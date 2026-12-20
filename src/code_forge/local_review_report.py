# SPDX-License-Identifier: Apache-2.0
"""Publish optional JSON reports and read the detached LOCAL MCP report."""

import json
import os
import stat
import tempfile
from contextlib import suppress
from pathlib import Path

from .review_recovery import (
    L1_CHECKLIST_VERDICTS,
    L1_RECOVERY_FRESH_REVIEW,
    L1_RECOVERY_SUPPLEMENT,
    valid_l1_checklist,
)
from .state import Mode, Verdict

LOCAL_REPORT_VERSIONS = frozenset({"local-v1", "local-summary-v1"})
LOCAL_NEXT_ACTION_CAPTURE_ENV = "_FORGE_LOCAL_NEXT_ACTION_REPORT_PATH"


def publish_local_review_report(
    path: Path, verdict: Verdict, host_attribution: dict[str, int] | None
) -> None:
    publish_review_report_file(path, "local-v1", Mode.LOCAL, verdict, host_attribution)


def publish_review_report_file(
    path: Path,
    version: str,
    mode: Mode,
    verdict: Verdict,
    host_attribution: dict[str, int] | None,
    *,
    summary: dict | None = None,
) -> None:
    raw = (
        json.dumps(
            {
                "reportVersion": version,
                "mode": mode.value.lower(),
                "verdict": verdict.value,
                "hostAttribution": host_attribution,
                **({"summary": summary} if summary is not None or version == "local-summary-v1" else {}),
            },
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    scratch = None
    try:
        # Publish a complete private file and refuse existing destinations,
        # including symlinks. No fallback to the diagnostic streams.
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".forge-local-report-", delete=False
        ) as out:
            scratch = out.name
            out.write(raw)
        os.link(scratch, path)
    finally:
        if scratch is not None:
            with suppress(OSError):
                os.unlink(scratch)


_LOCAL_COUNTS = {
    "version",
    "remainingProductPathCount",
    "attributedInterruptCount",
    "attributedReceiptBlockCount",
}
_MAX_LOCAL_REPORT_BYTES = 4096


_SUMMARY_COUNTS = {
    "confirmedCodeFindingRecords",
    "attributedReviewInterruptions",
    "independentEvidenceBlockerRecords",
    "interruptionOnlyReceiptRecords",
    "unclassifiedRecords",
}
_COMPLETION_FIELDS = {"recordedReviewCompletion", "truncatedL1Passes"}
_PASS_ORDER = ("qodo", "expert", "adversarial")


def _valid_summary(summary, verdict: str) -> bool:
    if summary is None:
        return True
    if type(summary) is not dict or summary.keys() - {"l1RerunChecklist", "l1NextAction"} not in (
        _SUMMARY_COUNTS,
        _SUMMARY_COUNTS | _COMPLETION_FIELDS,
        _SUMMARY_COUNTS | _COMPLETION_FIELDS | {"truncationRecovery"},
    ):
        return False
    if "l1RerunChecklist" in summary and (
        verdict not in L1_CHECKLIST_VERDICTS or not valid_l1_checklist(summary["l1RerunChecklist"])
    ):
        return False
    if "l1NextAction" in summary:
        action = summary["l1NextAction"]
        checklist = summary.get("l1RerunChecklist")
        if checklist is None or action not in (L1_RECOVERY_FRESH_REVIEW, L1_RECOVERY_SUPPLEMENT):
            return False
        if action == L1_RECOVERY_SUPPLEMENT and (
            len(checklist["retainedPasses"]) != 2 or len(checklist["missingPasses"]) != 1
        ):
            return False
    for key in _SUMMARY_COUNTS:
        count = summary[key]
        if key == "attributedReviewInterruptions" and count is None:
            continue
        if type(count) is not int or count < 0:
            return False
    if "recordedReviewCompletion" not in summary:
        return True
    passes = summary["truncatedL1Passes"]
    if (
        summary["recordedReviewCompletion"] != "incomplete"
        or type(passes) is not list
        or passes != [name for name in _PASS_ORDER if name in passes]
        or not (passes or summary["attributedReviewInterruptions"])
    ):
        return False
    if "truncationRecovery" not in summary:
        return True
    recovery = summary["truncationRecovery"]
    return (
        bool(passes)
        and type(recovery) is dict
        and recovery.keys() == set(passes)
        and all(action in ("check-output-budget", "cause-unknown") for action in recovery.values())
    )


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate LOCAL report key")
    return result


class LocalReportCapture:
    """One parent-owned scratch directory; the child filename starts absent."""

    def __init__(self, version: str = "local-v1") -> None:
        if version not in LOCAL_REPORT_VERSIONS:
            raise ValueError("unsupported LOCAL report version")
        self.version = version
        self._directory = tempfile.TemporaryDirectory(
            prefix="forge-mcp-local-report-", ignore_cleanup_errors=True
        )
        self.path = Path(self._directory.name).absolute() / "report.json"

    def close(self) -> None:
        self._directory.cleanup()

    def read(self, verdict: str) -> dict | None:
        """Detach one bounded report, without trusting stderr or changing verdict."""
        if verdict not in {v.value for v in Verdict if v is not Verdict.PENDING}:
            return None
        try:
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
            if self.path.is_symlink():
                return None
            with open(self.path, "rb", opener=lambda path, _: os.open(path, flags)) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return None
                raw = stream.read(_MAX_LOCAL_REPORT_BYTES + 1)
            if len(raw) > _MAX_LOCAL_REPORT_BYTES:
                return None
            report = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except (OSError, ValueError, RecursionError):
            return None
        keys = {"reportVersion", "mode", "verdict", "hostAttribution"}
        if self.version == "local-summary-v1":
            keys.add("summary")
        if (
            type(report) is not dict
            or report.keys() != keys
            or report["reportVersion"] != self.version
            or report["mode"] != "local"
            or report["verdict"] != verdict
        ):
            return None
        counts = report["hostAttribution"]
        if counts is not None and (
            type(counts) is not dict
            or counts.keys() != _LOCAL_COUNTS
            or any(type(value) is not int or value < 0 for value in counts.values())
            or counts["version"] != 1
        ):
            return None
        if self.version == "local-summary-v1" and not _valid_summary(report["summary"], verdict):
            return None
        return report
