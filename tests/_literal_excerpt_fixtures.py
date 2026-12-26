import json
from pathlib import Path

from code_forge.backend import BackendConfig
from code_forge.baseline import ResolvedReview
from code_forge.factories import build_l1_provider

DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,3 @@\n one\n-old.\n+new.\n three\n"

GOOD = "one\nnew.\nthree"
BAD = "one\nnew!\nthree"


def literal_envelope(content, *, findings=None):
    return json.dumps(
        {
            "findings": findings if findings is not None else [],
            "code_excerpts": [{"file": "a.py", "start_line": 1, "end_line": 3, "content": content}],
        }
    )


def literal_backend(monkeypatch, *, kind="api"):
    monkeypatch.setenv("FORGE_L1_SERIAL", "1")
    monkeypatch.setenv("EXCERPT_TEST_KEY", "fixture-not-a-credential")
    return BackendConfig(
        name="literal-test",
        type=kind,
        model="fixture",
        format="openai",
        base_url="https://example.invalid",
        api_key_env="EXCERPT_TEST_KEY",
        timeout_s=10,
    )


def literal_provider(backend, diff=DIFF):
    return build_l1_provider(
        "auto",
        ResolvedReview([Path("a.py")], None, diff, "git"),
        backend=backend,
        max_attempts=1,
        initial_delay_s=0,
    )
