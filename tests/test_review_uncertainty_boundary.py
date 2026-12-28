"""Unverified product candidates and receipt metadata have separate boundaries."""

import copy
import json
import subprocess
from pathlib import Path

import pytest

from tests._review_evidence_harness import (
    CONTENT,
    DIFF,
    _complete_excerpts,
    _finding,
    _machine,
)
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
    Verdict,
    is_receipt_audit,
    load_state,
    save_state,
)
from code_forge.verify import parse_diff_files, run_verify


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


@pytest.mark.parametrize("field", ["gaps", "incomplete"])
def test_ci_seeded_host_gap_fails_closed_without_dispatch(tmp_path, field):
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap("qodo", "ci-seeded-gap", "9" * 64, 0, "unbound")

    def provider():
        pytest.fail("seeded host gap must not dispatch provider")

    machine = _machine(tmp_path, mode=Mode.CI, provider=provider)
    if field == "gaps":
        machine._state.l1_evidence_gaps = (gap,)
    else:
        machine._state.l1_evidence_record_incomplete = True
    assert machine.run() is Verdict.FAIL
    stored = load_state(tmp_path / ".code-forge/state.json")
    assert stored.verdict is Verdict.FAIL and not stored.converged
    assert any("host evidence gap recovery is unsupported" in e for e in stored.infra_errors)
    if field == "gaps":
        assert stored.l1_evidence_gaps == (gap,)
    else:
        assert stored.l1_evidence_record_incomplete is True


def test_ci_after_local_gap_state_fails_closed_and_preserves_gap(tmp_path):
    from code_forge.machine import L1EvidenceBatch
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap("qodo", "cross-mode-gap", "a" * 64, 0, "unbound")
    local = _machine(
        tmp_path,
        provider=lambda: L1EvidenceBatch([], _complete_excerpts(), Usage(), 0.0, (gap,)),
    )
    assert local.run() is Verdict.FAIL
    state_path = tmp_path / ".code-forge/state.json"
    assert load_state(state_path).l1_evidence_gaps == (gap,)

    def provider():
        pytest.fail("CI must not dispatch after a prior unresolved gap")

    ci = _machine(tmp_path, mode=Mode.CI, provider=provider)
    assert ci.run() is Verdict.FAIL
    stored = load_state(state_path)
    assert stored.l1_evidence_gaps == (gap,)
    assert stored.verdict is Verdict.FAIL and not stored.converged


def test_ci_ignores_prior_gap_state_from_another_diff(tmp_path):
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap("qodo", "other-diff-gap", "c" * 64, 0, "unbound")
    state_path = tmp_path / ".code-forge" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    save_state(
        State(
            source_hash=compute_source_hash(git_diff="diff --git a/other b/other\n"),
            l1_evidence_gaps=(gap,),
            verdict=Verdict.FAIL,
        ),
        state_path,
    )
    machine = _machine(
        tmp_path,
        mode=Mode.CI,
        provider=lambda: ([], _complete_excerpts(), Usage(), 0.0),
    )
    assert machine.run() is Verdict.PASS
    stored = load_state(state_path)
    assert stored.source_hash == machine.source_hash
    assert not stored.l1_evidence_gaps
    assert stored.converged


@pytest.mark.parametrize(
    "payload",
    [
        b"[]",
        b"null",
        b"\xff\xfe",
        b'{"schema_version": 999}',
        b'{"schema_version": 1, "findings": "bad"}',
        b'{"schema_version": 1, "findings": [1]}',
        b'{"schema_version": 1, "dispositions": []}',
    ],
)
def test_ci_ignores_unreadable_or_old_prior_state(tmp_path, payload):
    state_path = tmp_path / ".code-forge" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_bytes(payload)
    machine = _machine(
        tmp_path,
        mode=Mode.CI,
        provider=lambda: ([], _complete_excerpts(), Usage(), 0.0),
    )
    assert machine.run() is Verdict.PASS


def test_ci_ignores_deeply_nested_prior_state(tmp_path):
    state_path = tmp_path / ".code-forge" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_bytes(b"[" * 10000)
    machine = _machine(
        tmp_path,
        mode=Mode.CI,
        provider=lambda: ([], _complete_excerpts(), Usage(), 0.0),
    )
    assert machine.run() is Verdict.PASS


def test_ci_ignores_unreadable_prior_state_file(tmp_path, monkeypatch):
    state_path = tmp_path / ".code-forge" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text('{"schema_version": 1}', encoding="utf-8")
    original = Path.read_bytes
    denied = []

    def read_bytes(self):
        if self == state_path and not denied:
            denied.append(True)
            raise PermissionError("denied")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    machine = _machine(
        tmp_path,
        mode=Mode.CI,
        provider=lambda: ([], _complete_excerpts(), Usage(), 0.0),
    )
    assert machine.run() is Verdict.PASS


def test_execute_round_refuses_to_discard_seeded_gap(tmp_path):
    from code_forge.state import L1EvidenceGap

    gap = L1EvidenceGap("qodo", "round-guard", "b" * 64, 0, "unbound")
    machine = _machine(tmp_path)
    machine._state.l1_evidence_gaps = (gap,)
    with pytest.raises(RuntimeError, match="cannot be discarded"):
        machine._execute_round(0)
    assert machine._state.l1_evidence_gaps == (gap,)


def test_l1_phase_begin_review_refusal_does_not_cancel_existing_review(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from code_forge import review_send_admission
    from code_forge.llm_invoke import LLMInvokeError

    cancelled = []

    class Controller:
        def begin_review(self):
            raise LLMInvokeError(
                "previous review work is still active", retryable=False, kind="send_budget"
            )

        def cancel(self):
            cancelled.append(True)

    binding = SimpleNamespace(controller=Controller())
    monkeypatch.setattr(review_send_admission, "capture_admission", lambda: binding)
    machine = _machine(tmp_path, provider=lambda: pytest.fail("provider must not run"))
    with pytest.raises(LLMInvokeError, match="previous review work"):
        machine._run_l1_phase()
    assert cancelled == []


def test_l1_phase_cancels_after_review_started_when_body_fails(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from code_forge import review_send_admission

    cancelled = []

    class Controller:
        limits = SimpleNamespace(speculative_pipeline=False)

        def begin_review(self):
            pass

        def cancel(self):
            cancelled.append(True)

    binding = SimpleNamespace(controller=Controller())
    monkeypatch.setattr(review_send_admission, "capture_admission", lambda: binding)

    def provider():
        raise RuntimeError("body failed")

    machine = _machine(tmp_path, provider=provider)
    with pytest.raises(RuntimeError, match="body failed"):
        machine._run_l1_phase()
    assert cancelled == [True]


def test_l1_phase_orders_finish_review_before_prepare_and_passes_worker_limit(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from code_forge import review_send_admission
    from code_forge.machine import _falsify_worker_limit

    events = []
    seen_workers = []

    class Controller:
        def begin_review(self):
            events.append("begin_review")

        def finish_review(self):
            events.append("finish_review")

        def cancel(self):
            events.append("cancel")

    class Pipeline:
        verdict = None

        def fatal_observed(self):
            events.append("fatal_observed")

        def finish_acquisition(self):
            events.append("finish_acquisition")

        def prepare(self, candidates, *, context_blocked_ids=None):
            events.append(("prepare", context_blocked_ids))
            self.finish_acquisition()
            return False

        def close(self, *, aborted):
            events.append(("close", aborted))

    pipeline = Pipeline()

    def make_pipeline(provider, falsifier, workers, audit):
        seen_workers.append(workers)
        return pipeline

    binding = SimpleNamespace(controller=Controller())
    monkeypatch.setattr(review_send_admission, "capture_admission", lambda: binding)
    monkeypatch.setattr("code_forge.review_pipeline.make_pipeline", make_pipeline)
    machine = _machine(tmp_path, provider=lambda: ([], _complete_excerpts(), Usage(), 0.0))
    findings, _ = machine._run_l1_phase()
    assert findings == []
    assert seen_workers == [_falsify_worker_limit(machine.falsifier)]
    assert 0 < seen_workers[0] < 2**30
    assert events == [
        "begin_review",
        "finish_acquisition",
        "finish_review",
        ("prepare", set()),
        "finish_acquisition",
        ("close", False),
    ]


@pytest.mark.parametrize("observed", [([], []), ([], [], Usage(), 0.0, ())])
def test_l1_provider_rejects_unexpected_batch_shape(tmp_path, observed):
    machine = _machine(tmp_path, provider=lambda: observed)
    with pytest.raises(TypeError, match="4-tuple or L1EvidenceBatch"):
        machine._run_l1_phase()


def test_falsify_worker_limit_has_explicit_ceiling(monkeypatch):
    from types import SimpleNamespace

    from code_forge.machine import _falsify_worker_limit, _falsify_workers

    api = SimpleNamespace(_backend=SimpleNamespace(type="api"))
    cli = SimpleNamespace(_backend=SimpleNamespace(type="cli"))
    monkeypatch.setenv("FORGE_FALSIFY_WORKERS", "7")
    assert _falsify_worker_limit(api) == 7
    assert _falsify_workers(2, api) == 2
    assert _falsify_worker_limit(cli) == 1
    monkeypatch.setenv("FORGE_FALSIFY_WORKERS", "bogus")
    assert _falsify_worker_limit(api) == 1
    monkeypatch.setenv("FORGE_FALSIFY_WORKERS", str(10**9))
    assert _falsify_worker_limit(api) == 1024
    assert _falsify_workers(5000, api) == 1024
