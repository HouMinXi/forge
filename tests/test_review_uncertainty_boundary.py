"""Unverified product candidates and receipt metadata have separate boundaries."""

import copy
import json
import subprocess
from pathlib import Path

import pytest

from tests._outside_gate import outside_gate_root
from code_forge.autofix import StubAutoFixer
from code_forge.baseline import GitRefBaseline, ResolvedReview, resolve_baseline
from code_forge.factories import build_l1_provider
from code_forge.falsify import StubFalsifier
from code_forge.hold import _prompt_one, run_hold_ui
from code_forge.llm_invoke import LLMResult, Usage
from code_forge.machine import StateMachine
from code_forge.receipt import write_receipts
from code_forge.reviewer_json import _json_to_state_findings
from code_forge.source import compute_source_hash
from code_forge.state import (
    Disposition,
    Mode,
    State,
    StateFinding,
    Verdict,
    is_receipt_audit,
    load_state,
    save_state,
)
from code_forge.verify import parse_diff_files, run_verify


CONTENT = "const context = 1;\nconst value = 2;\nconst end = 3;\n"
DIFF = (
    "diff --git a/control.ts b/control.ts\n"
    "--- a/control.ts\n+++ b/control.ts\n"
    "@@ -1,2 +1,3 @@\n const context = 1;\n"
    "+const value = 2;\n const end = 3;\n"
)


def _finding(audit=False, disposition=Disposition.UNCERTAIN):
    return StateFinding(
        id="RECEIPT_UNTRUSTED" if audit else "l1-expert-untrusted-product",
        fingerprint="receipt-metadata" if audit else "product",
        source="UNTRUSTED",
        disposition=disposition,
        file="control.ts",
        line_range=[2, 2],
        description="excerpt metadata" if audit else "Product candidate without usable evidence",
    )


def _machine(tmp_path, mode=Mode.LOCAL, provider=None):
    (tmp_path / "control.ts").write_text(CONTENT, encoding="utf-8")
    resolved = ResolvedReview([Path("control.ts")], None, DIFF, "git")
    return StateMachine(
        mode=mode,
        falsifier=StubFalsifier(),
        autofixer=StubAutoFixer(),
        revert_fn=lambda finding: None,
        resolved_review=resolved,
        source_hash=compute_source_hash(git_diff=DIFF),
        baseline_spec_repr="uncertainty fixture",
        cwd=tmp_path,
        test_config_root=outside_gate_root(tmp_path),  # #160
        registry={},
        l0_runner=lambda *args: ([], []),
        l1_provider=provider or (lambda: ([], [], Usage(), 0.0)),
        l2_runner=lambda *args, **kwargs: ([], []),
        max_total_rounds=3,
    )


def _complete_excerpts():
    return [
        {
            "file": "control.ts",
            "start_line": 1,
            "end_line": 3,
            "content": CONTENT,
            "pass_name": name,
        }
        for name in ("qodo", "expert", "adversarial")
    ]


@pytest.mark.parametrize("with_audit", [False, True])
@pytest.mark.parametrize("source", ["UNTRUSTED", "L0"])
def test_prior_pass_is_invalidated_by_unresolved_review(tmp_path, monkeypatch, with_audit, source):
    monkeypatch.delenv("FORGE_HOLD_NONINTERACTIVE", raising=False)
    state_path = tmp_path / ".code-forge/state.json"
    excerpts = _complete_excerpts()
    first = _machine(tmp_path, provider=lambda: ([], excerpts, Usage(), 0.0))
    assert first.run() is Verdict.PASS
    assert load_state(state_path).converged is True

    def make_review():
        product = _finding()
        product.source = source
        findings = [product] if source == "UNTRUSTED" else []
        if with_audit:
            findings.append(_finding(audit=True))
        machine = _machine(tmp_path, provider=lambda: (findings, excerpts, Usage(), 0.0))
        if source == "L0":
            machine.l0_runner = lambda *args: ([product], [])
        snapshots = []
        persist = machine._persist_state

        def record_state():
            persist()
            snapshots.append(load_state(state_path))

        monkeypatch.setattr(machine, "_persist_state", record_state)
        return machine, snapshots

    for _ in range(2):
        machine, snapshots = make_review()
        assert machine.run() is Verdict.PENDING
        final = load_state(state_path)
        assert final.converged is False
        assert final.consecutive_clean_rounds == 0
        assert final.hold_reason == "1 UNCERTAIN finding(s) awaiting human disposition"
        assert snapshots and all(state.converged is False for state in snapshots)
        assert (
            next(f for f in final.findings if f.fingerprint == "product").disposition
            is Disposition.UNCERTAIN
        )
    if source == "UNTRUSTED":
        verified = run_verify(
            tmp_path,
            machine.source_hash,
            parse_diff_files(DIFF),
            diff_text=DIFF,
            required_cycles=1,
            cycles=machine._written_cycles,
            respect_floor=False,
        )
        assert verified.passed is False
        assert "convergence not established" in verified.reason
    run_hold_ui(final, state_path, input_fn=lambda prompt: "d", output_fn=lambda message: None)
    machine, snapshots = make_review()
    assert machine.run() is Verdict.PASS
    restored = load_state(state_path)
    assert restored.converged is True
    assert restored.consecutive_clean_rounds == 3
    assert [state.converged for state in snapshots[:-1]] == [False] * (len(snapshots) - 1)
    assert snapshots[-1].converged is True
    assert all(row["fixpoint"] == "CLEAN" for row in restored.round_history[-3:])


def test_clean_review_resume_sets_convergence_only_at_terminal(tmp_path, monkeypatch):
    state_path = tmp_path / ".code-forge/state.json"
    excerpts = _complete_excerpts()
    first = _machine(tmp_path, provider=lambda: ([], excerpts, Usage(), 0.0))
    assert first.run() is Verdict.PASS
    resumed = _machine(tmp_path, provider=lambda: ([], excerpts, Usage(), 0.0))
    snapshots = []
    persist = resumed._persist_state

    def record_state():
        persist()
        snapshots.append(load_state(state_path).converged)

    monkeypatch.setattr(resumed, "_persist_state", record_state)
    assert resumed.run() is Verdict.PASS
    assert snapshots[:-1] == [False] * (len(snapshots) - 1)
    assert snapshots[-1] is True
    assert load_state(state_path).consecutive_clean_rounds == 4


@pytest.mark.parametrize("source", ["UNTRUSTED", "L0"])
def test_ci_after_local_pass_keeps_explicit_uncertainty_policy(tmp_path, source):
    state_path = tmp_path / ".code-forge/state.json"
    excerpts = _complete_excerpts()
    first = _machine(tmp_path, provider=lambda: ([], excerpts, Usage(), 0.0))
    assert first.run() is Verdict.PASS
    product = _finding()
    product.source = source

    def provider():
        return [product] if source == "UNTRUSTED" else [], excerpts, Usage(), 0.0

    machine = _machine(tmp_path, mode=Mode.CI, provider=provider)
    if source == "L0":
        machine.l0_runner = lambda *args: ([product], [])
    assert machine.run() is Verdict.PASS
    final = load_state(state_path)
    assert final.converged is (source == "L0")
    assert final.hold_reason is None
    assert final.consecutive_clean_rounds == 0
    assert len(final.round_history) == 1


@pytest.mark.parametrize("with_audit", [False, True])
def test_untrusted_product_resets_fixpoint_and_requires_hold(tmp_path, with_audit):
    machine = _machine(tmp_path)
    product = _finding()
    machine._state.findings = [product] + ([_finding(audit=True)] if with_audit else [])
    assert machine.active_findings == [product]
    assert machine._fixpoint_reached().name == "RESET"
    assert machine._should_enter_hold() is True
    machine.mode = Mode.CI
    assert machine._should_enter_hold() is False


def test_metadata_only_is_clean_without_hold(tmp_path):
    machine = _machine(tmp_path)
    audit = _finding(audit=True)
    machine._state.findings = [audit]
    assert machine.active_findings == []
    assert machine.receipt_audit == [audit]
    assert machine._fixpoint_reached().name == "CLEAN"
    assert machine._should_enter_hold() is False


@pytest.mark.parametrize("choice", ["c", "d"])
def test_restored_hold_only_dispositions_the_product(tmp_path, monkeypatch, choice):
    monkeypatch.delenv("FORGE_HOLD_NONINTERACTIVE", raising=False)
    audit, product = _finding(audit=True), _finding()
    path = tmp_path / "state.json"
    save_state(State(findings=[audit, product], hold_reason="pending"), path)
    restored = load_state(path)
    original_audit = copy.deepcopy(restored.findings[0])
    prompts, output = [], []

    def input_fn(prompt):
        prompts.append(prompt)
        return choice

    run_hold_ui(restored, path, input_fn=input_fn, output_fn=output.append)
    again = load_state(path)
    assert len(prompts) == 1
    assert again.findings[0] == original_audit
    assert is_receipt_audit(again.findings[0])
    assert again.findings[1].disposition is (
        Disposition.CONFIRMED if choice == "c" else Disposition.DISMISSED
    )
    assert output[0] == "HOLD: 1 UNCERTAIN finding(s) need human disposition."
    assert again.hold_reason is None


def test_noninteractive_hold_reports_products_only(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_HOLD_NONINTERACTIVE", "1")
    state = State(findings=[_finding(audit=True), _finding()])
    output = []
    run_hold_ui(state, tmp_path / "state.json", input_fn=None, output_fn=output.append)
    assert output == ["HOLD: 1 UNCERTAIN finding(s) left recorded; noninteractive, not prompting."]
    assert all(f.disposition is Disposition.UNCERTAIN for f in state.findings)


def test_direct_prompt_cannot_promote_receipt_audit():
    audit = _finding(audit=True)
    snapshot = copy.deepcopy(audit)
    calls = []
    _prompt_one(audit, lambda prompt: calls.append(prompt) or "c", calls.append)
    assert audit == snapshot
    assert calls == []
    assert is_receipt_audit(audit)


def test_direct_prompt_can_confirm_untrusted_product():
    product = _finding()
    _prompt_one(product, lambda prompt: "c", lambda message: None)
    assert product.disposition is Disposition.CONFIRMED
    assert not is_receipt_audit(product)


@pytest.mark.parametrize("with_history", [False, True])
def test_persisted_hold_dismissal_survives_real_redetection(tmp_path, monkeypatch, caplog, with_history):
    monkeypatch.delenv("FORGE_HOLD_NONINTERACTIVE", raising=False)
    product, audit = _finding(), _finding(audit=True)
    path = tmp_path / ".code-forge/state.json"
    first = _machine(tmp_path)
    state = State(source_hash=first.source_hash, findings=[audit, product])
    if with_history:
        state.round_history = [{"round": 0, "dispositions": {product.fingerprint: "UNCERTAIN"}}]
    save_state(state, path)
    restored = load_state(path)
    run_hold_ui(restored, path, input_fn=lambda prompt: "d", output_fn=lambda message: None)
    history = copy.deepcopy(restored.round_history)
    excerpts = [
        {
            "file": "control.ts",
            "start_line": 1,
            "end_line": 3,
            "content": CONTENT,
            "pass_name": "qodo",
        }
    ]
    machine = _machine(tmp_path, provider=lambda: ([_finding()], excerpts, Usage(), 0.0))
    if with_history:
        # e759d71 (#46): a legacy round row carries no CLEAN/reset proof, so
        # inherited clean credit is refused instead of silently trusted.
        with caplog.at_level("WARNING", logger="code_forge"):
            assert machine.run() is Verdict.FAIL
        assert "legacy round lacks an explicit CLEAN/reset transition" in caplog.text
        final = load_state(path)
        assert final.converged is False
        assert final.consecutive_clean_rounds == 0
        assert (
            next(f for f in final.findings if f.fingerprint == product.fingerprint).disposition
            is Disposition.DISMISSED
        )
        assert final.round_history[: len(history)] == history
        return
    assert machine.run() is Verdict.PASS
    final = load_state(path)
    assert final.converged is True
    assert final.consecutive_clean_rounds == 3
    assert (
        next(f for f in final.findings if f.fingerprint == product.fingerprint).disposition
        is Disposition.DISMISSED
    )
    assert final.round_history[: len(history)] == history


@pytest.mark.parametrize("disposition", list(Disposition))
def test_receipts_preserve_untrusted_product_with_unverified_basis(tmp_path, disposition):
    product, audit = _finding(disposition=disposition), _finding(audit=True)
    snapshot = copy.deepcopy([audit, product])
    paths = write_receipts(tmp_path / "receipts", 0, [audit, product], "hash", [], tmp_path)
    expert = json.loads(paths[1].read_text(encoding="utf-8"))
    assert expert["findings_count"] == 1
    assert expert["findings"][0]["description"] == product.description
    assert expert["findings"][0]["disposition"] == disposition.value
    assert expert["findings"][0]["basis"]["authority"] == "infra-unavailable"
    assert expert["findings"][0]["basis"]["falsification_survived"] is False
    assert [audit, product] == snapshot


@pytest.mark.parametrize("mode", [Mode.LOCAL, Mode.CI])
def test_real_provider_product_and_metadata_have_distinct_terminal_state(tmp_path, monkeypatch, mode):
    """The actual producer/receipt/state paths run with an explicit stub transport."""
    resolved = ResolvedReview([Path("control.ts")], None, DIFF, "git")
    payload = {
        "findings": [],
        "code_excerpts": [{"file": "control.ts", "start_line": 1, "end_line": 3, "content": CONTENT}],
    }
    calls = []

    def transport(prompt, **kwargs):
        role = prompt.rsplit("You are a ", 1)[-1]
        calls.append(role)
        result = copy.deepcopy(payload)
        if role.startswith("senior engineer"):
            result["code_excerpts"][0]["content"] = "const context = 1;"
            result["findings"] = [
                {
                    "file": "control.ts",
                    "line": 2,
                    "severity": "P1",
                    "description": "Product candidate without usable evidence",
                }
            ]
        elif role.startswith("structural code reviewer"):
            result["code_excerpts"][0]["content"] = "\n".join(CONTENT.splitlines()[:2])
        return LLMResult(result, Usage(), 0.0)

    monkeypatch.setattr("code_forge.llm_invoke.llm_invoke", transport)
    provider = build_l1_provider("auto", resolved, backend=None, max_attempts=1)
    machine = _machine(tmp_path, mode=mode, provider=provider)
    returned = machine.run()
    persisted = load_state(tmp_path / ".code-forge/state.json")
    assert len(calls) == 3
    # fafe03d (#46): the expert excerpt is rejected, so that pass is
    # incomplete and the attempt fails in both modes.
    assert returned is Verdict.FAIL
    assert persisted.verdict is returned
    assert persisted.converged is False
    assert persisted.consecutive_clean_rounds == 0
    products = [
        f
        for f in persisted.findings
        if not is_receipt_audit(f) and f.disposition is not Disposition.DISMISSED
    ]
    audit = [f for f in persisted.findings if is_receipt_audit(f)]
    invalid = [f for f in persisted.findings if f.id == "RECEIPT_INVALID"]
    products = [f for f in products if f not in invalid]
    assert len(products) == 1
    assert products[0].source == "UNTRUSTED"
    assert products[0].disposition is Disposition.UNCERTAIN
    assert len(audit) == 1
    assert audit[0].id == "RECEIPT_UNTRUSTED"
    assert len(invalid) == 1 and invalid[0].disposition is Disposition.CONFIRMED
    assert [f for f in machine.active_findings if f not in invalid] == products
    assert persisted.hold_reason is None
    assert all(h.get("fixpoint") != "CLEAN" for h in persisted.round_history)
    receipts = sorted((tmp_path / ".code-forge/receipts").glob("receipt-*.json"))
    assert len(receipts) == 3
    expert = json.loads(receipts[1].read_text(encoding="utf-8"))
    assert expert["findings_count"] == 1
    assert expert["findings"][0]["basis"]["falsification_survived"] is False


@pytest.mark.parametrize("mode", [Mode.LOCAL, Mode.CI])
def test_well_formed_metadata_slip_keeps_pass_complete(tmp_path, monkeypatch, mode):
    """A one-line coordinate slip is audit metadata, not a rejected pass (#46)."""
    resolved = ResolvedReview([Path("control.ts")], None, DIFF, "git")
    lines = CONTENT.splitlines()

    def transport(prompt, **kwargs):
        role = prompt.rsplit("You are a ", 1)[-1]
        result = {
            "findings": [],
            "code_excerpts": [
                {"file": "control.ts", "start_line": 1, "end_line": 3, "content": CONTENT}
            ],
        }
        if role.startswith("senior engineer"):
            # Lines 1-2 quoted exactly but numbered as 2-3.
            result["code_excerpts"] = [
                {"file": "control.ts", "start_line": 2, "end_line": 3, "content": "\n".join(lines[:2])}
            ]
            result["findings"] = [
                {"file": "control.ts", "line": 2, "severity": "P1", "description": "Product candidate"}
            ]
        return LLMResult(result, Usage(), 0.0)

    monkeypatch.setattr("code_forge.llm_invoke.llm_invoke", transport)
    monkeypatch.delenv("FORGE_HOLD_NONINTERACTIVE", raising=False)
    provider = build_l1_provider("auto", resolved, backend=None, max_attempts=1)
    machine = _machine(tmp_path, mode=mode, provider=provider)
    returned = machine.run()
    persisted = load_state(tmp_path / ".code-forge/state.json")
    assert returned is (Verdict.PENDING if mode is Mode.LOCAL else Verdict.FAIL)
    assert persisted.converged is False
    audit = [f for f in persisted.findings if is_receipt_audit(f)]
    assert [f.id for f in audit] == ["RECEIPT_UNTRUSTED"]
    assert "misnumbered by -1" in audit[0].description
    products = [f for f in persisted.findings if f.id.startswith("l1-expert-")]
    assert len(products) == 1
    assert products[0].source == "L1"
    assert products[0].disposition is Disposition.UNCERTAIN
    invalid = [f for f in persisted.findings if f.id == "RECEIPT_INVALID"]
    receipt = json.loads((tmp_path / ".code-forge/receipts/receipt-c1p2.json").read_text())
    if mode is Mode.LOCAL:
        assert invalid == []
        assert receipt["pass_status"] == "completed"
        assert persisted.hold_reason is not None
    else:
        assert len(invalid) == 1


def _salvaged_duplicate_machine(root, monkeypatch, *, distinct=False):
    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=root, check=True, capture_output=True, text=True, timeout=10
        ).stdout

    git("init", "-q")
    (root / "control.ts").write_text("placeholder\n", encoding="utf-8")
    git("add", "control.ts")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-qm",
        "fixture",
    )
    lines = ["const value%d = %d;" % (i, i) for i in range(1, 31)]
    (root / "control.ts").write_text("\n".join(lines) + "\n", encoding="utf-8")
    git("add", "control.ts")
    resolved = resolve_baseline(
        GitRefBaseline("HEAD"), GitRefBaseline("INDEX"), [Path("control.ts")], root
    )
    raw = {"file": "control.ts", "line": 2, "severity": "P1", "description": "Same product candidate"}
    round_number = -1
    windows = [[(1, 20)], [(11, 30)], [(1, 10), (21, 30)]]

    def transport(prompt, **kwargs):
        nonlocal round_number
        role = prompt.rsplit("You are a ", 1)[-1]
        if role.startswith("structural code reviewer"):
            round_number += 1
        payload = {
            "findings": [],
            "code_excerpts": [
                {
                    "file": "control.ts",
                    "start_line": start,
                    "end_line": end,
                    "content": "\n".join(lines[start - 1 : end]),
                }
                for start, end in windows[round_number]
            ],
        }
        if role.startswith("senior engineer"):
            payload["findings"] = [copy.deepcopy(raw), copy.deepcopy(raw)]
            if distinct:
                payload["findings"].append(
                    {
                        "file": "control.ts",
                        "line": 12,
                        "severity": "P1",
                        "description": "Distinct product candidate",
                    }
                )
            payload["code_excerpts"] = [
                {"file": "control.ts", "start_line": 1, "end_line": 3, "content": lines[0]}
            ]
        return LLMResult(payload, Usage(), 0.0)

    monkeypatch.setattr("code_forge.llm_invoke.llm_invoke", transport)
    monkeypatch.delenv("FORGE_HOLD_NONINTERACTIVE", raising=False)
    source_hash = compute_source_hash(git_diff=resolved.git_diff)

    def make_machine():
        return StateMachine(
            mode=Mode.LOCAL,
            falsifier=StubFalsifier(),
            autofixer=StubAutoFixer(),
            revert_fn=lambda finding: None,
            resolved_review=resolved,
            source_hash=source_hash,
            baseline_spec_repr="owned scratch INDEX",
            cwd=root,
            test_config_root=outside_gate_root(root),  # #160
            registry={},
            l0_runner=lambda *args: ([], []),
            l1_provider=build_l1_provider("auto", resolved, backend=None, max_attempts=1),
            l2_runner=lambda *args, **kwargs: ([], []),
            max_total_rounds=3,
        )

    return make_machine, _json_to_state_findings({"findings": [raw]}, "expert")[0], resolved


def _assert_incomplete_expert_pass(state, receipt):
    """fafe03d (#46): a rejected excerpt keeps its pass incomplete.

    The salvaged UNTRUSTED candidates stay visible, but the attempt cannot
    authorize a clean cycle: RECEIPT_INVALID fails it and nothing converges.
    """
    assert state.verdict is Verdict.FAIL
    assert state.converged is False
    assert state.consecutive_clean_rounds == 0
    assert state.earned_clean_window["cycles"] == []
    invalid = [f for f in state.findings if f.id == "RECEIPT_INVALID"]
    assert len(invalid) == 1 and invalid[0].disposition is Disposition.CONFIRMED
    assert receipt["pass_status"] == "incomplete"


@pytest.mark.parametrize("with_history", [False, True])
@pytest.mark.parametrize("disposition", [Disposition.DISMISSED, Disposition.STYLE])
def test_duplicate_salvage_preserves_terminal_disposition_in_all_receipts(
    tmp_path, monkeypatch, caplog, with_history, disposition
):
    make_machine, prior, resolved = _salvaged_duplicate_machine(tmp_path, monkeypatch)
    state_path = tmp_path / ".code-forge/state.json"
    source_hash = compute_source_hash(git_diff=resolved.git_diff)
    prior.disposition = Disposition.UNCERTAIN if disposition is Disposition.DISMISSED else disposition
    history = [{"round": 0, "dispositions": {prior.fingerprint: "UNCERTAIN"}}] if with_history else []
    save_state(State(source_hash=source_hash, findings=[prior], round_history=history), state_path)
    if disposition is Disposition.DISMISSED:
        restored = load_state(state_path)
        run_hold_ui(restored, state_path, input_fn=lambda prompt: "d", output_fn=lambda message: None)

    machine = make_machine()
    with caplog.at_level("WARNING", logger="code_forge"):
        assert machine.run() is Verdict.FAIL
    final = load_state(state_path)
    if with_history:
        assert "legacy round lacks an explicit CLEAN/reset transition" in caplog.text
        # e759d71 (#46): legacy history without CLEAN/reset proof is refused
        # before any new attempt is published; the dismissal still persists.
        assert final.converged is False
        assert final.round_history == history
        assert not list((tmp_path / ".code-forge/receipts").glob("receipt-*.json"))
        assert [f.disposition for f in final.findings if f.fingerprint == prior.fingerprint] == [
            disposition
        ]
        return
    receipt = json.loads((tmp_path / ".code-forge/receipts/receipt-c1p2.json").read_text())
    _assert_incomplete_expert_pass(final, receipt)
    assert machine._written_cycles == [1]
    assert not (tmp_path / ".code-forge/receipts/receipt-c2p2.json").exists()
    assert final.round_history[: len(history)] == history
    products = [
        finding
        for finding in final.findings
        if finding.source == "UNTRUSTED" and not is_receipt_audit(finding)
    ]
    assert len(products) == 1
    assert products[0].disposition is disposition
    # Both salvaged duplicates carry the sticky terminal disposition.
    assert receipt["findings_count"] == 2
    assert [finding["disposition"] for finding in receipt["findings"]] == [disposition.value] * 2
    assert all(finding["basis"]["authority"] == "infra-unavailable" for finding in receipt["findings"])
    verification = run_verify(
        tmp_path,
        source_hash,
        parse_diff_files(resolved.git_diff),
        diff_text=resolved.git_diff,
        required_cycles=1,
        respect_floor=False,
    )
    assert verification.passed is False
    # A second invocation re-detects both duplicates; the sticky terminal
    # disposition must carry into the later cycle's receipt as well.
    resumed = make_machine()
    assert resumed.run() is Verdict.FAIL
    assert resumed._written_cycles == [2]
    later = json.loads((tmp_path / ".code-forge/receipts/receipt-c2p2.json").read_text())
    _assert_incomplete_expert_pass(load_state(state_path), later)
    assert later["findings_count"] == 2
    assert [finding["disposition"] for finding in later["findings"]] == [disposition.value] * 2


def test_duplicate_dismissal_keeps_distinct_unverified_candidate_open(tmp_path, monkeypatch):
    make_machine, prior, resolved = _salvaged_duplicate_machine(tmp_path, monkeypatch, distinct=True)
    prior.disposition = Disposition.DISMISSED
    source_hash = compute_source_hash(git_diff=resolved.git_diff)
    state_path = tmp_path / ".code-forge/state.json"
    save_state(State(source_hash=source_hash, findings=[prior]), state_path)
    machine = make_machine()
    assert machine.run() is Verdict.FAIL
    final = load_state(state_path)
    receipt = json.loads((tmp_path / ".code-forge/receipts/receipt-c1p2.json").read_text())
    _assert_incomplete_expert_pass(final, receipt)
    products = [f for f in final.findings if f.source == "UNTRUSTED"]
    assert len(products) == 2
    assert [f.disposition for f in products] == [Disposition.DISMISSED, Disposition.UNCERTAIN]
    assert receipt["findings_count"] == 3
    assert [f["disposition"] for f in receipt["findings"]] == ["DISMISSED", "DISMISSED", "UNCERTAIN"]
    verification = run_verify(
        tmp_path,
        source_hash,
        parse_diff_files(resolved.git_diff),
        diff_text=resolved.git_diff,
        required_cycles=1,
        respect_floor=False,
    )
    assert verification.passed is False
    assert verification.reason == "earned window has 0 cycles; verifier floor demands 1"


def test_unresolved_duplicates_remain_visible_and_uncertain(tmp_path, monkeypatch):
    make_machine, _, resolved = _salvaged_duplicate_machine(tmp_path, monkeypatch)
    machine = make_machine()
    assert machine.run() is Verdict.FAIL
    products = [f for f in machine.active_findings if f.source == "UNTRUSTED"]
    assert len(products) == 1
    assert products[0].disposition is Disposition.UNCERTAIN
    receipt = json.loads((tmp_path / ".code-forge/receipts/receipt-c1p2.json").read_text())
    _assert_incomplete_expert_pass(load_state(tmp_path / ".code-forge/state.json"), receipt)
    assert receipt["findings_count"] == 2
    assert [f["disposition"] for f in receipt["findings"]] == ["UNCERTAIN", "UNCERTAIN"]


def test_two_distinct_unverified_candidates_keep_separate_hold_decisions(tmp_path, monkeypatch):
    make_machine, _, _ = _salvaged_duplicate_machine(tmp_path, monkeypatch, distinct=True)
    machine = make_machine()
    assert machine.run() is Verdict.FAIL
    assert len([f for f in machine.active_findings if f.source == "UNTRUSTED"]) == 2
    state_path = tmp_path / ".code-forge/state.json"
    state = load_state(state_path)
    prompts, output = [], []
    choices = iter(["d", "s"])

    def input_fn(prompt):
        prompts.append(prompt)
        return next(choices)

    run_hold_ui(state, state_path, input_fn=input_fn, output_fn=output.append)
    assert len(prompts) == 2
    assert output[0] == "HOLD: 2 UNCERTAIN finding(s) need human disposition."
    restored = load_state(state_path)
    assert [f.disposition for f in restored.findings if f.source == "UNTRUSTED"] == [
        Disposition.DISMISSED,
        Disposition.UNCERTAIN,
    ]
    resumed = make_machine()
    assert resumed.run() is Verdict.FAIL
    receipt = json.loads((tmp_path / ".code-forge/receipts/receipt-c2p2.json").read_text())
    _assert_incomplete_expert_pass(load_state(state_path), receipt)
    assert [f["disposition"] for f in receipt["findings"]] == ["DISMISSED", "DISMISSED", "UNCERTAIN"]


@pytest.mark.parametrize("inherited_policy", ["signing", "hooks", "both"])
def test_duplicate_git_fixture_ignores_inherited_commit_policy(tmp_path, monkeypatch, inherited_policy):
    config = tmp_path / "gitconfig"
    config.write_text("", encoding="utf-8")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    signer = tmp_path / "signer"
    hook = hooks / "pre-commit"
    for executable in (signer, hook):
        executable.write_text(
            '#!/bin/sh\nprintf "%s\\n" invoked >> "$0.invoked"\nexit 23\n',
            encoding="utf-8",
        )
        executable.chmod(0o700)
    values = {"gpg.program": str(signer), "user.signingkey": "fixture"}
    if inherited_policy in ("signing", "both"):
        values["commit.gpgsign"] = "true"
    if inherited_policy in ("hooks", "both"):
        values["core.hooksPath"] = str(hooks)
    for key, value in values.items():
        subprocess.run(
            ["git", "config", "--file", str(config), key, value],
            check=True,
            capture_output=True,
            timeout=10,
        )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    control = tmp_path / "control"
    control.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=control, check=True, capture_output=True, timeout=10)
    rejected = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "control",
        ],
        cwd=control,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert rejected.returncode != 0
    marker = Path(str(hook if inherited_policy in ("hooks", "both") else signer) + ".invoked")
    assert marker.read_text(encoding="utf-8") == "invoked\n"
    markers = {
        executable: Path(str(executable) + ".invoked").read_bytes()
        if Path(str(executable) + ".invoked").exists()
        else None
        for executable in (signer, hook)
    }
    subject = tmp_path / "subject"
    subject.mkdir()
    _, _, resolved = _salvaged_duplicate_machine(subject, monkeypatch)
    assert "+const value2 = 2;" in resolved.git_diff
    assert (
        subprocess.check_output(["git", "log", "-1", "--format=%G?"], cwd=subject, timeout=10).strip()
        == b"N"
    )
    for executable, before in markers.items():
        path = Path(str(executable) + ".invoked")
        assert (path.read_bytes() if path.exists() else None) == before
    for key in ("commit.gpgsign", "core.hooksPath"):
        local = subprocess.run(
            ["git", "config", "--local", "--get", key], cwd=subject, capture_output=True, timeout=10
        )
        assert local.returncode == 1


def test_raw_duplicate_receipts_follow_canonical_l0_precedence(tmp_path):
    first, second = _finding(), _finding(disposition=Disposition.DISMISSED)
    second.description = "Different wording at the same location"
    canonical = _finding(disposition=Disposition.CONFIRMED)
    canonical.source = "L0"
    machine = _machine(tmp_path, mode=Mode.CI, provider=lambda: ([first, second], [], Usage(), 0.0))
    machine.l0_runner = lambda *args: ([canonical], [])
    machine._execute_round(0)
    assert machine._state.findings == [canonical]
    receipt = json.loads((tmp_path / ".code-forge/receipts/receipt-c1p2.json").read_text())
    assert [f["disposition"] for f in receipt["findings"]] == ["CONFIRMED", "CONFIRMED"]
    assert all(f["basis"]["authority"] == "infra-unavailable" for f in receipt["findings"])
    assert [f["description"] for f in receipt["findings"]] == [first.description, second.description]


@pytest.mark.parametrize("mode", [Mode.CI, Mode.LOCAL])
def test_explicit_host_gap_blocks_native_settlement_even_with_root_coverage(tmp_path, mode):
    from code_forge.machine import L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap("qodo", "synthetic-1", "a" * 64, 0, "unbound")
    excerpts = _complete_excerpts()
    machine = _machine(
        tmp_path,
        mode=mode,
        provider=lambda: L1EvidenceBatch([], excerpts, Usage(), 0.0, (gap,)),
    )
    assert machine.run() is Verdict.FAIL
    persisted = load_state(tmp_path / ".code-forge/state.json")
    assert persisted.l1_evidence_gaps == (gap,)
    assert not persisted.converged
    assert persisted.consecutive_clean_rounds == 0
    assert any("unresolved host evidence gaps" in s for s in persisted.infra_errors)
    receipts = [
        json.loads((tmp_path / ".code-forge/receipts" / f"receipt-c1p{i}.json").read_text())
        for i in (1, 2, 3)
    ]
    assert [r["pass_status"] for r in receipts] == ["incomplete", "completed", "completed"]
    assert all(r["code_excerpts"] for r in receipts)
    checked = run_verify(
        tmp_path,
        machine.source_hash,
        parse_diff_files(DIFF),
        diff_text=DIFF,
        required_cycles=1,
        cycles=[1],
        respect_floor=False,
    )
    assert not checked.passed


@pytest.mark.parametrize("mode", [Mode.CI, Mode.LOCAL])
def test_explicit_complete_batch_keeps_legacy_gate(tmp_path, mode):
    from code_forge.machine import L1EvidenceBatch

    excerpts = _complete_excerpts()
    machine = _machine(
        tmp_path,
        mode=mode,
        provider=lambda: L1EvidenceBatch([], excerpts, Usage(), 0.0, ()),
    )
    assert machine.run() is Verdict.PASS
    raw = json.loads((tmp_path / ".code-forge/state.json").read_text())
    assert "l1_evidence_gaps" not in raw
    assert raw["converged"]


def test_explicit_gap_state_cannot_be_loaded_as_pass(tmp_path):
    from code_forge.errors import CorruptedStateError
    from code_forge.state import L1EvidenceGap

    path = tmp_path / "state.json"
    gap = L1EvidenceGap("expert", "synthetic", "b" * 64, None, "incomplete_envelope")
    save_state(
        State(
            source_hash=compute_source_hash(git_diff=DIFF), l1_evidence_gaps=(gap,), verdict=Verdict.FAIL
        ),
        path,
    )
    assert load_state(path).l1_evidence_gaps == (gap,)
    raw = json.loads(path.read_text())
    raw["verdict"] = Verdict.PASS.value
    raw["converged"] = True
    path.write_text(json.dumps(raw))
    with pytest.raises(CorruptedStateError, match="unresolved host evidence"):
        load_state(path)


def test_host_gap_native_settlement_preserves_sibling_disposition(tmp_path):
    from code_forge.machine import L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap("qodo", "synthetic-g1", "1" * 64, 0, "invalid_slot")
    sibling = StateFinding(
        id="l1-expert-synthetic-sibling",
        fingerprint="synthetic-sibling",
        source="L1",
        disposition=Disposition.UNCERTAIN,
        file="control.ts",
        line_range=[2, 2],
        description="Synthetic advisory",
    )
    calls = []
    machine = _machine(
        tmp_path,
        mode=Mode.CI,
        provider=lambda: L1EvidenceBatch([sibling], _complete_excerpts(), Usage(), 0.0, (gap,)),
    )

    class DismissFixture(StubFalsifier):
        def falsify(self, finding):
            calls.append(finding.fingerprint)
            return Disposition.DISMISSED

    machine.falsifier = DismissFixture()
    assert machine.run() is Verdict.FAIL
    assert calls == ["synthetic-sibling"]
    state = load_state(tmp_path / ".code-forge/state.json")
    assert state.l1_evidence_gaps == (gap,)
    assert (
        next(f for f in state.findings if f.fingerprint == "synthetic-sibling").disposition
        is Disposition.DISMISSED
    )


def test_previous_clean_credit_cannot_increment_on_host_gap(tmp_path):
    from code_forge.machine import L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    excerpts = _complete_excerpts()
    before = _machine(tmp_path, provider=lambda: ([], excerpts, Usage(), 0.0))
    assert before.run() is Verdict.PASS
    baseline = load_state(tmp_path / ".code-forge/state.json")
    assert baseline.consecutive_clean_rounds == 3
    gap = L1EvidenceGap("expert", "synthetic-2", "2" * 64, None, "incomplete_envelope")
    after = _machine(tmp_path, provider=lambda: L1EvidenceBatch([], excerpts, Usage(), 0.0, (gap,)))
    assert after.run() is Verdict.FAIL
    state = load_state(tmp_path / ".code-forge/state.json")
    assert not state.converged
    assert state.l1_evidence_gaps == (gap,)
    assert state.consecutive_clean_rounds <= baseline.consecutive_clean_rounds


def test_duplicate_gap_rejected_on_serialization(tmp_path):
    from code_forge.state import L1EvidenceGap

    g = L1EvidenceGap("expert", "synthetic-3", "3" * 64, 0, "unbound")
    with pytest.raises(ValueError, match="duplicate"):
        save_state(State(l1_evidence_gaps=(g, g)), tmp_path / "state.json")


@pytest.mark.parametrize("interrupted", [False, True])
def test_host_gap_refuses_unsupported_same_source_resume(tmp_path, monkeypatch, interrupted):
    from code_forge.machine import L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap("qodo", "synthetic-resume", "4" * 64, 0, "unbound")
    excerpts = _complete_excerpts()
    first = _machine(
        tmp_path,
        provider=lambda: L1EvidenceBatch([], excerpts, Usage(), 0.0, (gap,)),
    )
    state_path = tmp_path / ".code-forge/state.json"
    if interrupted:
        persist = first._persist_state
        stopped = False

        def interrupt_after_gap_checkpoint():
            nonlocal stopped
            persist()
            if first._state.l1_evidence_gaps and not stopped:
                stopped = True
                raise KeyboardInterrupt

        monkeypatch.setattr(first, "_persist_state", interrupt_after_gap_checkpoint)
        with pytest.raises(KeyboardInterrupt):
            first.run()
        assert stopped
    else:
        assert first.run() is Verdict.FAIL
    before = load_state(state_path)
    assert before.l1_evidence_gaps == (gap,)
    receipts = tmp_path / ".code-forge/receipts"
    originals = {p.name: p.read_bytes() for p in receipts.glob("receipt-*.json")}
    if not interrupted:
        assert originals
    calls = []

    def provider():
        calls.append("called")
        return L1EvidenceBatch([], excerpts, Usage(), 0.0, ())

    for _ in range(2):
        resumed = _machine(tmp_path, provider=provider)
        assert resumed.run() is Verdict.FAIL
        persisted = load_state(state_path)
        assert persisted.l1_evidence_gaps == (gap,)
        assert not persisted.converged
        assert persisted.consecutive_clean_rounds == before.consecutive_clean_rounds
        assert persisted.round_history == before.round_history
        assert any("host evidence gap recovery is unsupported" in e for e in persisted.infra_errors)
        assert {p.name: p.read_bytes() for p in receipts.glob("receipt-*.json")} == originals
    assert calls == []


@pytest.mark.parametrize("require_convergence", [False, True])
def test_prior_clean_receipts_cannot_override_current_host_gap(tmp_path, require_convergence):
    from code_forge.machine import L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    excerpts = _complete_excerpts()
    first = _machine(tmp_path, provider=lambda: ([], excerpts, Usage(), 0.0))
    assert first.run() is Verdict.PASS

    def verify_prior_cycle():
        return run_verify(
            tmp_path,
            first.source_hash,
            parse_diff_files(DIFF),
            diff_text=DIFF,
            required_cycles=1,
            cycles=[1],
            respect_floor=False,
            require_convergence=require_convergence,
        )

    assert verify_prior_cycle().passed
    gap = L1EvidenceGap("qodo", "synthetic-verify", "5" * 64, 0, "unbound")
    newer = _machine(
        tmp_path,
        provider=lambda: L1EvidenceBatch([], excerpts, Usage(), 0.0, (gap,)),
    )
    assert newer.run() is Verdict.FAIL
    assert load_state(tmp_path / ".code-forge/state.json").l1_evidence_gaps == (gap,)
    result = verify_prior_cycle()
    assert not result.passed
    assert "unresolved host evidence gaps" in result.reason
    default_result = run_verify(
        tmp_path,
        first.source_hash,
        parse_diff_files(DIFF),
        diff_text=DIFF,
        required_cycles=1,
        respect_floor=False,
        require_convergence=require_convergence,
    )
    assert not default_result.passed
    assert "unresolved host evidence gaps" in default_result.reason


@pytest.mark.parametrize("malformed", [None, {}, 0, ""])
def test_verify_refuses_malformed_gap_field_for_same_source(tmp_path, malformed):
    excerpts = _complete_excerpts()
    first = _machine(tmp_path, provider=lambda: ([], excerpts, Usage(), 0.0))
    assert first.run() is Verdict.PASS
    state_path = tmp_path / ".code-forge/state.json"
    raw = json.loads(state_path.read_text())

    def verify():
        return run_verify(
            tmp_path,
            first.source_hash,
            parse_diff_files(DIFF),
            diff_text=DIFF,
            required_cycles=1,
            cycles=[1],
            respect_floor=False,
        )

    raw["l1_evidence_gaps"] = []
    state_path.write_text(json.dumps(raw))
    assert verify().passed
    raw["l1_evidence_gaps"] = malformed
    state_path.write_text(json.dumps(raw))
    result = verify()
    assert not result.passed
    assert "malformed host evidence gaps" in result.reason
    raw["source_hash"] = "7" * 64
    state_path.write_text(json.dumps(raw))
    assert verify().passed


@pytest.mark.parametrize("source_identity", [None, "", "not-a-digest"])
def test_gap_state_without_source_identity_refuses_verification_and_resume(tmp_path, source_identity):
    from code_forge.errors import CorruptedStateError
    from code_forge.machine import L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    excerpts = _complete_excerpts()
    first = _machine(tmp_path, provider=lambda: ([], excerpts, Usage(), 0.0))
    assert first.run() is Verdict.PASS
    gap = L1EvidenceGap("qodo", "synthetic-source", "6" * 64, 0, "unbound")
    newer = _machine(
        tmp_path,
        provider=lambda: L1EvidenceBatch([], excerpts, Usage(), 0.0, (gap,)),
    )
    assert newer.run() is Verdict.FAIL
    state_path = tmp_path / ".code-forge/state.json"
    raw = json.loads(state_path.read_text())
    raw["source_hash"] = source_identity
    state_path.write_text(json.dumps(raw))
    original = state_path.read_bytes()
    result = run_verify(
        tmp_path,
        first.source_hash,
        parse_diff_files(DIFF),
        diff_text=DIFF,
        required_cycles=1,
        cycles=[1],
        respect_floor=False,
    )
    assert not result.passed
    assert "host evidence gaps lack valid source identity" in result.reason

    def provider():
        pytest.fail("unidentified gap state must not reach provider")

    with pytest.raises(CorruptedStateError, match="host evidence gaps lack valid source identity"):
        _machine(tmp_path, provider=provider).run()
    assert state_path.read_bytes() == original


def test_save_refuses_host_gap_without_source_identity(tmp_path):
    from code_forge.errors import CorruptedStateError
    from code_forge.state import L1EvidenceGap

    path = tmp_path / "state.json"
    gap = L1EvidenceGap("expert", "synthetic-source-save", "8" * 64, 0, "unbound")
    save_state(State(verdict=Verdict.FAIL), path)
    original = path.read_bytes()
    with pytest.raises(CorruptedStateError, match="host evidence gaps lack valid source identity"):
        save_state(State(l1_evidence_gaps=(gap,), verdict=Verdict.FAIL), path)
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "case",
    [
        "zero",
        "bound",
        "root_empty",
        "invalid_first",
        "invalid_last",
        "unknown_ref",
        "missing_findings",
        "null_findings",
        "object_findings",
        "duplicate_findings",
        "length",
        "filtered",
        "refused",
        "missing_done",
        "wrong_origin",
        "wrong_body",
        "invalid_host_flag",
    ],
)
def test_explicit_synthetic_numbered_packet_to_native_settlement(tmp_path, case):
    """Only fixed, manually authored records from a synthetic local Git tree."""
    import hashlib
    from dataclasses import replace

    from code_forge.evidence_binding import bind
    from code_forge.frozen_source import FrozenSource
    from code_forge.machine import L1EvidenceBatch
    from code_forge.numbered_response import (
        CompletionReceipt,
        ResponseContractError,
        ResponseLimits,
        parse_numbered_response,
    )
    from code_forge.state import L1EvidenceGap
    from code_forge.visible_evidence import RegisteredEvidence, verify_body

    frozen = tmp_path / "frozen"
    frozen.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(frozen), *args], timeout=10).decode().strip()

    git("init", "-q", "--template=")
    (frozen / "control.ts").write_bytes(CONTENT.encode())
    git("add", "control.ts")
    tree = git("write-tree")
    reader = FrozenSource(
        frozen, "synthetic-owned", tree, blob_limit=4096, cache_limit=4096, git_timeout=5
    )
    primary = reader.read("control.ts", 2, 2)
    context = reader.read("control.ts", 3, 3)
    registration = (
        RegisteredEvidence("r:value", primary, 0, 0, "user"),
        RegisteredEvidence("r:end", context, 0, 1, "user"),
    )
    request = json.dumps(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": json.dumps(entry.expected_block())}
                        for entry in registration
                    ],
                }
            ],
        }
    ).encode()
    manifest = verify_body(
        request,
        "r",
        registration,
        body_limit=8192,
        required_groups=(("synthetic-context", frozenset({primary.span, context.span})),),
    )
    # Frozen evidence is not a mutable checkout read.
    (frozen / "control.ts").write_text("const unrelated = 99;\n")

    good = {
        "severity": "P3",
        "description": "synthetic harmless advisory",
        "evidence_refs": ["r:value"],
        "primary_ref": "r:value",
    }
    invalid = {**good, "primary_ref": 17}
    unknown = {**good, "evidence_refs": ["r:old"], "primary_ref": "r:old"}
    findings = {
        "zero": [],
        "bound": [good],
        "root_empty": [good],
        "invalid_first": [invalid, good],
        "invalid_last": [good, invalid],
        "unknown_ref": [unknown],
    }.get(case, [])
    roots = [] if case == "root_empty" else _complete_excerpts()
    payload = {"findings": findings, "code_excerpts": roots}
    if case == "missing_findings":
        del payload["findings"]
    elif case == "null_findings":
        payload["findings"] = None
    elif case == "object_findings":
        payload["findings"] = {}
    body = json.dumps(payload).encode()
    if case == "duplicate_findings":
        body = body[:-1] + b',"findings":[]}'
    digest = hashlib.sha256(body).hexdigest()
    receipt = CompletionReceipt(
        "synthetic-send",
        "synthetic-send",
        digest,
        manifest.body_digest,
        True,
        0,
        0,
        "stop",
        False,
        False,
        True,
        True,
        False,
        True,
    )
    changes = {
        "length": {"finish_reason": "length"},
        "filtered": {"finish_reason": "content_filter"},
        "refused": {"refused_or_filtered": True},
        "missing_done": {"done_frame": False},
        "wrong_origin": {"response_send_id": "different"},
        "wrong_body": {"request_body_digest": "0" * 64},
        "invalid_host_flag": {"verified_transport": "false"},
    }
    receipt = replace(receipt, **changes.get(case, {}))
    protocol_errors = {
        "missing_findings",
        "null_findings",
        "object_findings",
        "duplicate_findings",
        "length",
        "filtered",
        "refused",
        "missing_done",
        "wrong_origin",
        "invalid_host_flag",
    }
    candidates = []
    gaps = []
    excerpts = []
    # This adapter is deliberately a test fixture, not an automatic review
    # provider. Expected cases and the only admissible synthetic claim are fixed.
    if case in protocol_errors:
        with pytest.raises(ResponseContractError):
            parse_numbered_response(body, receipt, ResponseLimits(8192, 12, 8, 4, 64))
        gaps.append(L1EvidenceGap("qodo", "synthetic-send", digest, None, "incomplete_envelope"))
    else:
        parsed = parse_numbered_response(body, receipt, ResponseLimits(8192, 12, 8, 4, 64))
        assert parsed.body == body
        batch = bind(parsed, manifest)
        if case == "wrong_body":
            assert batch.unresolved and batch.error
            gaps.append(L1EvidenceGap("qodo", "synthetic-send", digest, None, "incomplete_envelope"))
        else:
            assert batch.error is None
            excerpts = json.loads(parsed.original_root_fields)["code_excerpts"]
            assert excerpts == roots
            expected_bound = {"bound": 0, "root_empty": 0, "invalid_first": 1, "invalid_last": 0}
            expected_bad = {"invalid_first": 0, "invalid_last": 1, "unknown_ref": 0}
            if case in expected_bad:
                slot = batch.bindings[expected_bad[case]]
                assert not slot.bound and slot.slot.index == expected_bad[case]
                gaps.append(
                    L1EvidenceGap(
                        "qodo",
                        "synthetic-send",
                        digest,
                        slot.slot.index,
                        "invalid_slot" if slot.slot.error else "unbound",
                    )
                )
            if case in expected_bound:
                item = batch.bindings[expected_bound[case]]
                assert item.bound and item.primary == primary.span
                assert item.required_context == {context.span}
                assert item.selected == {primary.span}
                assert reader.recover(context.span).raw == b"const end = 3;\n"
                recovered = reader.recover(item.primary).raw
                assert recovered == b"const value = 2;\n"
                candidates.append(
                    StateFinding(
                        id="l1-expert-synthetic-numbered",
                        fingerprint="synthetic-numbered",
                        source="L1",
                        disposition=Disposition.UNCERTAIN,
                        file="control.ts",
                        line_range=[2, 2],
                        description="synthetic harmless advisory",
                        severity="P3",
                        excerpt=recovered.decode(),
                    )
                )
            assert len(batch.bindings) == len(candidates) + len(gaps)

    calls = []

    class DismissFixture(StubFalsifier):
        def falsify(self, finding):
            calls.append(finding.fingerprint)
            return Disposition.DISMISSED

    review = tmp_path / "review"
    review.mkdir()
    machine = _machine(
        review,
        mode=Mode.CI,
        provider=lambda: L1EvidenceBatch(candidates, excerpts, Usage(), 0.0, tuple(gaps)),
    )
    machine.falsifier = DismissFixture()
    expected = Verdict.PASS if case in ("zero", "bound") else Verdict.FAIL
    assert machine.run() is expected
    state = load_state(review / ".code-forge/state.json")
    assert state.l1_evidence_gaps == tuple(gaps)
    assert state.converged is (expected is Verdict.PASS)
    if gaps:
        assert state.consecutive_clean_rounds == 0
        assert any("unresolved host evidence gaps" in e for e in state.infra_errors)
    if candidates:
        assert calls == ["synthetic-numbered"]
        assert (
            next(f for f in state.findings if f.fingerprint == "synthetic-numbered").disposition
            is Disposition.DISMISSED
        )
    else:
        assert calls == []
    receipts = [
        json.loads((review / ".code-forge/receipts" / f"receipt-c1p{i}.json").read_text())
        for i in (1, 2, 3)
    ]
    if gaps:
        assert receipts[0]["pass_status"] == "incomplete"
    if case == "root_empty":
        assert all(not r["code_excerpts"] for r in receipts)
        assert state.consecutive_clean_rounds == 0
    checked = run_verify(
        review,
        machine.source_hash,
        parse_diff_files(DIFF),
        diff_text=DIFF,
        required_cycles=1,
        cycles=[1],
        respect_floor=False,
    )
    assert checked.passed is (expected is Verdict.PASS)


@pytest.mark.parametrize("blocked_first", [False, True])
def test_explicit_required_context_gap_never_dispatches_blocked_finding(tmp_path, blocked_first):
    from code_forge.machine import ContextBlockedFinding, L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap("qodo", "synthetic-context", "a" * 64, 0, "required_context_incomplete")

    def candidate(key):
        return StateFinding(
            id=f"l1-qodo-{key}",
            fingerprint=key,
            source="L1",
            disposition=Disposition.UNCERTAIN,
            file="control.ts",
            line_range=[2, 2],
            description=f"synthetic {key}",
            excerpt="const value = 2;\n",
        )

    blocked = candidate("blocked")
    sibling = candidate("sibling")
    candidates = [blocked, sibling] if blocked_first else [sibling, blocked]
    calls = []

    class DismissFixture(StubFalsifier):
        def falsify(self, finding):
            calls.append(finding.id)
            return Disposition.DISMISSED

    machine = _machine(
        tmp_path,
        mode=Mode.CI,
        provider=lambda: L1EvidenceBatch(
            candidates,
            _complete_excerpts(),
            Usage(),
            0.0,
            (gap,),
            (ContextBlockedFinding(blocked.id, gap),),
        ),
    )
    machine.falsifier = DismissFixture()
    assert machine.run() is Verdict.FAIL
    state = load_state(tmp_path / ".code-forge/state.json")
    assert calls == [sibling.id]
    assert getattr(state.l1_evidence_gaps[0], "finding_id", None) == blocked.id
    stored = {f.id: f for f in state.findings}
    assert stored[blocked.id].disposition is Disposition.UNCERTAIN
    assert stored[blocked.id].error == "host required context incomplete; falsifier not invoked"
    assert stored[sibling.id].disposition is Disposition.DISMISSED
    assert not state.converged and state.consecutive_clean_rounds == 0
    assert (
        json.loads((tmp_path / ".code-forge/receipts/receipt-c1p1.json").read_text())["pass_status"]
        == "incomplete"
    )


def test_unmatched_required_context_gap_cannot_start_falsification(tmp_path):
    from code_forge.machine import ContextBlockedFinding, L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap("qodo", "synthetic-context-orphan", "b" * 64, 0, "required_context_incomplete")
    machine = _machine(
        tmp_path,
        mode=Mode.CI,
        provider=lambda: L1EvidenceBatch(
            [],
            _complete_excerpts(),
            Usage(),
            0.0,
            (gap,),
            (ContextBlockedFinding("absent", gap),),
        ),
    )
    with pytest.raises(ValueError, match="unmatched host context-blocked candidate"):
        machine.run()
    state = load_state(tmp_path / ".code-forge/state.json")
    assert state.l1_evidence_gaps == (gap,)
    assert not state.converged


def test_context_block_without_gap_cannot_leave_previous_pass(tmp_path):
    from code_forge.machine import ContextBlockedFinding, L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    first = _machine(tmp_path, provider=lambda: ([], _complete_excerpts(), Usage(), 0.0))
    assert first.run() is Verdict.PASS
    gap = L1EvidenceGap("qodo", "synthetic-context-missing", "c" * 64, 0, "required_context_incomplete")
    machine = _machine(
        tmp_path,
        mode=Mode.CI,
        provider=lambda: L1EvidenceBatch(
            [],
            _complete_excerpts(),
            Usage(),
            0.0,
            (),
            (ContextBlockedFinding("absent", gap),),
        ),
    )
    with pytest.raises(ValueError, match="unmatched host required-context gap"):
        machine.run()
    state = load_state(tmp_path / ".code-forge/state.json")
    assert state.verdict is Verdict.FAIL and not state.converged
    assert "unmatched host required-context gap" in state.infra_errors
    assert state.l1_evidence_record_incomplete
    checked = run_verify(
        tmp_path,
        first.source_hash,
        parse_diff_files(DIFF),
        diff_text=DIFF,
        required_cycles=1,
        cycles=[1],
        respect_floor=False,
    )
    assert not checked.passed and "incomplete host evidence record" in checked.reason

    def provider():
        pytest.fail("unidentified incomplete record must not resume provider")

    assert _machine(tmp_path, provider=provider).run() is Verdict.FAIL
    assert load_state(tmp_path / ".code-forge/state.json").l1_evidence_record_incomplete


@pytest.mark.parametrize(
    "case",
    [
        "agree",
        "different",
        "missing_context",
        "extra_context",
        "budget",
        "wrong_finding",
        "missing_root",
    ],
)
def test_native_local_required_context_positive_and_refusal(tmp_path, case):
    """A fixed toy numeric behavior; the local responder is not a model."""
    from dataclasses import asdict
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    import code_forge.llm_invoke as invoke_module
    from code_forge.backend import BackendConfig
    from code_forge.falsify_real import RealFalsifier
    from code_forge.frozen_source import FrozenSource
    from code_forge.visible_evidence import LocalReviewContext

    frozen = tmp_path / "frozen"
    frozen.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(frozen), *args], timeout=10).decode().strip()

    git("init", "-q", "--template=")
    (frozen / "control.ts").write_text(CONTENT)
    (frozen / "wrapper.txt").write_text("expected number is set in setting.txt\n")
    expected_text = "expected = 3\n" if case == "different" else "expected = 2\n"
    (frozen / "setting.txt").write_text(expected_text)
    (frozen / "other1.txt").write_text("unrelated note one\n")
    (frozen / "other2.txt").write_text("unrelated note two\n")
    git("add", ".")
    tree = git("write-tree")
    reader = FrozenSource(
        frozen, "synthetic-context", tree, blob_limit=4096, cache_limit=8192, git_timeout=5
    )
    a = reader.read("control.ts", 2, 2)
    b = reader.read("wrapper.txt", 1, 1)
    c = reader.read("setting.txt", 1, 1)
    d = reader.read("other1.txt", 1, 1)
    e = reader.read("other2.txt", 1, 1)
    context = (("r:b", b), ("r:c", c))
    if case == "missing_context":
        context = context[:1]
    elif case == "extra_context":
        context += (("r:d", d),)
    finding = StateFinding(
        id="l1-qodo-toy-number",
        fingerprint="toy-number",
        source="L1",
        disposition=Disposition.UNCERTAIN,
        file="control.ts",
        line_range=[2, 2],
        description="the displayed number differs from the configured fixture number",
        excerpt=a.text,
    )
    prepared_context = LocalReviewContext(
        finding.id if case != "wrong_finding" else "another-fixture",
        "r",
        "r:a",
        (("r:a", a),),
        context,
        (
            ("ab", frozenset({a.span, b.span})),
            ("bc", frozenset({b.span, c.span})),
            ("unrelated", frozenset({d.span, e.span})),
        ),
        1 if case == "budget" else 16384,
    )
    captured = []
    shared_transport_calls = []
    original_transport = invoke_module._invoke_openai

    def shared_transport(*args, **kwargs):
        shared_transport_calls.append(True)
        return original_transport(*args, **kwargs)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.loads(body)
            blocks = payload["messages"][0]["content"]
            captured.append(blocks)
            # This responder implements only the toy oracle: compare two
            # literal expected labels in the manually supplied fixed records.
            # It is neither a general verifier nor a model.
            matching = any(
                item["text"]
                == json.dumps(
                    {
                        "kind": "forge.evidence.v1",
                        "ref": "r:c",
                        "span": asdict(c.span),
                        "source_text": "expected = 3\n",
                    },
                    ensure_ascii=True,
                    sort_keys=True,
                    allow_nan=False,
                    separators=(",", ":"),
                )
                for item in blocks
            )
            verdict = "CONFIRMED" if matching else "DISMISSED"
            reply = json.dumps(
                {
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "content": json.dumps(
                                    {
                                        "verdict": verdict,
                                        "reasoning": "fixed comparison of toy literal values",
                                    }
                                )
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    review = tmp_path / "review"
    review.mkdir()
    try:
        backend = BackendConfig(
            name="synthetic-context",
            type="api",
            model="fixture",
            format="openai",
            base_url=f"http://127.0.0.1:{server.server_port}",
            stream=False,
            max_tokens=64,
        )
        machine = _machine(
            review,
            mode=Mode.CI,
            provider=lambda: (
                [finding],
                [] if case == "missing_root" else _complete_excerpts(),
                Usage(),
                0.0,
            ),
        )
        machine.falsifier = RealFalsifier(
            backend=backend,
            diff_text=DIFF,
            local_fixture_context=prepared_context,
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(invoke_module, "_invoke_openai", shared_transport)
            verdict = machine.run()
        state = load_state(review / ".code-forge/state.json")
        if case in ("agree", "different", "missing_root"):
            assert len(captured) == 1
            assert shared_transport_calls == [True]
            texts = [item["text"] for item in captured[0]]
            assert texts[1] == "Active evidence (explicit local fixture)"
            assert texts[3] == "Host required context (not active references)"
            assert [json.loads(texts[i])["ref"] for i in (2, 4, 5)] == ["r:a", "r:b", "r:c"]
            assert json.loads(texts[2])["source_text"] == a.text
            assert json.loads(texts[4])["source_text"] == b.text
            assert json.loads(texts[5])["source_text"] == c.text
            assert "unrelated note" not in "".join(texts)
            stored = next(f for f in state.findings if f.id == finding.id)
            assert stored.disposition is (
                Disposition.CONFIRMED if case == "different" else Disposition.DISMISSED
            )
            assert verdict is (Verdict.PASS if case == "agree" else Verdict.FAIL)
            if case == "missing_root":
                assert state.consecutive_clean_rounds == 0
                for i in (1, 2, 3):
                    receipt = json.loads(
                        (review / ".code-forge/receipts" / f"receipt-c1p{i}.json").read_text()
                    )
                    assert receipt["code_excerpts"] == []
        else:
            assert captured == []
            # The budget refusal occurs at final transport admission, before any wire send.
            assert shared_transport_calls == ([True] if case == "budget" else [])
            assert verdict is Verdict.FAIL
            assert not state.converged and state.consecutive_clean_rounds == 0
            assert (
                next(f for f in state.findings if f.id == finding.id).disposition
                is Disposition.UNCERTAIN
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_context_association_survives_first_checkpoint_and_repeated_resume(tmp_path, monkeypatch):
    from code_forge.machine import ContextBlockedFinding, L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap(
        "qodo", "synthetic-context-checkpoint", "d" * 64, 0, "required_context_incomplete"
    )
    finding = StateFinding(
        id="l1-qodo-checkpoint",
        fingerprint="checkpoint-context",
        source="L1",
        disposition=Disposition.UNCERTAIN,
        file="control.ts",
        line_range=[2, 2],
        description="synthetic context checkpoint",
        excerpt="const value = 2;\n",
    )
    first = _machine(
        tmp_path,
        provider=lambda: L1EvidenceBatch(
            [finding],
            _complete_excerpts(),
            Usage(),
            0.0,
            (gap,),
            (ContextBlockedFinding(finding.id, gap),),
        ),
    )
    path = tmp_path / ".code-forge/state.json"
    persist = first._persist_state
    stopped = False

    def interrupt_after_checkpoint():
        nonlocal stopped
        persist()
        if first._state.l1_evidence_gaps and not stopped:
            raw = json.loads(path.read_text())
            assert raw["l1_evidence_gaps"][0]["finding_id"] == finding.id
            stopped = True
            raise KeyboardInterrupt

    monkeypatch.setattr(first, "_persist_state", interrupt_after_checkpoint)
    with pytest.raises(KeyboardInterrupt):
        first.run()
    assert stopped
    original = load_state(path)
    assert original.l1_evidence_gaps[0].finding_id == finding.id
    assert original.l1_evidence_gaps[0].physical_send_id == gap.physical_send_id

    def provider():
        pytest.fail("unsupported context recovery must not dispatch a new provider")

    for _ in range(2):
        assert _machine(tmp_path, provider=provider).run() is Verdict.FAIL
        stored = load_state(path)
        assert stored.l1_evidence_gaps == original.l1_evidence_gaps
        assert not stored.converged
        assert stored.consecutive_clean_rounds == original.consecutive_clean_rounds


def test_context_gap_rejects_conflicting_claimed_identity(tmp_path):
    from code_forge.machine import ContextBlockedFinding, L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap(
        "qodo",
        "synthetic-context-conflict",
        "e" * 64,
        0,
        "required_context_incomplete",
        finding_id="different",
    )
    finding = StateFinding(
        id="l1-qodo-conflict",
        fingerprint="conflict-context",
        source="L1",
        disposition=Disposition.UNCERTAIN,
        file="control.ts",
        line_range=[2, 2],
        description="synthetic context conflict",
        excerpt="const value = 2;\n",
    )
    machine = _machine(
        tmp_path,
        mode=Mode.CI,
        provider=lambda: L1EvidenceBatch(
            [finding],
            _complete_excerpts(),
            Usage(),
            0.0,
            (gap,),
            (ContextBlockedFinding(finding.id, gap),),
        ),
    )
    with pytest.raises(ValueError, match="unmatched host context-blocked candidate"):
        machine.run()
    stored = load_state(tmp_path / ".code-forge/state.json")
    assert stored.verdict is Verdict.FAIL and not stored.converged
    assert stored.l1_evidence_gaps[0].finding_id is None
    assert stored.l1_evidence_gaps[0].physical_send_id == gap.physical_send_id


def test_malformed_native_gap_collection_retains_incomplete_record(tmp_path):
    from code_forge.errors import CorruptedStateError
    from code_forge.machine import L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    first = _machine(tmp_path, provider=lambda: ([], _complete_excerpts(), Usage(), 0.0))
    assert first.run() is Verdict.PASS
    gap = L1EvidenceGap("qodo", "synthetic-duplicate", "f" * 64, 0, "unbound")
    machine = _machine(
        tmp_path,
        mode=Mode.CI,
        provider=lambda: L1EvidenceBatch([], _complete_excerpts(), Usage(), 0.0, (gap, gap)),
    )
    with pytest.raises(ValueError, match="duplicate host evidence gap"):
        machine.run()
    path = tmp_path / ".code-forge/state.json"
    state = load_state(path)
    assert state.l1_evidence_record_incomplete and state.verdict is Verdict.FAIL

    def verify_prior():
        return run_verify(
            tmp_path,
            first.source_hash,
            parse_diff_files(DIFF),
            diff_text=DIFF,
            required_cycles=1,
            cycles=[1],
            respect_floor=False,
        )

    assert "incomplete host evidence record" in verify_prior().reason
    data = json.loads(path.read_text())
    data["l1_evidence_record_incomplete"] = "false"
    path.write_text(json.dumps(data))
    assert not verify_prior().passed
    with pytest.raises(CorruptedStateError, match="completeness marker"):
        load_state(path)
