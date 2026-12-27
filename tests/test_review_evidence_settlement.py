"""Native settlement integrity for host evidence gaps and local fixtures."""

import copy
import json
import subprocess

import pytest

from tests._review_evidence_harness import (
    CONTENT,
    DIFF,
    _complete_excerpts,
    _machine,
    run_native_local_required_context_case,
)
from code_forge.falsify import StubFalsifier
from code_forge.llm_invoke import Usage
from code_forge.source import compute_source_hash
from code_forge.state import (
    Disposition,
    Mode,
    State,
    StateFinding,
    Verdict,
    load_state,
    save_state,
)
from code_forge.verify import parse_diff_files, run_verify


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
    assert not checked.passed and "unresolved host evidence gaps" in checked.reason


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
    # A host gap fails the receipt gate before round close, so earlier clean
    # credit is preserved exactly and cannot be incremented by this round.
    assert state.consecutive_clean_rounds == baseline.consecutive_clean_rounds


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

    from tests._git_env import clean_git_env

    def git(*args):
        return (
            subprocess.check_output(["git", "-C", str(frozen), *args], timeout=10, env=clean_git_env())
            .decode()
            .strip()
        )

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
        "missing_findings": "explicit findings array required",
        "null_findings": "explicit findings array required",
        "object_findings": "explicit findings array required",
        "duplicate_findings": "duplicate object key",
        "length": "response did not complete normally",
        "filtered": "response did not complete normally",
        "refused": "response did not complete normally",
        "missing_done": "response did not complete normally",
        "wrong_origin": "response origin not established",
        "invalid_host_flag": "invalid host completion flag",
    }
    candidates = []
    gaps = []
    excerpts = []
    # This adapter is deliberately a test fixture, not an automatic review
    # provider. Expected cases and the only admissible synthetic claim are fixed.
    if case in protocol_errors:
        with pytest.raises(ResponseContractError, match=protocol_errors[case]):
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
    run_native_local_required_context_case(tmp_path, case)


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
    assert "incomplete host evidence record" in verify_prior().reason
    with pytest.raises(CorruptedStateError, match="completeness marker"):
        load_state(path)


def _local_fixture_falsifier():
    import hashlib

    from code_forge.backend import BackendConfig
    from code_forge.falsify_real import RealFalsifier
    from code_forge.frozen_source import FrozenText, SourceSpan
    from code_forge.visible_evidence import LocalReviewContext

    raw = b"const value = 2;\n"
    span = SourceSpan("fixture", "tree", "blob", "control.ts", 1, 1, hashlib.sha256(raw).hexdigest())
    source = FrozenText(span, raw, 0, len(raw))
    context = LocalReviewContext("l1-qodo-local-fixture", "r", "r:a", (("r:a", source),), (), (), 8192)
    finding = StateFinding(
        id="l1-qodo-local-fixture",
        fingerprint="local-fixture",
        source="L1",
        disposition=Disposition.UNCERTAIN,
        file="control.ts",
        line_range=[1, 1],
        description="synthetic local fixture",
        excerpt=raw.decode(),
    )
    backend = BackendConfig(
        name="fixture",
        type="api",
        model="fixture",
        format="openai",
        base_url="http://127.0.0.1:1",
        stream=False,
        max_tokens=64,
    )
    falsifier = RealFalsifier(backend=backend, diff_text=DIFF, local_fixture_context=context)
    return falsifier, finding


@pytest.mark.parametrize(
    "reply",
    [
        None,
        17,
        "{not json",
        '{"verdict":"DISMISSED","verdict":"CONFIRMED"}',
        '{"verdict":NaN}',
        "[" * 300 + "]" * 300,
    ],
)
def test_local_fixture_reply_protocol_errors_are_normalized(monkeypatch, reply):
    import code_forge.llm_invoke as invoke_module
    from code_forge.falsify_real import FalsifyProtocolError

    falsifier, finding = _local_fixture_falsifier()
    monkeypatch.setattr(invoke_module, "_invoke_openai", lambda *args, **kwargs: (reply, {}))
    with pytest.raises(FalsifyProtocolError, match="invalid explicit local fixture verdict"):
        falsifier.falsify(finding)


def test_local_fixture_timeout_is_normalized(monkeypatch):
    import code_forge.llm_invoke as invoke_module
    from code_forge.falsify_real import FalsifyProtocolError

    falsifier, finding = _local_fixture_falsifier()

    def fail(*args, **kwargs):
        raise TimeoutError("fixture timeout")

    monkeypatch.setattr(invoke_module, "_invoke_openai", fail)
    with pytest.raises(FalsifyProtocolError, match="explicit local fixture transport timed out"):
        falsifier.falsify(finding)


def test_local_fixture_invoke_error_is_normalized(monkeypatch):
    import code_forge.llm_invoke as invoke_module
    from code_forge.falsify_real import FalsifyProtocolError
    from code_forge.llm_invoke import LLMInvokeError

    falsifier, finding = _local_fixture_falsifier()

    def fail(*args, **kwargs):
        raise LLMInvokeError("fixture transport failed", kind="conn")

    monkeypatch.setattr(invoke_module, "_invoke_openai", fail)
    with pytest.raises(FalsifyProtocolError, match="explicit local fixture transport failed"):
        falsifier.falsify(finding)


@pytest.mark.parametrize(
    "error",
    [
        "cancelled",
        "deadline",
        "audit",
        "admission",
    ],
)
def test_local_fixture_propagates_control_errors(monkeypatch, error):
    import code_forge.llm_invoke as invoke_module
    from code_forge.llm_invoke import (
        AuditPersistenceError,
        InvocationCancelledError,
        LLMInvokeError,
        SendDeadlineError,
    )

    errors = {
        "cancelled": InvocationCancelledError(),
        "deadline": SendDeadlineError(),
        "audit": AuditPersistenceError(),
        "admission": LLMInvokeError(
            "review send admission: denied", retryable=False, kind="send_budget"
        ),
    }
    falsifier, finding = _local_fixture_falsifier()
    raised = errors[error]

    def fail(*args, **kwargs):
        raise raised

    monkeypatch.setattr(invoke_module, "_invoke_openai", fail)
    with pytest.raises(type(raised)) as caught:
        falsifier.falsify(finding)
    assert caught.value is raised


def test_local_fixture_valid_reply_still_decides(monkeypatch):
    import code_forge.llm_invoke as invoke_module

    falsifier, finding = _local_fixture_falsifier()
    monkeypatch.setattr(
        invoke_module,
        "_invoke_openai",
        lambda *args, **kwargs: ('{"verdict":"DISMISSED","reasoning":"fixture"}', {}),
    )
    assert falsifier.falsify(finding) is Disposition.DISMISSED


@pytest.mark.parametrize(
    "changes",
    [
        {"pass_name": "unknown"},
        {"physical_send_id": ""},
        {"physical_send_id": "bad id"},
        {"response_sha256": "short"},
        {"slot_index": -1},
        {"slot_index": 256},
        {"slot_index": True},
        {"reason": "other"},
        {"reason": "incomplete_envelope", "slot_index": 0},
        {"reason": "unbound", "slot_index": None},
        {"reason": "unbound", "finding_id": "finding"},
        {"reason": "required_context_incomplete", "slot_index": 0, "finding_id": ""},
        {"reason": "required_context_incomplete", "slot_index": 0, "finding_id": "bad\x01"},
        {"reason": "required_context_incomplete", "slot_index": 0, "finding_id": "x" * 513},
    ],
)
def test_l1_evidence_gap_rejects_invalid_fields(changes):
    from code_forge.state import L1EvidenceGap

    base = {
        "pass_name": "qodo",
        "physical_send_id": "synthetic",
        "response_sha256": "a" * 64,
        "slot_index": 0,
        "reason": "unbound",
    }
    base.update(changes)
    with pytest.raises(ValueError, match="invalid host evidence gap"):
        L1EvidenceGap(**base)


def test_malformed_persisted_gap_rows_refused_on_load(tmp_path):
    from code_forge.errors import CorruptedStateError
    from code_forge.state import L1EvidenceGap

    def missing_field(raw):
        del raw["l1_evidence_gaps"][0]["pass_name"]

    def extra_field(raw):
        raw["l1_evidence_gaps"][0]["extra"] = "field"

    def bad_value(raw):
        raw["l1_evidence_gaps"][0]["pass_name"] = "unknown"

    def wrong_type(raw):
        raw["l1_evidence_gaps"][0]["slot_index"] = "0"

    def non_object(raw):
        raw["l1_evidence_gaps"][0] = "not-an-object"

    def too_many(raw):
        raw["l1_evidence_gaps"] = [raw["l1_evidence_gaps"][0]] * 257

    def non_list(raw):
        raw["l1_evidence_gaps"] = {}

    path = tmp_path / "state.json"
    gap = L1EvidenceGap("qodo", "synthetic", "a" * 64, 0, "unbound")
    save_state(
        State(
            source_hash=compute_source_hash(git_diff=DIFF),
            verdict=Verdict.FAIL,
            l1_evidence_gaps=(gap,),
        ),
        path,
    )
    original = json.loads(path.read_text())
    for mutate in (
        missing_field,
        extra_field,
        bad_value,
        wrong_type,
        non_object,
        too_many,
        non_list,
    ):
        raw = copy.deepcopy(original)
        mutate(raw)
        path.write_text(json.dumps(raw))
        with pytest.raises(CorruptedStateError, match="invalid persisted host evidence gaps"):
            load_state(path)


@pytest.mark.parametrize("source_hash", [None, "", "not-a-digest"])
def test_save_refuses_incomplete_marker_without_source_identity(tmp_path, source_hash):
    from code_forge.errors import CorruptedStateError

    path = tmp_path / "state.json"
    with pytest.raises(CorruptedStateError, match="host evidence record lacks valid source identity"):
        save_state(
            State(
                source_hash=source_hash,
                verdict=Verdict.FAIL,
                l1_evidence_record_incomplete=True,
            ),
            path,
        )
    assert not path.exists()


def test_incomplete_marker_cannot_attest_pass_on_save_or_load(tmp_path):
    from code_forge.errors import CorruptedStateError

    path = tmp_path / "state.json"
    source_hash = compute_source_hash(git_diff=DIFF)
    with pytest.raises(CorruptedStateError, match="incomplete host evidence record cannot attest PASS"):
        save_state(
            State(
                source_hash=source_hash,
                verdict=Verdict.PASS,
                converged=True,
                l1_evidence_record_incomplete=True,
            ),
            path,
        )
    save_state(
        State(
            source_hash=source_hash,
            verdict=Verdict.FAIL,
            l1_evidence_record_incomplete=True,
        ),
        path,
    )
    raw = json.loads(path.read_text())
    raw["verdict"] = Verdict.PASS.value
    raw["converged"] = True
    path.write_text(json.dumps(raw))
    with pytest.raises(CorruptedStateError, match="incomplete host evidence record cannot attest PASS"):
        load_state(path)
    raw["source_hash"] = None
    path.write_text(json.dumps(raw))
    with pytest.raises(CorruptedStateError, match="host evidence record lacks valid source identity"):
        load_state(path)


def test_host_evidence_validation_helper_covers_shared_rules():
    from code_forge.state import HOST_EVIDENCE_GAPS_ABSENT, validate_host_evidence_record

    clean = validate_host_evidence_record("a" * 64, (), False)
    assert not (
        clean.marker_invalid
        or clean.marker_active
        or clean.gaps_malformed
        or clean.gaps_nonempty
        or clean.gaps_missing_source
        or clean.marker_missing_source
        or clean.gaps_attest_pass
        or clean.marker_attest_pass
    )
    missing = validate_host_evidence_record(None, HOST_EVIDENCE_GAPS_ABSENT, True)
    assert missing.marker_active and missing.marker_missing_source
    assert not missing.gaps_malformed and not missing.gaps_nonempty
    malformed = validate_host_evidence_record("a" * 64, None, False)
    assert malformed.gaps_malformed and not malformed.gaps_nonempty
    assert not malformed.gaps_missing_source
    pass_conflict = validate_host_evidence_record(
        "a" * 64, [{"x": 1}], True, converged=True, verdict=Verdict.PASS
    )
    assert pass_conflict.gaps_attest_pass and pass_conflict.marker_attest_pass
