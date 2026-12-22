# SPDX-License-Identifier: Apache-2.0
"""Regression tests for bounded 4-way read-only concurrent sem impact queries."""

from __future__ import annotations

import threading
import time
from collections import Counter
from concurrent.futures import wait as wait_for_futures
from pathlib import Path
from unittest.mock import patch

import pytest

from code_forge.graph_triage import (
    GraphTriageRunner,
    SemAcquisition,
    SemCapability,
    _SEM_IMPACT_WORKERS,
)


def _ok_cap() -> SemCapability:
    return SemCapability(True, True, "modern", version="0.30.1")


_WAIT_TIMEOUT_S = 30.0


@pytest.mark.parametrize(
    "flag",
    [None, "1", "yes", "true", "on", " 1 ", "TRUE", " Yes "],
    ids=["default", "explicit", "yes", "true", "on", "padded-one", "upper-true", "mixed-yes"],
)
def test_concurrent_impact_preserves_deterministic_order_and_bounds_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str | None
) -> None:
    """Out-of-order completions still yield deterministic input order for ties."""
    if flag is None:
        monkeypatch.delenv("FORGE_SEM_PARALLEL_IMPACT", raising=False)
    else:
        monkeypatch.setenv("FORGE_SEM_PARALLEL_IMPACT", flag)
    monkeypatch.delenv("FORGE_SEM_SERIAL_FIRST", raising=False)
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
    expected_workers = 4
    first_batch = threading.Barrier(expected_workers, timeout=_WAIT_TIMEOUT_S)
    first_batch_names = {f"fn{i}" for i in range(expected_workers)}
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
            if name in first_batch_names:
                first_batch.wait()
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

    assert max_active == expected_workers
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
    # The report coordinates of each entity travel with its result.
    assert {f.description.split(" ", 1)[0]: f.line_range for f in findings} == {
        "fn4": (5, 9),
        "fn0": (1, 5),
        "fn1": (2, 6),
        "fn2": (3, 7),
        "fn3": (4, 8),
        "fn5": (6, 10),
    }


def test_concurrent_impact_any_failure_reports_impact_incomplete_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any non-deleted entity failure reports impact_incomplete for first failing entity."""
    monkeypatch.setenv("FORGE_SEM_PARALLEL_IMPACT", "1")
    monkeypatch.delenv("FORGE_SEM_SERIAL_FIRST", raising=False)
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


@pytest.mark.parametrize("seed", ["0", "1"], ids=["fanout", "serial-first"])
def test_later_failure_stops_refill_while_first_query_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: str
) -> None:
    monkeypatch.setenv("FORGE_SEM_PARALLEL_IMPACT", "1")
    monkeypatch.setenv("FORGE_SEM_SERIAL_FIRST", seed)
    offset = int(seed)
    fanout = {f"fn{i}" for i in range(offset, offset + _SEM_IMPACT_WORKERS)}
    coordinator = threading.current_thread()
    entities = [
        {
            "entityName": f"fn{i}",
            "entityId": f"src/a.ts::function::fn{i}",
            "filePath": "src/a.ts",
            "changeType": "modified",
        }
        for i in range(8)
    ]
    first_batch = threading.Barrier(_SEM_IMPACT_WORKERS, timeout=_WAIT_TIMEOUT_S)
    allow_peers_to_finish = threading.Event()
    lock = threading.Lock()
    started = []
    wait_calls = 0

    def fake_impact(name, *_args, **_kwargs):
        with lock:
            started.append(name)
        if seed == "1" and name == "fn0":
            assert threading.current_thread() is coordinator
            return {"impact": {"total": 7}, "dependents": [{"entityName": "seed_caller"}]}
        assert threading.current_thread() is not coordinator
        if name in fanout:
            first_batch.wait()
        if name == "fn1":
            return {"_status": "execution_error", "_error": "probe failure"}
        assert allow_peers_to_finish.wait(timeout=_WAIT_TIMEOUT_S)
        return {"impact": {"total": 3}, "dependents": []}

    def observed_wait(futures, *, return_when):
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 2:
            # The coordinator observed fn1 fail. No new work may have been
            # submitted, even though other first-window workers are blocked.
            assert len(futures) == _SEM_IMPACT_WORKERS - 1
            allow_peers_to_finish.set()
        return wait_for_futures(futures, return_when=return_when)

    runner = GraphTriageRunner()
    outcome = SemAcquisition("completed", entities, capability=_ok_cap())
    with (
        patch("code_forge.graph_triage._run_sem", return_value=outcome),
        patch("code_forge.graph_triage._get_sem_impact", side_effect=fake_impact),
        patch("code_forge.graph_triage.wait", side_effect=observed_wait),
    ):
        assert runner._run_with_sem("diff", tmp_path) == []

    expected = fanout | {"fn0"} if seed == "1" else fanout
    assert Counter(started) == Counter(expected)
    assert wait_calls >= 2
    assert runner._cached_findings is None
    assert runner.acquisition_outcome is not None
    assert runner.acquisition_outcome.status == "impact_incomplete"
    assert runner.acquisition_outcome.impact_complete is False
    assert "fn1" in runner.acquisition_outcome.diagnostic


@pytest.mark.parametrize(
    "flag",
    ["0", "", "no", "off", "false", "maybe"],
    ids=["zero", "blank", "no", "off", "false", "invalid"],
)
def test_serial_override_stops_at_first_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setenv("FORGE_SEM_PARALLEL_IMPACT", flag)
    monkeypatch.delenv("FORGE_SEM_SERIAL_FIRST", raising=False)
    threads: list[threading.Thread] = []

    def fake_impact(name, *_args, **_kwargs):
        threads.append(threading.current_thread())
        if name == "fn1":
            return {"_status": "timeout"}
        return {"impact": {"total": 3}}

    entities = [
        {"filePath": "src/a.ts", "entityName": f"fn{i}", "changeType": "modified"} for i in range(6)
    ]
    runner = GraphTriageRunner()
    outcome = SemAcquisition("completed", entities, capability=_ok_cap())
    with (
        patch("code_forge.graph_triage._run_sem", return_value=outcome),
        patch("code_forge.graph_triage._get_sem_impact", side_effect=fake_impact) as impact,
        patch(
            "code_forge.graph_triage.ThreadPoolExecutor",
            side_effect=AssertionError("serial mode must not build a pool"),
        ) as executor,
    ):
        assert runner._run_with_sem("diff", tmp_path) == []

    # Serial mode runs on the calling thread and stops at the first failure.
    coordinator = threading.current_thread()
    assert executor.call_count == 0
    assert threads == [coordinator, coordinator]
    assert [call.args[0] for call in impact.call_args_list] == ["fn0", "fn1"]
    assert runner.acquisition_outcome is not None
    assert runner.acquisition_outcome.status == "impact_incomplete"
    assert runner.acquisition_outcome.impact_complete is False


@pytest.mark.parametrize(
    ("parallel", "first_fails"),
    [("1", False), ("1", True), ("0", True), ("0", False)],
    ids=["seed-then-fanout", "seed-fails", "serial-override", "serial-first-success"],
)
def test_serial_first_impact_scheduling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parallel: str, first_fails: bool
) -> None:
    monkeypatch.setenv("FORGE_SEM_PARALLEL_IMPACT", parallel)
    monkeypatch.setenv("FORGE_SEM_SERIAL_FIRST", "1")
    entities = [
        {
            "entityId": f"src/m.ts::function::fn{i}",
            "entityName": f"fn{i}",
            "changeType": "modified",
            "filePath": "src/m.ts",
        }
        for i in range(5)
    ]
    seeded = threading.Event()
    fanout = threading.Barrier(4, timeout=_WAIT_TIMEOUT_S) if parallel == "1" else None
    coordinator = threading.current_thread()
    calls = []
    call_threads = {}

    def fake_impact(name, file_path, repo_root, *, entity_id=None):
        assert file_path == "src/m.ts" and repo_root == tmp_path
        assert entity_id == f"src/m.ts::function::{name}"
        calls.append(name)
        call_threads[name] = threading.current_thread()
        if name == "fn0":
            if first_fails:
                return {"_status": "timeout", "_error": "forced first-query timeout"}
            seeded.set()
        else:
            assert seeded.is_set()
            if parallel == "1":
                assert fanout is not None
                fanout.wait()
        return {"impact": {"total": 1}, "dependents": []}

    runner = GraphTriageRunner()
    with (
        patch(
            "code_forge.graph_triage._run_sem",
            return_value=SemAcquisition("completed", entities, capability=_ok_cap()),
        ),
        patch("code_forge.graph_triage._get_sem_impact", side_effect=fake_impact),
    ):
        findings = runner._run_with_sem("diff", tmp_path)
    assert call_threads["fn0"] is coordinator
    assert runner.acquisition_outcome is not None
    assert calls[0] == "fn0"
    if first_fails:
        assert calls == ["fn0"]
        assert not findings
        assert runner.acquisition_outcome.status == "impact_incomplete"
    else:
        assert Counter(calls) == Counter(f"fn{i}" for i in range(5))
        if parallel == "1":
            assert all(call_threads[f"fn{i}"] is not coordinator for i in range(1, 5))
        else:
            assert all(call_threads[f"fn{i}"] is coordinator for i in range(5))
        assert [f.description.split(" ", 1)[0] for f in findings] == list(calls[:1]) + [
            "fn1",
            "fn2",
            "fn3",
            "fn4",
        ]
        assert runner.acquisition_outcome.impact_complete
