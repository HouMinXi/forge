# SPDX-License-Identifier: Apache-2.0
"""Native CLI recorded-packet verification with synthetic fixtures only."""

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from code_forge.evidence_accounting import RoundObservation, SlotObservation
from code_forge.frozen_source import FrozenText, SourceSpan
from code_forge.numbered_response import CompletionReceipt
from code_forge.visible_evidence import RegisteredEvidence

SRC = Path(__file__).resolve().parents[1] / "src"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def compact(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()


def fixture(*, candidate=False, ref="r:a"):
    raw = b'  value = "\\t"\r\n'
    span = SourceSpan("fixture", "a" * 40, "b" * 40, "example.txt", 1, 1, sha(raw))
    source = FrozenText(span, raw, 0, len(raw))
    registration = RegisteredEvidence("r:a", source, 0, 0, "user")
    request = compact(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": compact(registration.expected_block()).decode()}
                    ],
                }
            ]
        }
    )
    finding = {
        "description": "synthetic observation",
        "severity": "P2",
        "evidence_refs": [ref],
        "primary_ref": ref,
    }
    findings = [finding] if candidate else []
    roots = {"code_excerpts": []}
    response = compact({"findings": findings, **roots})
    completion = CompletionReceipt(
        "send-1",
        "send-1",
        sha(response),
        sha(request),
        True,
        0,
        0,
        "stop",
        False,
        False,
        True,
        True,
        False,
        True,
    )
    slots = (SlotObservation(0, sha(compact(finding)), "dismissed"),) if candidate else ()
    observation = RoundObservation(
        "round-1",
        "send-1",
        sha(request),
        sha(response),
        sha(compact(roots)),
        True,
        True,
        0,
        0,
        slots,
    )
    return {
        "schema": "forge.offline-evidence-record.v1",
        "namespace": "r",
        "request_body": request.decode(),
        "response_body": response.decode(),
        "registrations": [
            {
                "ref": "r:a",
                "span": asdict(span),
                "source_text": raw.decode(),
                "message_index": 0,
                "content_index": 0,
                "role": "user",
            }
        ],
        "groups": [],
        "completion": asdict(completion),
        "observation": asdict(observation),
    }


def invoke(tmp_path, packet):
    path = tmp_path / "record.json"
    path.write_bytes(compact(packet))
    env = os.environ | {"PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run(
        [sys.executable, "-B", "-m", "code_forge.cli", "evidence-receipt-audit", "--packet", str(path)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert not (tmp_path / ".code-forge").exists()
    return result


def test_consistent_packet_never_grants_review_credit(tmp_path):
    packet = fixture(candidate=True)
    result = invoke(tmp_path, packet)
    assert result.returncode == 3, result.stderr
    out = json.loads(result.stdout)
    assert out["record_consistent"]
    assert not out["current_run_credit"]
    assert not out["transport_authenticated"]
    assert not out["source_identity_authenticated"]


def test_bad_candidate_filtered_to_empty_is_detected(tmp_path):
    packet = fixture(candidate=True, ref="old:a")
    packet["observation"]["slots"] = []
    packet["observation"]["clean_after"] = 1
    result = invoke(tmp_path, packet)
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout)["audit"]["unresolved_indices"] == [0]


@pytest.mark.parametrize("reason", ["length", "content_filter", "tool_calls"])
def test_complete_json_with_abnormal_recorded_end(tmp_path, reason):
    packet = fixture()
    packet["completion"]["finish_reason"] = reason
    packet["observation"]["clean_after"] = 1
    result = invoke(tmp_path, packet)
    assert result.returncode == 1, result.stderr
    assert not json.loads(result.stdout)["protocol_complete_as_recorded"]


@pytest.mark.parametrize("reply", ["{}", '{"findings":null}', '{"findings":{}}'])
def test_nonarray_not_zero(tmp_path, reply):
    packet = fixture()
    packet["response_body"] = reply
    digest = sha(reply.encode())
    packet["completion"]["response_sha256"] = digest
    packet["observation"]["response_sha256"] = digest
    packet["observation"]["clean_after"] = 1
    result = invoke(tmp_path, packet)
    assert result.returncode == 1, result.stderr
    assert not json.loads(result.stdout)["protocol_complete_as_recorded"]


def test_registration_position_not_free_text_search(tmp_path):
    packet = fixture()
    packet["registrations"][0]["content_index"] = 1
    result = invoke(tmp_path, packet)
    assert result.returncode == 2
    assert not result.stdout
    assert "offline evidence packet invalid" in result.stderr


def test_origin_mismatch(tmp_path):
    packet = fixture()
    packet["observation"]["physical_send_id"] = "send-2"
    result = invoke(tmp_path, packet)
    assert result.returncode == 1
    assert "recorded origin mismatch" in json.loads(result.stdout)["audit"]["issues"]


def test_reject_untyped_transport_fact(tmp_path):
    packet = fixture()
    packet["completion"]["http_complete"] = "true"
    result = invoke(tmp_path, packet)
    assert result.returncode == 2
    assert not result.stdout
    assert "offline evidence packet invalid" in result.stderr


def test_incomplete_record_still_checks_origin(tmp_path):
    packet = fixture()
    packet["completion"]["finish_reason"] = "length"
    packet["observation"]["incomplete"] = True
    packet["observation"]["response_sha256"] = "0" * 64
    result = invoke(tmp_path, packet)
    assert result.returncode == 1
    assert "recorded origin mismatch" in json.loads(result.stdout)["audit"]["issues"]


def test_explicit_empty_shape_never_awards_credit_in_audit(tmp_path):
    packet = fixture()
    packet["observation"]["clean_after"] = 1
    result = invoke(tmp_path, packet)
    assert result.returncode == 3
    out = json.loads(result.stdout)
    assert out["protocol_complete_as_recorded"] and out["record_consistent"]
    assert not out["current_run_credit"]


def test_duplicate_keys_fail_packet_before_review(tmp_path):
    path = tmp_path / "record.json"
    path.write_text('{"schema":"x","schema":"y"}')
    result = subprocess.run(
        [sys.executable, "-B", "-m", "code_forge.cli", "evidence-receipt-audit", "--packet", str(path)],
        cwd=tmp_path,
        env=os.environ | {"PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 2
    assert not result.stdout
    assert "offline evidence packet invalid" in result.stderr


def test_native_processing_deadline_terminates_blocked_worker(tmp_path):
    packet = tmp_path / "record.json"
    packet.write_bytes(compact(fixture()))
    pid_file = tmp_path / "worker.pid"
    late_file = tmp_path / "late"
    # The subprocess drives actual CLI dispatch; injection occurs only in
    # this local synthetic test, inside the parser that the worker executes.
    code = """
import os, sys, time
from pathlib import Path
from code_forge import cli, evidence_receipt_audit
pid, late, packet = sys.argv[1:4]
def blocked(_):
    Path(pid).write_text(str(os.getpid()))
    time.sleep(5)
    Path(late).write_text("should not run")
    return {}
evidence_receipt_audit.inspect_packet = blocked
sys.argv = ["code-forge", "evidence-receipt-audit", "--packet", packet,
            "--timeout-ms", "1000"]
raise SystemExit(cli.main())
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(pid_file), str(late_file), str(packet)],
        cwd=tmp_path,
        env=os.environ | {"PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 6, result.stderr
    out = json.loads(result.stdout)
    assert out["processing_timeout"] and out["worker_reaped"]
    assert not out["processing_complete"] and not out["current_run_credit"]
    assert out["record_consistent"] is None
    assert out["record_consistency"] == "indeterminate"
    assert 1000 <= out["elapsed_ms"] < 15_000
    assert pid_file.is_file() and not late_file.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_native_invalid_timeout(tmp_path):
    packet = tmp_path / "record.json"
    packet.write_bytes(compact(fixture()))
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "code_forge.cli",
            "evidence-receipt-audit",
            "--packet",
            str(packet),
            "--timeout-ms",
            "0",
        ],
        cwd=tmp_path,
        env=os.environ | {"PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 2 and not result.stdout
    assert "offline audit deadline unavailable or invalid" in result.stderr


def test_native_fifo_is_not_a_record(tmp_path):
    packet = tmp_path / "record.fifo"
    os.mkfifo(packet)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "code_forge.cli",
            "evidence-receipt-audit",
            "--packet",
            str(packet),
            "--timeout-ms",
            "1000",
        ],
        cwd=tmp_path,
        env=os.environ | {"PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 2 and not result.stdout
    assert "offline evidence packet invalid" in result.stderr


def test_native_oversized_packet(tmp_path):
    from code_forge.evidence_receipt_audit import MAX_PACKET

    packet = tmp_path / "record.json"
    packet.write_bytes(b" " * (MAX_PACKET + 1))
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "code_forge.cli",
            "evidence-receipt-audit",
            "--packet",
            str(packet),
        ],
        cwd=tmp_path,
        env=os.environ | {"PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 2 and not result.stdout
    assert "offline evidence packet invalid" in result.stderr


def explicit_snapshot(tmp_path):
    repo = tmp_path / "local-synthetic-repo"
    repo.mkdir()

    def git(*args):
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            env=os.environ | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
        )
        return result.stdout.decode().strip()

    git("init", "-q", "--template=")
    packet = fixture(candidate=True)
    raw = packet["registrations"][0]["source_text"].encode()
    (repo / "example.txt").write_bytes(raw)
    (repo / "other.txt").write_bytes(b"another local fixture\n")
    (repo / "alias-link").symlink_to("example.txt")
    git("add", ".")
    tree = git("write-tree")
    blob = git("rev-parse", ":example.txt")
    other_blob = git("rev-parse", ":other.txt")
    span = packet["registrations"][0]["span"]
    span.update(tree_oid=tree, blob_oid=blob)
    update_recorded_body(packet)
    return repo, tree, other_blob, packet


def update_recorded_body(packet):
    request = json.loads(packet["request_body"])
    block = json.loads(request["messages"][0]["content"][0]["text"])
    reg = packet["registrations"][0]
    block["span"] = reg["span"]
    block["source_text"] = reg["source_text"]
    request["messages"][0]["content"][0]["text"] = compact(block).decode()
    packet["request_body"] = compact(request).decode()
    digest = sha(packet["request_body"].encode())
    packet["completion"]["request_body_digest"] = digest
    packet["observation"]["request_sha256"] = digest


def invoke_with_snapshot(tmp_path, packet, repo, tree, scope="fixture"):
    path = tmp_path / "record.json"
    path.write_bytes(compact(packet))
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "code_forge.cli",
            "evidence-receipt-audit",
            "--packet",
            str(path),
            "--source-repo",
            str(repo),
            "--source-tree",
            tree,
            "--source-scope",
            scope,
        ],
        cwd=tmp_path,
        env=os.environ | {"PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def test_native_explicit_frozen_snapshot_verified(tmp_path):
    repo, tree, _, packet = explicit_snapshot(tmp_path)
    assert not json.loads(invoke(tmp_path, packet).stdout)["source_identity_authenticated"]
    result = invoke_with_snapshot(tmp_path, packet, repo, tree)
    assert result.returncode == 3, result.stderr
    out = json.loads(result.stdout)
    assert out["source_identity_authenticated"]
    assert out["source_verification"] == "explicit_local_tree_verified"
    assert not out["transport_authenticated"] and not out["current_run_credit"]


@pytest.mark.parametrize(
    "kind", ["wrong_blob", "wrong_tree", "wrong_path", "symlink", "wrong_scope", "wrong_digest"]
)
def test_native_snapshot_rejects_internally_consistent_forged_record(tmp_path, kind):
    repo, tree, other_blob, packet = explicit_snapshot(tmp_path)
    span = packet["registrations"][0]["span"]
    scope = "fixture"
    if kind == "wrong_blob":
        span["blob_oid"] = other_blob
    elif kind == "wrong_tree":
        span["tree_oid"] = "c" * 40
    elif kind == "wrong_path":
        span["path"] = "EXAMPLE.txt"
    elif kind == "symlink":
        span["path"] = "alias-link"
    elif kind == "wrong_scope":
        scope = "other"
    else:
        packet["registrations"][0]["source_text"] = "made up fixture\n"
        span["source_digest"] = sha(packet["registrations"][0]["source_text"].encode())
    update_recorded_body(packet)
    # Same internal record can be structurally consistent without a trusted tree.
    assert invoke(tmp_path, packet).returncode == 3
    result = invoke_with_snapshot(tmp_path, packet, repo, tree, scope)
    assert result.returncode == 2, result.stderr
    assert not result.stdout
    assert "offline evidence packet invalid" in result.stderr


def test_deadline_stops_worker_local_child(tmp_path):
    packet = tmp_path / "record.json"
    packet.write_bytes(compact(fixture()))
    pid_file = tmp_path / "child.pid"
    late = tmp_path / "child-late"
    code = """
import os, subprocess, sys, time
from pathlib import Path
from code_forge import cli, evidence_receipt_audit
pid, late, packet = sys.argv[1:4]
def blocked(_):
    child = subprocess.Popen([sys.executable, "-c", "import sys,time; from pathlib import Path; time.sleep(5); Path(sys.argv[1]).write_text('late')", late])
    Path(pid).write_text(str(child.pid))
    child.wait()
    return {}
evidence_receipt_audit.inspect_packet = blocked
sys.argv = ["code-forge", "evidence-receipt-audit", "--packet", packet,
            "--timeout-ms", "1500"]
raise SystemExit(cli.main())
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(pid_file), str(late), str(packet)],
        cwd=tmp_path,
        env=os.environ | {"PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 6, result.stderr
    assert json.loads(result.stdout)["worker_reaped"]
    assert pid_file.exists() and not late.exists()
    child_stat = Path(f"/proc/{int(pid_file.read_text())}/stat")
    try:
        state = child_stat.read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        state = None
    # An orphaned zombie has no executable work; its reaper is OS-managed.
    assert state in (None, "Z")


def test_native_snapshot_empty_registration_not_authenticated(tmp_path):
    repo, tree, _, packet = explicit_snapshot(tmp_path)
    packet = fixture()
    packet["registrations"] = []
    result = invoke_with_snapshot(tmp_path, packet, repo, tree)
    assert result.returncode == 3, result.stderr
    out = json.loads(result.stdout)
    assert not out["source_identity_authenticated"]
    assert out["source_verification"] == "empty_registration"


def test_native_snapshot_partial_selection_rejected(tmp_path):
    packet = tmp_path / "record.json"
    packet.write_bytes(compact(fixture()))
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "code_forge.cli",
            "evidence-receipt-audit",
            "--packet",
            str(packet),
            "--source-tree",
            "a" * 40,
        ],
        cwd=tmp_path,
        env=os.environ | {"PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 2 and not result.stdout
    assert "all explicit snapshot arguments are required" in result.stderr


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "length",
        "half_group",
        "wrong_position",
        "legacy_string",
        "legacy_falsifier",
        "native_structured",
        "native_half_group",
        "native_wrong_position",
        "native_body_budget",
        "native_nonlocal",
        "native_redirect",
        "native_invalid_content",
    ],
)
def test_fixed_owned_packet_native_http_loopback(tmp_path, monkeypatch, case):
    """Local fixture transport only; no production provider or external endpoint."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time
    import urllib.request

    from code_forge.backend import BackendConfig
    from code_forge.frozen_source import FrozenSource
    from code_forge.invocation_redirect import open_with_redirects
    from code_forge.llm_invoke import _invoke_openai_impl
    from code_forge.visible_evidence import VisibilityError, verify_body

    repo, tree, _, packet = explicit_snapshot(tmp_path)
    reader = FrozenSource(repo, "fixture", tree, blob_limit=4096, cache_limit=4096, git_timeout=5)
    first = reader.read("example.txt", 1, 1)
    second = reader.read("other.txt", 1, 1)
    registrations = (
        RegisteredEvidence("r:a", first, 0, 0, "user"),
        RegisteredEvidence("r:b", second, 0, 1, "user"),
    )
    group = (("fixture-pair", frozenset({first.span, second.span})),)
    request = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": compact(item.expected_block()).decode()}
                    for item in registrations
                ],
            }
        ]
    }
    packet["registrations"] = [
        {
            "ref": item.ref,
            "span": asdict(item.source.span),
            "source_text": item.source.text,
            "message_index": item.message_index,
            "content_index": item.content_index,
            "role": item.role,
        }
        for item in registrations
    ]
    packet["groups"] = [{"key": "fixture-pair", "refs": ["r:a", "r:b"]}]
    if case in ("half_group", "native_half_group"):
        request["messages"][0]["content"].pop()
    elif case in ("wrong_position", "native_wrong_position"):
        # The literal exists elsewhere, not at its registered position.
        content = request["messages"][0]["content"]
        content[0], content[1] = content[1], content[0]
    request_bytes = compact(request)
    response_text = packet["response_body"]
    if case == "legacy_falsifier":
        response_text = compact(
            {"verdict": "UNCERTAIN", "reasoning": "fixed synthetic response"}
        ).decode()
    finish = "length" if case == "length" else "stop"
    response_bytes = compact(
        {
            "choices": [{"index": 0, "message": {"content": response_text}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
    )
    captured = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            captured.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            if case == "native_redirect":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response_bytes)))
            self.end_headers()
            self.wfile.write(response_bytes)

        def log_message(self, *_args):
            pass

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        if case.startswith("native_"):
            from code_forge.llm_invoke import LLMInvokeError
            from code_forge.visible_evidence import LocalEvidenceInput

            texts = tuple(item["text"] for item in request["messages"][0]["content"])
            if case == "native_invalid_content":
                texts = (17,)
            explicit = LocalEvidenceInput(
                "r",
                texts,
                registrations,
                1 if case == "native_body_budget" else 8192,
                group,
            )
            backend = BackendConfig(
                name="synthetic-loopback",
                type="api",
                model="fixture",
                format="openai",
                base_url=base if case != "native_nonlocal" else "http://example.invalid",
                stream=False,
                max_tokens=64,
            )
            # A controlled local fixture must not consult an ambient proxy.
            monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
            monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
            monkeypatch.setenv("NO_PROXY", "")
            monkeypatch.setenv("no_proxy", "")
            if case == "native_nonlocal":

                def unexpected_network(*_args, **_kwargs):
                    pytest.fail("nonlocal explicit input must never reach transport")

                monkeypatch.setattr("code_forge.llm_invoke._open_url", unexpected_network)
            if case != "native_structured":
                with pytest.raises(LLMInvokeError) as refused:
                    _invoke_openai_impl(explicit, backend, "fixture-not-a-secret", 5)
                if case == "native_redirect":
                    assert refused.value.exit_code == 302
                    assert len(captured) == 1 and captured[0][0] == "/chat/completions"
                else:
                    assert refused.value.kind == "request_body"
                    assert not refused.value.retryable
                    assert captured == []
                return
            actual_text, _usage = _invoke_openai_impl(explicit, backend, "fixture-not-a-secret", 5)
            assert actual_text == response_text
            assert len(captured) == 1 and captured[0][0] == "/chat/completions"
            posted = captured[0][1]
            assert json.loads(posted)["messages"][0]["content"] == request["messages"][0]["content"]
            manifest = explicit.verify(posted)
            assert manifest.body_digest == sha(posted)
            packet["request_body"] = posted.decode()
            packet["response_body"] = actual_text
            packet["completion"].update(
                request_body_digest=sha(posted),
                response_sha256=sha(actual_text.encode()),
                streaming=False,
                done_frame=False,
            )
            packet["observation"]["request_sha256"] = sha(posted)
            result = invoke_with_snapshot(tmp_path, packet, repo, tree)
            assert result.returncode == 3, result.stderr
            audit = json.loads(result.stdout)
            assert audit["record_consistent"] and audit["source_identity_authenticated"]
            assert not audit["current_run_credit"]
            return
        if case in ("half_group", "wrong_position"):
            with pytest.raises(
                VisibilityError,
                match="registered block absent"
                if case == "half_group"
                else "registered evidence differs",
            ):
                verify_body(request_bytes, "r", registrations, body_limit=8192, required_groups=group)
            assert captured == []
            return
        if case == "legacy_string":
            from code_forge.visible_evidence import LocalEvidenceInput

            def unexpected_evidence_validation(*_args):
                pytest.fail("legacy string must not prepare or validate explicit evidence")

            monkeypatch.setattr(LocalEvidenceInput, "verify", unexpected_evidence_validation)
            # Existing OpenAI client serializes a plain prompt string. The
            # numbered structure must not be inferred from matching text.
            backend = BackendConfig(
                name="synthetic-loopback",
                type="api",
                model="fixture",
                format="openai",
                base_url=base,
                stream=False,
                max_tokens=64,
            )
            text, _usage = _invoke_openai_impl(
                compact(registrations[0].expected_block()).decode(),
                backend,
                "fixture-not-a-secret",
                5,
            )
            assert text == response_text
            assert len(captured) == 1
            actual = captured[0][1]
            assert isinstance(json.loads(actual)["messages"][0]["content"], str)
            with pytest.raises(VisibilityError, match="unsupported content structure"):
                verify_body(actual, "r", registrations, body_limit=8192, required_groups=group)
            return

        if case == "legacy_falsifier":
            from code_forge.evidence_binding import bind
            from code_forge.falsify_real import RealFalsifier
            from code_forge.numbered_response import ResponseLimits, parse_numbered_response
            from code_forge.state import Disposition, StateFinding

            manifest = verify_body(
                request_bytes,
                "r",
                registrations,
                body_limit=8192,
                required_groups=group,
            )
            recorded = packet["response_body"].encode()
            receipt = CompletionReceipt(
                **{
                    **packet["completion"],
                    "request_body_digest": manifest.body_digest,
                }
            )
            envelope = parse_numbered_response(recorded, receipt, ResponseLimits(8192, 12, 8, 4, 64))
            bound = bind(envelope, manifest).bindings[0]
            assert bound.primary == first.span and bound.required_context == {second.span}
            # The native legacy falsifier accepts a finding, not the numbered
            # binding/context object. Capture this limitation on a harmless
            # fixed advisory; the server never performs semantic evaluation.
            monkeypatch.setenv("FORGE_SYNTHETIC_LOOPBACK_KEY", "fixture-not-a-secret")
            backend = BackendConfig(
                name="synthetic-loopback",
                type="api",
                model="fixture",
                format="openai",
                base_url=base,
                stream=False,
                max_tokens=64,
                api_key_env="FORGE_SYNTHETIC_LOOPBACK_KEY",
            )
            finding = StateFinding(
                id="synthetic-l2",
                fingerprint="synthetic-l2",
                source="L1",
                disposition=Disposition.UNCERTAIN,
                file="example.txt",
                line_range=[1, 1],
                description="synthetic harmless advisory",
                excerpt=reader.recover(first.span).text,
            )
            verdict = RealFalsifier(backend=backend).falsify(finding)
            assert verdict is Disposition.UNCERTAIN
            assert len(captured) == 1
            prompt = json.loads(captured[0][1])["messages"][0]["content"]
            assert finding.description in prompt
            assert second.text.strip() not in prompt
            return

        # The explicit fixture caller validates the fixed body before the
        # native transport sends it. This is not automatic prompt rendering.
        manifest = verify_body(
            request_bytes,
            "r",
            registrations,
            body_limit=8192,
            required_groups=group,
        )
        req = urllib.request.Request(  # noqa: S310 - local-only fixture transport
            base + "/chat/completions",
            data=request_bytes,
            headers={"Content-Type": "application/json"},
        )

        def no_redirect(*_args):
            pytest.fail("fixed loopback endpoint unexpectedly redirected")

        with open_with_redirects(
            req, deadline=time.monotonic() + 5, capture_hop=no_redirect
        ) as response:
            actual_response = response.read()
            assert response.status == 200
        assert captured == [("/chat/completions", request_bytes)]
        assert actual_response == response_bytes
        assert manifest.body_digest == sha(captured[0][1])
        actual = json.loads(actual_response)["choices"][0]
        packet["request_body"] = captured[0][1].decode()
        packet["response_body"] = actual["message"]["content"]
        packet["completion"].update(
            request_body_digest=sha(captured[0][1]),
            response_sha256=sha(packet["response_body"].encode()),
            finish_reason=actual["finish_reason"],
            streaming=False,
            done_frame=False,
            choice_index=actual["index"],
        )
        packet["observation"]["request_sha256"] = sha(captured[0][1])
        result = invoke_with_snapshot(tmp_path, packet, repo, tree)
        if case == "normal":
            assert result.returncode == 3, result.stderr
            out = json.loads(result.stdout)
            assert out["record_consistent"] and out["source_identity_authenticated"]
            assert not out["current_run_credit"] and not out["transport_authenticated"]
        else:
            # The observation purports to be a completed clean packet. The
            # observed length finish must invalidate that assertion.
            assert result.returncode == 1, result.stderr
            out = json.loads(result.stdout)
            assert not out["record_consistent"] and not out["current_run_credit"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_bound_confirmed_recorded_credit_reports_indeterminate_without_native_basis(tmp_path):
    packet = fixture(candidate=True)
    packet["observation"]["slots"][0]["disposition"] = "confirmed"
    packet["observation"]["clean_after"] = 1
    result = invoke(tmp_path, packet)
    assert result.returncode == 3, result.stderr
    out = json.loads(result.stdout)
    assert out["record_consistency"] == "indeterminate"
    assert out["record_consistent"] is None
    assert not out["current_run_credit"]
    assert out["audit"]["indeterminate_indices"] == [0]
    assert not out["audit"]["issues"]


def test_stop_worker_kills_own_process_group_while_alive(monkeypatch):
    from code_forge import evidence_receipt_audit as audit

    calls = []

    class Worker:
        pid = 4321

        def is_alive(self):
            return True

        def kill(self):
            calls.append(("kill",))

    monkeypatch.setattr(audit.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(audit.os, "killpg", lambda pid, sig: calls.append(("killpg", pid, sig)))
    audit._stop_worker(Worker())
    assert calls == [("killpg", 4321, audit.signal.SIGKILL)]


def test_stop_worker_never_signals_a_reaped_worker(monkeypatch):
    from code_forge import evidence_receipt_audit as audit

    calls = []

    class Worker:
        pid = 4321

        def is_alive(self):
            return False

        def kill(self):
            calls.append(("kill",))

    monkeypatch.setattr(audit.os, "getpgid", lambda pid: calls.append(("getpgid", pid)) or pid)
    monkeypatch.setattr(audit.os, "killpg", lambda pid, sig: calls.append(("killpg", pid, sig)))
    audit._stop_worker(Worker())
    assert calls == []


def test_stop_worker_kills_leader_outside_own_group(monkeypatch):
    from code_forge import evidence_receipt_audit as audit

    calls = []

    class Worker:
        pid = 4321

        def is_alive(self):
            return True

        def kill(self):
            calls.append(("kill",))

    monkeypatch.setattr(audit.os, "getpgid", lambda pid: 999)
    monkeypatch.setattr(audit.os, "killpg", lambda pid, sig: calls.append(("killpg", pid, sig)))
    audit._stop_worker(Worker())
    assert calls == [("kill",)]


def test_stop_worker_ignores_missing_or_denied_process_group(monkeypatch):
    from code_forge import evidence_receipt_audit as audit

    class Worker:
        pid = 4321

        def is_alive(self):
            return True

        def kill(self):
            raise AssertionError("worker.kill must not run when killpg is attempted")

    monkeypatch.setattr(audit.os, "getpgid", lambda pid: pid)
    for error in (ProcessLookupError(), PermissionError()):

        def denied(pid, sig, error=error):
            raise error

        monkeypatch.setattr(audit.os, "killpg", denied)
        audit._stop_worker(Worker())


def test_run_reports_bounded_error_when_worker_start_asserts(tmp_path, monkeypatch, capsys):
    from code_forge import evidence_receipt_audit as audit

    packet = tmp_path / "record.json"
    packet.write_bytes(compact(fixture()))

    class FakeProcess:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise AssertionError("daemonic processes are not allowed to have children")

    class FakeContext:
        def Process(self, *args, **kwargs):
            return FakeProcess()

    monkeypatch.setattr(audit.multiprocessing, "get_context", lambda method: FakeContext())
    assert audit.run(packet, timeout_ms=1000) == 2
    assert "offline audit worker not started" in capsys.readouterr().err


def test_typed_record_rejects_unknown_fields_and_unsupported_types():
    from code_forge.evidence_receipt_audit import _typed_record
    from code_forge.frozen_source import SourceSpan

    span = asdict(SourceSpan("fixture", "a" * 40, "b" * 40, "example.txt", 1, 1, "c" * 64))
    assert _typed_record(SourceSpan, span) == SourceSpan(**span)
    with pytest.raises(ValueError, match="unsupported record type"):
        _typed_record(dict, {})
    with pytest.raises(ValueError, match="incorrect object fields"):
        _typed_record(SourceSpan, span | {"extra": "field"})
    with pytest.raises(ValueError, match="incorrect record field type"):
        _typed_record(SourceSpan, span | {"start_line": "1"})
    with pytest.raises(ValueError, match="unsupported record override"):
        _typed_record(SourceSpan, span, overrides={"extra": "field"})


def test_packet_rejects_unknown_record_field(tmp_path):
    packet = fixture()
    packet["observation"]["unexpected"] = 1
    result = invoke(tmp_path, packet)
    assert result.returncode == 2
    assert not result.stdout
    assert "offline evidence packet invalid" in result.stderr
