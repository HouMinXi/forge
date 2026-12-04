# SPDX-License-Identifier: Apache-2.0
"""Publish optional JSON reports and read the detached LOCAL MCP report."""

import json
import os
import stat
import tempfile
from contextlib import suppress
from pathlib import Path

from .state import Mode, Verdict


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
                **({"summary": summary} if summary is not None else {}),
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


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate LOCAL report key")
    return result


class LocalReportCapture:
    """One parent-owned scratch directory; the child filename starts absent."""

    def __init__(self) -> None:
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
        if (
            type(report) is not dict
            or report.keys() != {"reportVersion", "mode", "verdict", "hostAttribution"}
            or report["reportVersion"] != "local-v1"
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
        return report
