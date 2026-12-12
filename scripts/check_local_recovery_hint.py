# SPDX-License-Identifier: Apache-2.0
"""Compare installed base and candidate Forge against a local HTTP recorder."""

import argparse
import asyncio
import json
import tempfile
import threading
from datetime import timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from check_l1_supplement import ORIGIN, SOURCE, Recorder, call, digests, parsed, setup

NO_ORIGIN = (
    "no single-pass supplement was authorized for this run; start a fresh review for a new verdict"
)
WITH_ORIGIN = (
    "the original adjudication cannot be resumed. To fetch an unadjudicated candidate only, "
    "replace --prepare-l1-supplement with --supplement-l1 ORIGIN (use the origin shown above) "
    "and keep the other review options"
)
CHECKLIST = "retained-receipts=qodo,expert missing-results=adversarial:"


async def mcp_review(bindir, cwd, env, selector):
    params = StdioServerParameters(command=str(bindir / "code-forge-mcp"), env=env, cwd=str(cwd))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=35)) as session:
            await session.initialize()
            result = await session.call_tool(
                "forge_review",
                {
                    "project_dir": str(cwd),
                    "backend": "fixture",
                    "allow_main": True,
                    "timeout_s": 27,
                    **({"report_version": selector} if selector else {}),
                },
            )
            assert not result.isError, result
            return result.structuredContent


def observe(bindir, root, *, candidate):
    recorder = Recorder()
    with ThreadingHTTPServer(("127.0.0.1", 0), recorder.handler()) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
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
            for name, extra in (
                ("unchanged", []),
                ("interrupted", []),
                ("legacy", ["--report-version", "v1"]),
                ("prepared", ["--prepare-l1-supplement"]),
            ):
                cwd, env = setup(root, name, bindir, server.server_port)
                if name == "unchanged":
                    (cwd / "billing.py").write_text(SOURCE.replace("n + 2", "n + 1"))
                reply = call([*cli, *extra], cwd, env)
                exit_code = 0 if name == "unchanged" else 1
                assert reply.returncode == exit_code, reply
                marker = f"verdict={'PASS' if exit_code == 0 else 'FAIL'} exit={exit_code}"
                assert reply.stderr.splitlines()[-1].endswith(f" command done: {marker}"), reply
                assert (NO_ORIGIN in reply.stderr) is (candidate and name == "interrupted"), reply
                assert (WITH_ORIGIN in reply.stderr) is (candidate and name == "prepared"), reply
                assert (CHECKLIST in reply.stderr) is (name in ("interrupted", "prepared")), reply
                origins = ORIGIN.findall(reply.stderr)
                issued = len(origins)
                assert issued == (1 if name == "prepared" else 0), reply
                registry_count = len(list(Path(env["XDG_STATE_HOME"]).rglob("l1-supplements-v1")))
                assert registry_count == issued, reply
                checks[name] = {
                    "exit": exit_code,
                    "marker": marker,
                    "stdout": reply.stdout,
                    "posts": sorted(role for role, _ in recorder.calls.get(name, [])),
                }
                if issued:
                    original = digests(cwd)
                    requests = recorder.calls[name]
                    before = len(requests)
                    original_lane = next(entry for entry in requests if entry[0] == "adversarial")
                    supplement = call([*cli, "--supplement-l1", origins[0]], cwd, env)
                    data = parsed(supplement)
                    assert supplement.returncode == 0 and data["l1Supplement"] == "received", data
                    assert data["reviewCredit"] is False and "verdict" not in data, data
                    assert len(requests) == before + 1 and requests[-1] == original_lane
                    assert digests(cwd) == original
                    checks[name]["replacement_posts"] = len(requests) - before
            for selector in (None, "local-summary-v1"):
                name = selector or "mcp-default"
                cwd, env = setup(root, name, bindir, server.server_port)
                data = asyncio.run(mcp_review(bindir, cwd, env, selector))
                assert data["exit_code"] == 1 and data["verdict"] == "FAIL", data
                assert not any(hint in data["output"] for hint in (NO_ORIGIN, WITH_ORIGIN)), data
                report = data.get("local_report")
                if selector:
                    checklist = report["summary"]["l1RerunChecklist"]
                    assert checklist["retainedPasses"] == ["qodo", "expert"], checklist
                    assert set(checklist["missingPasses"]) == {"adversarial"}, checklist
                    assert checklist["selectiveRerun"] == "not-authorized", checklist
                else:
                    assert report is None and CHECKLIST not in data["output"], data
                    checklist = None
                checks[name] = {
                    "verdict": data["verdict"],
                    "exit": data["exit_code"],
                    "checklist": checklist,
                    "posts": sorted(role for role, _ in recorder.calls[name]),
                }
            return checks
        finally:
            server.shutdown()
            worker.join(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_bin", type=Path)
    parser.add_argument("candidate_bin", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="forge-local-recovery-hint-") as folder:
        left, right = Path(folder) / "base", Path(folder) / "candidate"
        left.mkdir()
        right.mkdir()
        base = observe(args.base_bin.resolve(), left, candidate=False)
        candidate = observe(args.candidate_bin.resolve(), right, candidate=True)
        assert base == candidate, (base, candidate)
        print(json.dumps(candidate, sort_keys=True))
