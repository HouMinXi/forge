# SPDX-License-Identifier: Apache-2.0
"""Installed Forge smoke against a disposable local recorder, with no paid calls."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ORIGIN = re.compile(r"^code-forge: L1 supplement origin: ([0-9a-f]{32})$", re.M)
SOURCE = '"""Synthetic example."""\n\ndef cost(n: int) -> int:\n    return n + 2\n'
EXCERPT = {"file": "billing.py", "start_line": 4, "end_line": 4, "content": "    return n + 2"}
FINDING = {
    "file": "billing.py",
    "line": 4,
    "severity": "P2",
    "description": "Returns a sum instead of echoing n.",
    "code_excerpt": EXCERPT,
}


class Recorder:
    def __init__(self):
        self.calls = {}
        self.redirect_targets = []
        self.ready = threading.Event()
        self.release = threading.Event()
        self.mutex = threading.Lock()

    def handler(self):
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):  # noqa: N802 - HTTP handler
                _, name, *_ = self.path.split("/")
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                body = json.loads(raw)
                content = body["messages"][0]["content"]
                role = content.rsplit("\nYou are a ", 1)[-1]
                lane = (
                    "qodo"
                    if role.startswith("structural code reviewer:")
                    else "expert"
                    if role.startswith("senior engineer:")
                    else "adversarial"
                    if role.startswith("adversarial QE:")
                    else "unexpected"
                )
                with recorder.mutex:
                    requests = recorder.calls.setdefault(name, [])
                    attempt = 1 + sum(previous == lane for previous, _ in requests)
                    first = attempt == 1
                    requests.append((lane, raw))
                if "/redirect-target/" in self.path:
                    recorder.redirect_targets.append((name, lane))
                if name in ("retry-cut", "retry-redirect") and lane == "adversarial" and first:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if lane == "adversarial" and (
                    (name == "redirect" and first) or (name == "retry-redirect" and attempt == 2)
                ):
                    self.send_response(307)
                    self.send_header("Location", f"/{name}/redirect-target/chat/completions")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                truncated = lane == "adversarial" and (first or (name == "retry-cut" and attempt == 2))
                if name == "lost" and lane == "adversarial" and not first:
                    recorder.ready.set()
                    recorder.release.wait(timeout=25)
                    return
                answer = (
                    '{"findings": ['
                    if truncated
                    else json.dumps({"findings": [] if first else [FINDING], "code_excerpts": [EXCERPT]})
                )
                payload = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {"content": answer},
                                "finish_reason": "length" if truncated else "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 42, "completion_tokens": 128 if truncated else 25},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        return Handler


def call(cmd, cwd, env):
    return subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True, timeout=40)


def setup(root, name, bindir, port, *, limit=1):
    cwd = root / name
    cwd.mkdir()
    env = {
        "HOME": str(root / "home"),
        "PATH": f"{bindir}{os.pathsep}{os.defpath}",
        "XDG_CONFIG_HOME": str(root / ("config-" + name)),
        "XDG_STATE_HOME": str(root / ("state-" + name)),
        "FORGE_OUTLET": "subprocess",
        "FORGE_ALLOW_MAIN": "1",
        "FORGE_PROJECT_DIR": str(cwd),
        "FORGE_FALSIFICATION_ENGINE": "real",
        "FORGE_MAX_TOTAL_ROUNDS": "1",
        "FORGE_MAX_FIX_ATTEMPTS_PER_FINGERPRINT": "1",
        "TEST_PROVIDER_TOKEN": "local-fixture-only",
        "LANG": "C.UTF-8",
    }
    (root / "home").mkdir(exist_ok=True)
    (root / ("state-" + name)).mkdir(mode=0o700)
    config = cwd / ".code-forge"
    config.mkdir(mode=0o700)
    (config / "gate.yaml").write_text(f"""
backends:
  fixture:
    type: api
    format: openai
    base_url: http://127.0.0.1:{port}/{name}/v1
    api_key_env: TEST_PROVIDER_TOKEN
    model: fixture
    max_tokens: 128
    timeout_s: 12
    openai_post_attempt_limit: {limit}
    default: true
""")
    (config / "tools.yaml").write_text(
        "tools:\n  ruff:\n    command: 'true'\n    file_patterns: ['*.py']\n    output_format: sarif\n"
    )
    (cwd / ".gitignore").write_text(".code-forge/*\n!.code-forge/gate.yaml\n!.code-forge/tools.yaml\n")
    source = cwd / "billing.py"
    source.write_text(SOURCE.replace("n + 2", "n + 1"))
    for args in (
        ["init", "-q", "-b", "trial"],
        ["add", "."],
        [
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "Baseline",
        ],
    ):
        result = call(["git", *args], cwd, env)
        assert result.returncode == 0, result.stderr
    source.write_text(SOURCE)
    result = call([str(bindir / "code-forge"), "trust"], cwd, env)
    assert result.returncode == 0, result.stderr
    return cwd, env


def digests(cwd, *, expected=4):
    files = [
        cwd / ".code-forge" / "state.json",
        *(cwd / ".code-forge" / "receipts").glob("receipt-*.json"),
    ]
    assert len(files) == expected, files
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def verify_first(result, recorder, name):
    assert result.returncode == 1 and "FAIL" in result.stderr, (result.returncode, result.stderr)
    found = ORIGIN.findall(result.stderr)
    assert len(found) == 1, result.stderr
    assert sorted(role for role, _ in recorder.calls[name] if role != "unexpected") == [
        "adversarial",
        "expert",
        "qodo",
    ], result.stderr
    return found[0]


def parsed(result):
    return json.loads(result.stdout)


async def mcp_supplement(bindir, cwd, env, origin, *, expected):
    params = StdioServerParameters(command=str(bindir / "code-forge-mcp"), env=env, cwd=str(cwd))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=30)) as session:
            await session.initialize()
            result = await session.call_tool(
                "forge_supplement_l1",
                {"project_dir": str(cwd), "origin": origin, "backend": "fixture", "allow_main": True},
            )
            assert not result.isError, result
            data = result.structuredContent
            assert data["exit_code"] == expected and "verdict" not in data, data
            return data


async def mcp_origin(bindir, cwd, env, recorder):
    params = StdioServerParameters(command=str(bindir / "code-forge-mcp"), env=env, cwd=str(cwd))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=30)) as session:
            await session.initialize()
            result = await session.call_tool(
                "forge_review",
                {
                    "project_dir": str(cwd),
                    "backend": "fixture",
                    "allow_main": True,
                    "prepare_l1_supplement": True,
                    "timeout_s": 24,
                },
            )
            assert not result.isError, result
            data = result.structuredContent
            assert data["exit_code"] == 1 and data["verdict"] == "FAIL", data
            ids = ORIGIN.findall(data["output"])
            assert len(ids) == 1, data
            assert sorted(role for role, _ in recorder.calls["mcp"] if role != "unexpected") == [
                "adversarial",
                "expert",
                "qodo",
            ]
            return ids[0]


def main(bindir, root):
    recorder = Recorder()
    with ThreadingHTTPServer(("127.0.0.1", 0), recorder.handler()) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cli = [
            str(bindir / "code-forge"),
            "review",
            "--mode",
            "local",
            "--outlet",
            "subprocess",
            "--backend",
            "fixture",
        ]
        checks = {}
        try:
            # Positive CLI and MCP, each starting from a real separate review.
            for name in ("normal", "mcp", "lost", "stale"):
                cwd, env = setup(root, name, bindir, server.server_port)
                origin = (
                    asyncio.run(mcp_origin(bindir, cwd, env, recorder))
                    if name == "mcp"
                    else verify_first(call([*cli, "--prepare-l1-supplement"], cwd, env), recorder, name)
                )
                spec = [*cli, "--supplement-l1", origin]
                initial = digests(cwd)
                original_count = len(recorder.calls[name])
                if name == "normal":
                    source = cwd / "billing.py"
                    source.write_text(SOURCE.replace("n + 2", "n + 1"))
                    reverted = call(spec, cwd, env)
                    assert reverted.returncode == 2 and parsed(reverted)["l1Supplement"] == "refused"
                    reverted_mcp = asyncio.run(mcp_supplement(bindir, cwd, env, origin, expected=2))
                    assert reverted_mcp["supplement"]["l1Supplement"] == "refused"
                    assert len(recorder.calls[name]) == original_count and digests(cwd) == initial
                    source.write_text(SOURCE)
                    registry = cwd / ".code-forge" / "tools.yaml"
                    saved_registry = registry.read_bytes()
                    registry.unlink()
                    try:
                        no_registry = call(spec, cwd, env)
                        assert no_registry.returncode == 2 and not no_registry.stdout
                        mcp_error = asyncio.run(mcp_supplement(bindir, cwd, env, origin, expected=2))
                        assert (
                            "supplement" not in mcp_error
                            and "existing tools registry" in mcp_error["output"]
                        )
                        assert len(recorder.calls[name]) == original_count and digests(cwd) == initial
                    finally:
                        registry.write_bytes(saved_registry)
                    source.write_text(SOURCE.replace("n + 2\n", "n + 2 \n"))
                    changed = call(spec, cwd, env)
                    assert changed.returncode == 2 and len(recorder.calls[name]) == original_count, (
                        changed
                    )
                    (cwd / "billing.py").write_text(SOURCE)
                    changed_key = call(
                        spec, cwd, {**env, "TEST_PROVIDER_TOKEN": "different-fixture-key"}
                    )
                    assert changed_key.returncode == 2 and len(recorder.calls[name]) == original_count, (
                        changed_key
                    )
                    result = call(spec, cwd, env)
                    assert result.returncode == 0, result
                    data = parsed(result)
                    assert data["l1Supplement"] == "received" and not data["reviewCredit"], data
                    assert len(data["unadjudicatedFindings"]) == 1, data
                    duplicate = call(spec, cwd, env)
                    assert (
                        duplicate.returncode == 1
                        and parsed(duplicate)["l1Supplement"] == "outcome-unknown"
                    )
                elif name == "mcp":
                    data = asyncio.run(mcp_supplement(bindir, cwd, env, origin, expected=0))
                    assert data["supplement"]["l1Supplement"] == "received"
                    assert "Returns a sum" in data["output"]
                elif name == "lost":
                    client = subprocess.Popen(
                        spec, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
                    )
                    try:
                        assert recorder.ready.wait(timeout=12), (
                            "first supplemental POST did not reach recorder"
                        )
                        contender = asyncio.run(mcp_supplement(bindir, cwd, env, origin, expected=2))
                        assert len(recorder.calls[name]) == original_count + 1, contender
                    finally:
                        if client.poll() is None:
                            client.kill()
                        client.communicate(timeout=5)
                        recorder.release.set()
                    data = asyncio.run(mcp_supplement(bindir, cwd, env, origin, expected=1))
                    assert data["supplement"]["l1Supplement"] == "outcome-unknown", data
                else:
                    later = call(cli, cwd, env)
                    assert (
                        later.returncode != 0
                        and digests(cwd, expected=7)["state.json"] != initial["state.json"]
                    ), later
                    latest = digests(cwd, expected=7)
                    count = len(recorder.calls[name])
                    stale = call(spec, cwd, env)
                    assert stale.returncode == 2 and len(recorder.calls[name]) == count, stale
                    assert digests(cwd, expected=7) == latest
                    checks[name] = {"stale_origin_posts": 0, "latest_bytes_unchanged": True}
                    continue
                rows = recorder.calls[name]
                assert len(rows) == original_count + 1 and rows[-1][0] == "adversarial", rows
                assert rows[-1] == next(row for row in rows[:original_count] if row[0] == "adversarial")
                assert digests(cwd) == initial
                checks[name] = {
                    "original_posts": original_count,
                    "supplemental_posts": 1,
                    "origin_bytes_unchanged": True,
                }
            cwd, env = setup(root, "unbounded", bindir, server.server_port, limit=0)
            rejected = call([*cli, "--prepare-l1-supplement"], cwd, env)
            assert rejected.returncode == 2 and "to disable redirects" in rejected.stderr
            assert not ORIGIN.search(rejected.stderr) and not recorder.calls.get("unbounded")
            cwd, env = setup(root, "redirect", bindir, server.server_port)
            rejected = call([*cli, "--prepare-l1-supplement"], cwd, env)
            assert rejected.returncode == 1 and not ORIGIN.search(rejected.stderr), rejected
            assert sum(role == "adversarial" for role, _ in recorder.calls["redirect"]) == 1
            assert not recorder.redirect_targets
            checks["redirect"] = {"origin_issued": False, "redirect_target_posts": 0}
            for name in ("retry-cut", "retry-redirect"):
                cwd, env = setup(root, name, bindir, server.server_port, limit=2)
                reply = call([*cli, "--prepare-l1-supplement"], cwd, env)
                requests = recorder.calls[name]
                lane_posts = [raw for role, raw in requests if role == "adversarial"]
                assert sum(role == "qodo" for role, _ in requests) == 1
                assert sum(role == "expert" for role, _ in requests) == 1
                assert len(lane_posts) == 2, [role for role, _ in requests]
                assert lane_posts[0] == lane_posts[1]
                assert not recorder.redirect_targets
                origin_issued = ORIGIN.search(reply.stderr) is not None
                assert reply.returncode == 1 and origin_issued == (name == "retry-cut"), reply
                checks[name] = {
                    "original_lane_posts": len(lane_posts),
                    "origin_issued": origin_issued,
                    "redirect_target_posts": len(recorder.redirect_targets),
                }
            checks["unbounded"] = {"origin_issued": False, "posts": 0}
            print(json.dumps(checks, sort_keys=True))
        finally:
            recorder.release.set()
            server.shutdown()
            thread.join(timeout=5)


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("bindir", type=Path)
    cli_args = args.parse_args()
    with tempfile.TemporaryDirectory(prefix="forge-supplement-smoke-") as directory:
        main(cli_args.bindir.resolve(), Path(directory))
