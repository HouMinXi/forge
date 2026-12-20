"""Freeze authentic first-observed bot-reviewed revisions, without reading labels."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

CASES = [
    (20403, "e23b43952533ed21d1bde211882ea9d2f14f18cb", "16bf4b30c6f88675782ca9490a6c6470f33bae4f"),
    (20712, "1e6e8dfc21e5e30d9566e72116f853d63b43791e", "622525add54330fcd2d95f6659f537dd6bf6f946"),
]


def main(repo: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ATTR_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )

    def git_at(directory: str, *args: str) -> bytes:
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", directory, *args], env=env, timeout=15
        )

    objects = os.fsdecode(
        git_at(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").removesuffix(b"\n")
    )
    if not Path(objects).is_absolute() or "\n" in objects or "\r" in objects:
        raise ValueError("cannot pin an unambiguous object directory")
    with tempfile.TemporaryDirectory(prefix="forge-holdout-objects-") as bare:
        git_at(bare, "init", "--bare", "--quiet", "--template=", "--object-format=sha1")
        # Only reuse objects, not the clone's config, worktree or local attributes.
        (Path(bare) / "objects" / "info" / "alternates").write_bytes(os.fsencode(objects) + b"\n")
        freeze(lambda *args: git_at(bare, *args))


def freeze(git) -> None:
    out = []
    for number, base, head in CASES:
        parents = git("show", "-s", "--format=%P", head).decode().strip().split()
        if parents != [base]:
            raise ValueError(f"#{number}: exact base is not the only parent")
        diff = git(
            "--attr-source=" + head,
            "-c",
            "core.quotePath=true",
            "-c",
            "diff.suppressBlankEmpty=false",
            "diff",
            "-O" + os.devnull,
            "--no-relative",
            "--inter-hunk-context=0",
            "--ignore-submodules=none",
            "--submodule=short",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--full-index",
            "--no-renames",
            "--binary",
            "--unified=3",
            "--diff-algorithm=myers",
            "--no-indent-heuristic",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            base,
            head,
            "--",
        )
        if not 0 < len(diff) <= 2 * 1024 * 1024:
            raise ValueError(f"#{number}: empty or oversized diff")
        out.append(
            {
                "pr": number,
                "base": base,
                "head": head,
                "diff_sha256": hashlib.sha256(diff).hexdigest(),
                "diff_bytes": len(diff),
                "url": f"https://github.com/cheaper-inference/OmniRoute/commit/{head}",
            }
        )
    print(
        json.dumps(
            {
                "state": "frozen_inputs_not_run",
                "selection": "First observed exact bot-reviewed head; reported base verified as its only parent. No review comments supplied to extractor.",
                "cases": out,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python3 freeze-holdouts.py OMNI_REPO")
    main(sys.argv[1])
