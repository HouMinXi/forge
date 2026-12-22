"""Prepare a private Git commit for tests that also run in source snapshots."""

import os
import subprocess


def git_env(**updates):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="",
    )
    env.update(updates)
    return env


def commit_snapshot(repo, *paths):
    env = git_env()

    def git(*args):
        subprocess.run(
            ["git", *args],
            cwd=repo,
            env=env,
            check=True,
            timeout=10,
        )

    git("init", "-q", "--template=", "--object-format=sha1")
    git("add", "--", *paths)
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "fixture snapshot",
    )
