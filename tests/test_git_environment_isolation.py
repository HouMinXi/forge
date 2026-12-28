# SPDX-License-Identifier: Apache-2.0
"""Exercise real inherited Git environment against an unrelated repository."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("injection", ["repository", "config"])
def test_inherited_git_environment_cannot_modify_other_repo(tmp_path, injection):
    source = Path(__file__).resolve().parent
    suite = tmp_path / "suite"
    victim = tmp_path / "unrelated"
    suite.mkdir()
    victim.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["PYTHONPATH"] = str(source.parent / "src")
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    for root in (suite, victim):
        subprocess.run(
            ["git", "init", "--quiet", str(root)], env=env, check=True, capture_output=True, timeout=10
        )
    hook = victim / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 23\n", encoding="utf-8")
    before = {
        path.relative_to(victim): path.read_bytes()
        for path in (victim / ".git").rglob("*")
        if path.is_file()
    }
    if injection == "repository":
        env.update(
            GIT_DIR=str(victim / ".git"),
            GIT_WORK_TREE=str(victim),
            GIT_COMMON_DIR=str(victim / ".git"),
            GIT_INDEX_FILE=str(victim / ".git" / "index"),
        )
    else:
        env.update(
            GIT_CONFIG_COUNT="2",
            GIT_CONFIG_KEY_0="core.filemode",
            GIT_CONFIG_VALUE_0="false",
            GIT_CONFIG_KEY_1="core.hooksPath",
            GIT_CONFIG_VALUE_1=str(victim / ".git" / "hooks"),
        )
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from code_forge.install_hooks import check_hooks_path_override, resolve_hooks_dir\n"
        "suite = Path(sys.argv[1])\n"
        "assert resolve_hooks_dir(suite) == (suite / '.git' / 'hooks').resolve()\n"
        "assert check_hooks_path_override(suite) is None\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(suite)],
        cwd=suite,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    after = {
        path.relative_to(victim): path.read_bytes()
        for path in (victim / ".git").rglob("*")
        if path.is_file()
    }
    assert after == before, result.stdout + result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
