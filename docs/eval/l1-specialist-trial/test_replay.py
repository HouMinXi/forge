"""Process, artifact and manual-grouping controls for the offline trial."""

import contextlib
import copy
import errno
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import replay


def load(path):
    return json.loads(path.read_bytes())


def normalized(report):
    return {key: value for key, value in report.items() if key != "run_id"}


def wait_for(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("the expected event did not arrive before the deadline")
        time.sleep(0.005)


def bounded_admission_clock(tick, staging_parent, wall_seconds=5, *, wall_clock=time.monotonic):
    """Fail the test, not the task, when its fake clock can no longer advance."""
    wall_deadline = wall_clock() + wall_seconds

    def clock():
        if wall_clock() >= wall_deadline:
            if not any(staging_parent.glob("*/accepted-failure")):
                detail = "sibling failure was not accepted or its acceptance marker is missing"
            elif not any(staging_parent.glob("*/result.answer.json")):
                detail = "target result reply did not arrive"
            else:
                detail = "target result reply arrived but was not processed"
            raise AssertionError(f"deadline test exceeded its wall-clock limit: {detail}")
        return tick[0]

    return clock


def reap_owned_test_group(parent):
    # A failed test may have reaped the leader but still own live children.
    try:
        os.killpg(parent.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    finally:
        parent.wait(timeout=2)


class Rehearsal(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixture = load(replay.HERE / "regression.json")

    def test_public_cli_artifacts_and_clean_control(self):
        for fixture_name, group_count in (("regression", 2), ("clean", 0)):
            output = self.root / fixture_name
            args = [
                sys.executable,
                "-I",
                "-B",
                str(replay.HERE / "replay.py"),
                "--fixture",
                fixture_name,
                "--output",
                str(output),
            ]
            completed = subprocess.run(args, capture_output=True, timeout=10, check=True)
            self.assertEqual(completed.stdout.decode().strip(), str(output / "report.json"))
            report = load(output / "report.json")
            plan = load(output / "plan.json")
            self.assertTrue(report["complete"])
            self.assertEqual(len(report["groups"]), group_count)
            self.assertEqual(len(report["tasks"]), 4)
            self.assertEqual({task["category"] for task in plan["tasks"]}, {"behavior", "resources"})
            self.assertEqual(report["run_id"], plan["run_id"])
            self.assertEqual(report["plan_id"], plan["plan_id"])
            for task in plan["tasks"]:
                prefix = task["task_id"]
                receipt = load(output / f"{prefix}.receipt.json")
                raw = (output / f"{prefix}.raw.json").read_bytes()
                request = load(output / f"{prefix}.request.json")
                self.assertNotIn("reply", request)
                self.assertEqual(
                    replay.digest(replay.encoded(request["packet"])), receipt["packet_digest"]
                )
                self.assertEqual(receipt["response_sha256"], replay.digest(raw))
                self.assertEqual(request["identity"], replay.identity(plan, task))
                self.assertEqual(json.loads(raw)["identity"], request["identity"])
                for field, value in request["identity"].items():
                    self.assertEqual(receipt[field], value)
                self.assertEqual(receipt["plan_id"], plan["plan_id"])
            if group_count:
                self.assertEqual(len(report["groups"]["wrong-failure-status"]), 2)
                self.assertEqual(len(report["groups"]["leaked-handle"]), 1)
            prior = (output / "report.json").read_bytes()
            rejected = subprocess.run(args, capture_output=True, timeout=10)
            self.assertEqual(rejected.returncode, 2)
            self.assertEqual((output / "report.json").read_bytes(), prior)

    def test_overlap_and_reversed_actual_completion(self):
        snapshots = {}
        for control in ("forward", "reverse"):
            output = self.root / control

            def observe(stage, _workers, _ledger):
                self.assertTrue((stage / "result.ready").exists())
                self.assertTrue((stage / "failure.ready").exists())

            snapshots[control] = normalized(
                replay.run(output, self.fixture, control=control, after_publish=observe)
            )
            self.assertTrue(snapshots[control]["complete"])
        self.assertEqual(snapshots["forward"], snapshots["reverse"])

    def test_missing_never_started_and_empty_are_distinct(self):
        output = self.root / "partial"
        report = replay.run(output, self.fixture, omitted=("work",))
        self.assertFalse(report["complete"])
        outcomes = {row["task_id"]: row["outcome"] for row in report["tasks"]}
        self.assertEqual(outcomes["work"], "not_started")
        self.assertEqual(outcomes["result"], "no_findings")
        self.assertIn("wrong-failure-status", report["groups"])
        self.assertFalse((output / "work.receipt.json").exists())

        plan = replay.plan_for(self.fixture)
        ledger = replay.Ledger(plan, {})
        ledger.start("work")
        self.assertEqual(ledger.report()["tasks"][2]["outcome"], "missing")

    def test_launch_failure_publishes_incomplete_cli_report(self):
        real_popen = subprocess.Popen
        for missing in replay.CHECKS:
            with self.subTest(task=missing):
                output = self.root / f"failed-{missing}"
                attempts = []

                def launch(argv, *, attempts=attempts, missing=missing, **kwargs):
                    name = Path(argv[5]).name.removesuffix(".request.json")
                    attempts.append(name)
                    if name == missing:
                        raise OSError(errno.EAGAIN, "synthetic spawn failure")
                    return real_popen(argv, **kwargs)

                stdout = io.StringIO()
                with mock.patch.object(subprocess, "Popen", side_effect=launch):
                    with contextlib.redirect_stdout(stdout):
                        rc = replay.main(["--output", str(output)])
                self.assertEqual(rc, 2)
                self.assertEqual(stdout.getvalue().strip(), str(output / "report.json"))
                report = load(output / "report.json")
                self.assertFalse(report["complete"])
                self.assertEqual(attempts, list(replay.CHECKS))
                self.assertEqual([row["task_id"] for row in report["tasks"]], attempts)
                for row in report["tasks"]:
                    key = row["task_id"]
                    if key == missing:
                        self.assertEqual(
                            row,
                            {"task_id": missing, "outcome": "not_started", "reason": "launch_failed"},
                        )
                    else:
                        expected = "findings" if self.fixture["results"][key] else "no_findings"
                        self.assertEqual(row["outcome"], expected)
                    for suffix in ("request", "raw", "receipt"):
                        self.assertEqual((output / f"{key}.{suffix}.json").exists(), key != missing)
                expected_groups = {"wrong-failure-status": "failure", "leaked-handle": "cleanup"}
                self.assertEqual(
                    set(report["groups"]),
                    {group for group, task in expected_groups.items() if task != missing},
                )

    def test_same_run_and_packet_cannot_accept_reply_from_different_settings(self):
        old = replay.plan_for(self.fixture, timeout=5)
        new = replay.plan_for(self.fixture, timeout=6)
        new["run_id"] = old["run_id"]  # Isolate settings from ordinary cross-run rejection.
        self.assertEqual(new["snapshot"], old["snapshot"])
        self.assertEqual(new["tasks"], old["tasks"])
        self.assertNotEqual(new["plan_id"], old["plan_id"])
        ledger = replay.Ledger(new, {})
        ledger.start("failure")
        findings = self.fixture["results"]["failure"]
        self.assertFalse(
            ledger.accept(
                "failure",
                {
                    "identity": replay.identity(old, old["tasks"][1]),
                    "findings": findings,
                },
            )
        )
        self.assertTrue(
            ledger.accept(
                "failure",
                {
                    "identity": replay.identity(new, new["tasks"][1]),
                    "findings": findings,
                },
            )
        )

    def test_identity_evidence_rejection_and_duplicate(self):
        plan = replay.plan_for(self.fixture)
        ledger = replay.Ledger(plan, {})
        task = plan["tasks"][1]
        reply = {"identity": replay.identity(plan, task), "findings": self.fixture["results"]["failure"]}
        ledger.start("failure")
        variants = {"snapshot": "wrong", "packet_digest": "wrong", "attempt": True, "task_id": "work"}
        for field, bad in variants.items():
            with self.subTest(field=field):
                altered = copy.deepcopy(reply)
                altered["identity"][field] = bad
                self.assertFalse(ledger.accept("failure", altered))
        old = copy.deepcopy(reply)
        old["identity"]["run_id"] = replay.plan_for(self.fixture)["run_id"]
        self.assertFalse(ledger.accept("failure", old))
        bad_quote = copy.deepcopy(reply)
        bad_quote["findings"][0]["quote"] = "different"
        self.assertFalse(ledger.accept("failure", bad_quote))
        self.assertTrue(ledger.accept("failure", reply))
        self.assertFalse(ledger.accept("failure", reply))
        self.assertFalse(ledger.accept("work", reply))
        self.assertEqual(len(ledger.report()["tasks"]), 4)

    def test_explicit_abstentions_are_not_empty_or_missing(self):
        self.fixture["results"]["result"] = {
            "outcome": "not_applicable",
            "findings": [],
            "reason": "The check does not apply to this unit.",
        }
        self.fixture["results"]["work"] = {
            "outcome": "insufficient_evidence",
            "findings": [],
            "reason": "The number of calls is not established.",
        }
        output = self.root / "abstentions"
        report = replay.run(output, self.fixture)
        rows = {row["task_id"]: row for row in report["tasks"]}
        self.assertFalse(report["complete"])
        for key in ("result", "work"):
            receipt = load(output / f"{key}.receipt.json")
            raw = (output / f"{key}.raw.json").read_bytes()
            self.assertEqual(rows[key]["outcome"], self.fixture["results"][key]["outcome"])
            self.assertEqual(rows[key]["reason"], self.fixture["results"][key]["reason"])
            self.assertEqual(receipt["outcome"], rows[key]["outcome"])
            self.assertEqual(receipt["response_sha256"], replay.digest(raw))
        self.assertIn("wrong-failure-status", report["groups"])
        self.fixture["results"]["work"]["outcome"] = "not_applicable"
        self.assertTrue(replay.run(self.root / "applicability-only", self.fixture)["complete"])

        self.fixture["results"]["failure"] = {
            "outcome": "not_applicable",
            "reason": "Contradicts its finding.",
            "findings": self.fixture["results"]["failure"],
        }
        rejected = self.root / "conflicting"
        report = replay.run(rejected, self.fixture)
        self.assertEqual(report["tasks"][1]["outcome"], "missing")
        self.assertFalse(report["complete"])
        self.assertTrue((rejected / "failure.raw.json").exists())
        self.assertFalse((rejected / "failure.receipt.json").exists())

    def test_missing_caller_context_never_looks_clean(self):
        self.fixture["callers"] = []
        output = self.root / "context"
        report = replay.run(output, self.fixture)
        self.assertFalse(report["complete"])
        for row in report["tasks"][:2]:
            key = row["task_id"]
            self.assertEqual(
                row,
                {
                    "task_id": key,
                    "outcome": "insufficient_evidence",
                    "reason": "context_incomplete",
                    "missing_context": ["callers"],
                },
            )
            self.assertFalse((output / f"{key}.request.json").exists())
            self.assertFalse((output / f"{key}.receipt.json").exists())
        self.assertIn("leaked-handle", report["groups"])

    def test_failed_worker_is_distinct_from_missing_and_keeps_other_results(self):
        output = self.root / "worker-failed"
        launch = replay.launch

        def fail_cleanup(request, answer, staging, control):
            if request.name == "cleanup.request.json":
                return subprocess.Popen([sys.executable, "-I", "-B", "-c", "raise SystemExit(7)"])
            return launch(request, answer, staging, control)

        with mock.patch.object(replay, "launch", side_effect=fail_cleanup):
            report = replay.run(output, self.fixture)
        self.assertEqual(report["tasks"][-1], {"task_id": "cleanup", "outcome": "failed"})
        self.assertFalse(report["complete"])
        self.assertIn("wrong-failure-status", report["groups"])
        self.assertTrue((output / "cleanup.request.json").exists())
        self.assertFalse((output / "cleanup.receipt.json").exists())

    def test_sigint_reclaims_active_worker_and_preserves_completed_finding(self):
        output = self.root / "cancel"
        real_run = replay.run
        observed = []

        def hold_and_interrupt(path, fixture, *, cancel_requested):
            def trigger():
                if not observed and (path / "failure.receipt.json").exists():
                    os.kill(os.getpid(), signal.SIGINT)
                    observed.append(True)
                return cancel_requested()

            def published(_stage, workers, _ledger):
                observed.append(workers["result"][0])

            return real_run(
                path, fixture, control="hold", cancel_requested=trigger, after_publish=published
            )

        with mock.patch.object(replay, "run", side_effect=hold_and_interrupt):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(replay.main(["--output", str(output)]), 2)
        report = load(output / "report.json")
        self.assertFalse(report["complete"])
        self.assertEqual(
            [row["outcome"] for row in report["tasks"]],
            ["cancelled", "findings", "not_started", "not_started"],
        )
        self.assertIn("wrong-failure-status", report["groups"])
        self.assertTrue(observed[0])
        self.assertIsNotNone(observed[1].poll())
        self.assertFalse((output / "result.receipt.json").exists())

    def test_sigint_during_final_reply_read_does_not_accept_it(self):
        launch = replay.launch
        read_bytes = Path.read_bytes

        def make_result_last(request, answer, staging, control):
            worker = launch(request, answer, staging, control)
            if request.name == "result.request.json":
                poll = worker.poll

                def poll_after_siblings():
                    siblings = ("failure", "work", "cleanup")
                    if all((staging / f"accepted-{key}").exists() for key in siblings):
                        return poll()
                    return None

                worker.poll = poll_after_siblings
            return worker

        for interrupt in (False, True):
            with self.subTest(interrupt=interrupt):
                output = self.root / f"last-reply-{interrupt}"
                observed = []

                def read(path, *, output=output, observed=observed, interrupt=interrupt):
                    raw = read_bytes(path)
                    if path.name == "result.answer.json":
                        for sibling in ("failure", "work", "cleanup"):
                            self.assertTrue((output / f"{sibling}.receipt.json").is_file())
                        observed.append(True)
                        if interrupt:
                            os.kill(os.getpid(), signal.SIGINT)
                    return raw

                with mock.patch.object(replay, "launch", side_effect=make_result_last):
                    with mock.patch.object(Path, "read_bytes", read):
                        with contextlib.redirect_stdout(io.StringIO()):
                            self.assertEqual(
                                replay.main(["--output", str(output)]), 2 if interrupt else 0
                            )
                self.assertEqual(observed, [True])
                report = load(output / "report.json")
                self.assertEqual(report["complete"], not interrupt)
                self.assertEqual(
                    report["tasks"][0]["outcome"], "cancelled" if interrupt else "no_findings"
                )
                self.assertEqual(report["tasks"][1]["outcome"], "findings")
                self.assertEqual((output / "result.receipt.json").exists(), not interrupt)
                self.assertTrue((output / "result.raw.json").is_file())
                self.assertIn("wrong-failure-status", report["groups"])

    def test_reply_crossing_host_deadline_is_not_admitted(self):
        read_bytes = Path.read_bytes
        for read_finish in (4.9, 5.0, 5.1):
            with self.subTest(read_finish=read_finish):
                output = self.root / f"deadline-{read_finish}"
                tick = [0.0]
                staging = self.root / f"stage-{read_finish}"
                staging.mkdir()

                def read(path, *, tick=tick, read_finish=read_finish, output=output):
                    raw = read_bytes(path)
                    if path.name == "result.answer.json":
                        self.assertTrue((output / "failure.receipt.json").is_file())
                        tick[0] = read_finish
                    return raw

                with mock.patch.object(Path, "read_bytes", read):
                    report = replay.run(
                        output,
                        self.fixture,
                        control="reverse",
                        omitted=("work", "cleanup"),
                        staging_parent=staging,
                        clock=bounded_admission_clock(tick, staging),
                    )
                admitted = read_finish < 5
                self.assertEqual(report["tasks"][0]["outcome"], "no_findings" if admitted else "timeout")
                self.assertEqual((output / "result.receipt.json").exists(), admitted)
                self.assertTrue((output / "result.raw.json").is_file())
                self.assertIn("wrong-failure-status", report["groups"])

    def test_deadline_watchdog_diagnosis_is_independent_of_startup_time(self):
        staging = self.root / "diagnosis"
        worker_stage = staging / "fake-run"
        worker_stage.mkdir(parents=True)
        tick = [0.0]
        for marker, expected in (
            (None, "sibling failure was not accepted"),
            ("accepted-failure", "target result reply did not arrive"),
            ("result.answer.json", "target result reply arrived but was not processed"),
        ):
            with self.subTest(marker=marker):
                if marker is not None:
                    (worker_stage / marker).touch()
                ticks = iter((0.0, 1.9, 2.0))
                clock = bounded_admission_clock(tick, staging, 2, wall_clock=ticks.__next__)
                self.assertEqual(clock(), 0.0)
                with self.assertRaisesRegex(AssertionError, "wall-clock limit: " + expected):
                    clock()

    def test_deadline_watchdog_reaps_workers_after_confirmed_hold(self):
        output = self.root / "watchdog"
        staging = self.root / "watchdog-stage"
        staging.mkdir()
        children = []
        launch = replay.launch
        startup_limit = time.monotonic() + 8
        tick = [0.0]

        def observe_launch(*args):
            worker = launch(*args)
            children.append(worker)
            return worker

        def wall_clock():
            if time.monotonic() >= startup_limit:
                raise AssertionError("watchdog setup exceeded its real-time limit")
            started = any(staging.glob("*/result.ready"))
            accepted = any(staging.glob("*/accepted-failure"))
            # Only trigger the simulated watchdog after the hold is established.
            return 2.0 if started and accepted else 0.0

        with mock.patch.object(replay, "launch", side_effect=observe_launch):
            with self.assertRaisesRegex(
                AssertionError, "wall-clock limit: target result reply did not arrive"
            ):
                replay.run(
                    output,
                    self.fixture,
                    control="hold",
                    omitted=("work", "cleanup"),
                    clock=bounded_admission_clock(tick, staging, 2, wall_clock=wall_clock),
                    staging_parent=staging,
                )
        self.assertEqual(tick, [0.0])
        self.assertEqual(len(children), 2)
        self.assertTrue(all(child.returncode is not None for child in children))
        self.assertTrue((output / "failure.receipt.json").is_file())
        self.assertFalse((output / "report.json").exists())
        self.assertFalse(list(staging.iterdir()))

    def test_cancel_during_missing_reply_check_is_not_missing(self):
        launch = replay.launch
        exists = Path.exists

        def exit_without_reply(request, answer, staging, control):
            if request.name != "cleanup.request.json":
                return launch(request, answer, staging, control)
            worker = subprocess.Popen([sys.executable, "-I", "-B", "-c", "pass"])
            poll = worker.poll

            def poll_after_finding():
                return poll() if (staging / "accepted-failure").exists() else None

            worker.poll = poll_after_finding
            return worker

        for interrupt in (False, True):
            with self.subTest(interrupt=interrupt):
                output = self.root / f"no-reply-{interrupt}"

                def check(path, *, interrupt=interrupt):
                    if interrupt and path.name == "cleanup.answer.json":
                        os.kill(os.getpid(), signal.SIGINT)
                    return exists(path)

                with mock.patch.object(replay, "launch", side_effect=exit_without_reply):
                    with mock.patch.object(Path, "exists", check):
                        with contextlib.redirect_stdout(io.StringIO()):
                            self.assertEqual(replay.main(["--output", str(output)]), 2)
                report = load(output / "report.json")
                self.assertEqual(report["tasks"][-1]["outcome"], "cancelled" if interrupt else "missing")
                self.assertFalse((output / "cleanup.receipt.json").exists())
                self.assertIn("wrong-failure-status", report["groups"])

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_terminal_style_group_sigint_reaps_in_flight_children(self):
        output = self.root / "group"
        staging = self.root / "group-stage"
        staging.mkdir()
        script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import replay
run = replay.run
def controlled(output, fixture, **kwargs):
    return run(output, fixture, control="hold", timeout=10,
               omitted=("work", "cleanup"), staging_parent=Path(sys.argv[3]), **kwargs)
replay.run = controlled
raise SystemExit(replay.main(["--output", sys.argv[2]]))
"""
        parent = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", script, str(replay.HERE), str(output), str(staging)],
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            wait_for((output / "failure.receipt.json").is_file)
            ready = list(staging.glob("*/result.ready"))
            self.assertEqual(len(ready), 1)
            worker = int(ready[0].read_text())
            sibling = int(ready[0].with_name("failure.ready").read_text())
            self.assertEqual(os.getpgid(worker), parent.pid)
            os.killpg(parent.pid, signal.SIGINT)
            stdout, stderr = parent.communicate(timeout=5)
            self.assertEqual(parent.returncode, 2, stderr.decode())
            self.assertEqual(stdout.decode().strip(), str(output / "report.json"))
            report = load(output / "report.json")
            self.assertEqual(
                [row["outcome"] for row in report["tasks"]],
                ["cancelled", "findings", "not_started", "not_started"],
            )
            self.assertIn("wrong-failure-status", report["groups"])
            self.assertFalse((output / "result.receipt.json").exists())
            self.assertFalse(list(staging.iterdir()))
            for pid in (worker, sibling):
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
        finally:
            reap_owned_test_group(parent)

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_group_cleanup_attempts_reap_even_after_leader_exit(self):
        parent = mock.Mock(pid=123)
        parent.poll.return_value = 1
        for gone in (False, True):
            with self.subTest(group_already_gone=gone):
                parent.reset_mock()
                with mock.patch.object(
                    os, "killpg", side_effect=ProcessLookupError if gone else None
                ) as kill:
                    reap_owned_test_group(parent)
                kill.assert_called_once_with(parent.pid, signal.SIGKILL)
                parent.wait.assert_called_once_with(timeout=2)

    def test_late_valid_reply_cannot_change_external_report(self):
        # Test via a separate reader process. It sees the atomic publication
        # while the held worker still has not produced its response.
        output = self.root / "late"
        self.fixture["results"]["result"] = [
            {**self.fixture["results"]["failure"][0], "id": "late"},
        ]

        def release(stage, workers, ledger):
            path = output / "report.json"
            before = subprocess.check_output(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "import sys; print(open(sys.argv[1]).read(), end='')",
                    str(path),
                ],
                timeout=3,
            )
            published = json.loads(before)
            self.assertEqual(published["tasks"][0]["outcome"], "timeout")
            self.assertEqual(published["tasks"][1]["outcome"], "findings")
            self.assertIn("wrong-failure-status", published["groups"])
            worker, answer, _ = workers["result"]
            self.assertIsNone(worker.poll())
            self.assertFalse(answer.exists())
            (stage / "release-result").touch()
            worker.wait(timeout=3)
            received = load(answer)
            eligibility = replay.Ledger(ledger.plan, ledger.assignments)
            eligibility.start("result")
            self.assertTrue(eligibility.accept("result", received))
            self.assertFalse(ledger.accept("result", received))
            self.assertEqual(ledger.report(), published)
            self.assertEqual(path.read_bytes(), before)

        replay.run(
            output,
            self.fixture,
            control="hold",
            timeout=1.5,
            omitted=("work", "cleanup"),
            after_publish=release,
        )

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_held_worker_reclaimed_and_subprocess_exits_without_release(self):
        output = self.root / "shutdown"
        stage_parent = self.root / "stage"
        stage_parent.mkdir()
        script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import replay
run = replay.run
def controlled(output, fixture, **kwargs):
    return run(output, fixture, control="hold", timeout=2,
               staging_parent=Path(sys.argv[3]), **kwargs)
replay.run = controlled
raise SystemExit(replay.main(["--output", sys.argv[2]]))
"""
        command = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", script, str(replay.HERE), str(output), str(stage_parent)],
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:

            def ready():
                return next(iter(stage_parent.glob("*/result.ready")), None)

            wait_for(ready)
            pid = int(ready().read_text())
            stdout, stderr = command.communicate(timeout=7)
            self.assertEqual(command.returncode, 2, stderr.decode())
            self.assertEqual(stdout.decode().strip(), str(output / "report.json"))
            report = load(output / "report.json")
            self.assertFalse(report["complete"])
            self.assertEqual(report["tasks"][0]["outcome"], "timeout")
            self.assertFalse((output / "result.receipt.json").exists())
            self.assertFalse(list(stage_parent.iterdir()))
            with self.assertRaises(ProcessLookupError) as error:
                os.kill(pid, 0)
            self.assertEqual(error.exception.errno, errno.ESRCH)
        finally:
            reap_owned_test_group(command)

    def test_two_independent_repairs_for_same_line(self):
        source = self.fixture["candidate"]
        variants = [
            (source, ("saved", False)),
            (
                source.replace('return "saved", None', 'return "retryable", None', 1),
                ("retryable", False),
            ),
            (
                source.replace('return "saved", None', 'return "saved", handle.close()', 1),
                ("saved", True),
            ),
            (self.fixture["base"], ("retryable", True)),
        ]

        class Handle:
            closed = False

            def close(self):
                self.closed = True

        def fail(_handle):
            raise OSError("synthetic data unavailable")

        for code, expected in variants:
            scope = {}
            exec(compile(code, "<repository-owned-fixture>", "exec"), scope)  # noqa: S102
            handle = Handle()
            status, _ = scope["save"](lambda handle=handle: handle, fail)
            self.assertEqual((status, handle.closed), expected)


if __name__ == "__main__":
    unittest.main()
