# SPDX-License-Identifier: Apache-2.0
"""The explicit host-attributed product view for #70.

Legacy v1 fields stay on reporting_product_findings. The separate view
only drops a record when the current run both captured it and
can still point at exactly one persisted finding. A matching shape is not
enough, and a matching id or fingerprint is not enough once two records
share them.
"""

import hashlib

import pytest

from code_forge.disposition import Disposition
from code_forge.host_attributed_view import host_attributed_report
from code_forge.state import Mode, State, StateFinding, Verdict
from tests import _review_harness as _harness
from tests.mcp_sdk_helpers import wire_field


def _interrupt(pass_name, *, kind, is_timeout=False):
    failure = {"kind": kind} if kind else None
    return StateFinding(
        id="l1-%s-invoke-fail" % pass_name,
        fingerprint="invoke-fail-%s" % pass_name,
        source="INFRA",
        disposition=Disposition.CONFIRMED,
        file="<llm-invoke>",
        line_range=[0, 0],
        description="L1 invoke failed: constructed",
        is_timeout=is_timeout,
        provider_failure=failure,
    )


def _receipt(text):
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return StateFinding(
        id="RECEIPT_INVALID",
        fingerprint="receipt-%s" % digest,
        source="INFRA",
        disposition=Disposition.CONFIRMED,
        file="<receipt-evidence>",
        line_range=[0, 0],
        description=text,
    )


def _product(fingerprint="product-1"):
    return StateFinding(
        id="P1",
        fingerprint=fingerprint,
        source="L1",
        disposition=Disposition.CONFIRMED,
        file="control.ts",
        line_range=[2, 2],
        description="constructed product defect",
    )


def _state(findings, *, mode=Mode.CI):
    return State(findings=findings, mode=mode, verdict=Verdict.FAIL, round=3)


def _captured(finding, *, kind):
    """What the host records at the moment it catches this round's exception."""
    return {
        "id": finding.id,
        "fingerprint": finding.fingerprint,
        "kind": kind,
        "description": finding.description,
        "is_timeout": finding.is_timeout,
    }


def _booked(finding):
    """A receipt record this round actually appended, not one it skipped."""
    return {"fingerprint": finding.fingerprint, "description": finding.description}


def test_pure_no_json_reports_no_product_and_keeps_both_records():
    interrupt = _interrupt("adversarial", kind="no_json")
    receipt = _receipt("receipt acceptance: adversarial no_json")
    state = _state([interrupt, receipt])
    report = host_attributed_report(
        state,
        captured=[_captured(interrupt, kind="no_json")],
        booked=[_booked(receipt)],
    )
    assert report["product_count"] == 0
    assert report["interrupts"] == [interrupt.fingerprint]
    assert report["receipt_blocks"] == [receipt.fingerprint]
    assert [f.id for f in state.findings] == ["l1-adversarial-invoke-fail", "RECEIPT_INVALID"]
    assert report["summary"].startswith("code-forge: FAIL findings=0 ")
    assert report["results"] == []


def test_plain_timeout_reports_no_product():
    interrupt = _interrupt("adversarial", kind="", is_timeout=True)
    receipt = _receipt("receipt acceptance: adversarial timeout")
    report = host_attributed_report(
        _state([interrupt, receipt]),
        captured=[_captured(interrupt, kind="")],
        booked=[_booked(receipt)],
    )
    assert report["product_count"] == 0
    assert report["summary"].startswith("code-forge: FAIL findings=0 ")
    assert report["results"] == []


def test_shape_alone_does_not_drop_a_receipt():
    receipt = _receipt("receipt acceptance: looks real")
    report = host_attributed_report(_state([receipt]), captured=[], booked=[])
    assert report["product_count"] == 1
    assert [r["fingerprint"] for r in report["results"]] == [receipt.fingerprint]


def test_prior_round_same_identity_is_kept_when_this_round_captured_nothing():
    stale = _interrupt("adversarial", kind="no_json")
    report = host_attributed_report(_state([stale]), captured=[], booked=[])
    assert report["product_count"] == 1
    assert report["results"][0]["fingerprint"] == stale.fingerprint


def test_reload_cannot_tell_same_identity_records_apart_so_neither_drops():
    # Both rounds persisted the same id and fingerprint. After a reload the
    # report has no field naming which record this round captured, so it must
    # not guess by position and must not drop both.
    older = _interrupt("adversarial", kind="no_json")
    newer = _interrupt("adversarial", kind="no_json")
    report = host_attributed_report(
        _state([older, newer]),
        captured=[_captured(newer, kind="no_json")],
        booked=[],
    )
    assert report["product_count"] == 2
    assert [r["fingerprint"] for r in report["results"]] == [older.fingerprint, newer.fingerprint]


def test_identical_prior_receipt_text_is_kept_when_this_round_booked_nothing():
    # The gate saw the same error text this round but refused to append,
    # because a record with that fingerprint was already there. The booking
    # therefore names the prior record's description, and the view must not
    # treat that as a record this round added.
    stale = _receipt("receipt acceptance: adversarial no_json")
    report = host_attributed_report(
        _state([stale]),
        captured=[],
        booked=[{"fingerprint": stale.fingerprint, "description": "not appended this round"}],
    )
    assert report["product_count"] == 1
    assert report["results"][0]["fingerprint"] == stale.fingerprint


def test_verify_failure_with_an_independent_evidence_problem_keeps_the_unattributable():
    owned = _receipt("receipt acceptance: adversarial no_json")
    independent = _receipt("coverage 40% < 60% cycle 3")
    report = host_attributed_report(
        _state([owned, independent]),
        captured=[],
        booked=[_booked(owned)],
    )
    assert report["product_count"] == 1
    assert [r["fingerprint"] for r in report["results"]] == [independent.fingerprint]


def test_unattributable_verify_failure_keeps_its_classification():
    # The gate booked one record whose text names neither the interruption nor
    # a separable evidence problem. Nothing says which part belongs to the
    # interruption, so the record stays a product finding.
    mixed = _receipt("receipt acceptance: adversarial no_json; coverage 40% < 60%")
    report = host_attributed_report(
        _state([mixed]),
        captured=[],
        booked=[_booked(mixed)],
        attributable=False,
    )
    assert report["product_count"] == 1
    assert report["results"][0]["fingerprint"] == mixed.fingerprint


def test_real_defect_beside_an_interruption_counts_as_one():
    interrupt = _interrupt("adversarial", kind="no_json")
    receipt = _receipt("receipt acceptance: adversarial no_json")
    product = _product()
    for mode, verdict in ((Mode.CI, "FAIL"), (Mode.LOCAL, "ESCALATED")):
        state = _state([interrupt, receipt, product], mode=mode)
        state.verdict = Verdict.FAIL if mode is Mode.CI else Verdict.ESCALATED
        report = host_attributed_report(
            state,
            captured=[_captured(interrupt, kind="no_json")],
            booked=[_booked(receipt)],
        )
        assert report["product_count"] == 1
        assert [r["fingerprint"] for r in report["results"]] == [product.fingerprint]
        assert report["summary"].startswith("code-forge: %s findings=1 " % verdict)


def test_a_live_round_feeds_the_view_from_its_own_captures():
    # The capture is taken where the exception is handled, then read back
    # from the machine after the round. Nothing here rebuilds it by hand.
    import shutil
    import tempfile
    from pathlib import Path

    import pytest

    from tests import _review_harness as harness

    monkeypatch = pytest.MonkeyPatch()
    workspace = Path(tempfile.mkdtemp())
    try:
        monkeypatch.chdir(workspace)
        (workspace / ".code-forge").mkdir()
        monkeypatch.setattr("code_forge.machine.resolve_ledger_root", lambda cwd: workspace)
        monkeypatch.setattr("code_forge.ledger.resolve_ledger_root", lambda cwd: workspace)
        for name, content in harness.CONTENT.items():
            (workspace / name).write_text(content)
        (workspace / ".code-forge" / "gate.yaml").write_text("verify:\n  required_cycles: 3\n")
        machine, _calls = harness._new_machine(workspace, monkeypatch, fault="no-json", rounds=1)
        verdict = machine.run()
        attribution = machine.host_attribution
        assert attribution is not None
        assert verdict.value == "FAIL"
        captured = attribution["captured"]
        assert len(captured) == 1
        assert captured[0]["kind"] == "no_json"
        assert captured[0]["fingerprint"] == "invoke-fail-adversarial"
    finally:
        monkeypatch.undo()
        shutil.rmtree(workspace, ignore_errors=True)


def test_a_shared_fingerprint_does_not_drop_the_other_record():
    # The interruption and a real defect can share a fingerprint. The view
    # names the interruption by index, so the defect stays in the product count.
    interrupt = _interrupt("adversarial", kind="no_json")
    twin = _product(fingerprint=interrupt.fingerprint)
    report = host_attributed_report(
        _state([interrupt, twin]),
        captured=[_captured(interrupt, kind="no_json")],
        booked=[],
    )
    assert report["excluded_indices"] == []
    assert report["product_count"] == 2
    assert interrupt.fingerprint in report["kept_fingerprints"]


def test_default_report_is_unchanged():
    # The shared projection still counts both records. The new view is opt-in.
    from code_forge.state import reporting_product_findings

    interrupt = _interrupt("adversarial", kind="no_json")
    receipt = _receipt("receipt acceptance: adversarial no_json")
    assert len(reporting_product_findings([interrupt, receipt])) == 2


def test_summary_and_results_come_from_the_same_view():
    interrupt = _interrupt("adversarial", kind="no_json")
    receipt = _receipt("receipt acceptance: adversarial no_json")
    product = _product()
    report = host_attributed_report(
        _state([interrupt, receipt, product]),
        captured=[_captured(interrupt, kind="no_json")],
        booked=[_booked(receipt)],
    )
    assert "findings=%d " % report["product_count"] in report["summary"]
    assert len(report["results"]) == report["product_count"]


def test_default_ci_output_preserves_legacy_fields_with_live_attribution(tmp_path, monkeypatch):
    import json

    from code_forge.state import save_state

    interrupt = _interrupt("adversarial", kind="no_json")
    receipt = _receipt("pass did not complete: c1p3 status=incomplete")
    state_path = tmp_path / "state.json"
    digest = save_state(_state([interrupt, receipt]), state_path, capture_sha256=True)
    prior_state = state_path.read_bytes()
    attribution = {
        "state_sha256": digest,
        "captured": [_captured(interrupt, kind="no_json")],
        "booked": [_booked(receipt)],
    }

    before, before_summary = _once_more(state_path)
    after, after_summary = _once_more(state_path, host_attribution=attribution)
    assert before_summary == after_summary
    assert "code-forge: FAIL findings=2 " in after_summary
    actual = json.loads(after)
    assert actual["runs"][0]["properties"].pop("hostAttribution") == {
        "version": 1,
        "remainingProductPathCount": 0,
        "attributedInterruptCount": 1,
        "attributedReceiptBlockCount": 1,
    }
    assert actual == json.loads(before)
    assert state_path.read_bytes() == prior_state
    assert _once_more(state_path) == (before, before_summary)

    show = {"show_host_attribution_summary": True}
    live_line = "code-forge: host-attribution remaining-product-path=0 interrupts=1 receipt-blocks=1"
    unavailable_line = "code-forge: host-attribution unavailable"
    shown, shown_summary = _once_more(state_path, host_attribution=attribution, **show)
    assert shown == after
    assert shown_summary.splitlines().count(live_line) == 1
    assert shown_summary == after_summary + live_line + "\n"
    for unavailable in (None, {**attribution, "state_sha256": "0" * 64}):
        shown, shown_summary = _once_more(state_path, host_attribution=unavailable, **show)
        assert shown == before
        assert shown_summary.splitlines().count(unavailable_line) == 1
        assert shown_summary == before_summary + unavailable_line + "\n"

    # The v2 writer and its completed-v1 fallback contract stay unchanged.
    assert _once_more(state_path, report_version="v2", host_attribution=attribution, **show) == (
        _once_more(state_path, report_version="v2")
    )

    # At the exact old report limit, do not sacrifice its classification
    # (or change its bytes) to insert companion metadata.
    monkeypatch.setattr("code_forge.report_presentation._MAX_SARIF_REPORT_CHARS", len(before))
    assert _once_more(state_path, host_attribution=attribution) == (before, before_summary)
    shown, shown_summary = _once_more(state_path, host_attribution=attribution, **show)
    assert shown == before
    assert shown_summary == before_summary + unavailable_line + "\n"
    assert shown_summary.splitlines().count(unavailable_line) == 1


def test_ci_attribution_counts_stdout_newline_against_real_mcp_budget(tmp_path, monkeypatch):
    from code_forge.mcp_server import _sarif_projection_with_status
    from code_forge.state import save_state

    interrupt = _interrupt("adversarial", kind="no_json")
    state_path = tmp_path / "state.json"
    digest = save_state(_state([interrupt]), state_path, capture_sha256=True)
    attribution = {"state_sha256": digest, "captured": [_captured(interrupt, kind="no_json")]}
    legacy = _once_more(state_path)
    extended = _once_more(state_path, host_attribution=attribution)
    assert len(legacy[0]) < len(extended[0]) and extended[0].endswith("\n")
    assert _sarif_projection_with_status(legacy[0], 1)[0] == 1

    for budget, expected in ((len(extended[0]), extended), (len(extended[0]) - 1, legacy)):
        monkeypatch.setattr("code_forge.report_presentation._MAX_SARIF_REPORT_CHARS", budget)
        monkeypatch.setattr("code_forge.mcp_server._MAX_SARIF_REPORT_CHARS", budget)
        actual = _once_more(state_path, host_attribution=attribution)
        assert actual == expected
        assert _sarif_projection_with_status(actual[0], 1) == _sarif_projection_with_status(legacy[0], 1)


def test_ci_attribution_requires_the_exact_state_written_by_this_run(tmp_path, capsys):
    from code_forge.cli import _emit_host_attributed_view
    from code_forge.state import save_state

    finding = _interrupt("adversarial", kind="no_json")
    state_path = tmp_path / "state.json"
    digest = save_state(_state([finding]), state_path, capture_sha256=True)
    attribution = {"state_sha256": digest, "captured": [_captured(finding, kind="no_json")]}
    assert "hostAttribution" in _once_more(state_path, host_attribution=attribution)[0]

    # Same matching fields, different provider failure. The actual state
    # reader sees the replacement, and legacy output describes that state.
    finding.provider_failure = {"kind": "credentials"}
    save_state(_state([finding]), state_path)
    assert _once_more(state_path, host_attribution=attribution) == _once_more(state_path)
    _emit_host_attributed_view(attribution, state_path)
    assert capsys.readouterr().err == ""


def test_ci_attribution_does_not_filter_ambiguous_or_independent_records(tmp_path):
    import json

    from code_forge.state import save_state

    interrupt = _interrupt("adversarial", kind="no_json")
    duplicate = _interrupt("adversarial", kind="no_json")
    receipt = _receipt("coverage 40% < 60% cycle 3")
    state_path = tmp_path / "state.json"
    digest = save_state(_state([interrupt, duplicate, receipt]), state_path, capture_sha256=True)

    stdout, _ = _once_more(
        state_path,
        host_attribution={
            "state_sha256": digest,
            "captured": [_captured(interrupt, kind="no_json")],
            "booked": [dict(_booked(receipt), pure=False)],
        },
    )
    run = json.loads(stdout)["runs"][0]
    assert len(run["results"]) == 3
    assert run["properties"]["hostAttribution"] == {
        "version": 1,
        "remainingProductPathCount": 3,
        "attributedInterruptCount": 0,
        "attributedReceiptBlockCount": 0,
    }


def _once_more(state_path, **kwargs):
    import io
    from contextlib import redirect_stderr, redirect_stdout

    from code_forge.cli import _emit_ci_output

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        _emit_ci_output(state_path, {}, **kwargs)
    return out.getvalue(), err.getvalue()


def _ci_round(fault):
    """Run one constructed CI round and return the host-attributed view."""
    import os
    import shutil
    import tempfile
    from pathlib import Path

    import pytest

    from code_forge.host_attributed_view import host_attributed_report
    from code_forge.state import Mode
    from tests import _review_harness as harness

    home = os.getcwd()
    workspace = Path(tempfile.mkdtemp())
    monkeypatch = pytest.MonkeyPatch()
    try:
        (workspace / ".code-forge").mkdir()
        for name, content in harness.CONTENT.items():
            (workspace / name).write_text(content)
        (workspace / ".code-forge" / "gate.yaml").write_text("verify:\n  required_cycles: 3\n")
        monkeypatch.chdir(workspace)
        monkeypatch.setattr("code_forge.machine.resolve_ledger_root", lambda cwd: workspace)
        monkeypatch.setattr("code_forge.ledger.resolve_ledger_root", lambda cwd: workspace)
        machine, _calls = harness._new_machine(
            workspace, monkeypatch, fault=fault, rounds=1, mode=Mode.CI
        )
        verdict = machine.run()
        attribution = machine.host_attribution
        report = host_attributed_report(
            machine._state, captured=attribution["captured"], booked=attribution["booked"]
        )
        import json

        stdout, stderr = _once_more(
            workspace / ".code-forge" / "state.json",
            host_attribution={**attribution, "state_sha256": machine.host_attribution_state_sha256},
        )
        from code_forge.mcp_server import _make_result

        counts = json.loads(stdout)["runs"][0]["properties"]["hostAttribution"]
        mcp = wire_field(_make_result(stdout, 1, 0.0, stderr), "structuredContent")
        assert mcp["host_attribution"] == counts
        assert mcp["findings_count"] == 2
        assert mcp["verdict"] == "FAIL"
        assert counts["remainingProductPathCount"] == report["product_count"]
        assert counts["attributedInterruptCount"] == len(report["interrupts"])
        assert counts["attributedReceiptBlockCount"] == len(report["receipt_blocks"])
        assert "code-forge: FAIL" in stderr
        return verdict.value, report, list(machine._state.findings)
    finally:
        os.chdir(home)
        monkeypatch.undo()
        shutil.rmtree(workspace, ignore_errors=True)


def test_ci_pure_no_json_is_zero_one_one():
    verdict, report, _findings = _ci_round("no-json")
    assert verdict == "FAIL"
    assert report["product_count"] == 0
    assert len(report["interrupts"]) == 1
    assert len(report["receipt_blocks"]) == 1


def test_ci_plain_timeout_is_zero_one_one():
    verdict, report, _findings = _ci_round("timeout-empty-kind")
    assert verdict == "FAIL"
    assert report["product_count"] == 0
    assert len(report["interrupts"]) == 1
    assert len(report["receipt_blocks"]) == 1


def test_ci_other_failure_keeps_both_records():
    # A connect timeout is an interruption the host caught, but it is not one
    # of the two kinds this change reclassifies. Both the interruption and
    # the receipt stay in the product count, and the view must say which.
    verdict, report, findings = _ci_round("connect-timeout")
    assert verdict == "FAIL"
    kept = sorted(f.id for f in findings if f.fingerprint in report["kept_fingerprints"])
    assert kept == ["RECEIPT_INVALID", "l1-adversarial-invoke-fail"]
    assert report["interrupts"] == []
    assert report["receipt_blocks"] == []


def test_host_attributed_flag_prints_the_view_without_touching_the_report(tmp_path):
    import io
    from contextlib import redirect_stderr, redirect_stdout

    from code_forge.cli import _emit_ci_output, _emit_host_attributed_view
    from code_forge.state import save_state

    interrupt = _interrupt("adversarial", kind="no_json")
    receipt = _receipt("pass did not complete: c1p3 status=error")
    state_path = tmp_path / "state.json"
    digest = save_state(_state([interrupt, receipt]), state_path, capture_sha256=True)
    attribution = {
        "state_sha256": digest,
        "captured": [_captured(interrupt, kind="no_json")],
        "booked": [_booked(receipt)],
    }

    def report():
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            _emit_ci_output(state_path, {})
        return out.getvalue(), err.getvalue()

    before = report()
    view = io.StringIO()
    with redirect_stderr(view):
        _emit_host_attributed_view(attribution, state_path)
    after = report()
    assert before == after
    assert (
        view.getvalue().strip() == "code-forge: host-attributed product=0 interrupts=1 receipt-blocks=1"
    )
    # No attribution in hand means no line, rather than a guessed count.
    silent = io.StringIO()
    with redirect_stderr(silent):
        _emit_host_attributed_view(None, state_path)
    assert silent.getvalue() == ""


def test_ci_mixed_failure_keeps_the_receipt(tmp_path):
    # One pass returns no JSON while another reports a real defect. The
    # verifier returns one result for both, and the receipt must stay.
    import os
    import shutil

    import pytest

    from code_forge.host_attributed_view import host_attributed_report
    from code_forge.state import Mode
    from tests import _review_harness as harness

    home = os.getcwd()
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch = pytest.MonkeyPatch()
    try:
        (workspace / ".code-forge").mkdir()
        for name, content in harness.CONTENT.items():
            (workspace / name).write_text(content)
        (workspace / ".code-forge" / "gate.yaml").write_text("verify:\n  required_cycles: 3\n")
        monkeypatch.chdir(workspace)
        monkeypatch.setattr("code_forge.machine.resolve_ledger_root", lambda cwd: workspace)
        monkeypatch.setattr("code_forge.ledger.resolve_ledger_root", lambda cwd: workspace)
        machine, _calls = harness._new_machine(
            workspace, monkeypatch, fault="no-json", rounds=1, mode=Mode.CI, mixed_product=True
        )
        verdict = machine.run()
        attribution = machine.host_attribution
        report = host_attributed_report(
            machine._state, captured=attribution["captured"], booked=attribution["booked"]
        )
        kept = sorted(
            f.id for f in machine._state.findings if f.fingerprint in report["kept_fingerprints"]
        )
        assert verdict.value == "FAIL"
        # The verified defect is in the receipt, but it did not refuse the
        # receipt. The only unresolved row is the interruption, so the
        # receipt leaves and the defect is the one product finding.
        assert report["product_count"] == 1
        assert "RECEIPT_INVALID" not in kept
        assert any(item.startswith("l1-qodo-") for item in kept)
        assert len(report["interrupts"]) == 1
        assert len(report["receipt_blocks"]) == 1
        from code_forge.mcp_server import _make_result

        state_path = workspace / ".code-forge" / "state.json"
        stdout, stderr = _once_more(
            state_path,
            host_attribution={**attribution, "state_sha256": machine.host_attribution_state_sha256},
            show_host_attribution_summary=True,
        )
        assert (
            "code-forge: host-attribution remaining-product-path=1 interrupts=1 receipt-blocks=1"
            in stderr.splitlines()
        )
        mcp = wire_field(_make_result(stdout, 1, 0.0, stderr), "structuredContent")
        assert mcp["host_attribution"] == {
            "version": 1,
            "remainingProductPathCount": 1,
            "attributedInterruptCount": 1,
            "attributedReceiptBlockCount": 1,
        }
        assert mcp["findings_count"] == 3
        assert mcp["verdict"] == "FAIL"
        without_binding, _ = _once_more(state_path)
        unavailable = wire_field(_make_result(without_binding, 1, 0.0), "structuredContent")
        assert "host_attribution" not in unavailable
        assert unavailable["findings_count"] == 3
    finally:
        os.chdir(home)
        monkeypatch.undo()
        shutil.rmtree(workspace, ignore_errors=True)


def test_local_pure_no_json_is_zero_one_one(tmp_path):
    import os
    import shutil

    import pytest

    from code_forge.host_attributed_view import host_attributed_report
    from code_forge.state import Mode
    from tests import _review_harness as harness

    home = os.getcwd()
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch = pytest.MonkeyPatch()
    try:
        (workspace / ".code-forge").mkdir()
        for name, content in harness.CONTENT.items():
            (workspace / name).write_text(content)
        (workspace / ".code-forge" / "gate.yaml").write_text("verify:\n  required_cycles: 3\n")
        monkeypatch.chdir(workspace)
        monkeypatch.setattr("code_forge.machine.resolve_ledger_root", lambda cwd: workspace)
        monkeypatch.setattr("code_forge.ledger.resolve_ledger_root", lambda cwd: workspace)
        machine, _calls = harness._new_machine(
            workspace, monkeypatch, fault="no-json", rounds=1, mode=Mode.LOCAL
        )
        verdict = machine.run()
        attribution = machine.host_attribution
        report = host_attributed_report(
            machine._state, captured=attribution["captured"], booked=attribution["booked"]
        )
        assert verdict.value == "FAIL"
        assert report["product_count"] == 0
        assert len(report["interrupts"]) == 1
        assert len(report["receipt_blocks"]) == 1
    finally:
        os.chdir(home)
        monkeypatch.undo()
        shutil.rmtree(workspace, ignore_errors=True)


def test_a_receipt_that_names_its_own_rejection_stays(tmp_path):
    # The receipt text carries an independent rejection after the pass marker.
    # The booking comes from the real gate, and the view must keep that record.
    import os
    import shutil

    import pytest

    from code_forge.host_attributed_view import host_attributed_report
    from code_forge.state import Mode
    from tests import _review_harness as harness

    home = os.getcwd()
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch = pytest.MonkeyPatch()
    try:
        (workspace / ".code-forge").mkdir()
        for name, content in harness.CONTENT.items():
            (workspace / name).write_text(content)
        (workspace / ".code-forge" / "gate.yaml").write_text("verify:\n  required_cycles: 3\n")
        monkeypatch.chdir(workspace)
        monkeypatch.setattr("code_forge.machine.resolve_ledger_root", lambda cwd: workspace)
        monkeypatch.setattr("code_forge.ledger.resolve_ledger_root", lambda cwd: workspace)
        machine, _calls = harness._new_machine(
            workspace, monkeypatch, fault="no-json", rounds=1, mode=Mode.CI
        )
        real = machine._record_receipt_gate_failure

        def with_extra_row(error, **kwargs):
            rows = error.verification.unresolved_findings
            error.verification.unresolved_findings = rows + ((rows[0][0], 1, rows[0][2], "coverage"),)
            return real(error, **kwargs)

        monkeypatch.setattr(machine, "_record_receipt_gate_failure", with_extra_row)
        machine.run()
        attribution = machine.host_attribution
        report = host_attributed_report(
            machine._state, captured=attribution["captured"], booked=attribution["booked"]
        )
        kept = [f.id for f in machine._state.findings if f.fingerprint in report["kept_fingerprints"]]
        assert "RECEIPT_INVALID" in kept
        assert report["receipt_blocks"] == []
    finally:
        os.chdir(home)
        monkeypatch.undo()
        shutil.rmtree(workspace, ignore_errors=True)


def test_an_incomparable_receipt_row_keeps_the_receipt(tmp_path):
    # A receipt row whose line is a list cannot be hashed. The booking must
    # keep the receipt instead of raising, because it cannot prove the row is
    # only the interruption.
    import os
    import shutil

    import pytest

    from code_forge.host_attributed_view import host_attributed_report
    from code_forge.state import Mode
    from tests import _review_harness as harness

    home = os.getcwd()
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch = pytest.MonkeyPatch()
    try:
        (workspace / ".code-forge").mkdir()
        for name, content in harness.CONTENT.items():
            (workspace / name).write_text(content)
        (workspace / ".code-forge" / "gate.yaml").write_text("verify:\n  required_cycles: 3\n")
        monkeypatch.chdir(workspace)
        monkeypatch.setattr("code_forge.machine.resolve_ledger_root", lambda cwd: workspace)
        monkeypatch.setattr("code_forge.ledger.resolve_ledger_root", lambda cwd: workspace)
        machine, _calls = harness._new_machine(
            workspace, monkeypatch, fault="no-json", rounds=1, mode=Mode.CI
        )
        real = machine._record_receipt_gate_failure

        def with_list_line(error, **kwargs):
            rows = getattr(error.verification, "unresolved_findings", ())
            error.verification.unresolved_findings = tuple(
                (row[0], row[1], row[2], ["not", "comparable"]) for row in rows
            )
            return real(error, **kwargs)

        monkeypatch.setattr(machine, "_record_receipt_gate_failure", with_list_line)
        machine.run()
        attribution = machine.host_attribution
        report = host_attributed_report(
            machine._state, captured=attribution["captured"], booked=attribution["booked"]
        )
        kept = [f.id for f in machine._state.findings if f.fingerprint in report["kept_fingerprints"]]
        assert "RECEIPT_INVALID" in kept
        assert report["receipt_blocks"] == []
    finally:
        os.chdir(home)
        monkeypatch.undo()
        shutil.rmtree(workspace, ignore_errors=True)


def test_a_quoted_interruption_still_matches(tmp_path):
    # A description that holds a quote is escaped inside the JSON row. The
    # booking compares whole rows, so the quote must not stop the match.
    import os
    import shutil

    import pytest

    from code_forge.host_attributed_view import host_attributed_report
    from code_forge.state import Mode
    from tests import _review_harness as harness

    home = os.getcwd()
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch = pytest.MonkeyPatch()
    try:
        (workspace / ".code-forge").mkdir()
        for name, content in harness.CONTENT.items():
            (workspace / name).write_text(content)
        (workspace / ".code-forge" / "gate.yaml").write_text("verify:\n  required_cycles: 3\n")
        monkeypatch.chdir(workspace)
        monkeypatch.setattr("code_forge.machine.resolve_ledger_root", lambda cwd: workspace)
        monkeypatch.setattr("code_forge.ledger.resolve_ledger_root", lambda cwd: workspace)
        machine, _calls = harness._new_machine(
            workspace, monkeypatch, fault="no-json", rounds=1, mode=Mode.CI
        )
        real = machine._record_receipt_gate_failure

        def quote_the_row(error, **kwargs):
            rows = error.verification.unresolved_findings
            quoted = rows[0][3].replace("constructed", 'said "no"')
            error.verification.unresolved_findings = (rows[0][:3] + (quoted,),)
            machine._acquisition_receipts = error.verification.unresolved_findings
            return real(error, **kwargs)

        monkeypatch.setattr(machine, "_record_receipt_gate_failure", quote_the_row)
        machine.run()
        attribution = machine.host_attribution
        report = host_attributed_report(
            machine._state, captured=attribution["captured"], booked=attribution["booked"]
        )
        assert report["product_count"] == 0
        assert len(report["receipt_blocks"]) == 1
    finally:
        os.chdir(home)
        monkeypatch.undo()
        shutil.rmtree(workspace, ignore_errors=True)


# The ordinary LOCAL harness actually earns the first two rounds. Its
# transport and analyzer seams remain offline; the ledger, receipts and
# report consumers below are real.

offline_workspace = _harness.offline_workspace


@pytest.mark.parametrize(
    "fault,mixed,drift,credit,verdict,counts,legacy_count",
    [
        ("no-json", False, False, 2, "FAIL", (0, 1, 1), 2),
        ("timeout-empty-kind", False, False, 2, "FAIL", (0, 1, 1), 2),
        ("timeout-empty-kind", True, False, 0, "ESCALATED", (1, 1, 0), 2),
        ("no-json", False, True, 0, "FAIL", (0, 1, 1), 2),
    ],
    ids=["no-json", "timeout", "timeout-with-product", "no-json-after-source-change"],
)
def test_earned_credit_and_live_attribution_agree(
    offline_workspace, monkeypatch, capsys, fault, mixed, drift, credit, verdict, counts, legacy_count
):
    import json

    from code_forge.cli import _emit_host_attributed_view
    from code_forge.exit_codes import verdict_to_exit
    from code_forge.mcp_server import _make_result
    from code_forge.source import compute_source_hash

    root = offline_workspace
    proof, original = _harness._earned_prefix(root, monkeypatch)
    diff = _harness.CHANGED_DIFF if drift else _harness.DIFF
    if drift:
        (root / "control.ts").write_text(
            _harness.CONTENT["control.ts"].replace("value = 2", "value = 20"), encoding="utf-8"
        )
    machine, calls = _harness._new_machine(
        root, monkeypatch, diff=diff, fault=fault, mixed_product=mixed
    )
    result = machine.run()
    assert result.value == verdict
    _harness._assert_calls(calls, [3])
    state, _ = _harness._state(root)
    assert not state.converged
    assert state.verdict == result
    assert state.source_hash == compute_source_hash(git_diff=diff)
    assert state.consecutive_clean_rounds == credit
    assert state.earned_clean_window["cycles"] == (proof["cycles"] if credit else [])
    assert state.round_history[-1]["clean_credit_action"] == ("reset" if mixed else "interrupted")
    assert state.round_history[-1]["clean_rounds_after"] == credit
    _harness._assert_original_receipts(original)
    assert not _harness._verify(root, diff).passed

    attribution = {**machine.host_attribution, "state_sha256": machine.host_attribution_state_sha256}
    state_path = root / ".code-forge" / "state.json"
    capsys.readouterr()
    _emit_host_attributed_view(attribution, state_path)
    product, interrupts, receipt_blocks = counts
    assert capsys.readouterr().err.strip() == (
        f"code-forge: host-attributed product={product} "
        f"interrupts={interrupts} receipt-blocks={receipt_blocks}"
    )
    # Feed the actual v1 emitter and MCP decoder the just-persisted LOCAL
    # state. This is a report projection check, not a multi-round CI run.
    stdout, stderr = _once_more(state_path, host_attribution=attribution)
    run = json.loads(stdout)["runs"][0]
    expected = {
        "version": 1,
        "remainingProductPathCount": product,
        "attributedInterruptCount": interrupts,
        "attributedReceiptBlockCount": receipt_blocks,
    }
    assert run["properties"]["hostAttribution"] == expected
    assert len(run["results"]) == legacy_count
    assert f"code-forge: {verdict} findings={legacy_count}" in stderr
    if mixed:
        assert any("constructed product defect" in row["message"]["text"] for row in run["results"])
    mcp = wire_field(_make_result(stdout, verdict_to_exit(result), 0.0, stderr), "structuredContent")
    assert mcp["host_attribution"] == expected
    assert mcp["findings_count"] == legacy_count
    assert mcp["verdict"] == verdict


@pytest.mark.parametrize(
    ("code", "cause_code", "attributed"),
    [
        (401, 401, True),
        (429, 429, True),
        (503, 503, True),
        (401, None, False),
        (401, 429, False),
        (403, 403, False),
    ],
    ids=["401", "429", "503", "exit-code-only", "mismatched-cause", "out-of-scope"],
)
def test_ci_http_attribution_requires_matching_transport_status(
    monkeypatch, code, cause_code, attributed
):
    from urllib.error import HTTPError

    from code_forge.llm_invoke import LLMInvokeError

    def fixture_error(_case):
        error = LLMInvokeError("provider HTTP 401 in the displayed text", exit_code=code)
        if cause_code is not None:
            error.__cause__ = HTTPError("http://127.0.0.1/", cause_code, "fixture", None, None)
        return error

    monkeypatch.setattr(_harness, "_acquisition_error", fixture_error)
    verdict, report, findings = _ci_round("http-401")
    assert verdict == "FAIL"
    assert len(findings) == 2
    assert report["product_count"] == (0 if attributed else 2)
    assert len(report["interrupts"]) == len(report["receipt_blocks"]) == int(attributed)


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("pure", (0, 1, 0, 1, 0)),
        ("confirmed", (1, 1, 0, 1, 0)),
        ("same-receipt", (0, 1, 1, 0, 1)),
        ("stale", (0, None, 0, 0, 3)),
        ("double-pure", (0, 2, 0, 0, 1)),
        ("double-mixed", (0, 2, 1, 0, 1)),
        ("double-unmatched", (0, 2, 0, 0, 2)),
    ],
)
def test_ci_summary_from_real_receipt_booking(offline_workspace, monkeypatch, case, expected):
    import io
    import json
    from contextlib import redirect_stderr, redirect_stdout

    from code_forge import llm_invoke
    from code_forge.cli import _emit_ci_output
    from code_forge.llm_invoke import LLMInvokeError
    from code_forge.state import Mode, Verdict

    root = offline_workspace
    machine, _ = _harness._new_machine(
        root,
        monkeypatch,
        mode=Mode.CI,
        fault="no-json",
        mixed_product=case == "confirmed",
        falsifier_reply=(
            LLMInvokeError("constructed verification interruption")
            if case in {"same-receipt", "stale", "double-mixed", "double-unmatched"}
            else None
        ),
    )
    if case.startswith("double-"):
        transport = llm_invoke._invoke_api

        def two_interruptions(prompt, *args, **kwargs):
            if _harness._reviewer_role(prompt) == "expert":
                raise _harness._acquisition_error("no-json")
            return transport(prompt, *args, **kwargs)

        monkeypatch.setattr(llm_invoke, "_invoke_api", two_interruptions)

    if case == "double-unmatched":
        book = machine._record_receipt_gate_failure

        def with_missing_acquisition(error, **kwargs):
            # Leave verifier and live attribution intact, but remove one of
            # the exact rows required to separate the evidence safely.
            monkeypatch.setattr(machine, "_acquisition_receipts", machine._acquisition_receipts[:1])
            return book(error, **kwargs)

        monkeypatch.setattr(machine, "_record_receipt_gate_failure", with_missing_acquisition)

    assert machine.run() is Verdict.FAIL
    capture = {
        **machine.host_attribution,
        "state_sha256": ("0" * 64 if case == "stale" else machine.host_attribution_state_sha256),
    }
    if case == "same-receipt":
        (booking,) = capture["booked"]
        assert booking["pure"] is False
        assert booking["independent_evidence"] is True
    state_path = root / ".code-forge" / "state.json"
    old_stdout, old_stderr = _once_more(state_path, host_attribution=capture)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        _, summary = _emit_ci_output(
            state_path, {}, host_attribution=capture, detached_for=Verdict.FAIL, with_summary=True
        )
    if case.startswith("double-"):
        # The legacy attribution never books a multi-pass receipt as pure.
        legacy = json.loads(old_stdout)["runs"][0]["properties"]["hostAttribution"]
        assert legacy["attributedInterruptCount"] == 2
        assert legacy["attributedReceiptBlockCount"] == 0
    assert (
        tuple(
            summary[key]
            for key in (
                "confirmedCodeFindingRecords",
                "attributedReviewInterruptions",
                "independentEvidenceBlockerRecords",
                "interruptionOnlyReceiptRecords",
                "unclassifiedRecords",
            )
        )
        == expected
    ), summary
    if expected[1]:
        assert summary["recordedReviewCompletion"] == "incomplete"
        assert summary["truncatedL1Passes"] == []
    else:
        assert "recordedReviewCompletion" not in summary
    assert out.getvalue() == old_stdout
    assert err.getvalue().startswith(old_stderr + "code-forge: CI review summary ")


def test_truncation_recovery_does_not_transfer_limit_evidence_between_records():
    from code_forge.state import FindingDiagnosticKind, recorded_l1_truncation_recovery

    known = _interrupt("qodo", kind="truncated")
    unknown = _interrupt("qodo", kind="truncated")
    expert = _interrupt("expert", kind="truncated")
    malformed = _interrupt("adversarial", kind="truncated")
    for finding in (known, unknown, expert, malformed):
        finding.diagnostic_kind = FindingDiagnosticKind.PROVIDER_CAPACITY
    known.output_limit_reported = expert.output_limit_reported = malformed.output_limit_reported = True
    malformed.is_timeout = True

    for findings in ([known, unknown, expert, malformed], [expert, unknown, known]):
        assert recorded_l1_truncation_recovery(findings) == {
            "qodo": "cause-unknown",
            "expert": "check-output-budget",
        }


@pytest.mark.parametrize("response_evidence", [True, False], ids=["mixed", "receipt-without-response"])
def test_real_l1_receipts_report_only_recorded_recovery(
    offline_workspace, monkeypatch, response_evidence
):
    import json
    from dataclasses import replace

    from code_forge import llm_invoke
    from code_forge.cli import _local_terminal_summary

    machine, calls = _harness._new_machine(offline_workspace, monkeypatch, fault="no-json")
    transport = llm_invoke._invoke_api

    def with_raw_response(prompt, *args, **kwargs):
        result = transport(prompt, *args, **kwargs)
        if not response_evidence and _harness._reviewer_role(prompt) == "expert":
            return result
        return replace(result, raw_response=json.dumps(result.content))

    monkeypatch.setattr(llm_invoke, "_invoke_api", with_raw_response)
    machine.capture_report_state = True
    verdict = machine.run()
    _harness._assert_calls(calls, [1])
    assert verdict is Verdict.FAIL
    path = offline_workspace / ".code-forge" / "state.json"
    before = path.read_bytes()
    summary = _local_terminal_summary(
        path,
        verdict,
        machine.host_attribution_state_sha256,
        machine.host_attribution,
        machine.report_l1_receipts,
    )
    assert summary["l1RerunChecklist"] == {
        "cycle": 1,
        "retainedPasses": ["qodo", "expert"] if response_evidence else ["qodo"],
        "missingPasses": {"adversarial": "error"},
        "unknownPasses": [] if response_evidence else ["expert"],
        "selectiveRerun": "not-authorized",
        "reason": "verified-resume-identity-unavailable",
    }
    assert path.read_bytes() == before
    _harness._assert_calls(calls, [1])


@pytest.mark.parametrize(
    "fault", ["wrong-source", "wrong-cycle", "wrong-pass", "repeat-pass", "partial-batch"]
)
def test_recovery_capture_rejects_wrong_receipt_identity(fault):
    from code_forge.review_recovery import capture_l1_receipts

    rows = [
        {"cycle": 1, "pass": number, "diff_sha256": "current", "pass_status": status}
        for number, status in enumerate(("completed", "completed", "error"), 1)
    ]
    if fault == "partial-batch":
        rows.pop()
    else:
        rows[1].update(
            {
                "wrong-source": {"diff_sha256": "previous"},
                "wrong-cycle": {"cycle": 2},
                "wrong-pass": {"pass": True},
                "repeat-pass": {"pass": 1},
            }[fault]
        )
    assert capture_l1_receipts(1, "current", rows) is None


def test_terminal_summary_omits_previous_cycle_checklist_without_final_receipt_batch(
    offline_workspace, monkeypatch
):
    import json
    from dataclasses import replace

    from code_forge import llm_invoke, receipt
    from code_forge.cli import _local_terminal_summary

    machine, calls = _harness._new_machine(
        offline_workspace, monkeypatch, fault="no-json", fault_rounds={1}, rounds=2, mixed_product=True
    )
    transport = llm_invoke._invoke_api
    original_write = receipt.write_receipts

    def with_raw_response(prompt, *args, **kwargs):
        result = transport(prompt, *args, **kwargs)
        return replace(result, raw_response=json.dumps(result.content))

    def fail_terminal_write(**kwargs):
        if kwargs["round_index"] == 1:
            raise OSError("fixture: terminal receipt batch not written")
        return original_write(**kwargs)

    def observe_first_round(round_index):
        if round_index != 0:
            return
        snapshot = machine.report_l1_receipts
        assert snapshot is not None
        checklist = snapshot.checklist(machine._state)
        assert checklist is not None
        assert checklist["cycle"] == 1
        assert checklist["retainedPasses"] == ["qodo", "expert"]
        assert checklist["missingPasses"] == {"adversarial": "error"}

    monkeypatch.setattr(llm_invoke, "_invoke_api", with_raw_response)
    monkeypatch.setattr(receipt, "write_receipts", fail_terminal_write)
    machine.post_round_hook = observe_first_round
    machine.capture_report_state = True
    verdict = machine.run()
    _harness._assert_calls(calls, [1, 2])
    assert verdict is Verdict.FAIL
    assert machine.report_l1_receipts is None
    path = offline_workspace / ".code-forge" / "state.json"
    before = path.read_bytes()
    state = _harness.load_state(path)
    assert state is not None and state.round == 1 and state.verdict is verdict
    assert not list((path.parent / "receipts").glob("receipt-c2p*.json"))
    summary = _local_terminal_summary(
        path,
        verdict,
        machine.host_attribution_state_sha256,
        machine.host_attribution,
        machine.report_l1_receipts,
    )
    assert summary is not None
    assert summary["confirmedCodeFindingRecords"] == 1
    assert "l1RerunChecklist" not in summary
    assert path.read_bytes() == before
