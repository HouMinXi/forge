"""Loopback-only request parity control for Forge's specialist trial."""

import argparse
import json
import os
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from code_forge.backend import BackendConfig
from code_forge.llm_invoke import llm_invoke
from replay import CHECKS, HERE, digest, encoded, plan_for

ARMS = ("A", "B")
GENERALIST = "Review correctness and resource behavior. Report only evidence-backed defects."
KEY_ENV = "FORGE_SPECIALIST_PREFLIGHT_FAKE_TOKEN"
PATH = "/v1/chat/completions"
MAX_BODY = 64 * 1024


def freeze():
    source = json.loads((HERE / "regression.json").read_bytes())
    rehearsal = plan_for(source)
    return {
        "version": 1,
        "snapshot": rehearsal["snapshot"],
        "evidence": rehearsal["tasks"][0]["packet"]["evidence"],
        "settings": {
            "model": "offline-parity-fixture",
            "max_completion_tokens": 512,
            "reasoning_effort": "high",
            "temperature": 0.0,
            "stream": False,
        },
        "transport": {
            "path": PATH,
            "stream": False,
            "max_in_flight": 1,
            "attempt_limit": 1,
            "timeout_s": 4,
        },
        "tasks": {
            task: {"A": GENERALIST, "B": instruction} for task, (_, instruction) in CHECKS.items()
        },
        "ordered_tasks": list(CHECKS),
    }


def prompt_for(plan, slot, *, omit_caller=False):
    arm, task = slot
    evidence = plan["evidence"]
    if omit_caller:
        evidence = {**evidence, "callers": evidence["callers"][:-1]}
    return encoded({"responsibility": plan["tasks"][task][arm], "evidence": evidence}).decode()


def compare(plan, records):
    """Reconcile all planned slots, then check receiver-observed payloads."""
    expected = {(arm, task) for arm in ARMS for task in plan["ordered_tasks"]}
    paired = {}
    problems = []
    for slot, path, raw in records:
        if slot not in expected:
            problems.append({"slot": slot, "reason": "unexpected"})
        elif slot in paired:
            problems.append({"slot": slot, "reason": "duplicate"})
        else:
            paired[slot] = path, raw

    for slot in sorted(expected):
        if slot not in paired:
            problems.append({"slot": slot, "reason": "missing"})
            continue
        path, raw = paired[slot]
        if path != plan["transport"]["path"]:
            problems.append({"slot": slot, "reason": "path"})
        try:
            body = json.loads(raw, object_pairs_hook=unique_fields)
            if not isinstance(body, dict):
                raise TypeError("body is not an object")
            messages = body.pop("messages")
            if (
                not isinstance(messages, list)
                or len(messages) != 1
                or not isinstance(messages[0], dict)
                or set(messages[0]) != {"role", "content"}
                or messages[0]["role"] != "user"
                or not isinstance(messages[0]["content"], str)
            ):
                raise ValueError("invalid messages")
            content = messages[0]["content"]
            prompt = json.loads(content, object_pairs_hook=unique_fields)
            if not isinstance(prompt, dict) or set(prompt) != {"responsibility", "evidence"}:
                raise ValueError("invalid prompt object")
            if encoded(body) != encoded(plan["settings"]):
                problems.append({"slot": slot, "reason": "settings"})
            evidence = prompt["evidence"]
            if not isinstance(evidence, dict) or set(evidence) != set(plan["evidence"]):
                problems.append({"slot": slot, "reason": "evidence"})
            else:
                for field, frozen in plan["evidence"].items():
                    if encoded(evidence[field]) != encoded(frozen):
                        problems.append({"slot": slot, "reason": "evidence." + field})
            if prompt["responsibility"] != plan["tasks"][slot[1]][slot[0]]:
                problems.append({"slot": slot, "reason": "responsibility"})
            # Whitespace and key-order changes inside model-visible text also
            # matter. Re-render the observed two fields, not the expected evidence,
            # so a missing caller gets the evidence diagnosis, not just formatting.
            if content != encoded(prompt).decode():
                problems.append({"slot": slot, "reason": "prompt_rendering"})
        except (KeyError, TypeError, UnicodeError, ValueError, RecursionError):
            problems.append({"slot": slot, "reason": "invalid_wire"})
    return {
        "eligible_for_attribution": not problems,
        "expected_requests": len(expected),
        "observed_requests": len(records),
        "violations": problems,
    }


def unique_fields(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class CaptureFailure(Exception):
    def __init__(self, stage, slot=None):
        super().__init__(stage)
        self.stage = stage
        self.slot = slot


def capture(plan, record, *, omit_caller=False, drift_settings=False):
    """Run Forge's real Chat Completions sender against a local fake provider."""
    active = None
    receiver_failure = None
    reply = encoded({"choices": [{"message": {"content": '{"findings":[]}'}, "finish_reason": "stop"}]})

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            nonlocal receiver_failure
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                self.send_error(413)
                return
            # Slot correlation is external to the model-visible body. Calls
            # are sequential and every arrival in a slot is retained.
            self.connection.settimeout(4)
            stage = "request_read"
            try:
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise OSError("short request body")
                stage = "capture_write"
                record(active, self.path, raw)
            except OSError:
                receiver_failure = CaptureFailure(stage, active)
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            backend = BackendConfig(
                "local-parity",
                "api",
                plan["settings"]["model"],
                format="openai",
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                api_key_env=KEY_ENV,
                max_completion_tokens=plan["settings"]["max_completion_tokens"],
                reasoning_effort=plan["settings"]["reasoning_effort"],
                temperature=plan["settings"]["temperature"],
                stream=False,
                openai_post_attempt_limit=1,
            )
            # Force loopback to bypass proxies and use only a built-in dummy key.
            with patch.dict(os.environ, {KEY_ENV: "loopback-only", "no_proxy": "*", "NO_PROXY": "*"}):
                for task in plan["ordered_tasks"]:
                    for arm in ARMS:
                        active = (arm, task)
                        changed = active == ("B", "failure")
                        try:
                            llm_invoke(
                                prompt_for(plan, active, omit_caller=omit_caller and changed),
                                replace(backend, temperature=0.5)
                                if drift_settings and changed
                                else backend,
                                timeout_s=plan["transport"]["timeout_s"],
                                max_attempts=1,
                                strict_response=True,
                                expected_keys=frozenset({"findings"}),
                            )
                        except Exception as exc:
                            raise (receiver_failure or CaptureFailure("invoke", active)) from exc
                        if receiver_failure is not None:
                            raise receiver_failure
        finally:
            server.shutdown()
            thread.join(timeout=2)


def run_control(output, plan, name, options, expected, *, skipped):
    records = []
    captures = []

    def record(slot, path, raw):
        filename = f"{name}-{len(records):02d}.request.json"
        target = output / filename
        staged = target.with_suffix(".tmp")
        staged.write_bytes(raw)
        staged.replace(target)
        records.append((slot, path, raw))
        captures.append(
            {"slot": slot, "path": path, "file": filename, "sha256": digest(raw), "bytes": len(raw)}
        )

    failure = None
    if skipped:
        status = "not_started"
    else:
        try:
            capture(plan, record, **options)
        except CaptureFailure as exc:
            status = "interrupted"
            failure = {"stage": exc.stage, "slot": exc.slot}
        except (OSError, KeyboardInterrupt) as exc:
            status = "interrupted"
            failure = {"stage": "cancelled" if isinstance(exc, KeyboardInterrupt) else "capture"}
        else:
            status = "complete"
    result = compare(plan, records)
    result["status"] = status
    result["captures"] = captures
    if failure is not None:
        result["failure"] = failure
    if status != "complete":
        result["eligible_for_attribution"] = False
    result["control_passed"] = status == "complete" and result["violations"] == expected
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new artifact directory")
    args = parser.parse_args(argv)
    args.output.mkdir()
    plan = freeze()
    frozen_bytes = encoded(plan)
    (args.output / "plan.json").write_bytes(frozen_bytes)
    report = {"plan_sha256": digest(frozen_bytes), "controls": {}}
    interrupted = False
    for name, options, expected in (
        ("role-only", {}, []),
        (
            "missing-caller",
            {"omit_caller": True},
            [{"slot": ("B", "failure"), "reason": "evidence.callers"}],
        ),
        ("settings-drift", {"drift_settings": True}, [{"slot": ("B", "failure"), "reason": "settings"}]),
    ):
        result = run_control(args.output, plan, name, options, expected, skipped=interrupted)
        report["controls"][name] = result
        interrupted |= result["status"] == "interrupted"
    report["complete"] = not interrupted
    report["passed"] = report["complete"] and all(
        control["control_passed"] for control in report["controls"].values()
    )
    if not report["passed"]:
        for control in report["controls"].values():
            control["eligible_for_attribution"] = False
    path = args.output / "parity-report.json"
    staged = path.with_suffix(".tmp")
    staged.write_bytes(encoded(report))
    staged.replace(path)
    print(path)
    return 0 if report["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
