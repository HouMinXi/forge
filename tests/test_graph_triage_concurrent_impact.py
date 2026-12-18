# SPDX-License-Identifier: Apache-2.0
"""Regression tests for bounded 4-way read-only concurrent sem impact queries."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import patch

from code_forge.graph_triage import (
    GraphTriageRunner,
    SemAcquisition,
    SemCapability,
    _SEM_IMPACT_WORKERS,
)


def _ok_cap() -> SemCapability:
    return SemCapability(True, True, "modern", version="0.30.1")


def test_concurrent_impact_preserves_deterministic_order_and_bounds_workers(
    tmp_path: Path,
) -> None:
    """Out-of-order completions still yield deterministic input order for ties."""
    assert _SEM_IMPACT_WORKERS == 4

    entities = [
        {
            "entityId": f"src/m{i}.ts::function::fn{i}",
            "entityName": f"fn{i}",
            "changeType": "modified",
            "filePath": f"src/m{i}.ts",
            "startLine": i + 1,
            "endLine": i + 5,
        }
        for i in range(6)
    ]
    # Later entities finish faster; all have equal total=10 except fn4 (total=20).
    delays = {f"fn{i}": (0.06 if i < 2 else 0.0) for i in range(6)}
    lock = threading.Lock()
    active = 0
    max_active = 0

    def fake_impact(name, file_path, repo_root, *, entity_id=None):
        nonlocal active, max_active
        with lock:
            active += 1
            if active > max_active:
                max_active = active
        try:
            time.sleep(delays[name])
            total = 20 if name == "fn4" else 10
            return {
                "impact": {"total": total},
                "dependents": [{"entityName": f"dep_{name}"}],
            }
        finally:
            with lock:
                active -= 1

    runner = GraphTriageRunner()
    acq = SemAcquisition("completed", entities, capability=_ok_cap())
    with (
        patch("code_forge.graph_triage._run_sem", return_value=acq),
        patch("code_forge.graph_triage._get_sem_impact", side_effect=fake_impact),
    ):
        findings = runner._run_with_sem("diff", tmp_path)

    assert 2 <= max_active <= 4
    assert runner.acquisition_outcome is not None
    assert runner.acquisition_outcome.status == "completed"
    assert runner.acquisition_outcome.impact_complete is True
    assert [f.description.split(" ", 1)[0] for f in findings] == [
        "fn4",
        "fn0",
        "fn1",
        "fn2",
        "fn3",
        "fn5",
    ]


def test_concurrent_impact_any_failure_reports_impact_incomplete_deterministically(
    tmp_path: Path,
) -> None:
    """Any non-deleted entity failure reports impact_incomplete for first failing entity."""
    entities = [
        {
            "entityId": "src/del.ts::function::gone",
            "entityName": "gone",
            "changeType": "deleted",
            "filePath": "src/del.ts",
            "startLine": 1,
            "endLine": 1,
        },
        {
            "entityId": "src/a.ts::function::okA",
            "entityName": "okA",
            "changeType": "modified",
            "filePath": "src/a.ts",
            "startLine": 1,
            "endLine": 2,
        },
        {
            "entityId": "src/b.ts::function::failFirst",
            "entityName": "failFirst",
            "changeType": "modified",
            "filePath": "src/b.ts",
            "startLine": 1,
            "endLine": 2,
        },
        {
            "entityId": "src/c.ts::function::failSecond",
            "entityName": "failSecond",
            "changeType": "modified",
            "filePath": "src/c.ts",
            "startLine": 1,
            "endLine": 2,
        },
    ]

    def fake_impact(name, file_path, repo_root, *, entity_id=None):
        if name == "failFirst":
            time.sleep(0.05)
            return {
                "impact": {"total": 0},
                "dependents": [],
                "_status": "execution_error",
                "_error": "sem impact exited with code 1",
            }
        if name == "failSecond":
            return {
                "impact": {"total": 0},
                "dependents": [],
                "_timed_out": True,
                "_status": "timeout",
                "_error": "sem impact timed out",
            }
        return {"impact": {"total": 3}, "dependents": [{"entityName": "caller"}]}

    runner = GraphTriageRunner()
    acq = SemAcquisition("completed", entities, capability=_ok_cap())
    with (
        patch("code_forge.graph_triage._run_sem", return_value=acq),
        patch("code_forge.graph_triage._get_sem_impact", side_effect=fake_impact),
    ):
        findings = runner._run_with_sem("diff", tmp_path)

    assert findings == []
    assert runner.acquisition_outcome is not None
    assert runner.acquisition_outcome.status == "impact_incomplete"
    assert runner.acquisition_outcome.impact_complete is False
    assert runner.acquisition_outcome.skipped_deleted_count == 1
    assert "failFirst" in runner.acquisition_outcome.diagnostic
    assert len(runner.infra_errors) == 1
