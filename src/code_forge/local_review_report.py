# SPDX-License-Identifier: Apache-2.0
"""Publish the optional LOCAL report without touching review artifacts."""

import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path

from .state import Verdict


def publish_local_review_report(
    path: Path, verdict: Verdict, host_attribution: dict[str, int] | None
) -> None:
    raw = (
        json.dumps(
            {
                "reportVersion": "local-v1",
                "mode": "local",
                "verdict": verdict.value,
                "hostAttribution": host_attribution,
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
