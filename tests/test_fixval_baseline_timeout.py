# SPDX-License-Identifier: Apache-2.0
"""FIXVAL's baseline guard honours the configured test timeout.

It used to run with the guard's 120s default no matter what gate.yaml said,
so a full-suite test command timed out every time (#142 run, round 4:
"baseline tests timed out after 120s" with timeout_seconds: 2400)."""

from __future__ import annotations

import pytest

from code_forge import fixval

PATCH = (
    "diff --git a/src/pkg/mod.py b/src/pkg/mod.py\n"
    "--- a/src/pkg/mod.py\n+++ b/src/pkg/mod.py\n@@ -1 +1 @@\n-value = 0\n+value = 1\n"
)


@pytest.mark.parametrize("retry", [False, True], ids=["initial", "env-retry"])
def test_guard_gets_the_configured_timeout(tmp_path, monkeypatch, retry):
    calls = []

    def guard(
        cmd,
        env,
        root,
        *,
        allow_strip_retry,
        timeout=None,
        run_command=None,
        retry_cause=None,
        first_attempt=None,
    ):
        calls.append(timeout)
        if retry and allow_strip_retry:
            return ("needs_strip_retry", [], [])
        return ("skip", [], ["stop here"])

    monkeypatch.setattr(fixval, "_run_baseline_guard", guard)
    candidate = fixval.FixvalCandidate(["tests/test_mod.py"], ["src/pkg/mod.py"])
    result = fixval.run_fixval(
        candidate,
        ["python3", "-m", "pytest"],
        tmp_path,
        "fix",
        PATCH,
        baseline_timeout=2400,
    )
    assert result.status == fixval.FixvalStatus.SKIPPED
    assert calls == ([2400, 2400] if retry else [2400])


def test_default_passes_test_timeout_to_guard(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    script = r"""
import importlib
import sys
from pathlib import Path

from code_forge import mutation_config

mutation_config.DEFAULT_TEST_TIMEOUT = 7
import code_forge.fixval as fixval

importlib.reload(fixval)
calls = []


def guard(
    cmd,
    env,
    root,
    *,
    allow_strip_retry,
    timeout=None,
    run_command=None,
    retry_cause=None,
    first_attempt=None,
):
    calls.append(timeout)
    return ("skip", [], ["stop"])


fixval._run_baseline_guard = guard
candidate = fixval.FixvalCandidate(["tests/test_mod.py"], ["src/pkg/mod.py"])
patch = (
    "diff --git a/src/pkg/mod.py b/src/pkg/mod.py\n"
    "--- a/src/pkg/mod.py\n+++ b/src/pkg/mod.py\n@@ -1 +1 @@\n-value = 0\n+value = 1\n"
)
fixval.run_fixval(candidate, ["python3", "-m", "pytest"], Path(sys.argv[1]), "fix", patch)
assert calls == [7], calls
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    subprocess.run([sys.executable, "-c", script, str(tmp_path)], check=True, env=env, timeout=30)


def _git(root, *args):
    import subprocess

    subprocess.run(
        [
            "git",
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )


def test_reverted_run_timeout_is_inconclusive_not_pass(tmp_path, monkeypatch):
    """#187: the reverted run gets the gate timeout. A timeout there measured
    nothing, so it is a non-PASS FIXVAL_INCONCLUSIVE BLOCK naming the
    timeout (not SKIPPED, which the machine turns into PASS), and not a
    FIXVAL_TRANSACTION error; the fix is still restored."""
    import subprocess

    from code_forge.disposition import Disposition

    mod = tmp_path / "src" / "pkg" / "mod.py"
    mod.parent.mkdir(parents=True)
    mod.write_text("value = 0\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    mod.write_text("value = 1\n")
    monkeypatch.setattr(fixval, "_run_baseline_guard", lambda *a, **k: ("passed", [], []))
    real = subprocess.run
    seen = []

    def run(argv, **kw):
        if "tests/test_mod.py" in argv:
            seen.append(kw.get("timeout"))
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"), output="collected 3 items")
        return real(argv, **kw)

    monkeypatch.setattr(fixval.subprocess, "run", run)
    candidate = fixval.FixvalCandidate(["tests/test_mod.py"], ["src/pkg/mod.py"])
    result = fixval.run_fixval(
        candidate,
        ["python3", "-m", "pytest"],
        tmp_path,
        "fix",
        PATCH,
        baseline_timeout=2400,
    )
    assert seen == [2400]
    assert result.status == fixval.FixvalStatus.BLOCK, result
    assert [f.id for f in result.findings] == ["FIXVAL_INCONCLUSIVE"]
    finding = result.findings[0]
    assert finding.disposition == Disposition.UNCERTAIN
    assert finding.description == result.block_message == finding.error
    assert finding.description.startswith(
        "FIXVAL inconclusive: reverted-code test run timed out after 2400s; "
        "the test was not judged, so the fix is unverified"
    )
    assert finding.description.endswith("Output: collected 3 items")
    assert mod.read_text() == "value = 1\n"
    assert not list(tmp_path.glob(".fixval-recovery-*"))


def test_overfit_run_timeout_is_an_inconclusive_advisory(tmp_path, monkeypatch):
    """#187: the overfit run gets the gate timeout and never raises or blocks
    on it, but says the check was not measured instead of staying silent."""
    import subprocess

    src = tmp_path / "src" / "module.py"
    src.parent.mkdir()
    original = "def compute():\n    result = 42\n    return result\n"
    src.write_text(original)
    seen = []

    def run(argv, **kw):
        seen.append(kw.get("timeout"))
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))

    monkeypatch.setattr(fixval.subprocess, "run", run)
    candidate = fixval.FixvalCandidate(["tests/test_module.py"], [str(src)])
    advisories = fixval.run_overfit_guard(candidate, ["pytest"], tmp_path, timeout=2400)
    assert [a.id for a in advisories] == ["FIXVAL_OVERFIT_INCONCLUSIVE"]
    assert advisories[0].description.endswith("the test run timed out after 2400s")
    assert "'result' -> 'result_renamed'" in advisories[0].description
    assert seen == [2400]
    assert src.read_text() == original
