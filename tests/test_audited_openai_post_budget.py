"""Real recorder and loopback HTTP; no external provider or benchmark inputs."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading

import pytest

from code_forge import invocation_audit, invocation_io
from code_forge.backend import BackendConfig
from code_forge.invocation_audit import AttemptRecorder
from code_forge.invocation_host import HostAuditLimits, HostAuditSession
from code_forge.invocation_owner import InvocationOwner
from code_forge.llm_invoke import AuditPersistenceError, LLMInvokeError, llm_invoke
from tests.test_invocation_owner import bound_context, manifest
from tests.test_ordinary_audit_native import _journal

pytest_plugins = ["tests.test_invocation_audit"]

REPLY = json.dumps(
    {
        "choices": [{"message": {"content": '{"findings":[]}'}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 5},
    }
).encode()


@pytest.fixture
def isolated_audit_io(monkeypatch):
    # The production singleton outlives hosts; do not leave this fixture's
    # worker running in the shared pytest process.
    monkeypatch.setattr(invocation_io, "_PROCESS", None)
    yield
    process = invocation_io._PROCESS
    if process is not None:
        process.close()
        if process._worker is not None:
            process._worker.join(2)
            assert not process._worker.is_alive(), "audit fixture left a live worker"


@pytest.fixture
def rig(disk_root, monkeypatch, isolated_audit_io):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("FORGE_BOUNDED_TEST_KEY", "test-only")
    root = disk_root
    context = bound_context()
    run = root / context.run_id
    hosts = []

    def new_host(strict=False):
        host = HostAuditSession(
            artifact_root=root,
            context=context,
            manifest=manifest(context),
            strict=strict,
            limits=HostAuditLimits(control_timeout_s=3),
            warn=lambda _: None,
        )
        hosts.append(host)
        return host

    calls, plans = [], []
    reached, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):  # noqa: N802 - stdlib HTTP handler
            body = self.rfile.read(int(self.headers["Content-Length"]))
            starts = [row for row in _journal(run) if row["event"] == "start"]
            calls.append((self.path, body, starts))
            plan = plans[min(len(calls) - 1, len(plans) - 1)]
            if plan == "drop":
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if plan == "hold":
                reached.set()
                release.wait(timeout=15)
                return
            status = {"partial": 200, "partial_503": 503}.get(plan, plan)
            payload = REPLY if status == 200 else b"fixture error"
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/other")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload[:5] if plan in ("partial", "partial_503") else payload)

        def do_GET(self):  # noqa: N802 - stdlib HTTP handler
            calls.append((self.path, b"", []))
            self.send_error(500)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, ThreadPoolExecutor(1) as pool:
        server_task = pool.submit(server.serve_forever)
        base = f"http://127.0.0.1:{server.server_port}/v1"
        backend = BackendConfig(
            name="bounded-fixture",
            type="api",
            format="openai",
            base_url=base,
            model="fixture",
            api_key_env="FORGE_BOUNDED_TEST_KEY",
            openai_post_attempt_limit=3,
        )
        try:
            yield backend, new_host, root, run, calls, plans, context, reached
        finally:
            release.set()
            server.shutdown()
            server_task.result(timeout=5)
            for host in hosts:
                host.close(primary=RuntimeError("fixture cleanup"))


def invoke(backend, host, prompt="benign fixture"):
    return llm_invoke(
        prompt,
        backend,
        timeout_s=12,
        initial_delay_s=0,
        host_audit=host.scope(pass_name="fixture"),
    )


@pytest.mark.parametrize(
    "plans, expected, success",
    [
        ([503], 3, False),
        ([503, 200], 2, True),
        ([429], 1, False),
        ([302], 1, False),
        (["drop"], 1, False),
        (["partial"], 1, False),
        (["partial_503"], 1, False),
    ],
)
def test_audited_wire_and_reopened_attempts(rig, plans, expected, success):
    backend, new_host, root, run, calls, server_plans, _, _ = rig
    server_plans.extend(plans)
    host = new_host()
    if success:
        assert invoke(backend, host).content == {"findings": []}
    else:
        with pytest.raises(LLMInvokeError):
            invoke(backend, host)
    assert len(calls) == expected
    assert len({body for _, body, _ in calls}) == 1
    for index, (path, body, starts) in enumerate(calls, start=1):
        assert path == "/v1/chat/completions"
        assert len(starts) == index
        digest = hashlib.sha256(
            b"POST\0" + (backend.base_url + "/chat/completions").encode() + b"\0" + body
        ).hexdigest()
        assert starts[-1]["request_digest"] == digest
        assert starts[-1]["request_bytes"] == len(body)
    attempts = AttemptRecorder.reopen_scoped(root, run.name).attempts
    assert len(attempts) == expected
    assert all(a.dispatch_state == "entered_api_send" for a in attempts)
    assert attempts[-1].outcome == ("completed" if success else "failed")


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("point", ["start", "entered"])
def test_admission_failure_sends_nothing(rig, monkeypatch, strict, point):
    backend, new_host, _, _, calls, _, _, _ = rig
    append = invocation_audit._append

    def append_with_failed_start(fd, event, **kwargs):
        if event["event"] == "start":
            raise OSError("synthetic journal write failure")
        return append(fd, event, **kwargs)

    def fail(*_args, **_kwargs):
        raise OSError("synthetic admission failure")

    if point == "start":
        monkeypatch.setattr(invocation_audit, "_append", append_with_failed_start)
    else:
        monkeypatch.setattr(InvocationOwner, "_entered", fail)
    with pytest.raises(AuditPersistenceError):
        invoke(backend, new_host(strict))
    assert calls == []


def test_post_arrives_after_journal_fsync(rig, monkeypatch):
    backend, new_host, _, run, calls, plans, _, _ = rig
    synced = []
    fsync = os.fsync

    def track(fd):
        fsync(fd)
        journal = run / "journal"
        if journal.exists():
            actual, expected = os.fstat(fd), journal.stat()
            if (actual.st_dev, actual.st_ino) == (expected.st_dev, expected.st_ino):
                synced.append(len([row for row in _journal(run) if row["event"] == "start"]))

    def check_open(self, request, *, timeout):
        assert synced and synced[-1] == len(calls) + 1
        return original_open(self, request, timeout=timeout)

    from urllib.request import OpenerDirector

    original_open = OpenerDirector.open
    monkeypatch.setattr(os, "fsync", track)
    monkeypatch.setattr(OpenerDirector, "open", check_open)
    plans.extend([503, 200])
    assert invoke(backend, new_host()).content == {"findings": []}
    assert len(calls) == 2


def test_failed_settlement_does_not_repost_a_503(rig, monkeypatch):
    backend, new_host, _, _, calls, plans, _, _ = rig
    plans.extend([503, 200])

    def fail(*_args, **_kwargs):
        raise OSError("synthetic settlement failure")

    monkeypatch.setattr(AttemptRecorder, "finish", fail)
    with pytest.raises(LLMInvokeError) as caught:
        invoke(backend, new_host())
    assert caught.value.exit_code == 503
    assert len(calls) == 1


@pytest.mark.parametrize("limit", [0, 3])
def test_successful_reply_with_failed_settlement_stays_unadmitted(rig, monkeypatch, limit):
    backend, new_host, _, _, calls, plans, _, _ = rig
    plans.append(200)

    def fail(*_args, **_kwargs):
        raise OSError("synthetic settlement failure")

    monkeypatch.setattr(AttemptRecorder, "finish", fail)
    backend = replace(backend, openai_post_attempt_limit=limit)
    if limit:
        with pytest.raises(AuditPersistenceError) as caught:
            invoke(backend, new_host())
        assert caught.value.observed_usage.input_tokens == 3
        assert caught.value.observed_usage.output_tokens == 5
    else:
        assert invoke(backend, new_host()).content == {"findings": []}
    assert len(calls) == 1


def test_same_run_cannot_send_again_from_new_host(rig):
    backend, new_host, root, run, calls, plans, _, _ = rig
    plans.append("drop")
    old = new_host()
    with pytest.raises(LLMInvokeError):
        invoke(backend, old)
    old.close()
    before = (run / "journal").read_bytes()
    with pytest.raises(AuditPersistenceError):
        invoke(backend, new_host())
    assert len(calls) == 1
    assert (run / "journal").read_bytes() == before
    assert len(AttemptRecorder.reopen_scoped(root, run.name).attempts) == 1


def test_unbounded_audit_retains_503_recovery(rig):
    backend, new_host, _, _, calls, plans, _, _ = rig
    plans.extend([503, 503, 503, 503, 200])
    assert invoke(replace(backend, openai_post_attempt_limit=0), new_host()).content == {"findings": []}
    assert len(calls) == 5


def test_process_death_after_post_leaves_reservation_and_refuses_replay(rig):
    backend, new_host, root, run, calls, plans, context, reached = rig
    plans.append("hold")
    code = """
from pathlib import Path
import sys
from code_forge.backend import BackendConfig
from code_forge.invocation_audit import InvocationContext
from code_forge.invocation_host import HostAuditSession, HostAuditLimits
from tests.test_audited_openai_post_budget import invoke
from tests.test_invocation_owner import manifest
context = InvocationContext(sys.argv[3], sys.argv[4], sys.argv[5],
                            None, None, None, None, "review", None)
host = HostAuditSession(artifact_root=Path(sys.argv[1]), context=context,
                        manifest=manifest(context), limits=HostAuditLimits(control_timeout_s=3),
                        warn=lambda _: None)
backend = BackendConfig(name="bounded-fixture", type="api", format="openai",
                        base_url=sys.argv[2], model="fixture",
                        api_key_env="FORGE_BOUNDED_TEST_KEY", openai_post_attempt_limit=3)
invoke(backend, host)
"""
    with subprocess.Popen(  # noqa: S603 - fixed local Python and test code
        [
            sys.executable,
            "-c",
            code,
            str(root),
            backend.base_url,
            context.run_id,
            context.source_hash,
            context.snapshot_id,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    ) as child:
        try:
            assert reached.wait(timeout=10), "loopback server did not receive POST"
            assert child.poll() is None
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)
    (attempt,) = AttemptRecorder.reopen_scoped(root, run.name).attempts
    assert attempt.outcome == attempt.dispatch_state == "unknown"
    assert [row["event"] for row in _journal(run)].count("start") == 1
    assert not any(row["event"] == "finish" for row in _journal(run))
    before = (run / "journal").read_bytes()
    with pytest.raises(AuditPersistenceError):
        invoke(backend, new_host())
    assert len(calls) == 1
    assert (run / "journal").read_bytes() == before
