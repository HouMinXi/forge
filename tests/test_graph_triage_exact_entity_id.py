# SPDX-License-Identifier: Apache-2.0
"""Targeted regressions for exact sem entityId resolution in graph_triage."""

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
    _get_sem_impact,
    _run_sem,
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


def test_same_file_same_name_entities_resolve_via_entity_id(tmp_path: Path) -> None:
    """TS property/getter and duplicate Markdown headings query by exact entityId."""
    prop_id = "src/lib/db/adapters/bunSqliteAdapter.ts::interface::BunSqliteDatabaseLike::inTransaction"
    getter_id = (
        "src/lib/db/adapters/bunSqliteAdapter.ts::function::createBunSqliteAdapter::inTransaction"
    )
    h1_id = "CHANGELOG.md::heading::Release by the numbers@L101"
    h2_id = "CHANGELOG.md::heading::Release by the numbers@L1441"

    entities = [
        {
            "entityId": prop_id,
            "entityName": "inTransaction",
            "filePath": "src/lib/db/adapters/bunSqliteAdapter.ts",
            "startLine": 22,
            "endLine": 22,
        },
        {
            "entityId": getter_id,
            "entityName": "inTransaction",
            "filePath": "src/lib/db/adapters/bunSqliteAdapter.ts",
            "startLine": 75,
            "endLine": 77,
        },
        {
            "entityId": h1_id,
            "entityName": "Release by the numbers",
            "filePath": "CHANGELOG.md",
            "startLine": 101,
            "endLine": 105,
        },
        {
            "entityId": h2_id,
            "entityName": "Release by the numbers",
            "filePath": "CHANGELOG.md",
            "startLine": 1441,
            "endLine": 1445,
        },
    ]
    responses = {
        prop_id: {
            "impact": {"total": 2},
            "dependents": [{"entityId": "dep::a"}, {"entityId": "dep::b"}],
        },
        getter_id: {"impact": {"total": 5}, "dependents": [{"entityId": f"dep::{i}"} for i in range(5)]},
        h1_id: {"impact": {"total": 0}, "dependents": []},
        h2_id: {"impact": {"total": 1}, "dependents": [{"entityId": "dep::doc"}]},
    }
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        assert cmd[:3] == ["sem", "impact", "--entity-id"]
        assert "--file" not in cmd
        return _completed_proc(responses[cmd[3]])

    runner = GraphTriageRunner()
    acq = SemAcquisition("completed", entities, capability=_ok_cap())
    with (
        patch("code_forge.graph_triage._run_sem", return_value=acq),
        patch("code_forge.graph_triage.subprocess.run", side_effect=fake_run),
    ):
        findings = runner._run_with_sem("diff", tmp_path)

    assert len(calls) == 4
    assert Counter(c[3] for c in calls) == Counter([prop_id, getter_id, h1_id, h2_id])
    assert runner.acquisition_outcome is not None
    assert runner.acquisition_outcome.impact_complete is True
    assert len(findings) == 3
    assert "5 downstream" in findings[0].description
    assert "2 downstream" in findings[1].description
    assert "1 downstream" in findings[2].description


def test_missing_entity_id_falls_back_to_name_and_file(tmp_path: Path) -> None:
    """Legacy sem diff output without entityId keeps the name + --file path."""
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return _completed_proc({"impact": {"total": 1}, "dependents": [{"entityId": "dep::x"}]})

    runner = GraphTriageRunner()
    acq = SemAcquisition(
        "completed",
        [{"entityName": "legacyFn", "filePath": "src/legacy.ts", "startLine": 1, "endLine": 5}],
        capability=_ok_cap(),
    )
    with (
        patch("code_forge.graph_triage._run_sem", return_value=acq),
        patch("code_forge.graph_triage.subprocess.run", side_effect=fake_run),
    ):
        findings = runner._run_with_sem("diff", tmp_path)

    assert calls == [["sem", "impact", "legacyFn", "--file", "src/legacy.ts", "--json"]]
    assert runner.acquisition_outcome is not None
    assert runner.acquisition_outcome.impact_complete is True
    assert len(findings) == 1


def test_entity_id_failure_does_not_fallback_or_report_zero(tmp_path: Path) -> None:
    """Non-zero exit on --entity-id marks impact_incomplete with no name+file retry."""
    eid = "src/lib/db/adapters/bunSqliteAdapter.ts::function::createBunSqliteAdapter::inTransaction"
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="boom")

    runner = GraphTriageRunner()
    acq = SemAcquisition(
        "completed",
        [
            {
                "entityId": eid,
                "entityName": "inTransaction",
                "filePath": "src/lib/db/adapters/bunSqliteAdapter.ts",
                "startLine": 75,
                "endLine": 77,
            }
        ],
        capability=_ok_cap(),
    )
    with (
        patch("code_forge.graph_triage._run_sem", return_value=acq),
        patch("code_forge.graph_triage.subprocess.run", side_effect=fake_run),
    ):
        findings = runner._run_with_sem("diff", tmp_path)

    assert calls == [["sem", "impact", "--entity-id", eid, "--json"]]
    assert findings == []
    assert runner.acquisition_outcome is not None
    assert runner.acquisition_outcome.status == "impact_incomplete"
    assert runner.acquisition_outcome.impact_complete is False
    assert runner.infra_errors


def test_entity_id_timeout_does_not_fallback_or_report_zero(tmp_path: Path) -> None:
    """Timeout on --entity-id trips impact_incomplete with no name+file retry."""
    eid = "src/lib/db/adapters/bunSqliteAdapter.ts::function::createBunSqliteAdapter::inTransaction"
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)

    with patch("code_forge.graph_triage.subprocess.run", side_effect=fake_run):
        res = _get_sem_impact(
            "inTransaction",
            "src/lib/db/adapters/bunSqliteAdapter.ts",
            tmp_path,
            entity_id=eid,
        )

    assert calls == [["sem", "impact", "--entity-id", eid, "--json"]]
    assert res.get("_timed_out") is True
    assert res.get("_status") == "timeout"


@pytest.mark.parametrize("value", [None, 37, "", " "])
def test_present_malformed_id_is_not_legacy_fallback(tmp_path: Path, value: object) -> None:
    payload = {"changes": [{"filePath": "src/item.py", "entityName": "item", "entityId": value}]}
    with (
        patch("code_forge.graph_triage._sem_capability", return_value=_ok_cap()),
        patch("code_forge.graph_triage.subprocess.run", return_value=_completed_proc(payload)),
    ):
        outcome = _run_sem("diff", tmp_path)
    assert outcome.status == "schema_error"
    assert "entityId" in outcome.diagnostic
