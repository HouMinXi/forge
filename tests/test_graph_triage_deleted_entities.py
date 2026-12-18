# SPDX-License-Identifier: Apache-2.0
"""Targeted regressions for skipping changeType=='deleted' entities in graph_triage."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest

from code_forge.graph_triage import (
    GraphTriageRunner,
    SemAcquisition,
    SemCapability,
)


def _ok_cap() -> SemCapability:
    return SemCapability(True, True, "available", version="0.30.1")


def _completed_proc(payload: dict) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[],
        returncode=0,
        stdout=json.dumps(payload),
        stderr="",
    )


def test_mixed_deleted_added_modified_skips_only_deleted(tmp_path: Path, capsys) -> None:
    """Mixed diff skips changeType=='deleted' and queries added/modified normally."""
    del_id = "scripts/dev/responses-ws-proxy.mjs::variable::SESSION_TERMINAL_TURN_KEY"
    add_id = "scripts/dev/responses-ws-proxy.mjs::class::PrepareFailure"
    mod_id = "scripts/dev/responses-ws-proxy.mjs::class::ResponsesWsSession"
    entities = [
        {
            "entityId": del_id,
            "entityName": "SESSION_TERMINAL_TURN_KEY",
            "changeType": "deleted",
            "filePath": "scripts/dev/responses-ws-proxy.mjs",
            "startLine": 67,
            "endLine": 67,
        },
        {
            "entityId": add_id,
            "entityName": "PrepareFailure",
            "changeType": "added",
            "filePath": "scripts/dev/responses-ws-proxy.mjs",
            "startLine": 69,
            "endLine": 76,
        },
        {
            "entityId": mod_id,
            "entityName": "ResponsesWsSession",
            "changeType": "modified",
            "filePath": "scripts/dev/responses-ws-proxy.mjs",
            "startLine": 552,
            "endLine": 1102,
        },
    ]
    responses = {
        add_id: {"impact": {"total": 2}, "dependents": [{"entityId": "dep::a"}, {"entityId": "dep::b"}]},
        mod_id: {"impact": {"total": 5}, "dependents": [{"entityId": f"dep::{i}"} for i in range(5)]},
    }
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return _completed_proc(responses[cmd[3]])

    runner = GraphTriageRunner()
    acq = SemAcquisition("completed", entities, capability=_ok_cap())
    with (
        patch("code_forge.graph_triage._run_sem", return_value=acq),
        patch("code_forge.graph_triage.subprocess.run", side_effect=fake_run),
    ):
        findings = runner._run_with_sem("diff", tmp_path)

    captured = capsys.readouterr()
    assert Counter(c[3] for c in calls) == Counter([add_id, mod_id])
    assert len(findings) == 2
    assert "5 downstream" in findings[0].description
    assert "2 downstream" in findings[1].description
    assert runner.acquisition_outcome is not None
    assert runner.acquisition_outcome.impact_complete is True
    assert runner.acquisition_outcome.skipped_deleted_count == 1
    assert "HEAD" in runner.acquisition_outcome.scope_note
    assert "1" in runner.acquisition_outcome.scope_note
    assert "HEAD" in captured.err
    assert "1" in captured.err


def test_all_deleted_does_not_query_head_or_claim_complete(tmp_path: Path, capsys) -> None:
    """When every named entity is deleted, skip all HEAD queries and mark incomplete."""
    entities = [
        {
            "entityId": "src/a.ts::function::removedA",
            "entityName": "removedA",
            "changeType": "deleted",
            "filePath": "src/a.ts",
            "startLine": 1,
            "endLine": 5,
        },
        {
            "entityId": "src/b.ts::function::removedB",
            "entityName": "removedB",
            "changeType": "deleted",
            "filePath": "src/b.ts",
            "startLine": 10,
            "endLine": 15,
        },
    ]
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        raise AssertionError("should not invoke sem impact on deleted-only diff")

    runner = GraphTriageRunner()
    acq = SemAcquisition("completed", entities, capability=_ok_cap())
    with (
        patch("code_forge.graph_triage._run_sem", return_value=acq),
        patch("code_forge.graph_triage.subprocess.run", side_effect=fake_run),
    ):
        findings = runner._run_with_sem("diff", tmp_path)

    captured = capsys.readouterr()
    assert calls == []
    assert findings == []
    assert runner.acquisition_outcome is not None
    assert runner.acquisition_outcome.status == "completed_empty"
    assert runner.acquisition_outcome.impact_complete is False
    assert runner.acquisition_outcome.skipped_deleted_count == 2
    assert "HEAD" in runner.acquisition_outcome.scope_note
    assert "2" in runner.acquisition_outcome.scope_note
    assert "HEAD" in captured.err


@pytest.mark.parametrize("deleted_first", [True, False], ids=["deleted-first", "failure-first"])
def test_non_deleted_failure_still_marks_impact_incomplete(tmp_path: Path, deleted_first: bool) -> None:
    """Query failure on a non-deleted entity must still fail closed as impact_incomplete."""
    del_id = "scripts/dev/responses-ws-proxy.mjs::variable::SESSION_TERMINAL_TURN_KEY"
    mod_id = "scripts/dev/responses-ws-proxy.mjs::class::ResponsesWsSession"
    entities = [
        {
            "entityId": del_id,
            "entityName": "SESSION_TERMINAL_TURN_KEY",
            "changeType": "deleted",
            "filePath": "scripts/dev/responses-ws-proxy.mjs",
            "startLine": 67,
            "endLine": 67,
        },
        {
            "entityId": mod_id,
            "entityName": "ResponsesWsSession",
            "changeType": "modified",
            "filePath": "scripts/dev/responses-ws-proxy.mjs",
            "startLine": 552,
            "endLine": 1102,
        },
    ]
    if not deleted_first:
        entities.reverse()
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="not found")

    runner = GraphTriageRunner()
    acq = SemAcquisition("completed", entities, capability=_ok_cap())
    with (
        patch("code_forge.graph_triage._run_sem", return_value=acq),
        patch("code_forge.graph_triage.subprocess.run", side_effect=fake_run),
    ):
        findings = runner._run_with_sem("diff", tmp_path)

    assert calls == [["sem", "impact", "--entity-id", mod_id, "--json"]]
    assert findings == []
    assert runner.acquisition_outcome is not None
    assert runner.acquisition_outcome.status == "impact_incomplete"
    assert runner.acquisition_outcome.impact_complete is False
    assert runner.acquisition_outcome.skipped_deleted_count == 1
    assert runner.infra_errors
