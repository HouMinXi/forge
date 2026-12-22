# ruff: noqa: F811 - pytest fixtures imported by name
"""Local integration rehearsal #702 + #704: no early POST on blocked evidence."""

import json

import pytest

from code_forge import factories
from code_forge.disposition import Disposition
from code_forge.falsify_real import RealFalsifier
from code_forge.l1_adjudication import adjudicate_candidates
from code_forge.llm_invoke import Usage
from code_forge.machine import ContextBlockedFinding, L1EvidenceBatch, StateMachine
from code_forge.review_pipeline import current_pipeline, make_pipeline
from code_forge.review_send_admission import ReviewProtection, ReviewSendLimits, review_send_admission
from code_forge.state import L1EvidenceGap, Mode, StateFinding, Verdict, load_state
from tests.test_review_send_admission import server, wait_for  # noqa: F401
from tests.test_invocation_send_audit import host_factory  # noqa: F401
from tests.test_review_uncertainty_boundary import DIFF, _complete_excerpts, _machine
from tests import test_review_uncertainty_boundary as evidence_tests


def _limits():
    return ReviewSendLimits(
        max_inflight=6,
        max_sends=20,
        max_output_tokens=1_000_000,
        max_request_bytes=1_000_000,
        deadline_s=20,
        max_speculative_sends=3,
        review_protection=ReviewProtection(12, 500_000, 800_000),
        speculative_pipeline=True,
    )


def _candidate(key):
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


def _native_provider(machine, backend):
    return factories.build_grouped_l1_provider(
        "auto",
        [{"name": "native", "resolved": machine.resolved_review}],
        backend=backend,
        max_attempts=1,
    )


@pytest.mark.parametrize("blocked_first", [False, True])
def test_wrapped_native_backend_without_prefix_proof_preserves_blocked_gap(
    server, tmp_path, blocked_first
):  # noqa: F811
    blocked, sibling = _candidate("blocked"), _candidate("sibling")
    candidates = [blocked, sibling] if blocked_first else [sibling, blocked]
    gap = L1EvidenceGap("qodo", "synthetic-context", "a" * 64, 0, "required_context_incomplete")
    wire_prompts = []

    def respond(prompt, _):
        wire_prompts.append(prompt)
        return 200, {"verdict": "DISMISSED", "reasoning": "fixture"}

    with server(respond) as (be, wire), review_send_admission(_limits()) as ctl:
        machine = _machine(tmp_path, mode=Mode.CI)
        machine.falsifier = RealFalsifier(backend=be, diff_text=DIFF)
        provider = _native_provider(machine, be)
        native_body = provider._body
        assert make_pipeline(provider, machine.falsifier, 1, None) is not None

        def explicit_evidence_body(_call):
            # This trusted test wrapper models an evidence-aware provider
            # retaining the native backend marker but replacing its body.
            # Its candidates are not eligible before context settlement.
            pipeline = current_pipeline()
            if pipeline is not None:
                pipeline.start_groups(2)
                pipeline.fold_group(1, [blocked])
                wait_for(lambda: bool(wire))
            return L1EvidenceBatch(
                candidates,
                _complete_excerpts(),
                Usage(),
                0.0,
                (gap,),
                (ContextBlockedFinding(blocked.id, gap),),
            )

        provider._body = explicit_evidence_body
        assert provider._body is not native_body
        machine.l1_provider = provider
        assert machine.run() is Verdict.FAIL
        state = load_state(tmp_path / ".code-forge/state.json")
        assert len(wire) == 1 and "synthetic sibling" in wire_prompts[0]
        assert "synthetic blocked" not in wire_prompts[0]
        assert ctl.snapshot()["speculative_reserved"] == 0
        assert ctl.snapshot()["entered_by_lane"]["falsify"] == 1
        assert state.l1_evidence_gaps[0].finding_id == blocked.id
        stored = {f.id: f for f in state.findings}
        assert stored[blocked.id].disposition is Disposition.UNCERTAIN
        assert stored[blocked.id].error == "host required context incomplete; falsifier not invoked"
        assert stored[sibling.id].disposition is Disposition.DISMISSED
        assert not state.converged and state.consecutive_clean_rounds == 0
        assert (
            json.loads((tmp_path / ".code-forge/receipts/receipt-c1p1.json").read_text())["pass_status"]
            == "incomplete"
        )


def test_shared_adjudication_does_not_allocate_blocked_audit_scope(server, host_factory, tmp_path):  # noqa: F811
    blocked, sibling = _candidate("blocked"), _candidate("sibling")
    blocked.error = "host required context incomplete; falsifier not invoked"
    scopes = []

    class Round:
        def falsifier_scope(self):
            host = host_factory(strict=True)
            host.strict_failed = False
            scopes.append(host)
            return host

    with (
        server(lambda *_: (200, {"verdict": "DISMISSED", "reasoning": "fixture"})) as (be, wire),
        review_send_admission(_limits()) as ctl,
    ):
        ctl.begin_review()
        ctl.finish_review()
        failures, protocol, errors = [], [], []
        from code_forge.review_send_admission import admission_lane

        with admission_lane("falsify"):
            batch = adjudicate_candidates(
                [blocked, sibling],
                RealFalsifier(backend=be, diff_text=DIFF),
                review_diff=DIFF,
                cwd=tmp_path,
                workers=2,
                audit_round=Round(),
                protocol_findings=protocol,
                failed_findings=failures,
                infra_errors=errors,
                context_blocked_ids={blocked.id},
            )
        assert batch.findings == [blocked, sibling]
        assert blocked.disposition is Disposition.UNCERTAIN and "not invoked" in blocked.error
        assert sibling.disposition is Disposition.DISMISSED
        assert len(scopes) == len(wire) == 1
        assert len(scopes[0].requests) == 1 and scopes[0].attempts[0].finished
        assert "synthetic sibling" in wire[0][0] and "synthetic blocked" not in wire[0][0]
        assert ctl.snapshot()["entered_by_lane"]["falsify"] == 1
        assert not failures and not protocol and not errors


@pytest.mark.parametrize("case", ["agree", "missing_context"])
def test_explicit_context_falsifier_keeps_barrier_and_original_payload(tmp_path, monkeypatch, case):
    original = StateMachine.run
    reached = []

    def run(machine):
        with review_send_admission(_limits()) as ctl:
            native = _native_provider(machine, machine.falsifier._backend)
            ordinary = RealFalsifier(backend=machine.falsifier._backend, diff_text=DIFF)
            assert make_pipeline(native, ordinary, 1, None) is not None
            assert machine.falsifier._local_fixture_context is not None
            assert make_pipeline(native, machine.falsifier, 1, None) is None
            result = original(machine)
            snap = ctl.snapshot()
            assert snap["speculative_reserved"] == 0
            assert snap["entered_by_lane"]["falsify"] == (1 if case == "agree" else 0)
            reached.append(True)
            return result

    monkeypatch.setattr(StateMachine, "run", run)
    # Existing #704 real frozen tree and explicit block-body oracle; the
    # entire acceptance is rerun under the #702 trusted host opt-in.
    evidence_tests.test_native_local_required_context_positive_and_refusal(tmp_path, case)
    assert reached == [True]
