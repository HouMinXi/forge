"""Prove that held-out Git configuration does not reorder frozen patches."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent


class HoldoutReplay(unittest.TestCase):
    def test_configured_order_and_rendering_do_not_change_frozen_json(self):
        repo = os.environ.get("OMNI_REPO")
        self.assertIsNotNone(repo, "set OMNI_REPO to the checkout with the frozen objects")
        env = {
            key: value
            for key, value in os.environ.items()
            if key != "GIT_CONFIG_PARAMETERS" and not key.startswith("GIT_CONFIG_")
        }
        cmd = [sys.executable, str(HERE / "freeze-holdouts.py"), repo]
        expected = (HERE / "holdouts.json").read_bytes()
        self.assertEqual(subprocess.check_output(cmd, env=env, timeout=40), expected)
        with tempfile.TemporaryDirectory() as tmp:
            order = Path(tmp) / "order"
            order.write_text("tests/**\nsrc/**\nopen-sse/**\n", encoding="utf-8")
            dirty = {
                **env,
                "GIT_CONFIG_COUNT": "4",
                "GIT_CONFIG_KEY_0": "diff.orderFile",
                "GIT_CONFIG_VALUE_0": str(order),
                "GIT_CONFIG_KEY_1": "diff.suppressBlankEmpty",
                "GIT_CONFIG_VALUE_1": "true",
                "GIT_CONFIG_KEY_2": "diff.mnemonicPrefix",
                "GIT_CONFIG_VALUE_2": "true",
                "GIT_CONFIG_KEY_3": "diff.interHunkContext",
                "GIT_CONFIG_VALUE_3": "99",
            }
            self.assertEqual(subprocess.check_output(cmd, env=dirty, timeout=40), expected)


if __name__ == "__main__":
    unittest.main()
