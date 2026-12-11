# SPDX-License-Identifier: Apache-2.0
"""Offline acceptance using two distinct installed Forge wheels of one version."""

import argparse
import asyncio
import json
import os
import shlex
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def run(command, workspace, env):
    return subprocess.run(
        [str(arg) for arg in command],
        cwd=workspace,
        env=env,
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout


async def review(a, child_path, workspace, env, *, requested=True, release=None):
    params = StdioServerParameters(
        command=str(a / "bin/code-forge-mcp"),
        env={**env, "PATH": f"{child_path}{os.pathsep}{env['PATH']}"},
        cwd=str(workspace),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=65)) as session:
            await session.initialize()
            response = await session.call_tool(
                "forge_review",
                {
                    "project_dir": str(workspace),
                    "allow_main": True,
                    "timeout_s": 55,
                    **({"include_runtime_identity": True} if requested else {}),
                },
            )
            assert not response.isError, response
            result = response.structuredContent
            if release is not None:
                job = result["job_id"]
                assert result["result"] is None
                release.touch()
                async with asyncio.timeout(15):
                    while True:
                        poll = await session.call_tool("forge_job_status", {"job_id": job})
                        assert not poll.isError, poll
                        if poll.structuredContent["status"] != "running":
                            break
                        await asyncio.sleep(0.1)
                assert poll.structuredContent["status"] == "completed", poll
                result = poll.structuredContent["result"]
                again = await session.call_tool("forge_job_status", {"job_id": job})
                assert again.structuredContent["result"] == result
            assert "job_id" not in result, result
            assert (result["verdict"], result["exit_code"]) == ("PASS", 0), result
            return result


async def check(a, b, root):
    project = root / "project"
    project.mkdir()
    env = {
        "HOME": str(root / "home"),
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_STATE_HOME": str(root / "state"),
        "FORGE_PROJECT_DIR": str(project),
        "FORGE_OUTLET": "subprocess",
    }
    for name in ("home", "state", "config"):
        (root / name).mkdir(mode=0o700)
    run(["git", "init", "-q", "-b", "trial"], project, env)
    # A completely clean tracked file takes the real CLI no-diff path. Configure
    # a non-routable localhost backend for MCP preflight; no provider is needed.
    config = project / ".code-forge"
    config.mkdir()
    (config / "gate.yaml").write_text(
        "backends:\n  fixture:\n    type: api\n    format: openai\n"
        "    base_url: http://127.0.0.1:1/v1\n    api_key_env: FORGE_FIXTURE_KEY\n"
        "    model: fixture\n    default: true\n",
        encoding="utf-8",
    )
    (config / "tools.yaml").write_text(
        "tools:\n  flake8:\n    command: 'true'\n    file_patterns: ['*.py']\n"
        "    output_format: flake8\n",
        encoding="utf-8",
    )
    env["FORGE_FIXTURE_KEY"] = "offline-fixture"
    (project / "control.py").write_text("value = 1\n", encoding="utf-8")
    run(["git", "add", "."], project, env)
    run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "Clean fixture",
        ],
        project,
        env,
    )
    run([a / "bin/code-forge", "trust"], project, env)
    arc = json.loads(run([a / "bin/code-forge", "--runtime-identity"], project, env))
    brc = json.loads(run([b / "bin/code-forge", "--runtime-identity"], project, env))
    for identity, installed in ((arc, a), (brc, b)):
        assert identity["layout"] == "wheel" and identity["selection"] == "installed", identity
        assert Path(identity["package_path"]).is_relative_to(installed), identity
    assert arc["version"] == brc["version"]
    legacy = f"code-forge {arc['version']}"
    assert run([a / "bin/code-forge", "--version"], project, env).strip() == legacy
    assert arc["source_binding_sha256"] != brc["source_binding_sha256"]

    release = root / "release"
    delay = root / "delayed"
    absent = root / "absent"
    for directory in (delay, absent):
        directory.mkdir()
    target = shlex.quote(str(b / "bin/code-forge"))
    # Hold the actual child until MCP returns its real job ID, then exec the
    # installed console entry in the same process. No production timer patch.
    delayed = delay / "code-forge"
    delayed.write_text(
        "#!/bin/sh\n"
        f"i=0; until test -f {shlex.quote(str(release))}; do\n"
        '  i=$((i+1)); test "$i" -lt 45 || exit 2; sleep 1\n'
        "done\n"
        f'exec {target} "$@"\n',
        encoding="utf-8",
    )
    unavailable = absent / "code-forge"
    unavailable.write_text(
        f'#!/bin/sh\nunset _FORGE_RUNTIME_IDENTITY_DIRECTORY\nexec {target} "$@"\n',
        encoding="utf-8",
    )
    for shim in (delayed, unavailable):
        shim.chmod(0o700)

    assert "runtime_identity" not in await review(a, b / "bin", project, env, requested=False)
    checks = [
        ("aligned inline", a / "bin", arc, None),
        ("split inline", b / "bin", brc, None),
        ("split polled", delay, brc, release),
        ("unavailable inline", absent, None, None),
    ]
    for label, path, expected, marker in checks:
        result = await review(a, path, project, env, release=marker)
        assert result["runtime_identity"] == {"server": arc, "review_child": expected}, result
        print(f"{label}: verified", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("server_venv", type=Path)
    parser.add_argument("other_venv", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="forge-identity-smoke-") as scratch:
        asyncio.run(
            check(
                args.server_venv.resolve(strict=True),
                args.other_venv.resolve(strict=True),
                Path(scratch),
            )
        )


if __name__ == "__main__":
    main()
