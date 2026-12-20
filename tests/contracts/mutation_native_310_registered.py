# SPDX-License-Identifier: Apache-2.0
"""Explicit Linux registration acceptance; requires delegated cgroup and bwrap."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("arm", ["sibling-first", "unconsumed"])
def test_exact_310_real_registered_route(tmp_path, arm):
    cgroup = Path(os.environ["FORGE_NATIVE_TEST_CGROUP_ROOT"])
    assert cgroup.is_relative_to("/sys/fs/cgroup") and cgroup.is_dir()
    assert not Path(sys.prefix).is_relative_to("/tmp"), "the sandbox needs a private empty /tmp"
    tests = Path(__file__).resolve().parents[1]
    fixtures = tests / "integration" / "fixtures"
    source = tests.parent / "src"
    env = {
        **os.environ,
        "PYTHONPATH": str(source),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            str(fixtures / "routes" / "ra_nodes.py"),
            str(tmp_path),
            str(fixtures / "forge85_ld" / "project"),
            sys.executable,
            arm,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads((tmp_path / "result.json").read_bytes())
    assert result["tool_version"] == result["identity"]["tool_version"] == "3.10.0"
    assert result["baseline"]["state"] == "passed" and result["baseline"]["test_count"] == 2
    assert result["cleanup"]["owned_group_empty"] and result["cleanup"]["owned_mounts_removed"]
    assert not result["cleanup"]["errors"]
    evidence = tmp_path / "state" / "runs" / "ra-arithmetic" / "native-evidence"
    event = json.loads((evidence / "event-outer-000000.json").read_bytes())["payload"]
    snapshot = json.loads((evidence / "config-effective-child-000000.json").read_bytes())
    assert snapshot["native_pin"] == "b533ee208f1c6e84e39f240e41c4d0d6b02ba002"
    assert len(snapshot["fields"]) == 32 and snapshot["fields"]["process_isolation"] == "fork"
    assert event["accepted"] is (arm == "sibling-first")
    assert event["owner_cleanup_ref"] is not None
    if arm == "sibling-first":
        assert result["run_state"] == "complete" and not result["infrastructure_errors"]
        assert result["inventory"]["completed"] == 1
        assert [row["normalized_status"] for row in result["outcomes"]] == ["killed"]
        stats = json.loads((evidence / "native-invocation-child-000001.json").read_bytes())
        assert stats["phase"] == "stats"
        assert stats["collected"] == [
            "tests/test_exec_child.py::test_no_target",
            "tests/test_exec_child.py::test_exec_child",
        ]
        assert event["stats_ref"] and event["terminal_meta_ref"]
    else:
        assert result["run_state"] == "incomplete"
        assert event["stats_ref"] is None and event["terminal_meta_ref"] is None
        assert not result["outcomes"]
