"""Controls for request parity, including the documented command."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from replay import digest, encoded
from wire_parity import ARMS, compare, freeze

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
            self.assertTrue(report["passed"])
            self.assertEqual(set(plan["evidence"]), {"base", "candidate", "diff", "contract", "callers"})
            for name, control in report["controls"].items():
                with self.subTest(control=name):
                    self.assertEqual(control["observed_requests"], 8)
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
