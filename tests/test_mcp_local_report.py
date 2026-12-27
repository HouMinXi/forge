# SPDX-License-Identifier: Apache-2.0
"""The opt-in LOCAL report follows its child through both MCP result paths."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from code_forge import mcp_jobs as jobs
from code_forge import mcp_server as server
from code_forge.local_review_report import LocalReportCapture, publish_local_review_report
from code_forge.state import Verdict
from tests.mcp_sdk_helpers import wire_field

COUNTS = {
    "version": 1,
    "remainingProductPathCount": 1,
    "attributedInterruptCount": 1,
    "attributedReceiptBlockCount": 1,
}
DIAGNOSTIC = "code-forge: LOCAL JSON report not published; review result unchanged"
WIRE = '{"version":"2.1.0","runs":[{"tool":{"driver":{"name":"fixture"}},"results":[]}]}'


def _sample(verdict="PASS", counts=None):
    return {"reportVersion": "local-v1", "mode": "local", "verdict": verdict, "hostAttribution": counts}


@pytest.mark.parametrize(
    "patch",
    [
        {"mode": "ci"},
        {"reportVersion": "v2"},
        {"verdict": "FAIL"},
        {"extra": 1},
        {"hostAttribution": {**COUNTS, "version": True}},
        {"hostAttribution": {**COUNTS, "attributedInterruptCount": -1}},
        {"hostAttribution": {**COUNTS, "attributedReceiptBlockCount": 1.0}},
        {"hostAttribution": {"version": 1}},
    ],
)
def test_parser_rejects_bad_identity_or_counts(patch):
    cap = LocalReportCapture()
    try:
        cap.path.write_text(json.dumps({**_sample(), **patch}))
        assert cap.read("PASS") is None
    finally:
        cap.close()
    assert not cap.path.parent.exists()


@pytest.mark.parametrize(
    "raw",
    [b"{", b"\xff", b" " * 4097, b'{"mode":"ci",' + json.dumps(_sample()).encode()[1:]],
)
def test_parser_rejects_bad_bytes(raw):
    cap = LocalReportCapture()
    try:
        cap.path.write_bytes(raw)
        assert cap.read("PASS") is None
    finally:
        cap.close()


def test_parser_rejects_symlink(tmp_path):
    cap = LocalReportCapture()
    try:
        target = tmp_path / "external"
        target.write_text(json.dumps(_sample()))
        cap.path.symlink_to(target)
        assert cap.read("PASS") is None
    finally:
        cap.close()
    assert target.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("case", ["healthy", "interruption", "no-diff", "write-failure"])
async def test_explicit_report_delivery_and_legacy_result(tmp_path, monkeypatch, queued, case):
    failure = case in {"interruption", "write-failure"}
    verdict, code = (Verdict.FAIL, 1) if failure else (Verdict.PASS, 0)
    counts = COUNTS if case == "interruption" else None
    stderr = DIAGNOSTIC if case == "write-failure" else ""
    paths = []

    async def run(*args, **_kwargs):
        path = Path(args[args.index("--json-report-file") + 1])
        assert not await asyncio.to_thread(path.exists)
        assert (await asyncio.to_thread(path.parent.stat)).st_mode & 0o077 == 0
        paths.append(path)
        if queued:

            async def child():
                await release.wait()
                if case in {"healthy", "interruption"}:
                    publish_local_review_report(path, verdict, counts)
                return WIRE.encode(), stderr.encode()

            return asyncio.create_task(child()), SimpleNamespace(returncode=code), None
        if case in {"healthy", "interruption"}:
            publish_local_review_report(path, verdict, counts)
        return WIRE, code, 0.1, stderr

    release = asyncio.Event()
    monkeypatch.setattr(server, "_run_cli_budgeted", run)
    response = await server._dispatch_cli(["review"], tmp_path, None, report_version="local-v1")
    value = wire_field(response, "structuredContent")
    if queued:
        job_id = value["job_id"]
        try:
            assert paths[0].parent.exists()
            assert (
                wire_field((await server.forge_job_status(job_id)), "structuredContent")["result"]
                is None
            )
            release.set()
            await jobs.get_job(job_id)["wait_task"]
            assert not paths[0].parent.exists()
            terminal = await server.forge_job_status(job_id)
            assert wire_field(terminal, "structuredContent")["status"] == "completed"
            assert wire_field(
                (await server.forge_job_status(job_id)), "structuredContent"
            ) == wire_field(terminal, "structuredContent")
            response = terminal
            value = wire_field(response, "structuredContent")["result"]
        finally:
            jobs._jobs.pop(job_id, None)

    assert not paths[0].parent.exists()
    wire = json.loads(response.model_dump_json(by_alias=True))["structuredContent"]
    wire = wire["result"] if queued else wire
    if case in {"healthy", "interruption"}:
        assert wire.pop("local_report") == _sample(verdict.value, counts)
    else:
        assert "local_report" not in wire
    baseline = wire_field(server._make_result(WIRE, code, 0, stderr), "structuredContent")
    assert {k: v for k, v in wire.items() if k != "duration_s"} == {
        k: v for k, v in baseline.items() if k != "duration_s"
    }
    if case == "write-failure":
        assert DIAGNOSTIC in wire["output"]
        assert DIAGNOSTIC in response.content[0].text


@pytest.mark.asyncio
async def test_failed_launch_cleans_report_directory(tmp_path, monkeypatch):
    paths = []

    async def run(*args, **_kwargs):
        paths.append(Path(args[-1]))
        raise OSError("spawn failed")

    monkeypatch.setattr(server, "_run_cli_budgeted", run)
    with pytest.raises(OSError, match="spawn failed"):
        await server._dispatch_cli(["review"], tmp_path, None, report_version="local-v1")
    assert len(paths) == 1 and not paths[0].parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("capture_available", [True, False], ids=["capture", "no-capture"])
async def test_handoff_failure_reaps_before_cleaning(tmp_path, monkeypatch, capture_available):
    from code_forge import local_review_report as reports

    paths = []
    child = object()
    communicate = object()
    registration_error = RuntimeError("registration failed")
    stderr_path = tmp_path / "child.stderr"
    stderr_path.touch()

    def no_space():
        raise OSError("scratch unavailable")

    if not capture_available:
        monkeypatch.setattr(reports, "LocalReportCapture", no_space)

    async def run(*args, **_kwargs):
        if capture_available:
            paths.append(Path(args[args.index("--json-report-file") + 1]))
        else:
            assert "--json-report-file" not in args
        return communicate, child, str(stderr_path)

    def reject(*_args, **_kwargs):
        raise registration_error

    async def reap(proc, task):
        assert proc is child and task is communicate
        assert stderr_path.exists()
        if capture_available:
            assert paths[0].parent.exists()

    monkeypatch.setattr(server, "_run_cli_budgeted", run)
    monkeypatch.setattr(server, "start_job", reject)
    reap_mock = AsyncMock(side_effect=reap)
    monkeypatch.setattr(server, "_kill_and_reap", reap_mock)
    with pytest.raises(RuntimeError, match="registration failed") as caught:
        await server._dispatch_cli(["review"], tmp_path, None, report_version="local-v1")
    assert caught.value is registration_error
    reap_mock.assert_awaited_once_with(child, communicate)
    assert not stderr_path.exists()
    if capture_available:
        assert not paths[0].parent.exists()


@pytest.mark.asyncio
async def test_timeout_with_valid_file_cannot_attest_lost_stdout():
    cap = LocalReportCapture()
    publish_local_review_report(cap.path, Verdict.PASS, None)
    comm = asyncio.create_task(asyncio.sleep(60))
    proc = SimpleNamespace(returncode=0)
    jid = jobs.start_job(comm, proc, max_lifetime_s=0, report_version="local-v1", local_capture=cap)
    try:
        await jobs.get_job(jid)["wait_task"]
        result = wire_field((await server.forge_job_status(jid)), "structuredContent")["result"]
        assert (result["verdict"], result["exit_code"]) == ("UNRELIABLE", 0)
        assert "local_report" not in result
        assert not cap.path.parent.exists()
    finally:
        jobs._jobs.pop(jid, None)


@pytest.mark.asyncio
async def test_shutdown_before_waiter_starts_cleans_capture():
    cap = LocalReportCapture()
    future = asyncio.get_running_loop().create_future()
    future.set_result((b"", b""))
    jobs.start_job(future, SimpleNamespace(returncode=0), report_version="local-v1", local_capture=cap)
    await jobs.cleanup_all()
    assert not cap.path.parent.exists()


@pytest.mark.asyncio
async def test_selector_requests_local_without_rewriting_legacy(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_MODE", "ci")
    monkeypatch.setenv("FORGE_OUTLET", "subprocess")
    monkeypatch.setattr(server, "_workspace_for", AsyncMock(return_value=tmp_path))
    monkeypatch.setattr(server, "_check_backend", lambda _workspace: None)
    dispatch = AsyncMock()
    monkeypatch.setattr(server, "_dispatch_cli", dispatch)
    await server.forge_review(report_version="local-v1", timeout_s=60)
    assert dispatch.call_args.args[0] == ["review", "--no-color", "--mode", "local"]
    assert dispatch.call_args.kwargs["report_version"] == "local-v1"
    await server.forge_review(timeout_s=60)
    assert dispatch.call_args.args[0] == ["review", "--no-color", "--report-version", "v1"]
    assert "report_version" not in dispatch.call_args.kwargs
    await server.forge_review(report_version="v2", timeout_s=60)
    assert dispatch.call_args.args[0] == [
        "review",
        "--no-color",
        "--report-version",
        "v2",
        "--mode",
        "ci",
    ]


@pytest.mark.asyncio
async def test_cancel_inline_removes_capture(tmp_path, monkeypatch):
    entered = asyncio.Event()
    paths = []

    async def run(*args, **_kwargs):
        paths.append(Path(args[-1]))
        entered.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(server, "_run_cli_budgeted", run)
    task = asyncio.create_task(
        server._dispatch_cli(["review"], tmp_path, None, report_version="local-v1")
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not paths[0].parent.exists()


@pytest.mark.asyncio
async def test_capture_allocation_failure_still_runs_local(tmp_path, monkeypatch):
    from code_forge import local_review_report as reports

    def no_space():
        raise OSError("scratch unavailable")

    run = AsyncMock(return_value=("", 0, 0, ""))
    monkeypatch.setattr(reports, "LocalReportCapture", no_space)
    monkeypatch.setattr(server, "_run_cli_budgeted", run)
    result = await server._dispatch_cli(
        ["review", "--mode", "local"], tmp_path, None, report_version="local-v1"
    )
    assert run.call_args.args == ("review", "--mode", "local", "--report-version", "v1")
    assert (
        wire_field(result, "structuredContent")["verdict"],
        wire_field(result, "structuredContent")["exit_code"],
    ) == ("PASS", 0)
    assert "local_report" not in wire_field(result, "structuredContent")


@pytest.mark.parametrize(
    "fault",
    [
        "legacy-wire",
        "bool-counter",
        "extra",
        "duplicate-pass",
        "wrong-pass",
        "wrong-action",
        "missing-action",
    ],
)
def test_summary_reader_rejects_ambiguous_reports(fault):
    from code_forge.local_review_report import publish_review_report_file
    from code_forge.state import Mode

    cap = LocalReportCapture("local-summary-v1")
    legacy = LocalReportCapture()
    summary = {
        "confirmedCodeFindingRecords": 1,
        "attributedReviewInterruptions": None,
        "independentEvidenceBlockerRecords": 0,
        "interruptionOnlyReceiptRecords": 0,
        "unclassifiedRecords": 2,
        "recordedReviewCompletion": "incomplete",
        "truncatedL1Passes": ["qodo", "expert"],
    }
    if fault == "bool-counter":
        summary["confirmedCodeFindingRecords"] = True
    elif fault == "extra":
        summary["diagnostic"] = "private raw text"
    elif fault == "duplicate-pass":
        summary["truncatedL1Passes"] = ["qodo", "qodo"]
    elif fault == "wrong-pass":
        summary["truncatedL1Passes"] = ["invented"]
    elif fault == "wrong-action":
        summary["truncationRecovery"] = {"qodo": True, "expert": "cause-unknown"}
    elif fault == "missing-action":
        summary["truncationRecovery"] = {"qodo": "check-output-budget"}
    try:
        if fault == "legacy-wire":
            publish_local_review_report(cap.path, Verdict.FAIL, None)
        else:
            publish_review_report_file(
                cap.path, "local-summary-v1", Mode.LOCAL, Verdict.FAIL, None, summary=summary
            )
        assert cap.read("FAIL") is None
        publish_review_report_file(
            legacy.path, "local-summary-v1", Mode.LOCAL, Verdict.FAIL, None, summary={}
        )
        assert legacy.read("FAIL") is None
    finally:
        cap.close()
        legacy.close()


@pytest.mark.parametrize("fault", ["ambiguous-pass", "unsupported-rerun", "non-integer-cycle"])
def test_mcp_summary_rejects_invalid_rerun_checklist(fault):
    from code_forge.local_review_report import publish_review_report_file
    from code_forge.state import Mode

    checklist = {
        "cycle": 1,
        "retainedPasses": ["qodo", "expert"],
        "missingPasses": {"adversarial": "error"},
        "unknownPasses": [],
        "selectiveRerun": "not-authorized",
        "reason": "verified-resume-identity-unavailable",
    }
    checklist.update(
        {
            "ambiguous-pass": {"retainedPasses": ["qodo", "adversarial"]},
            "unsupported-rerun": {"selectiveRerun": "allowed"},
            "non-integer-cycle": {"cycle": True},
        }[fault]
    )
    summary = {
        "confirmedCodeFindingRecords": 1,
        "attributedReviewInterruptions": None,
        "independentEvidenceBlockerRecords": 0,
        "interruptionOnlyReceiptRecords": 0,
        "unclassifiedRecords": 1,
        "l1RerunChecklist": checklist,
    }
    cap = LocalReportCapture("local-summary-v1")
    try:
        publish_review_report_file(
            cap.path, "local-summary-v1", Mode.LOCAL, Verdict.FAIL, None, summary=summary
        )
        assert cap.read("FAIL") is None
    finally:
        cap.close()


@pytest.mark.parametrize(
    ("verdict", "accepted"),
    [(Verdict.PASS, False), (Verdict.FAIL, True), (Verdict.ESCALATED, True)],
    ids=["pass", "fail", "escalated"],
)
def test_mcp_rerun_checklist_requires_failed_or_escalated_verdict(verdict, accepted):
    from code_forge.local_review_report import publish_review_report_file
    from code_forge.state import Mode

    summary = {
        "confirmedCodeFindingRecords": 0,
        "attributedReviewInterruptions": None,
        "independentEvidenceBlockerRecords": 0,
        "interruptionOnlyReceiptRecords": 0,
        "unclassifiedRecords": 1,
        "l1RerunChecklist": {
            "cycle": 1,
            "retainedPasses": ["qodo", "expert"],
            "missingPasses": {"adversarial": "error"},
            "unknownPasses": [],
            "selectiveRerun": "not-authorized",
            "reason": "verified-resume-identity-unavailable",
        },
    }
    cap = LocalReportCapture("local-summary-v1")
    try:
        publish_review_report_file(
            cap.path, "local-summary-v1", Mode.LOCAL, verdict, None, summary=summary
        )
        report = cap.read(verdict.value)
        if accepted:
            assert report is not None
            assert report["summary"] == summary
        else:
            assert report is None
    finally:
        cap.close()

    for action, action_ok in (
        ("fresh-review-for-new-verdict", True),
        ("manual-supplement-candidate-only", True),
        ("resume-verdict", False),
        (True, False),
    ):
        cap = LocalReportCapture("local-summary-v1")
        try:
            candidate = {**summary, "l1NextAction": action}
            publish_review_report_file(
                cap.path, "local-summary-v1", Mode.LOCAL, verdict, None, summary=candidate
            )
            actual = cap.read(verdict.value)
            assert (actual is not None) is (accepted and action_ok)
            if actual is not None:
                assert actual["summary"] == candidate
        finally:
            cap.close()

    for candidate in (
        {
            k: v
            for k, v in {**summary, "l1NextAction": "fresh-review-for-new-verdict"}.items()
            if k != "l1RerunChecklist"
        },
        {
            **summary,
            "l1RerunChecklist": {
                **summary["l1RerunChecklist"],
                "retainedPasses": ["qodo"],
                "missingPasses": {"expert": "timeout", "adversarial": "error"},
            },
            "l1NextAction": "manual-supplement-candidate-only",
        },
    ):
        cap = LocalReportCapture("local-summary-v1")
        try:
            publish_review_report_file(
                cap.path, "local-summary-v1", Mode.LOCAL, verdict, None, summary=candidate
            )
            assert cap.read(verdict.value) is None
        finally:
            cap.close()
