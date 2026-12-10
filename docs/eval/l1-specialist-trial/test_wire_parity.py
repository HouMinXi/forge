"""Controls for request parity, including the documented command."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from replay import digest, encoded
from wire_parity import ARMS, compare, freeze, main

HERE = Path(__file__).resolve().parent


class WireParity(unittest.TestCase):
    def test_public_command_captures_actual_bodies_and_rejects_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            result = subprocess.run(
                [sys.executable, "-B", str(HERE / "wire_parity.py"), "--output", str(output)],
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            report = json.loads((output / "parity-report.json").read_bytes())
            plan_bytes = (output / "plan.json").read_bytes()
            plan = json.loads(plan_bytes)
            self.assertEqual(report["plan_sha256"], digest(plan_bytes))
            self.assertTrue(report["complete"])
            self.assertTrue(report["passed"])
            self.assertEqual(set(plan["evidence"]), {"base", "candidate", "diff", "contract", "callers"})
            for name, control in report["controls"].items():
                with self.subTest(control=name):
                    self.assertEqual(control["observed_requests"], 8)
                    self.assertEqual(control["status"], "complete")
                    self.assertEqual(control["expected_requests"], 8)
                    self.assertEqual(control["eligible_for_attribution"], name == "role-only")
                    records = []
                    for entry in control["captures"]:
                        raw = (output / entry["file"]).read_bytes()
                        self.assertEqual(entry["sha256"], digest(raw))
                        self.assertEqual(entry["bytes"], len(raw))
                        records.append((tuple(entry["slot"]), entry["path"], raw))
                    self.assertEqual(
                        json.loads(encoded(compare(plan, records)))["violations"], control["violations"]
                    )
                    if name == "role-only":
                        self.assertEqual(compare(plan, list(reversed(records)))["violations"], [])
                        self.assertFalse(
                            compare(plan, records[:-1] + [records[0]])["eligible_for_attribution"]
                        )
                        self.assertEqual(
                            {
                                v["reason"]
                                for v in compare(plan, records[:-1] + [records[0]])["violations"]
                            },
                            {"duplicate", "missing"},
                        )
                    elif name == "missing-caller":
                        self.assertEqual(
                            control["violations"],
                            [{"slot": ["B", "failure"], "reason": "evidence.callers"}],
                        )
                    else:
                        self.assertEqual(
                            control["violations"], [{"slot": ["B", "failure"], "reason": "settings"}]
                        )

    def test_failed_invocation_preserves_prior_receipts_and_invalidates_batch(self):
        script = """
import sys
from pathlib import Path
from unittest.mock import patch
import wire_parity

root = Path(sys.argv[1])
original = wire_parity.llm_invoke
calls = 0
mode = sys.argv[2]

def fail(*args, **kwargs):
    global calls
    calls += 1
    if mode == "early" and calls >= 2:
        assert (root / "role-only-00.request.json").is_file()
        raise RuntimeError("private exception text")
    result = original(*args, **kwargs)
    if mode == "late" and calls >= 8:
        raise RuntimeError("private exception text")
    return result

with patch.object(wire_parity, "llm_invoke", side_effect=fail):
    code = wire_parity.main(["--output", str(root)])
assert calls == (2 if mode == "early" else 8)
raise SystemExit(code)
"""
        for mode, observed in (("early", 1), ("late", 8)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "out"
                command = subprocess.run(
                    [sys.executable, "-B", "-c", script, str(root), mode],
                    cwd=HERE,
                    env={**os.environ, "PYTHONPATH": str(HERE.parents[2] / "src")},
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(command.returncode, 2, command.stderr.decode())
                report_path = root / "parity-report.json"
                self.assertEqual(command.stdout.decode().strip(), str(report_path))
                report_bytes = report_path.read_bytes()
                self.assertNotIn(b"private exception text", report_bytes)
                report = json.loads(report_bytes)
                self.assertFalse(report["complete"])
                self.assertFalse(report["passed"])
                control = report["controls"]["role-only"]
                self.assertEqual(control["status"], "interrupted")
                self.assertEqual(control["failure"]["stage"], "invoke")
                self.assertEqual(control["observed_requests"], observed)
                self.assertEqual(len(control["captures"]), observed)
                self.assertEqual(len(control["violations"]), 8 - observed)
                for entry in control["captures"]:
                    self.assertEqual(digest((root / entry["file"]).read_bytes()), entry["sha256"])
                for name in ("missing-caller", "settings-drift"):
                    self.assertEqual(report["controls"][name]["status"], "not_started")
                    self.assertEqual(report["controls"][name]["observed_requests"], 0)
                self.assertFalse(
                    any(item["eligible_for_attribution"] for item in report["controls"].values())
                )

    def test_reordering_caller_evidence_does_not_make_a_fair_pair(self):
        from wire_parity import PATH, prompt_for

        plan = freeze()
        records = []
        for arm in ARMS:
            for task in plan["ordered_tasks"]:
                slot = arm, task
                prompt = json.loads(prompt_for(plan, slot))
                if slot == ("B", "failure"):
                    prompt["evidence"]["callers"] = list(reversed(prompt["evidence"]["callers"]))
                wire = encoded(
                    {
                        **plan["settings"],
                        "messages": [{"role": "user", "content": encoded(prompt).decode()}],
                    }
                )
                records.append((slot, PATH, wire))
        self.assertEqual(
            compare(plan, records)["violations"],
            [{"slot": ("B", "failure"), "reason": "evidence.callers"}],
        )

    def test_capture_write_error_revokes_even_the_completed_control(self):
        original = Path.write_bytes

        def write_bytes(path, data):
            if path.name == "missing-caller-01.request.tmp":
                raise OSError("local capture write failed")
            return original(path, data)

        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "write_bytes", write_bytes):
            root = Path(tmp) / "out"
            with patch("builtins.print"):
                self.assertEqual(main(["--output", str(root)]), 2)
            report = json.loads((root / "parity-report.json").read_bytes())
            self.assertFalse(report["complete"])
            controls = report["controls"]
            self.assertTrue(controls["role-only"]["control_passed"])
            self.assertFalse(controls["role-only"]["eligible_for_attribution"])
            self.assertEqual(controls["missing-caller"]["failure"]["stage"], "capture_write")
            self.assertEqual(controls["missing-caller"]["observed_requests"], 1)
            self.assertEqual(controls["settings-drift"]["status"], "not_started")
            self.assertEqual(len(list(root.glob("*.request.json"))), 9)
