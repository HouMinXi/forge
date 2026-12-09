"""Offline-only specialist review rehearsal; no production imports or transport."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECKS = {
    "result": ("behavior", "Successful return values and caller compatibility."),
    "failure": ("behavior", "Public status and fallback after failure; not resource cleanup."),
    "work": ("resources", "Repeated work and call counts; not return values."),
    "cleanup": ("resources", "Release acquired resources; not public status."),
}
COMPLETE = {"findings", "no_findings"}
POLL = 0.005


def encoded(value):
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def atomic_json(path, value):
    temporary = path.with_suffix(".pending")
    temporary.write_bytes(encoded(value))
    temporary.replace(path)


def plan_for(fixture, timeout=5.0):
    snapshot = {}
    for key in ("base", "candidate", "diff", "contract", "callers"):
        snapshot[key] = fixture[key]
    settings = {
        "provider": "offline-fixture",
        "concurrency": 2,
        "per_task_seconds": timeout,
        "attempt_limit": 1,
    }
    plan_id = digest(encoded({"fixture": fixture, "checks": CHECKS, "settings": settings, "version": 1}))
    snapshot_id = digest(encoded(snapshot))
    tasks = []
    for key, (category, rule) in CHECKS.items():
        packet = {"responsibility": rule, "evidence": snapshot}
        tasks.append(
            {
                "task_id": key,
                "check_id": key,
                "check_version": 1,
                "category": category,
                "packet": packet,
                "packet_digest": digest(encoded(packet)),
            }
        )
    return {
        "version": 1,
        "run_id": uuid.uuid4().hex,
        "plan_id": plan_id,
        "snapshot": snapshot_id,
        "tasks": tasks,
        "settings": settings,
    }


def identity(plan, task):
    return {
        "version": 1,
        "run_id": plan["run_id"],
        "plan_id": plan["plan_id"],
        "snapshot": plan["snapshot"],
        **{k: task[k] for k in ("task_id", "check_id", "check_version", "packet_digest")},
        "provider": plan["settings"]["provider"],
        "attempt": 1,
    }


def fake_worker(request_path, response_path, rendezvous, control):
    request = json.loads(request_path.read_bytes())
    if digest(encoded(request["packet"])) != request["identity"]["packet_digest"]:
        return 1
    task = request["identity"]["task_id"]
    rendezvous.joinpath(f"{task}.ready").write_text(str(os.getpid()))

    def not_started(key):
        return rendezvous.joinpath(f"{key}.not-started").exists()

    if task in {"result", "failure"}:
        # Wait for both workers, or for an explicit never-started peer.
        while not all(
            rendezvous.joinpath(f"{key}.ready").exists() or not_started(key)
            for key in ("result", "failure")
        ):
            time.sleep(POLL)
    if control == "hold" and task == "result":
        while not rendezvous.joinpath("release-result").exists():
            time.sleep(POLL)
    dependency = {("forward", "failure"): "result", ("reverse", "result"): "failure"}.get(
        (control, task)
    )
    if dependency:
        while not (rendezvous.joinpath(f"accepted-{dependency}").exists() or not_started(dependency)):
            time.sleep(POLL)
    canned = json.loads(rendezvous.joinpath("fake-results.json").read_bytes())
    atomic_json(response_path, {"identity": request["identity"], "findings": canned[task]})
    return 0


class Ledger:
    def __init__(self, plan, assignments):
        self.plan = plan
        self.tasks = {task["task_id"]: task for task in plan["tasks"]}
        self.assignments = assignments
        self.started = set()
        self.launch_failed = set()
        self.terminal = {}
        self.accepted = {}
        self.closed = False

    def start(self, key):
        self.started.add(key)

    def accept(self, key, reply):
        if self.closed or key not in self.started or key in self.terminal or not isinstance(reply, dict):
            return False
        expected = identity(self.plan, self.tasks[key])
        claimed = reply.get("identity")
        if not isinstance(claimed, dict) or set(claimed) != set(expected):
            return False
        if any(
            type(claimed[k]) is not type(value) or claimed[k] != value for k, value in expected.items()
        ):
            return False
        findings = reply.get("findings")
        if not isinstance(findings, list):
            return False
        seen = set()
        candidate = self.tasks[key]["packet"]["evidence"]["candidate"].splitlines()
        for row in findings:
            if not isinstance(row, dict) or set(row) != {"id", "line", "quote", "claim", "caller"}:
                return False
            observation_id = row["id"]
            line = row["line"]
            if (
                not isinstance(observation_id, str)
                or not observation_id
                or observation_id in seen
                or any(
                    not isinstance(row[field], str) or not row[field] for field in ("claim", "caller")
                )
                or type(line) is not int
                or not 1 <= line <= len(candidate)
                or candidate[line - 1] != row["quote"]
            ):
                return False
            seen.add(observation_id)
        self.accepted[key] = findings
        self.terminal[key] = "findings" if findings else "no_findings"
        return True

    def report(self):
        self.closed = True
        rows = []
        groups = {}
        for key in self.tasks:
            outcome = self.terminal.get(key, "missing" if key in self.started else "not_started")
            row = {"task_id": key, "outcome": outcome}
            if key in self.launch_failed:
                row["reason"] = "launch_failed"
            rows.append(row)
            for finding in sorted(self.accepted.get(key, []), key=lambda row: row["id"]):
                observation = f"{key}/{finding['id']}"
                # Only pre-recorded human decisions merge observations. No heuristic inference.
                group = self.assignments.get(observation, f"unassigned:{observation}")
                groups.setdefault(group, []).append({"task_id": key, **finding})
        return {
            "version": 1,
            "run_id": self.plan["run_id"],
            "plan_id": self.plan["plan_id"],
            "snapshot": self.plan["snapshot"],
            "complete": all(row["outcome"] in COMPLETE for row in rows),
            "tasks": rows,
            "groups": groups,
        }


def launch(request, answer, staging, control):
    worker = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            str(HERE / "replay.py"),
            "_fake",
            str(request),
            str(answer),
            str(staging),
            control,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return worker


def stop_workers(workers):
    for worker, _, _ in workers.values():
        if worker.poll() is None:
            worker.kill()
    for worker, _, _ in workers.values():
        worker.wait(timeout=2)


def run(
    output,
    fixture,
    *,
    timeout=5.0,
    control="normal",
    omitted=(),
    staging_parent=None,
    after_publish=None,
):
    """Run a fixed fake workload. Test controls are never selected by the public CLI."""
    output.mkdir(mode=0o700)
    plan = plan_for(fixture, timeout)
    atomic_json(output / "plan.json", plan)
    ledger = Ledger(plan, fixture["groups"])
    workers = {}
    active = {}
    pending = [task for task in plan["tasks"] if task["task_id"] not in omitted]
    with tempfile.TemporaryDirectory(prefix="specialist-", dir=staging_parent) as stage:
        staging = Path(stage)
        atomic_json(staging / "fake-results.json", fixture["results"])
        for key in ledger.tasks.keys() & set(omitted):
            (staging / f"{key}.not-started").touch()
        try:
            while pending or active:
                while pending and len(active) < plan["settings"]["concurrency"]:
                    task = pending.pop(0)
                    key = task["task_id"]
                    request = staging / f"{key}.request.json"
                    answer = staging / f"{key}.answer.json"
                    atomic_json(request, {"identity": identity(plan, task), "packet": task["packet"]})
                    try:
                        worker = launch(request, answer, staging, control)
                    except OSError:
                        ledger.launch_failed.add(key)
                        (staging / f"{key}.not-started").touch()
                        continue
                    deadline = time.monotonic() + plan["settings"]["per_task_seconds"]
                    workers[key] = active[key] = (worker, answer, deadline)
                    (output / request.name).write_bytes(request.read_bytes())
                    ledger.start(key)
                for key, (worker, answer, deadline) in list(active.items()):
                    if time.monotonic() >= deadline:
                        ledger.terminal[key] = "timeout"
                        # The test-only hold keeps this one child pending for external observation.
                        # It still occupies a physical slot; the public path always stops it here.
                        if not (key == "result" and control == "hold" and after_publish is not None):
                            if worker.poll() is None:
                                worker.kill()
                            worker.wait(timeout=2)
                        elif pending:
                            raise ValueError("the late-response control requires two planned starts")
                    elif worker.poll() is None:
                        continue
                    elif worker.returncode:
                        ledger.terminal[key] = "failed"
                    elif answer.exists():
                        raw = answer.read_bytes()
                        (output / f"{key}.raw.json").write_bytes(raw)
                        try:
                            reply = json.loads(raw)
                        except (UnicodeError, ValueError):
                            reply = None
                        if ledger.accept(key, reply):
                            atomic_json(
                                output / f"{key}.receipt.json",
                                {
                                    **identity(plan, ledger.tasks[key]),
                                    "outcome": ledger.terminal[key],
                                    "response_sha256": digest(raw),
                                },
                            )
                            (staging / f"accepted-{key}").touch()
                    active.pop(key)
                if active:
                    time.sleep(POLL)
            report = ledger.report()
            atomic_json(output / "report.json", report)
            if after_publish is not None:
                after_publish(staging, workers, ledger)
            return report
        finally:
            stop_workers(workers)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "_fake":
        _, request, answer, stage, control = args
        return fake_worker(Path(request), Path(answer), Path(stage), control)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, required=True, help="A new directory for offline evidence."
    )
    parser.add_argument("--fixture", choices=("regression", "clean"), default="regression")
    options = parser.parse_args(args)
    fixture = json.loads((HERE / f"{options.fixture}.json").read_bytes())
    try:
        report = run(options.output, fixture)
    except FileExistsError:
        parser.exit(2, "Output directory already exists; choose a new one.\n")
    print(options.output / "report.json")
    return 0 if report["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
