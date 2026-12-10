"""External reader checks for the saved local parity evidence."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import wire_parity

HERE = Path(__file__).resolve().parent


class VerifyWireParity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "evidence"

    def generate(self, expected=0):
        with patch("builtins.print"):
            self.assertEqual(wire_parity.main(["--output", str(self.root)]), expected)

    def check(self, code):
        result = subprocess.run(
            [sys.executable, "-B", str(HERE / "verify_wire_parity.py"), str(self.root)],
            capture_output=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_complete_batch_passes(self):
        self.generate()
        self.assertEqual(
            self.check(0),
            {
                "evidence_consistent": True,
                "complete": True,
                "passed": True,
                "captures": {"role-only": 8, "missing-caller": 8, "settings-drift": 8},
            },
        )

    def test_changed_bytes_fail_even_with_refreshed_hash(self):
        self.generate()
        path = self.root / "role-only-00.request.json"
        body = json.loads(path.read_bytes())
        body["temperature"] = 0.5
        raw = wire_parity.encoded(body)
        path.write_bytes(raw)
        self.assertRegex(self.check(1)["error"], "SHA-256|byte count")
        report_path = self.root / "parity-report.json"
        report = json.loads(report_path.read_bytes())
        report["controls"]["role-only"]["captures"][0].update(
            bytes=len(raw), sha256=wire_parity.digest(raw)
        )
        report_path.write_bytes(wire_parity.encoded(report))
        self.assertIn("violations", self.check(1)["error"])

    def test_unlisted_and_missing_files_fail(self):
        self.generate()
        extra = self.root / "unlisted.request.json"
        extra.write_text("{}")
        self.assertIn("unlisted", self.check(1)["error"])
        extra.unlink()
        (self.root / "role-only-00.request.json").unlink()
        self.assertIn("missing", self.check(1)["error"])

    def test_saved_interruption_with_all_eight_captures_cannot_be_promoted(self):
        invoke = wire_parity.llm_invoke
        count = 0

        def fail_after_receiver(*args, **kwargs):
            nonlocal count
            count += 1
            result = invoke(*args, **kwargs)
            if count == 8:
                raise RuntimeError("after final receipt")
            return result

        with patch.object(wire_parity, "llm_invoke", side_effect=fail_after_receiver):
            self.generate(2)
        result = self.check(2)
        self.assertTrue(result["evidence_consistent"])
        self.assertFalse(result["complete"])
        self.assertFalse(result["passed"])
        self.assertEqual(result["captures"], {"role-only": 8, "missing-caller": 0, "settings-drift": 0})

        report_path = self.root / "parity-report.json"
        report = json.loads(report_path.read_bytes())
        report["controls"]["role-only"]["eligible_for_attribution"] = True
        report_path.write_bytes(wire_parity.encoded(report))
        self.assertIn("attribution", self.check(1)["error"])

    def test_capture_write_failure_preserves_completed_control(self):
        write_bytes = Path.write_bytes

        def fail_second_capture(path, data):
            if path.name == "missing-caller-01.request.tmp":
                raise OSError("capture failed")
            return write_bytes(path, data)

        with patch.object(Path, "write_bytes", fail_second_capture):
            self.generate(2)
        result = self.check(2)
        self.assertTrue(result["evidence_consistent"])
        self.assertEqual(result["captures"], {"role-only": 8, "missing-caller": 1, "settings-drift": 0})

    def test_plan_replacement_and_duplicate_slot_fail(self):
        self.generate()
        plan = self.root / "plan.json"
        raw = plan.read_bytes()
        plan.write_bytes(raw + b" ")
        self.assertIn("pinned fixture", self.check(1)["error"])
        plan.write_bytes(raw)

        path = self.root / "parity-report.json"
        report = json.loads(path.read_bytes())
        captures = report["controls"]["role-only"]["captures"]
        captures[1]["slot"] = captures[0]["slot"]
        path.write_bytes(wire_parity.encoded(report))
        self.assertIn("slot", self.check(1)["error"])
