# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Local loopback acceptance tests for default-on 2-group API concurrency (Track C1)."""

from __future__ import annotations

from collections import Counter, deque
import concurrent.futures
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlunsplit

import pytest
import yaml

from code_forge import cli, factories, llm_invoke, trust
from code_forge.backend import BackendConfig
from code_forge.baseline import ResolvedReview
from code_forge.context_sources import GraphTriageSource, RemovedSymbolReaders
from code_forge.falsify import StubFalsifier
from code_forge.graph_triage import SemAcquisition
from code_forge.llm_invoke import (
    InvocationCancelledError,
    TruncationBreaker,
    _ExcerptCorrectionAllowance,
    _InvocationSendGate,
)
from code_forge.machine import TimeoutBreaker, TimeoutCircuitBreaker


def _c_file_diff(filename: str, line1: str, line2: str) -> str:
    return (
        f"diff --git a/{filename} b/{filename}\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        f"+++ b/{filename}\n"
        "@@ -0,0 +1,2 @@\n"
        f"+{line1}\n"
        f"+{line2}\n"
    )


def _extract_runtime_attribution(call_id_to_group: dict[int, str]) -> tuple[str, str, str]:
    """Resolve (group_name, pass_name, cause) from the calling thread's live
    production frames and child _L1Call object identity — zero prompt guessing.
    """
    group_name: str | None = None
    pass_name: str | None = None
    cause: str | None = None

    frame = sys._getframe(1)
    frames = []
    while frame is not None:
        frames.append(frame)
        frame = frame.f_back

    fn_names = [f.f_code.co_name for f in frames]
    for f in frames:
        cname = f.f_code.co_name
        if cname == "_invoke_pass":
            if "pn" in f.f_locals:
                pass_name = str(f.f_locals["pn"])
            if "call" in f.f_locals:
                cid = id(f.f_locals["call"])
                if cid in call_id_to_group:
                    group_name = call_id_to_group[cid]
        elif cname == "_provider" and group_name is None and "call" in f.f_locals:
            cid = id(f.f_locals["call"])
            if cid in call_id_to_group:
                group_name = call_id_to_group[cid]

    if "_repair_missing_excerpts" in fn_names:
        cause = "missing_excerpt_repair"
    elif "_maybe_correct_literal_excerpts" in fn_names:
        for f in frames:
            if f.f_code.co_name == "_maybe_correct_literal_excerpts":
                cause = str(f.f_locals.get("correction_kind") or "excerpt_correction")
                break
    elif any("headroom" in n for n in fn_names):
        cause = "headroom"
    elif any("continuation" in n or "truncated" in n for n in fn_names):
        cause = "continuation"
    else:
        for f in frames:
            if f.f_code.co_name == "_invoke_api":
                if f.f_locals.get("correction_active"):
                    cause = "syntax_correction"
                elif int(f.f_locals.get("attempt", 0)) > 0:
                    cause = "retry"
                else:
                    cause = "initial"
                break

    if group_name is None or pass_name not in ("qodo", "expert", "adversarial") or cause is None:
        raise AssertionError(
            f"Unattributed wire call: group={group_name!r}, role={pass_name!r}, cause={cause!r}"
        )
    return group_name, pass_name, cause


@contextlib.contextmanager
def install_exact_request_attribution(*, leg_label: str | None = None):
    """Bind each child _L1Call created by build_grouped_l1_provider to its
    ReviewGroupScope name by object identity, and stamp loopback headers on the
    outgoing urllib.request.Request without modifying prompt or body bytes.
    `orig_open_url` runs `_InvocationSendGate.admit()` first, so rejected post-cancel
    attempts never open a socket connection.
    """
    orig_build_grouped = factories.build_grouped_l1_provider
    orig_build_l1 = factories.build_l1_provider
    orig_open_url = llm_invoke._open_url

    pending_group_names: deque[str] = deque()
    call_id_to_group: dict[int, str] = {}
    mu = threading.Lock()

    def wrapped_build_grouped(engine: str, group_specs: list[dict], **kwargs):
        with mu:
            for spec in group_specs:
                pending_group_names.append(str(spec["name"]))
        return orig_build_grouped(engine, group_specs, **kwargs)

    def wrapped_build_l1(*args, **kwargs):
        child_call = orig_build_l1(*args, **kwargs)
        with mu:
            if pending_group_names:
                gname = pending_group_names.popleft()
                call_id_to_group[id(child_call)] = gname
        return child_call

    def wrapped_open_url(req, *args, **kwargs):
        group_name, pass_name, cause = _extract_runtime_attribution(call_id_to_group)
        req.add_unredirected_header("X-Forge-Test-Group", group_name)
        req.add_unredirected_header("X-Forge-Test-Role", pass_name)
        req.add_unredirected_header("X-Forge-Test-Cause", cause)
        if leg_label is not None:
            req.add_unredirected_header("X-Forge-Test-Leg", leg_label)
        return orig_open_url(req, *args, **kwargs)

    with (
        patch.object(factories, "build_grouped_l1_provider", wrapped_build_grouped),
        patch.object(factories, "build_l1_provider", wrapped_build_l1),
        patch.object(llm_invoke, "_open_url", wrapped_open_url),
    ):
        yield call_id_to_group


class LocalMockOpenAIServer:
    """Loopback OpenAI chat/completions server reading authoritative headers."""

    def __init__(self, responder) -> None:
        self._responder = responder
        self.lock = threading.Lock()
        self.active_requests = 0
        self.peak_requests = 0
        self.active_groups: dict[str, int] = {}
        self.peak_groups = 0
        self.records: list[dict] = []
        self._t0 = time.monotonic()

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                prompt = payload["messages"][0]["content"]
                prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()

                group = self.headers.get("X-Forge-Test-Group")
                role = self.headers.get("X-Forge-Test-Role")
                cause = self.headers.get("X-Forge-Test-Cause")
                leg = self.headers.get("X-Forge-Test-Leg")
                assert group and role and cause, (
                    f"Missing attribution headers: group={group!r}, role={role!r}, cause={cause!r}"
                )

                with outer.lock:
                    seq = len(outer.records) + 1
                    outer.active_requests += 1
                    outer.peak_requests = max(outer.peak_requests, outer.active_requests)
                    outer.active_groups[group] = outer.active_groups.get(group, 0) + 1
                    outer.peak_groups = max(outer.peak_groups, len(outer.active_groups))
                    rec = {
                        "seq": seq,
                        "leg": leg,
                        "group": group,
                        "role": role,
                        "cause": cause,
                        "prompt_sha256": prompt_sha256,
                        "t_enter_mono": time.monotonic(),
                        "t_enter_ms": round((time.monotonic() - outer._t0) * 1000.0, 2),
                        "concurrent_groups_at_enter": len(outer.active_groups),
                        "concurrent_requests_at_enter": outer.active_requests,
                    }
                    outer.records.append(rec)

                try:
                    status_code, body_dict = outer._responder(group, role, cause, prompt)
                    encoded = json.dumps(body_dict).encode("utf-8")
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    with outer.lock:
                        rec["t_exit_mono"] = time.monotonic()
                        rec["t_exit_ms"] = round((time.monotonic() - outer._t0) * 1000.0, 2)
                        outer.active_requests -= 1
                        outer.active_groups[group] -= 1
                        if outer.active_groups[group] == 0:
                            del outer.active_groups[group]

        bind_host = socket.gethostbyname("localhost")
        self._httpd = ThreadingHTTPServer((bind_host, 0), Handler)
        self._httpd.daemon_threads = True
        self.host, self.port = self._httpd.server_address[:2]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return urlunsplit(("http", f"{self.host}:{self.port}", "/v1", "", ""))

    def __enter__(self) -> LocalMockOpenAIServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def openai_ok(content_obj: dict, in_tok: int = 60, out_tok: int = 30) -> tuple[int, dict]:
    return (
        200,
        {
            "choices": [
                {"index": 0, "message": {"content": json.dumps(content_obj)}, "finish_reason": "stop"}
            ],
            "usage": {
                "prompt_tokens": in_tok,
                "completion_tokens": out_tok,
                "prompt_tokens_details": {"cached_tokens": 12},
            },
        },
    )


def openai_raw_text(raw_text: str, *, finish_reason: str = "stop") -> tuple[int, dict]:
    return (
        200,
        {
            "choices": [{"index": 0, "message": {"content": raw_text}, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 15},
        },
    )


def wave1_six_outcome_response(
    group: str,
    role: str,
    cause: str,
    lines_by_group: dict[str, tuple[str, str, str]],
    *,
    timeout_hold_event: threading.Event | None = None,
    timeout_wait_s: float = 1.80,
) -> tuple[int, dict]:
    fname, l1, l2 = lines_by_group[group]
    valid_payload = openai_ok(
        {
            "findings": [],
            "code_excerpts": [{"file": fname, "start_line": 1, "end_line": 2, "content": f"{l1}\n{l2}"}],
        }
    )
    if cause == "continuation":
        cont_tail = (
            '], "code_excerpts": '
            + json.dumps([{"file": fname, "start_line": 1, "end_line": 2, "content": f"{l1}\n{l2}"}])
            + "}"
        )
        return openai_raw_text(cont_tail, finish_reason="stop")
    if cause != "initial":
        return valid_payload

    if group == "grp-alpha" and role == "qodo":
        if timeout_hold_event is not None:
            timeout_hold_event.wait(timeout=timeout_wait_s)
        else:
            time.sleep(timeout_wait_s)
        return openai_ok({"findings": [], "code_excerpts": []})
    if group == "grp-alpha" and role == "expert":
        return valid_payload
    if group == "grp-alpha" and role == "adversarial":
        return 500, {"error": {"message": "simulated upstream 500"}}
    if group == "grp-beta" and role == "qodo":
        return openai_ok({"findings": []})
    if group == "grp-beta" and role == "expert":
        return openai_ok(
            {
                "findings": [
                    {
                        "file": fname,
                        "line": 2,
                        "severity": "P2",
                        "description": "beta defect",
                        "excerpt": l2,
                    }
                ],
                "code_excerpts": [
                    {"file": fname, "start_line": 1, "end_line": 2, "content": "typo_1();\ntypo_2();"}
                ],
            }
        )
    if group == "grp-beta" and role == "adversarial":
        return openai_raw_text('{"findings": [', finish_reason="length")
    return valid_payload


def setup_four_group_cli_workspace(root: Path, *, include_shared_boundary: bool = False):
    root.mkdir(parents=True, exist_ok=True)
    gate = root / ".code-forge" / "gate.yaml"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate_cfg = {"verify": {"required_cycles": 1}}
    gate.write_text(yaml.safe_dump(gate_cfg), encoding="utf-8")
    registry = gate.parent / "test-tools.yaml"
    registry.write_text("tools: {}\n", encoding="utf-8")
    trust.record_trust(gate, gate_cfg, config_dir=root / "user-config" / "code-forge")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    subprocess.run(
        ["git", "add", ".code-forge/gate.yaml", ".code-forge/test-tools.yaml"], cwd=root, check=True
    )
    subprocess.run(["git", "commit", "-q", "-m", "trust gate.yaml"], cwd=root, check=True)

    file_defs = [
        ("alpha.c", "int alpha_op(int x) {", "    return x + 1; }"),
        ("beta.c", "int beta_op(int x) {", "    return x + 2; }"),
        ("gamma.c", "int gamma_op(int x) {", "    return x + 3; }"),
        ("delta.c", "int delta_op(int x) {", "    return x + 4; }"),
    ]
    if include_shared_boundary:
        file_defs.append(("boundary.c", "int shared_boundary(int x) {", "    return x * 2; }"))

    diffs = []
    names = []
    file_map = {}
    for fname, l1, l2 in file_defs:
        (root / fname).write_text(f"{l1}\n{l2}\n", encoding="utf-8")
        diffs.append(_c_file_diff(fname, l1, l2))
        names.append(fname)
        file_map[fname] = (l1, l2)

    if include_shared_boundary:
        groups = [
            SimpleNamespace(name="grp-alpha", passes=3, members=["alpha.c", "boundary.c"]),
            SimpleNamespace(name="grp-beta", passes=3, members=["beta.c", "boundary.c"]),
            SimpleNamespace(name="grp-gamma", passes=3, members=["gamma.c", "boundary.c"]),
            SimpleNamespace(name="grp-delta", passes=3, members=["delta.c"]),
        ]
    else:
        groups = [
            SimpleNamespace(name="grp-alpha", passes=3, members=["alpha.c"]),
            SimpleNamespace(name="grp-beta", passes=3, members=["beta.c"]),
            SimpleNamespace(name="grp-gamma", passes=3, members=["gamma.c"]),
            SimpleNamespace(name="grp-delta", passes=3, members=["delta.c"]),
        ]

    edges = [
        {
            "from": "alpha.c",
            "from_group": "grp-alpha",
            "to": "beta.c",
            "to_group": "grp-beta",
            "symbols": ["alpha_op", "beta_op"],
        }
    ]
    return names, "".join(diffs), groups, edges, file_map


def run_cli_review_inprocess(
    root: Path,
    monkeypatch,
    base_url: str,
    *,
    group_concurrency_env: str | None,
    serial_override: bool = False,
    include_shared_boundary: bool = False,
):
    names, full_diff, groups, edges, _fmap = setup_four_group_cli_workspace(
        root, include_shared_boundary=include_shared_boundary
    )
    monkeypatch.chdir(root)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(root.parent.resolve()))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "user-config"))
    monkeypatch.setenv("FORGE_PROJECT_DIR", str(root))
    # The nested review must use the four-group workspace's own policy.
    monkeypatch.delenv("FORGE_TEST_CONFIG_ROOT", raising=False)
    monkeypatch.setenv("FORGE_MOCK_API_KEY", "mock-key")
    if group_concurrency_env is None:
        monkeypatch.delenv("FORGE_L1_GROUP_CONCURRENCY", raising=False)
    else:
        monkeypatch.setenv("FORGE_L1_GROUP_CONCURRENCY", group_concurrency_env)
    if serial_override:
        monkeypatch.setenv("FORGE_L1_SERIAL", "1")
    else:
        monkeypatch.delenv("FORGE_L1_SERIAL", raising=False)

    backend = BackendConfig(
        name="local-mock",
        type="api",
        format="openai",
        base_url=base_url,
        model="mock-model",
        api_key_env="FORGE_MOCK_API_KEY",
        max_tokens=4096,
        stream=False,
    )
    resolved = ResolvedReview(
        source_files=[root / n for n in names],
        baseline_content=None,
        git_diff=full_diff,
        mode_hint="git",
    )
    monkeypatch.setattr("code_forge.outlet_resolver.resolve_outlet", lambda *_a, **_kw: "subprocess")
    monkeypatch.setattr("code_forge.backend.resolve_backend", lambda *_a, **_kw: backend)
    monkeypatch.setattr(cli, "_merge_user_into", lambda configs, _data: configs)
    monkeypatch.setattr(cli, "_check_backend_credentials", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "resolve_baseline", lambda *_a: resolved)
    monkeypatch.setattr(GraphTriageSource, "facts", lambda *_a: [])
    monkeypatch.setattr(GraphTriageSource, "snapshot_sha", lambda *_a: None)
    monkeypatch.setattr(RemovedSymbolReaders, "facts", lambda *_a: [])
    monkeypatch.setattr("code_forge.user_config.load_user_retry", dict)
    monkeypatch.setattr("code_forge.diff_grouping.max_prompt_tokens_from_gate_config", lambda _d: 1)
    monkeypatch.setattr(
        "code_forge.graph_triage._run_sem", lambda *_a: SemAcquisition("completed_empty")
    )
    monkeypatch.setattr(
        "code_forge.diff_grouping.group_diff",
        lambda *_a, **_kw: SimpleNamespace(groups=groups, cross_group_edges=edges),
    )
    monkeypatch.setattr(factories, "build_falsifier", lambda *_a, **_kw: StubFalsifier())
    monkeypatch.setattr(cli, "build_falsifier", lambda *_a, **_kw: StubFalsifier())
    monkeypatch.setattr(
        cli.sys,
        "argv",
        [
            "code-forge",
            "review",
            "--mode",
            "local",
            "--allow-main",
            "--backend",
            "local-mock",
            "--registry",
            ".code-forge/test-tools.yaml",
            "--max-total-rounds",
            "1",
        ],
    )

    with install_exact_request_attribution():
        exit_code = cli.main()

    state_doc = json.loads((root / ".code-forge" / "state.json").read_text(encoding="utf-8"))
    return exit_code, state_doc


class SpyTimeoutCircuitBreaker(TimeoutCircuitBreaker):
    """Spy wrapper recording every post-seed callback reaching the real breaker."""

    def __init__(self, threshold: int = 3) -> None:
        super().__init__(threshold=threshold)
        self.post_seed_calls: list[str] = []
        self._armed = False

    def arm_spy(self) -> None:
        self._armed = True

    def record_timeout(self) -> None:
        if self._armed:
            self.post_seed_calls.append("record_timeout")
        super().record_timeout()

    def record_success(self) -> None:
        if self._armed:
            self.post_seed_calls.append("record_success")
        super().record_success()

    def record_other_error(self) -> None:
        if self._armed:
            self.post_seed_calls.append("record_other_error")
        super().record_other_error()


def _breaker_group_specs():
    return [
        {
            "name": group,
            "resolved": ResolvedReview(
                [Path(f"{group}.c")], None, _c_file_diff(f"{group}.c", "int x;", "int y;"), "git"
            ),
            "post_image": "int x;\nint y;\n",
            "split_context": f"breaker-fixture:{group}",
        }
        for group in ("alpha", "beta", "gamma")
    ]


class TestGroupedApiConcurrencyAcceptance:
    def test_timeout_trip_returns_before_active_sibling_can_recover(self, monkeypatch):
        monkeypatch.setenv("FORGE_MOCK_API_KEY", "mock-key")
        monkeypatch.delenv("FORGE_L1_GROUP_CONCURRENCY", raising=False)
        monkeypatch.delenv("FORGE_L1_SERIAL", raising=False)
        beta_ready = threading.Event()
        beta_arrived = threading.Barrier(3, action=beta_ready.set, timeout=8)
        release_beta = threading.Event()
        coordinator_done = threading.Event()
        breaker_replayed = threading.Event()
        errors = []
        breaker_error = TimeoutBreaker("original timeout breaker failure")

        class TripsOnTimeout(TimeoutCircuitBreaker):
            def record_timeout(self):
                breaker_replayed.set()
                raise breaker_error

        def responder(group, role, cause, _prompt):
            if group == "beta" and cause == "initial":
                beta_arrived.wait()
                assert release_beta.wait(timeout=12)
                if role == "qodo":
                    return openai_raw_text('{"findings": [BROKEN_JSON]}')
            return openai_ok({"findings": [], "code_excerpts": []})

        native_invoke = llm_invoke.llm_invoke

        def invoke(prompt, *args, **kwargs):
            if "breaker-fixture:alpha" in prompt:
                assert beta_ready.wait(timeout=8)
                raise llm_invoke.LLMInvokeError("controlled timeout", is_timeout=True)
            return native_invoke(prompt, *args, **kwargs)

        monkeypatch.setattr(llm_invoke, "llm_invoke", invoke)
        existing_threads = set(threading.enumerate())
        with LocalMockOpenAIServer(responder) as server, install_exact_request_attribution():
            backend = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=server.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                stream=False,
                timeout_s=15,
            )
            provider = factories.build_grouped_l1_provider(
                "auto",
                _breaker_group_specs(),
                backend=backend,
                breaker=TripsOnTimeout(),
                max_attempts=2,
                initial_delay_s=0.01,
            )

            def coordinate():
                try:
                    provider()
                except TimeoutBreaker as exc:
                    errors.append(exc)
                finally:
                    coordinator_done.set()

            coordinator = threading.Thread(target=coordinate, daemon=True)
            coordinator.start()
            try:
                assert beta_ready.wait(timeout=8)
                assert breaker_replayed.wait(timeout=8)
                returned_before_beta = coordinator_done.wait(timeout=2)
                gate_closed_before_beta = provider._last_send_gate.snapshot()["cancelled"]
            finally:
                release_beta.set()
                coordinator.join(timeout=8)
                for worker in set(threading.enumerate()) - existing_threads:
                    if worker.name.startswith("forge-c1-"):
                        worker.join(timeout=8)
                        assert not worker.is_alive()

            assert not coordinator.is_alive()
            assert errors == [breaker_error]
            assert returned_before_beta and gate_closed_before_beta
            assert Counter((r["group"], r["cause"]) for r in server.records) == {("beta", "initial"): 3}
            assert provider._last_send_gate.snapshot()["post_cancel_admissions"] == 0

    def test_pretripped_truncation_preserves_serial_infra_without_sending(self, monkeypatch):
        from code_forge.state import PassOutcome, derive_pass_outcomes

        monkeypatch.setenv("FORGE_MOCK_API_KEY", "mock-key")
        monkeypatch.delenv("FORGE_L1_SERIAL", raising=False)
        results = []
        with LocalMockOpenAIServer(
            lambda *_: openai_ok({"findings": [], "code_excerpts": []})
        ) as server:
            backend = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=server.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                stream=False,
            )
            for concurrency in ("0", None):
                if concurrency is None:
                    monkeypatch.delenv("FORGE_L1_GROUP_CONCURRENCY")
                else:
                    monkeypatch.setenv("FORGE_L1_GROUP_CONCURRENCY", concurrency)
                breaker = TruncationBreaker(threshold=1)
                with pytest.raises(llm_invoke.TruncationBreakerError):
                    breaker.record_truncation()
                provider = factories.build_grouped_l1_provider(
                    "auto",
                    _breaker_group_specs(),
                    backend=backend,
                    continuation_breaker=breaker,
                    max_attempts=1,
                )
                for _ in range(2):
                    findings, excerpts, usage, _ = provider()
                    assert not excerpts and (
                        usage.input_tokens,
                        usage.output_tokens,
                        usage.cached_input_tokens,
                    ) == (0, 0, 0)
                    outcomes = derive_pass_outcomes(findings)
                    assert outcomes == dict.fromkeys(
                        ("qodo", "expert", "adversarial"), PassOutcome.ERROR
                    )
                    assert {row["kind"] for row in provider.host_captures} == {"truncated"}
                    results.append([(f.id, f.source, f.description) for f in findings])
                assert breaker.count == 1
            assert server.records == []
        assert len(results) == 4 and all(result == results[0] for result in results)

    def test_breaker_mutation_is_ordered_against_lease_seal(self):
        class CheckedTruncationBreaker(TruncationBreaker):
            def record_truncation(self):
                assert truncation_lease._lock.locked()
                super().record_truncation()

        class CheckedTimeoutBreaker(TimeoutCircuitBreaker):
            def record_timeout(self):
                assert timeout_lease._lock.locked()
                super().record_timeout()

        truncation = CheckedTruncationBreaker()
        timeout = CheckedTimeoutBreaker()
        truncation_lease = factories._InvocationTruncationLease(truncation)
        timeout_lease = factories._GroupBreakerLease(timeout, passthrough=True)

        truncation_lease.record_truncation()
        timeout_lease.record("record_timeout")
        truncation_lease.seal()
        timeout_lease.seal()
        truncation_lease.record_truncation()
        timeout_lease.record("record_timeout")
        assert truncation.count == truncation_lease.count == timeout.count == 1

    def test_lease_reads_and_check_are_ordered_against_seal_and_record(self):
        class CheckedTruncationBreaker(TruncationBreaker):
            def record_truncation(self):
                assert truncation_lease._lock.locked()
                super().record_truncation()

            @property
            def count(self):
                assert truncation_lease._lock.locked()
                return super().count

            @property
            def tripped(self):
                assert truncation_lease._lock.locked()
                return super().tripped

            def check_tripped(self):
                assert truncation_lease._lock.locked()
                super().check_tripped()

        truncation = CheckedTruncationBreaker(threshold=2)
        truncation_lease = factories._InvocationTruncationLease(truncation)

        assert truncation_lease.count == 0
        assert truncation_lease.tripped is False
        truncation_lease.check_tripped()
        truncation_lease.record_truncation()
        assert truncation_lease.count == 1
        assert truncation_lease.tripped is False
        truncation_lease.seal()
        assert truncation_lease.count == 1
        assert truncation_lease.tripped is False
        truncation_lease.check_tripped()
        truncation_lease.record_truncation()
        assert truncation_lease.count == 1

    def test_default_on_with_serial_opt_out_and_cli_fallback(self, tmp_path, monkeypatch):
        tpe_creations = 0
        orig_tpe = concurrent.futures.ThreadPoolExecutor

        def spy_tpe(*args, **kwargs):
            nonlocal tpe_creations
            tpe_creations += 1
            return orig_tpe(*args, **kwargs)

        monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", spy_tpe)

        group_files = {
            "grp-alpha": ("alpha.c", "int alpha_op(int x) {", "    return x + 1; }"),
            "grp-beta": ("beta.c", "int beta_op(int x) {", "    return x + 2; }"),
            "grp-gamma": ("gamma.c", "int gamma_op(int x) {", "    return x + 3; }"),
            "grp-delta": ("delta.c", "int delta_op(int x) {", "    return x + 4; }"),
        }

        def responder(group: str, _role: str, _cause: str, _prompt: str):
            fname, l1, l2 = group_files[group]
            return openai_ok(
                {
                    "findings": [],
                    "code_excerpts": [
                        {"file": fname, "start_line": 1, "end_line": 2, "content": f"{l1}\n{l2}"}
                    ],
                }
            )

        tpe_creations = 0
        with LocalMockOpenAIServer(responder) as srv_def:
            rc_def, _ = run_cli_review_inprocess(
                tmp_path / "def", monkeypatch, srv_def.base_url, group_concurrency_env="0"
            )
        assert rc_def == 4
        assert tpe_creations == 4
        assert srv_def.peak_groups == 1

        tpe_creations = 0
        with LocalMockOpenAIServer(responder) as srv_c1:
            rc_c1, _ = run_cli_review_inprocess(
                tmp_path / "c1", monkeypatch, srv_c1.base_url, group_concurrency_env=None
            )
        assert rc_c1 == 4
        assert tpe_creations == 0

        with LocalMockOpenAIServer(responder) as srv_ser:
            rc_ser, _ = run_cli_review_inprocess(
                tmp_path / "ser",
                monkeypatch,
                srv_ser.base_url,
                group_concurrency_env=None,
                serial_override=True,
            )
        assert rc_ser == 4
        assert srv_ser.peak_groups == 1 and srv_ser.peak_requests == 1

        cli_bk = BackendConfig("cli-mock", "cli", "cli-model", command=["false"])
        cli_specs = [
            {
                "name": gname,
                "resolved": ResolvedReview([Path(fn)], None, _c_file_diff(fn, l1, l2), "git"),
                "post_image": f"{l1}\n{l2}\n",
                "conventions_digest": "",
                "split_context": "",
            }
            for gname, (fn, l1, l2) in list(group_files.items())[:2]
        ]
        cli_active = 0
        cli_peak = 0

        def fake_cli(_prompt: str, *_a, **_kw):
            nonlocal cli_active, cli_peak
            cli_active += 1
            cli_peak = max(cli_peak, cli_active)
            try:
                return llm_invoke.LLMResult(
                    content=json.dumps(
                        {
                            "findings": [],
                            "code_excerpts": [
                                {
                                    "file": "alpha.c",
                                    "start_line": 1,
                                    "end_line": 1,
                                    "content": "int alpha_op(int x) {",
                                }
                            ],
                        }
                    ),
                    usage=llm_invoke.Usage(),
                    duration_s=0.0,
                )
            finally:
                cli_active -= 1

        monkeypatch.delenv("FORGE_L1_GROUP_CONCURRENCY", raising=False)
        monkeypatch.setattr(llm_invoke, "_invoke_cli", fake_cli)
        factories.build_grouped_l1_provider("auto", cli_specs, backend=cli_bk, max_attempts=1)()
        assert cli_peak == 1

    def test_real_cli_6way_barrier_concurrency_and_declaration_order_merge(self, tmp_path, monkeypatch):
        primary_file = {
            "grp-alpha": ("alpha.c", "int alpha_op(int x) {", "    return x + 1; }"),
            "grp-beta": ("beta.c", "int beta_op(int x) {", "    return x + 2; }"),
            "grp-gamma": ("gamma.c", "int gamma_op(int x) {", "    return x + 3; }"),
            "grp-delta": ("delta.c", "int delta_op(int x) {", "    return x + 4; }"),
        }
        boundary_lines = ("int shared_boundary(int x) {", "    return x * 2; }")

        def build_payload(group: str, role: str):
            fname, l1, l2 = primary_file[group]
            excerpts = [{"file": fname, "start_line": 1, "end_line": 2, "content": f"{l1}\n{l2}"}]
            if group in ("grp-alpha", "grp-beta", "grp-gamma"):
                excerpts.append(
                    {
                        "file": "boundary.c",
                        "start_line": 1,
                        "end_line": 2,
                        "content": f"{boundary_lines[0]}\n{boundary_lines[1]}",
                    }
                )

            if group == "grp-alpha" and role == "qodo":
                return openai_ok(
                    {
                        "findings": [
                            {
                                "file": "boundary.c",
                                "line": 2,
                                "severity": "P1",
                                "description": "claim A: signed overflow on x * 2",
                                "excerpt": boundary_lines[1],
                            }
                        ],
                        "code_excerpts": excerpts,
                    }
                )
            if group == "grp-beta" and role == "qodo":
                return openai_ok(
                    {
                        "findings": [
                            {
                                "file": "boundary.c",
                                "line": 2,
                                "severity": "P1",
                                "description": "claim B: negative input shifts sign domain on x * 2",
                                "excerpt": boundary_lines[1],
                            }
                        ],
                        "code_excerpts": excerpts,
                    }
                )
            if group == "grp-beta" and role == "adversarial":
                return openai_ok(
                    {
                        "findings": [
                            {
                                "file": "beta.c",
                                "line": 2,
                                "severity": "P2",
                                "description": "untrusted diagnostic candidate in grp-beta",
                                "excerpt": l2,
                            }
                        ],
                        "code_excerpts": [
                            {
                                "file": "beta.c",
                                "start_line": 1,
                                "end_line": 5,
                                "content": "invented_line();",
                            }
                        ],
                    }
                )
            if group == "grp-gamma" and role == "qodo":
                return openai_ok(
                    {
                        "findings": [
                            {
                                "file": "boundary.c",
                                "line": 2,
                                "severity": "P1",
                                "description": "claim A: signed overflow on x * 2",
                                "excerpt": boundary_lines[1],
                            }
                        ],
                        "code_excerpts": excerpts,
                    }
                )
            if group == "grp-delta" and role == "expert":
                return openai_ok(
                    {
                        "findings": [
                            {
                                "file": "delta.c",
                                "line": 2,
                                "severity": "P2",
                                "description": "claim D: unchecked addition in delta_op",
                                "excerpt": l2,
                            }
                        ],
                        "code_excerpts": excerpts,
                    }
                )
            return openai_ok({"findings": [], "code_excerpts": excerpts})

        serial_barriers = {g: threading.Barrier(3, timeout=5.0) for g in primary_file}

        def serial_responder(group: str, role: str, _cause: str, _prompt: str):
            serial_barriers[group].wait()
            return build_payload(group, role)

        with LocalMockOpenAIServer(serial_responder) as srv_serial:
            rc_s, state_s = run_cli_review_inprocess(
                tmp_path / "cli_serial",
                monkeypatch,
                srv_serial.base_url,
                group_concurrency_env="0",
                include_shared_boundary=True,
            )

        wave1_barrier = threading.Barrier(6, timeout=5.0)
        wave2_barrier = threading.Barrier(6, timeout=5.0)

        def parallel_responder(group: str, role: str, _cause: str, _prompt: str):
            if group in ("grp-alpha", "grp-beta"):
                wave1_barrier.wait()
                if group == "grp-alpha":
                    time.sleep(0.08)
            else:
                wave2_barrier.wait()
                if group == "grp-gamma":
                    time.sleep(0.08)
            return build_payload(group, role)

        with LocalMockOpenAIServer(parallel_responder) as srv_parallel:
            rc_p, state_p = run_cli_review_inprocess(
                tmp_path / "cli_parallel",
                monkeypatch,
                srv_parallel.base_url,
                group_concurrency_env=None,
                include_shared_boundary=True,
            )

        assert rc_s == rc_p
        assert srv_serial.peak_groups == 1 and srv_serial.peak_requests == 3
        assert srv_parallel.peak_groups == 2 and srv_parallel.peak_requests == 6
        assert len(srv_serial.records) == len(srv_parallel.records) == 12

        max_beta_exit = max(r["t_exit_ms"] for r in srv_parallel.records if r["group"] == "grp-beta")
        min_alpha_exit = min(r["t_exit_ms"] for r in srv_parallel.records if r["group"] == "grp-alpha")
        max_delta_exit = max(r["t_exit_ms"] for r in srv_parallel.records if r["group"] == "grp-delta")
        min_gamma_exit = min(r["t_exit_ms"] for r in srv_parallel.records if r["group"] == "grp-gamma")
        assert max_beta_exit < min_alpha_exit
        assert max_delta_exit < min_gamma_exit

        s_prompts = sorted(
            (r["group"], r["role"], r["cause"], r["prompt_sha256"]) for r in srv_serial.records
        )
        p_prompts = sorted(
            (r["group"], r["role"], r["cause"], r["prompt_sha256"]) for r in srv_parallel.records
        )
        assert s_prompts == p_prompts

        proj_s = [
            (f["id"], f["fingerprint"], f["source"], f["file"], f["description"])
            for f in state_s["findings"]
        ]
        proj_p = [
            (f["id"], f["fingerprint"], f["source"], f["file"], f["description"])
            for f in state_p["findings"]
        ]
        assert proj_s == proj_p

        l1_rows = [row for row in proj_p if row[2] == "L1"]
        assert len(l1_rows) == 3
        assert l1_rows[0][0].endswith("-slice-group1") and "claim A" in l1_rows[0][4]
        assert l1_rows[1][0].endswith("-slice-group2") and "claim B" in l1_rows[1][4]
        assert l1_rows[0][1] == l1_rows[1][1]
        assert l1_rows[2][0].endswith("-slice-group4") and "claim D" in l1_rows[2][4]
        assert any(row[2] == "UNTRUSTED" and "grp-beta" in row[4] for row in proj_p)

    def test_attribution_distinguishes_byte_identical_prompts_across_groups(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FORGE_MOCK_API_KEY", "mock-key")
        same_diff = _c_file_diff("same.c", "int same(int x) {", "    return x; }")
        identical_specs = [
            {
                "name": gname,
                "resolved": ResolvedReview([Path("same.c")], None, same_diff, "git"),
                "post_image": "int same(int x) {\n    return x; }\n",
                "conventions_digest": "",
                "split_context": "",
            }
            for gname in ("grp-identical-1", "grp-identical-2")
        ]
        barrier6 = threading.Barrier(6, timeout=5.0)

        def responder(_group: str, _role: str, _cause: str, _prompt: str):
            barrier6.wait()
            return openai_ok(
                {
                    "findings": [],
                    "code_excerpts": [
                        {
                            "file": "same.c",
                            "start_line": 1,
                            "end_line": 2,
                            "content": "int same(int x) {\n    return x; }",
                        }
                    ],
                }
            )

        with LocalMockOpenAIServer(responder) as srv, install_exact_request_attribution():
            bk = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=srv.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                max_tokens=4096,
                stream=False,
            )
            factories.build_grouped_l1_provider(
                "auto", identical_specs, backend=bk, max_attempts=1, group_concurrency=True
            )()

        assert srv.peak_groups == 2 and srv.peak_requests == 6
        qodo_shas = [r["prompt_sha256"] for r in srv.records if r["role"] == "qodo"]
        assert len(qodo_shas) == 2 and qodo_shas[0] == qodo_shas[1]
        assert Counter(r["group"] for r in srv.records) == {
            "grp-identical-1": 3,
            "grp-identical-2": 3,
        }

    def test_real_sigint_to_cli_coordinator_stops_new_groups_and_exits_promptly(self, tmp_path):
        six_inflight = threading.Event()
        release_sockets = threading.Event()

        def hold_responder(_group: str, _role: str, _cause: str, _prompt: str):
            with srv.lock:
                if srv.active_requests == 6 and srv.peak_groups == 2:
                    six_inflight.set()
            release_sockets.wait(timeout=15.0)
            return openai_ok(
                {
                    "findings": [],
                    "code_excerpts": [
                        {
                            "file": "alpha.c",
                            "start_line": 1,
                            "end_line": 1,
                            "content": "int alpha_op(int x) {",
                        }
                    ],
                }
            )

        with LocalMockOpenAIServer(hold_responder) as srv:
            ws = tmp_path / "sigint_ws"
            names, full_diff, _groups, edges, _fmap = setup_four_group_cli_workspace(ws)
            child_driver = tmp_path / "run_cli_sigint_child.py"
            repo_root = Path(__file__).resolve().parents[1]
            child_driver.write_text(
                textwrap.dedent(
                    f"""
                    import sys
                    from pathlib import Path
                    from types import SimpleNamespace
                    sys.path.insert(0, {str(repo_root / "src")!r})
                    sys.path.insert(0, {str(repo_root)!r})
                    from code_forge import backend as B, cli, diff_grouping, factories, graph_triage, outlet_resolver, user_config
                    from code_forge.baseline import ResolvedReview
                    from code_forge.context_sources import GraphTriageSource, RemovedSymbolReaders
                    from code_forge.falsify import StubFalsifier
                    from code_forge.graph_triage import SemAcquisition
                    from tests.test_grouped_api_concurrency import install_exact_request_attribution

                    root = Path({str(ws)!r})
                    names = {names!r}
                    full_diff = {full_diff!r}
                    edges = {edges!r}
                    groups = [
                        SimpleNamespace(name="grp-alpha", passes=3, members=["alpha.c"]),
                        SimpleNamespace(name="grp-beta", passes=3, members=["beta.c"]),
                        SimpleNamespace(name="grp-gamma", passes=3, members=["gamma.c"]),
                        SimpleNamespace(name="grp-delta", passes=3, members=["delta.c"]),
                    ]
                    bk = B.BackendConfig(
                        name="local-mock",
                        type="api",
                        format="openai",
                        base_url={srv.base_url!r},
                        model="mock-model",
                        api_key_env="FORGE_MOCK_API_KEY",
                        max_tokens=4096,
                        stream=False,
                    )
                    resolved = ResolvedReview([root / n for n in names], None, full_diff, "git")
                    outlet_resolver.resolve_outlet = lambda *_a, **_kw: "subprocess"
                    B.resolve_backend = lambda *_a, **_kw: bk
                    cli._merge_user_into = lambda configs, _d: configs
                    cli._check_backend_credentials = lambda *_a, **_kw: None
                    cli.resolve_baseline = lambda *_a: resolved
                    GraphTriageSource.facts = lambda *_a: []
                    GraphTriageSource.snapshot_sha = lambda *_a: None
                    RemovedSymbolReaders.facts = lambda *_a: []
                    user_config.load_user_retry = dict
                    diff_grouping.max_prompt_tokens_from_gate_config = lambda _d: 1
                    graph_triage._run_sem = lambda *_a: SemAcquisition("completed_empty")
                    diff_grouping.group_diff = lambda *_a, **_kw: SimpleNamespace(groups=groups, cross_group_edges=edges)
                    factories.build_falsifier = lambda *_a, **_kw: StubFalsifier()
                    cli.build_falsifier = lambda *_a, **_kw: StubFalsifier()
                    sys.argv = [
                        "code-forge",
                        "review",
                        "--mode",
                        "local",
                        "--allow-main",
                        "--backend",
                        "local-mock",
                        "--registry",
                        ".code-forge/test-tools.yaml",
                        "--max-total-rounds",
                        "1",
                    ]
                    with install_exact_request_attribution():
                        raise SystemExit(cli.main())
                    """
                ),
                encoding="utf-8",
            )

            env = dict(os.environ)
            env["FORGE_L1_GROUP_CONCURRENCY"] = "1"
            env.pop("FORGE_L1_SERIAL", None)
            env.pop("FORGE_TEST_CONFIG_ROOT", None)
            env["FORGE_MOCK_API_KEY"] = "mock-key"
            env["GIT_CEILING_DIRECTORIES"] = str(tmp_path.resolve())
            env["XDG_CONFIG_HOME"] = str(ws / "user-config")
            env["FORGE_PROJECT_DIR"] = str(ws)

            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", str(child_driver)],
                cwd=str(ws),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                if not six_inflight.wait(timeout=10.0):
                    if proc.poll() is None:
                        proc.kill()
                    out_s, err_s = proc.communicate(timeout=2.0)
                    pytest.fail(
                        f"2 groups / 6 passes did not reach mock server "
                        f"(exit={proc.returncode}):\nstdout:\n{out_s}\nstderr:\n{err_s}"
                    )
                t_sig = time.monotonic()
                os.kill(proc.pid, signal.SIGINT)
                out_s, err_s = proc.communicate(timeout=2.0)
                exit_elapsed_s = time.monotonic() - t_sig
            finally:
                release_sockets.set()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

        dispatched_groups = Counter(r["group"] for r in srv.records)
        assert proc.returncode == 130, (proc.returncode, out_s, err_s)
        assert "code-forge: interrupted" in err_s
        assert "Traceback" not in err_s
        assert exit_elapsed_s < 2.0
        assert srv.peak_groups == 2 and srv.peak_requests == 6
        assert dispatched_groups == {"grp-alpha": 3, "grp-beta": 3}
        assert dispatched_groups["grp-gamma"] == 0 and dispatched_groups["grp-delta"] == 0

    def test_same_process_sigint_unwind_with_uncancelled_positive_control(self, monkeypatch):
        monkeypatch.setenv("FORGE_MOCK_API_KEY", "mock-key")
        monkeypatch.setenv("FORGE_L1_GROUP_CONCURRENCY", "1")
        monkeypatch.delenv("FORGE_L1_SERIAL", raising=False)

        lines_by_group = {
            "grp-alpha": ("alpha.c", "int alpha_op(int x) {", "    return x + 1; }"),
            "grp-beta": ("beta.c", "int beta_op(int x) {", "    return x + 2; }"),
            "grp-gamma": ("gamma.c", "int gamma_op(int x) {", "    return x + 3; }"),
            "grp-delta": ("delta.c", "int delta_op(int x) {", "    return x + 4; }"),
        }
        group_specs = [
            {
                "name": gname,
                "resolved": ResolvedReview([Path(fname)], None, _c_file_diff(fname, l1, l2), "git"),
                "post_image": f"{l1}\n{l2}\n",
                "conventions_digest": "",
                "split_context": "",
            }
            for gname, (fname, l1, l2) in lines_by_group.items()
        ]

        pos_allowance = _ExcerptCorrectionAllowance(slots=2)
        pos_breaker = SpyTimeoutCircuitBreaker(threshold=5)
        pos_breaker.arm_spy()
        pos_trunc = TruncationBreaker(threshold=5)

        def pos_responder(group: str, role: str, cause: str, _prompt: str):
            return wave1_six_outcome_response(group, role, cause, lines_by_group, timeout_wait_s=1.75)

        with LocalMockOpenAIServer(pos_responder) as srv_pos, install_exact_request_attribution():
            bk_pos = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=srv_pos.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                max_tokens=4096,
                stream=False,
                timeout_s=1.5,
            )
            factories.build_grouped_l1_provider(
                "auto",
                group_specs[:2],
                backend=bk_pos,
                max_attempts=2,
                initial_delay_s=0.01,
                excerpt_allowance=pos_allowance,
                breaker=pos_breaker,
                continuation_breaker=pos_trunc,
                group_concurrency=True,
            )()

        pos_derived_causes = {r["cause"] for r in srv_pos.records if r["cause"] != "initial"}
        assert pos_derived_causes == {
            "retry",
            "missing_excerpt_repair",
            "literal-excerpt-correction",
            "continuation",
        }
        assert len(srv_pos.records) == 10
        assert pos_allowance._slots == 1
        assert pos_trunc.count == 1
        assert "record_timeout" in pos_breaker.post_seed_calls

        cancel_allowance = _ExcerptCorrectionAllowance(slots=2)
        real_breaker = SpyTimeoutCircuitBreaker(threshold=3)
        real_breaker.record_timeout()
        assert real_breaker.count == 1
        real_breaker.arm_spy()

        real_trunc_breaker = TruncationBreaker(threshold=2)
        real_trunc_breaker.record_truncation()
        assert real_trunc_breaker.count == 1 and not real_trunc_breaker.tripped

        six_inflight = threading.Event()
        coordinator_unwound = threading.Event()
        release_after_unwind = threading.Event()
        release_timeout_hold = threading.Event()

        def cancelled_responder(group: str, role: str, cause: str, _prompt: str):
            with srv.lock:
                if srv.active_requests == 6 and srv.peak_groups == 2:
                    six_inflight.set()
            assert release_after_unwind.wait(timeout=10.0)
            assert coordinator_unwound.is_set()
            return wave1_six_outcome_response(
                group,
                role,
                cause,
                lines_by_group,
                timeout_hold_event=release_timeout_hold,
                timeout_wait_s=1.80,
            )

        baseline_threads = set(threading.enumerate())
        main_tid = threading.get_ident()

        def sigint_sender() -> None:
            assert six_inflight.wait(timeout=5.0)
            signal.pthread_kill(main_tid, signal.SIGINT)

        with LocalMockOpenAIServer(cancelled_responder) as srv, install_exact_request_attribution():
            bk = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=srv.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                max_tokens=4096,
                stream=False,
                timeout_s=1.5,
            )
            grouped_provider = factories.build_grouped_l1_provider(
                "auto",
                group_specs,
                backend=bk,
                max_attempts=2,
                initial_delay_s=0.01,
                excerpt_allowance=cancel_allowance,
                breaker=real_breaker,
                continuation_breaker=real_trunc_breaker,
                group_concurrency=True,
            )

            sig_thread = threading.Thread(target=sigint_sender, daemon=True)
            prev_handler = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, signal.default_int_handler)
            try:
                sig_thread.start()
                with pytest.raises(KeyboardInterrupt):
                    grouped_provider()
                coordinator_unwound.set()
            finally:
                signal.signal(signal.SIGINT, prev_handler)
                sig_thread.join(timeout=2.0)

            assert srv.active_requests == 6
            c1_threads = [
                t
                for t in threading.enumerate()
                if t not in baseline_threads and t.name.startswith("forge-c1-")
            ]
            assert len(c1_threads) >= 2

            release_after_unwind.set()
            for t in c1_threads:
                t.join(timeout=5.0)
                assert not t.is_alive(), f"Worker thread did not drain: {t.name}"
            release_timeout_hold.set()

            deadline = time.monotonic() + 2.0
            while srv.active_requests > 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert srv.active_requests == 0

        gate_snap = grouped_provider._last_send_gate.snapshot()
        assert gate_snap["cancelled"] is True
        assert gate_snap["admitted_at_cancel"] == 6
        assert gate_snap["admitted_count"] == 6
        assert gate_snap["post_cancel_admissions"] == 0

        assert len(srv.records) == 6
        assert [r for r in srv.records if r["cause"] != "initial"] == []
        dispatched = Counter(r["group"] for r in srv.records)
        assert dispatched == {"grp-alpha": 3, "grp-beta": 3}
        assert dispatched["grp-gamma"] == 0 and dispatched["grp-delta"] == 0

        assert real_breaker.count == 1
        assert real_breaker.post_seed_calls == []
        assert real_trunc_breaker.count == 1
        assert not real_trunc_breaker.tripped
        assert cancel_allowance._slots == 2

    def test_invalid_json_syntax_correction_and_send_gate_lock_ordering_controls(self, monkeypatch):
        monkeypatch.setenv("FORGE_MOCK_API_KEY", "mock-key")
        lines_by_group = {
            "grp-alpha": ("alpha.c", "int alpha_op(int x) {", "    return x + 1; }"),
            "grp-beta": ("beta.c", "int beta_op(int x) {", "    return x + 2; }"),
            "grp-gamma": ("gamma.c", "int gamma_op(int x) {", "    return x + 3; }"),
            "grp-delta": ("delta.c", "int delta_op(int x) {", "    return x + 4; }"),
        }
        group_specs = [
            {
                "name": gname,
                "resolved": ResolvedReview([Path(fname)], None, _c_file_diff(fname, l1, l2), "git"),
                "post_image": f"{l1}\n{l2}\n",
                "conventions_digest": "",
                "split_context": "",
            }
            for gname, (fname, l1, l2) in lines_by_group.items()
        ]

        def invalid_json_responder_factory(*, wait_event: threading.Event | None = None, on_enter=None):
            def responder(group: str, role: str, cause: str, _prompt: str):
                if on_enter is not None:
                    on_enter()
                if wait_event is not None:
                    assert wait_event.wait(timeout=10.0)
                fname, l1, l2 = lines_by_group[group]
                if group == "grp-alpha" and role == "qodo" and cause == "initial":
                    return openai_raw_text(
                        '{"findings": [{"file": "alpha.c", BROKEN_JSON}]}', finish_reason="stop"
                    )
                return openai_ok(
                    {
                        "findings": [],
                        "code_excerpts": [
                            {"file": fname, "start_line": 1, "end_line": 2, "content": f"{l1}\n{l2}"}
                        ],
                    }
                )

            return responder

        with (
            LocalMockOpenAIServer(invalid_json_responder_factory()) as srv_pos,
            install_exact_request_attribution(),
        ):
            bk_pos = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=srv_pos.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                max_tokens=4096,
                stream=False,
            )
            factories.build_grouped_l1_provider(
                "auto",
                group_specs[:2],
                backend=bk_pos,
                max_attempts=2,
                initial_delay_s=0.01,
                group_concurrency=True,
            )()
        assert [
            (r["group"], r["role"], r["cause"]) for r in srv_pos.records if r["cause"] != "initial"
        ] == [("grp-alpha", "qodo", "syntax_correction")]
        assert len(srv_pos.records) == 7

        six_in = threading.Event()
        rel = threading.Event()
        spy_cb = SpyTimeoutCircuitBreaker(threshold=3)
        spy_cb.record_timeout()
        spy_cb.arm_spy()
        spy_tb = TruncationBreaker(threshold=2)
        spy_tb.record_truncation()

        def _note_enter():
            with srv_can.lock:
                if srv_can.active_requests == 6 and srv_can.peak_groups == 2:
                    six_in.set()

        base_threads = set(threading.enumerate())
        main_tid = threading.get_ident()
        with (
            LocalMockOpenAIServer(
                invalid_json_responder_factory(wait_event=rel, on_enter=_note_enter)
            ) as srv_can,
            install_exact_request_attribution(),
        ):
            bk_can = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=srv_can.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                max_tokens=4096,
                stream=False,
            )
            gp_can = factories.build_grouped_l1_provider(
                "auto",
                group_specs,
                backend=bk_can,
                max_attempts=2,
                initial_delay_s=0.01,
                breaker=spy_cb,
                continuation_breaker=spy_tb,
                group_concurrency=True,
            )

            def _send_sig():
                assert six_in.wait(timeout=5.0)
                signal.pthread_kill(main_tid, signal.SIGINT)

            st = threading.Thread(target=_send_sig, daemon=True)
            prev = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, signal.default_int_handler)
            try:
                st.start()
                with pytest.raises(KeyboardInterrupt):
                    gp_can()
            finally:
                signal.signal(signal.SIGINT, prev)
                st.join(timeout=2.0)

            c1_threads = [
                t
                for t in threading.enumerate()
                if t not in base_threads and t.name.startswith("forge-c1-")
            ]
            rel.set()
            for t in c1_threads:
                t.join(timeout=5.0)
                assert not t.is_alive()

        assert len(srv_can.records) == 6
        assert [r for r in srv_can.records if r["cause"] != "initial"] == []
        assert Counter(r["group"] for r in srv_can.records) == {"grp-alpha": 3, "grp-beta": 3}
        assert spy_cb.count == 1 and spy_cb.post_seed_calls == []
        assert spy_tb.count == 1 and not spy_tb.tripped
        assert gp_can._last_send_gate.snapshot()["post_cancel_admissions"] == 0

        gate = _InvocationSendGate()
        assert gate.admit() == 1
        assert not gate._lock.locked()
        start_gun = threading.Barrier(9, timeout=5.0)
        tickets: list[int] = []
        tickets_mu = threading.Lock()

        def _racer():
            start_gun.wait()
            for _ in range(200):
                try:
                    tkt = gate.admit()
                    with tickets_mu:
                        tickets.append(tkt)
                except InvocationCancelledError:
                    return

        racers = [threading.Thread(target=_racer, daemon=True) for _ in range(8)]
        for r_t in racers:
            r_t.start()
        start_gun.wait()
        time.sleep(0.001)
        at_cancel = gate.cancel()
        for r_t in racers:
            r_t.join(timeout=2.0)
        snap = gate.snapshot()
        assert snap["admitted_at_cancel"] == at_cancel
        assert snap["admitted_count"] == at_cancel
        assert snap["post_cancel_admissions"] == 0
        assert max(tickets, default=1) <= at_cancel

    def test_documented_fault_divergences_allowance_and_breakers(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FORGE_MOCK_API_KEY", "mock-key")
        lines_by_group = {
            "grp-alpha": ("alpha.c", "int alpha_op(int x) {", "    return x + 1; }"),
            "grp-beta": ("beta.c", "int beta_op(int x) {", "    return x + 2; }"),
            "grp-gamma": ("gamma.c", "int gamma_op(int x) {", "    return x + 3; }"),
            "grp-delta": ("delta.c", "int delta_op(int x) {", "    return x + 4; }"),
        }
        group_specs = [
            {
                "name": gname,
                "resolved": ResolvedReview([Path(fname)], None, _c_file_diff(fname, l1, l2), "git"),
                "post_image": f"{l1}\n{l2}\n",
                "conventions_digest": "",
                "split_context": "",
            }
            for gname, (fname, l1, l2) in lines_by_group.items()
        ]

        def make_allowance_responder(parallel_wave: bool):
            bar = threading.Barrier(6, timeout=5.0) if parallel_wave else None

            def responder(group: str, role: str, cause: str, _prompt: str):
                fname, l1, l2 = lines_by_group[group]
                if bar is not None and cause == "initial":
                    bar.wait()
                    if group == "grp-alpha":
                        time.sleep(0.08)
                if cause == "literal-excerpt-correction":
                    return openai_ok(
                        {
                            "findings": [
                                {
                                    "file": fname,
                                    "line": 2,
                                    "severity": "P2",
                                    "description": f"bug {group}",
                                    "excerpt": l2,
                                }
                            ],
                            "code_excerpts": [
                                {"file": fname, "start_line": 1, "end_line": 2, "content": f"{l1}\n{l2}"}
                            ],
                        }
                    )
                if group in ("grp-alpha", "grp-beta") and role == "expert":
                    return openai_ok(
                        {
                            "findings": [
                                {
                                    "file": fname,
                                    "line": 2,
                                    "severity": "P2",
                                    "description": f"bug {group}",
                                    "excerpt": l2,
                                }
                            ],
                            "code_excerpts": [
                                {
                                    "file": fname,
                                    "start_line": 1,
                                    "end_line": 2,
                                    "content": "typo_line_1();\ntypo_line_2();",
                                }
                            ],
                        }
                    )
                return openai_ok(
                    {
                        "findings": [],
                        "code_excerpts": [
                            {"file": fname, "start_line": 1, "end_line": 2, "content": f"{l1}\n{l2}"}
                        ],
                    }
                )

            return responder

        with (
            LocalMockOpenAIServer(make_allowance_responder(False)) as srv_as,
            install_exact_request_attribution(),
        ):
            bk_s = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=srv_as.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                max_tokens=4096,
                stream=False,
            )
            factories.build_grouped_l1_provider(
                "auto",
                group_specs[:2],
                backend=bk_s,
                max_attempts=1,
                excerpt_allowance=_ExcerptCorrectionAllowance(slots=1),
                group_concurrency=False,
            )()
        with (
            LocalMockOpenAIServer(make_allowance_responder(True)) as srv_ap,
            install_exact_request_attribution(),
        ):
            bk_p = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=srv_ap.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                max_tokens=4096,
                stream=False,
            )
            factories.build_grouped_l1_provider(
                "auto",
                group_specs[:2],
                backend=bk_p,
                max_attempts=1,
                excerpt_allowance=_ExcerptCorrectionAllowance(slots=1),
                group_concurrency=True,
            )()

        corr_s = [(r["group"], r["role"], r["cause"]) for r in srv_as.records if r["cause"] != "initial"]
        corr_p = [(r["group"], r["role"], r["cause"]) for r in srv_ap.records if r["cause"] != "initial"]
        assert corr_s == [("grp-alpha", "expert", "literal-excerpt-correction")]
        assert corr_p == [("grp-beta", "expert", "literal-excerpt-correction")]

        def make_trunc_responder(parallel_wave: bool):
            bar = threading.Barrier(6, timeout=5.0) if parallel_wave else None

            def responder(group: str, role: str, cause: str, _prompt: str):
                fname, l1, l2 = lines_by_group[group]
                if bar is not None and cause == "initial":
                    bar.wait()
                    if group == "grp-alpha":
                        time.sleep(0.08)
                if group == "grp-alpha" and role == "qodo":
                    return (
                        200,
                        {
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"content": '{"findings": ['},
                                    "finish_reason": "length",
                                }
                            ],
                            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                        },
                    )
                return openai_ok(
                    {
                        "findings": [],
                        "code_excerpts": [
                            {"file": fname, "start_line": 1, "end_line": 2, "content": f"{l1}\n{l2}"}
                        ],
                    }
                )

            return responder

        with (
            LocalMockOpenAIServer(make_trunc_responder(False)) as srv_tbs,
            install_exact_request_attribution(),
        ):
            bk_tbs = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=srv_tbs.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                max_tokens=4096,
                stream=False,
            )
            tb_s = TruncationBreaker(threshold=2)
            factories.build_grouped_l1_provider(
                "auto",
                group_specs,
                backend=bk_tbs,
                max_attempts=1,
                continuation_breaker=tb_s,
                group_concurrency=False,
            )()
        with (
            LocalMockOpenAIServer(make_trunc_responder(True)) as srv_tbp,
            install_exact_request_attribution(),
        ):
            bk_tbp = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=srv_tbp.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                max_tokens=4096,
                stream=False,
            )
            tb_p = TruncationBreaker(threshold=2)
            factories.build_grouped_l1_provider(
                "auto",
                group_specs,
                backend=bk_tbp,
                max_attempts=1,
                continuation_breaker=tb_p,
                group_concurrency=True,
            )()

        c_tbs = Counter(r["group"] for r in srv_tbs.records)
        c_tbp = Counter(r["group"] for r in srv_tbp.records)
        assert tb_s.tripped and tb_p.tripped
        assert c_tbs["grp-beta"] == 0 and c_tbp["grp-beta"] == 3
        assert c_tbp["grp-gamma"] == 0 and c_tbp["grp-delta"] == 0

        bar_to = threading.Barrier(6, timeout=5.0)

        def timeout_responder(group: str, _role: str, _cause: str, _prompt: str):
            fname, l1, l2 = lines_by_group[group]
            bar_to.wait()
            if group == "grp-alpha":
                time.sleep(0.20)
                return openai_ok({"findings": [], "code_excerpts": []})
            return openai_ok(
                {
                    "findings": [],
                    "code_excerpts": [
                        {"file": fname, "start_line": 1, "end_line": 2, "content": f"{l1}\n{l2}"}
                    ],
                }
            )

        with LocalMockOpenAIServer(timeout_responder) as srv_top, install_exact_request_attribution():
            bk_top = BackendConfig(
                "local-mock",
                "api",
                "mock",
                format="openai",
                base_url=srv_top.base_url,
                api_key_env="FORGE_MOCK_API_KEY",
                max_tokens=4096,
                stream=False,
                timeout_s=0.06,
            )
            cb_p = TimeoutCircuitBreaker(threshold=3)
            tripped_to = False
            try:
                factories.build_grouped_l1_provider(
                    "auto",
                    group_specs,
                    backend=bk_top,
                    max_attempts=1,
                    breaker=cb_p,
                    group_concurrency=True,
                )()
            except TimeoutBreaker:
                tripped_to = True

        c_top = Counter(r["group"] for r in srv_top.records)
        assert tripped_to is True
        assert c_top == {"grp-alpha": 3, "grp-beta": 3}
        assert c_top["grp-gamma"] == 0 and c_top["grp-delta"] == 0


def _observe_second_window_outcome(monkeypatch, event):
    """Observe actual queue publication, not scheduler-dependent sleep."""
    from code_forge import review_scheduler

    original = review_scheduler.queue.SimpleQueue

    class ObservableQueue:
        def __init__(self):
            self.inner = original()

        def get(self, *args, **kwargs):
            return self.inner.get(*args, **kwargs)

        def put(self, item):
            self.inner.put(item)
            if isinstance(item, tuple) and item[0] == 1:
                event.set()

    monkeypatch.setattr(review_scheduler.queue, "SimpleQueue", ObservableQueue)


def test_extracted_ordered_window_folds_only_committed_prefix(monkeypatch):
    from code_forge.review_scheduler import run_ordered_window

    second_reported = threading.Event()
    _observe_second_window_outcome(monkeypatch, second_reported)
    folded = []
    sealed = []
    cancelled = threading.Event()

    def execute(index):
        if index == 0:
            assert second_reported.wait(5)
        if index >= 2:
            assert index - 2 in folded
        return index

    def fold(index, result):
        assert index == result
        folded.append(index)

    run_ordered_window(
        4,
        2,
        execute,
        fold,
        stop_admission=lambda: False,
        gate_cancelled=cancelled.is_set,
        cancel_admissions=cancelled.set,
        seal=lambda: sealed.append(cancelled.is_set()),
        thread_name_prefix="forge-window-test",
    )
    assert folded == [0, 1, 2, 3]
    assert sealed == [True]


def test_extracted_ordered_window_propagates_caller_context_to_callbacks():
    import contextvars

    from code_forge.review_scheduler import run_ordered_window

    marker = contextvars.ContextVar("forge-window-context-marker", default=None)
    seen_execute = []
    seen_fold = []
    worker_threads = []
    cancelled = threading.Event()

    def execute(index):
        seen_execute.append(marker.get())
        worker_threads.append(threading.current_thread())
        return index

    def fold(index, result):
        assert index == result
        seen_fold.append(marker.get())

    token = marker.set("caller-context")
    try:
        run_ordered_window(
            3,
            2,
            execute,
            fold,
            stop_admission=lambda: False,
            gate_cancelled=cancelled.is_set,
            cancel_admissions=cancelled.set,
            seal=lambda: None,
            thread_name_prefix="forge-window-context",
        )
    finally:
        marker.reset(token)
    assert seen_execute == ["caller-context"] * 3
    assert seen_fold == ["caller-context"] * 3
    assert worker_threads and all(thread is not threading.main_thread() for thread in worker_threads)


def test_extracted_ordered_window_late_fatal_preserves_prefix_and_escape(monkeypatch):
    from code_forge.review_scheduler import run_ordered_window

    second_reported = threading.Event()
    _observe_second_window_outcome(monkeypatch, second_reported)
    entered = []
    folded = []
    sealed = []
    cancelled = threading.Event()
    fatal = RuntimeError("later group fatal")

    def execute(index):
        entered.append(index)
        if index == 0:
            assert second_reported.wait(5)
            return index
        if index == 1:
            raise fatal
        pytest.fail("a fatal outcome must stop replenishment")

    with pytest.raises(RuntimeError) as exc:
        run_ordered_window(
            4,
            2,
            execute,
            lambda i, result: folded.append((i, result)),
            stop_admission=lambda: False,
            gate_cancelled=cancelled.is_set,
            cancel_admissions=cancelled.set,
            seal=lambda: sealed.append(cancelled.is_set()),
            thread_name_prefix="forge-window-test",
        )
    assert exc.value is fatal
    assert sorted(entered) == [0, 1]
    assert folded == [(0, 0)]
    assert sealed == [True]


def test_ordered_window_fold_fatal_fences_before_local_gate_cleanup():
    from code_forge.review_scheduler import run_ordered_window

    events = []
    fatal = RuntimeError("fold fixture fatal")

    def fold(_idx, _result):
        raise fatal

    def cancel():
        assert events == ["observed"]
        events.append("cancel")

    with pytest.raises(RuntimeError) as exc:
        run_ordered_window(
            1,
            1,
            lambda idx: idx,
            fold,
            stop_admission=lambda: False,
            gate_cancelled=lambda: False,
            cancel_admissions=cancel,
            seal=lambda: events.append("seal"),
            thread_name_prefix="fold-fatal-fixture",
            on_fatal_observed=lambda: events.append("observed"),
        )
    assert exc.value is fatal
    assert events == ["observed", "cancel", "seal"]


def test_ordered_window_cancel_failure_still_seals():
    from code_forge.review_scheduler import run_ordered_window

    sealed = []

    def cancel():
        raise RuntimeError("cancel failed")

    with pytest.raises(RuntimeError, match="cancel failed"):
        run_ordered_window(
            1,
            1,
            lambda index: index,
            lambda *_: None,
            stop_admission=lambda: False,
            gate_cancelled=lambda: False,
            cancel_admissions=cancel,
            seal=lambda: sealed.append(True),
            thread_name_prefix="cancel-fatal-fixture",
        )
    assert sealed == [True]


@pytest.mark.parametrize("failure", ["seal", "cancel", "both", "fold"])
def test_ordered_window_cleanup_preserves_first_failure_and_wakes_worker(monkeypatch, failure):
    from code_forge import review_scheduler
    from code_forge.review_scheduler import run_ordered_window

    worker_waiting = threading.Event()
    worker_thread: list[threading.Thread] = []
    work_queues = []
    original = review_scheduler.queue.SimpleQueue

    class TrackingQueue:
        def __init__(self):
            self.inner = original()
            self.blocking_gets = 0

        def get(self, *args, **kwargs):
            if not args and not kwargs:
                self.blocking_gets += 1
                if self.blocking_gets == 2:
                    worker_thread.append(threading.current_thread())
                    work_queues.append(self)
                    worker_waiting.set()
            return self.inner.get(*args, **kwargs)

        def put(self, item):
            self.inner.put(item)

    queues = SimpleNamespace(SimpleQueue=TrackingQueue, Empty=review_scheduler.queue.Empty)
    monkeypatch.setattr(review_scheduler, "queue", queues)
    calls = []
    primary = RuntimeError("fold failed")
    cancellation = RuntimeError("cancel failed")
    sealing = RuntimeError("seal failed")

    def fold(index, result):
        assert index == result
        assert worker_waiting.wait(5)
        if failure == "fold":
            raise primary

    def cancel():
        calls.append("cancel")
        if failure != "seal":
            raise cancellation

    def seal():
        calls.append("seal")
        if failure != "cancel":
            raise sealing

    try:
        with pytest.raises(RuntimeError) as exc:
            run_ordered_window(
                1,
                1,
                lambda index: index,
                fold,
                stop_admission=lambda: False,
                gate_cancelled=lambda: False,
                cancel_admissions=cancel,
                seal=seal,
                thread_name_prefix="seal-fatal-fixture",
            )
        assert calls == ["cancel", "seal"]
        assert worker_thread
        worker_thread[0].join(timeout=5)
        assert not worker_thread[0].is_alive(), "blocked worker was not woken after cleanup failure"
        expected = {"fold": primary, "seal": sealing, "cancel": cancellation, "both": cancellation}
        assert exc.value is expected[failure]
        if failure in ("fold", "both"):
            assert "seal" in exc.value.__notes__[-1]
        if failure == "fold":
            assert "cancel" in exc.value.__notes__[0]
    finally:
        for work_queue in work_queues:
            work_queue.put(None)
        for thread in worker_thread:
            thread.join(timeout=5)


@pytest.mark.parametrize("count,limit", [(0, 1), (-1, 1), (1, 0), (1, -1)])
def test_ordered_window_rejects_non_positive_count_or_limit(count, limit):
    from code_forge.review_scheduler import run_ordered_window

    with pytest.raises(ValueError, match="positive count and limit"):
        run_ordered_window(
            count,
            limit,
            lambda index: index,
            lambda *_: None,
            stop_admission=lambda: False,
            gate_cancelled=lambda: False,
            cancel_admissions=lambda: None,
            seal=lambda: None,
            thread_name_prefix="forge-window-boundary",
        )
