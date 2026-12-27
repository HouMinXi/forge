# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
from types import SimpleNamespace

import pytest

from code_forge import mcp_jobs as jobs
from code_forge import mcp_server as server
from code_forge import runtime_identity
from code_forge.runtime_identity import ReviewIdentityCapture, publish_launch_identity
from tests.mcp_sdk_helpers import wire_field

IDENTITY = {
    "version": "2.9.0",
    "package_path": "/fixture/child/code_forge",
    "package_path_escaped": False,
    "layout": "wheel",
    "selection": "installed",
    "source_binding_sha256": "d" * 64,
}
SERVER = {**IDENTITY, "package_path": "/fixture/server/code_forge", "source_binding_sha256": "a" * 64}


@pytest.mark.parametrize("fault", ["absent", "wrong-pid", "oversize", "wrong-shape", "symlink"])
def test_capture_rejects_unbound_or_invalid_observation(tmp_path, fault):
    cap = ReviewIdentityCapture()
    cap.pid = 42
    target = cap.directory / "identity.json"
    payload = {"pid": cap.pid, "identity": IDENTITY.copy()}
    try:
        if fault == "absent":
            pass
        elif fault == "oversize":
            target.write_bytes(b" " * 8193)
        elif fault == "symlink":
            other = tmp_path / "identity.json"
            other.write_text(json.dumps(payload), encoding="ascii")
            target.symlink_to(other)
        else:
            if fault == "wrong-pid":
                payload["pid"] += 1
            else:
                payload["identity"]["source_binding_sha256"] = "not-a-digest"
            target.write_text(json.dumps(payload), encoding="ascii")
        assert cap.read() is None
    finally:
        cap.close()
    assert not cap.directory.exists()


def test_launcher_observation_is_private_and_not_overwritten(monkeypatch):
    cap = ReviewIdentityCapture()
    cap.pid = 42
    monkeypatch.setattr(runtime_identity.os, "getpid", lambda: 42)
    try:
        assert cap.read() is None
        publish_launch_identity(str(cap.directory), IDENTITY)
        publish_launch_identity(str(cap.directory), SERVER)
        assert cap.read() == IDENTITY
        assert (cap.directory / "identity.json").stat().st_mode & 0o077 == 0
    finally:
        cap.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True], ids=["inline", "queued"])
@pytest.mark.parametrize("capture_kind", ["observed", "unknown", "no-getuid"])
async def test_opt_in_identity_follows_review_result(tmp_path, monkeypatch, queued, capture_kind):
    monkeypatch.setattr(server.code_forge, "_launcher_runtime_identity", SERVER, raising=False)
    paths = []
    release = asyncio.Event()

    def observe(cap):
        cap.pid = 42
        paths.append(cap.directory)
        if capture_kind == "observed":
            (cap.directory / "identity.json").write_text(
                json.dumps({"pid": 42, "identity": IDENTITY}), encoding="ascii"
            )
        elif capture_kind == "no-getuid":
            # Run the real publisher with the Windows capability missing,
            # without changing the process-wide os module used by pytest.
            without_getuid = SimpleNamespace(
                getpid=lambda: cap.pid, link=runtime_identity.os.link, unlink=runtime_identity.os.unlink
            )
            with monkeypatch.context() as patch:
                patch.setattr(runtime_identity, "os", without_getuid)
                publish_launch_identity(str(cap.directory), IDENTITY)
            assert list(cap.directory.iterdir()) == []

    async def run(*_args, workspace, env, identity_capture=None):
        if identity_capture is None:
            return "review stdout", 1, 0.1, "diagnostic stderr"
        if not queued:
            observe(identity_capture)
            return "review stdout", 1, 0.1, "diagnostic stderr"

        async def child():
            await release.wait()
            observe(identity_capture)
            return b"review stdout", b"diagnostic stderr"

        return asyncio.create_task(child()), SimpleNamespace(returncode=1), None

    monkeypatch.setattr(server, "_run_cli_budgeted", run)
    baseline = await server._dispatch_cli(["review"], tmp_path, None)
    assert "runtime_identity" not in wire_field(baseline, "structuredContent")
    reply = await server._dispatch_cli(["review"], tmp_path, None, include_runtime_identity=True)
    result = wire_field(reply, "structuredContent")
    if queued:
        job_id = result["job_id"]
        try:
            assert result["result"] is None
            release.set()
            await jobs.get_job(job_id)["wait_task"]
            result = wire_field((await server.forge_job_status(job_id)), "structuredContent")["result"]
        finally:
            jobs._jobs.pop(job_id, None)
    assert result.pop("runtime_identity") == {
        "server": SERVER,
        "review_child": IDENTITY if capture_kind == "observed" else None,
    }
    assert {k: v for k, v in result.items() if k != "duration_s"} == {
        k: v for k, v in wire_field(baseline, "structuredContent").items() if k != "duration_s"
    }
    assert len(paths) == 1 and not paths[0].exists()


@pytest.mark.asyncio
async def test_identity_allocation_failure_does_not_change_review(tmp_path, monkeypatch):
    def no_directory():
        raise OSError("no temporary directory")

    async def run(*_args, workspace, env):
        return "", 0, 0.1, ""

    monkeypatch.setattr(server, "ReviewIdentityCapture", no_directory)
    monkeypatch.setattr(server, "_run_cli_budgeted", run)
    result = await server._dispatch_cli(["review"], tmp_path, None, include_runtime_identity=True)
    assert wire_field(result, "structuredContent")["runtime_identity"]["review_child"] is None
    assert wire_field(result, "structuredContent")["exit_code"] == 0


@pytest.mark.asyncio
async def test_identity_handoff_failure_reaps_before_capture_cleanup(tmp_path, monkeypatch):
    paths = []
    reaped = []

    async def run(*_args, workspace, env, identity_capture):
        paths.append(identity_capture.directory)
        return object(), object(), None

    def failed_registration(*_args, **_kwargs):
        raise RuntimeError("cannot register")

    async def reap(*_args):
        assert paths[0].is_dir()
        reaped.append(True)

    monkeypatch.setattr(server, "_run_cli_budgeted", run)
    monkeypatch.setattr(server, "start_job", failed_registration)
    monkeypatch.setattr(server, "_kill_and_reap", reap)
    with pytest.raises(RuntimeError, match="cannot register"):
        await server._dispatch_cli(["review"], tmp_path, None, include_runtime_identity=True)
    assert reaped == [True]
    assert not paths[0].exists()


@pytest.mark.asyncio
async def test_queued_observations_stay_with_their_jobs(tmp_path, monkeypatch):
    releases = {name: asyncio.Event() for name in ("first", "second")}
    identities = {"first": IDENTITY, "second": {**IDENTITY, "source_binding_sha256": "e" * 64}}
    paths = {}

    async def run(*_args, workspace, env, identity_capture):
        name = workspace.name
        pid = 42 if name == "first" else 43
        identity_capture.pid = pid
        paths[name] = identity_capture.directory

        async def child():
            await releases[name].wait()
            (paths[name] / "identity.json").write_text(
                json.dumps({"pid": pid, "identity": identities[name]}), encoding="ascii"
            )
            return b"", b""

        return asyncio.create_task(child()), SimpleNamespace(returncode=0), None

    monkeypatch.setattr(server, "_run_cli_budgeted", run)
    ids = {}
    try:
        for name in releases:
            result = await server._dispatch_cli(
                ["review"], tmp_path / name, None, include_runtime_identity=True
            )
            ids[name] = wire_field(result, "structuredContent")["job_id"]
        assert paths["first"] != paths["second"]
        for name in ("second", "first"):
            releases[name].set()
            job_id = ids[name]
            await jobs.get_job(job_id)["wait_task"]
            result = wire_field((await server.forge_job_status(job_id)), "structuredContent")["result"]
            assert result["runtime_identity"]["review_child"] == identities[name]
    finally:
        for name, job_id in ids.items():
            releases[name].set()
            await jobs.get_job(job_id)["wait_task"]
            jobs._jobs.pop(job_id, None)
    assert not any(path.exists() for path in paths.values())


@pytest.mark.asyncio
async def test_job_deadline_preserves_observed_child_without_claiming_pass():
    capture = ReviewIdentityCapture()
    capture.pid = 42
    (capture.directory / "identity.json").write_text(
        json.dumps({"pid": 42, "identity": IDENTITY}), encoding="ascii"
    )
    # The child exited at the timeout boundary, but the host lost stdout.
    comm = asyncio.get_running_loop().create_future()
    job_id = jobs.start_job(
        comm,
        SimpleNamespace(returncode=0),
        max_lifetime_s=0,
        include_runtime_identity=True,
        identity_capture=capture,
    )
    try:
        await jobs.get_job(job_id)["wait_task"]
        result = wire_field((await server.forge_job_status(job_id)), "structuredContent")["result"]
        assert result["runtime_identity"]["review_child"] == IDENTITY
        assert result["verdict"] == "UNRELIABLE"
        assert not capture.directory.exists()
    finally:
        jobs._jobs.pop(job_id, None)
        capture.close()
