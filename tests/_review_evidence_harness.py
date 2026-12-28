"""Shared fixtures for review evidence settlement tests.

Kept outside test modules so tests can share construction helpers without
importing another test module or calling its test functions.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from code_forge.autofix import StubAutoFixer
from code_forge.baseline import ResolvedReview
from code_forge.falsify import StubFalsifier
from code_forge.llm_invoke import Usage
from code_forge.machine import StateMachine
from code_forge.source import compute_source_hash
from code_forge.state import _PASS_NAMES, Disposition, Mode, StateFinding, Verdict, load_state
from tests._outside_gate import outside_gate_root

CONTENT = "const context = 1;\nconst value = 2;\nconst end = 3;\n"
DIFF = (
    "diff --git a/control.ts b/control.ts\n"
    "--- a/control.ts\n+++ b/control.ts\n"
    "@@ -1,2 +1,3 @@\n const context = 1;\n"
    "+const value = 2;\n const end = 3;\n"
)


def _finding(audit=False, disposition=Disposition.UNCERTAIN):
    return StateFinding(
        id="RECEIPT_UNTRUSTED" if audit else "l1-expert-untrusted-product",
        fingerprint="receipt-metadata" if audit else "product",
        source="UNTRUSTED",
        disposition=disposition,
        file="control.ts",
        line_range=[2, 2],
        description="excerpt metadata" if audit else "Product candidate without usable evidence",
    )


def _machine(tmp_path, mode=Mode.LOCAL, provider=None):
    (tmp_path / "control.ts").write_text(CONTENT, encoding="utf-8")
    resolved = ResolvedReview([Path("control.ts")], None, DIFF, "git")
    return StateMachine(
        mode=mode,
        falsifier=StubFalsifier(),
        autofixer=StubAutoFixer(),
        revert_fn=lambda finding: None,
        resolved_review=resolved,
        source_hash=compute_source_hash(git_diff=DIFF),
        baseline_spec_repr="uncertainty fixture",
        cwd=tmp_path,
        test_config_root=outside_gate_root(tmp_path),  # #160
        registry={},
        l0_runner=lambda *args: ([], []),
        l1_provider=provider or (lambda: ([], [], Usage(), 0.0)),
        l2_runner=lambda *args, **kwargs: ([], []),
        max_total_rounds=3,
    )


def _complete_excerpts():
    return [
        {
            "file": "control.ts",
            "start_line": 1,
            "end_line": 3,
            "content": CONTENT,
            "pass_name": name,
        }
        for name in _PASS_NAMES
    ]


def run_native_local_required_context_case(tmp_path, case):
    """A fixed toy numeric behavior; the local responder is not a model."""
    from dataclasses import asdict
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    import code_forge.llm_invoke as invoke_module
    from code_forge.backend import BackendConfig
    from code_forge.falsify_real import RealFalsifier
    from code_forge.frozen_source import FrozenSource
    from code_forge.visible_evidence import LocalReviewContext

    frozen = tmp_path / "frozen"
    frozen.mkdir()

    from tests._git_env import clean_git_env

    def git(*args):
        return (
            subprocess.check_output(["git", "-C", str(frozen), *args], timeout=10, env=clean_git_env())
            .decode()
            .strip()
        )

    git("init", "-q", "--template=")
    (frozen / "control.ts").write_text(CONTENT)
    (frozen / "wrapper.txt").write_text("expected number is set in setting.txt\n")
    expected_text = "expected = 3\n" if case == "different" else "expected = 2\n"
    (frozen / "setting.txt").write_text(expected_text)
    (frozen / "other1.txt").write_text("unrelated note one\n")
    (frozen / "other2.txt").write_text("unrelated note two\n")
    git("add", ".")
    tree = git("write-tree")
    reader = FrozenSource(
        frozen, "synthetic-context", tree, blob_limit=4096, cache_limit=8192, git_timeout=5
    )
    a = reader.read("control.ts", 2, 2)
    b = reader.read("wrapper.txt", 1, 1)
    c = reader.read("setting.txt", 1, 1)
    d = reader.read("other1.txt", 1, 1)
    e = reader.read("other2.txt", 1, 1)
    context = (("r:b", b), ("r:c", c))
    if case == "missing_context":
        context = context[:1]
    elif case == "extra_context":
        context += (("r:d", d),)
    finding = StateFinding(
        id="l1-qodo-toy-number",
        fingerprint="toy-number",
        source="L1",
        disposition=Disposition.UNCERTAIN,
        file="control.ts",
        line_range=[2, 2],
        description="the displayed number differs from the configured fixture number",
        excerpt=a.text,
    )
    prepared_context = LocalReviewContext(
        finding.id if case != "wrong_finding" else "another-fixture",
        "r",
        "r:a",
        (("r:a", a),),
        context,
        (
            ("ab", frozenset({a.span, b.span})),
            ("bc", frozenset({b.span, c.span})),
            ("unrelated", frozenset({d.span, e.span})),
        ),
        1 if case == "budget" else 16384,
    )
    captured = []
    shared_transport_calls = []
    original_transport = invoke_module._invoke_openai

    def shared_transport(*args, **kwargs):
        shared_transport_calls.append(True)
        return original_transport(*args, **kwargs)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.loads(body)
            blocks = payload["messages"][0]["content"]
            captured.append(blocks)
            # This responder implements only the toy oracle: compare two
            # literal expected labels in the manually supplied fixed records.
            # It is neither a general verifier nor a model.
            matching = any(
                item["text"]
                == json.dumps(
                    {
                        "kind": "forge.evidence.v1",
                        "ref": "r:c",
                        "span": asdict(c.span),
                        "source_text": "expected = 3\n",
                    },
                    ensure_ascii=True,
                    sort_keys=True,
                    allow_nan=False,
                    separators=(",", ":"),
                )
                for item in blocks
            )
            verdict = "CONFIRMED" if matching else "DISMISSED"
            reply = json.dumps(
                {
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "content": json.dumps(
                                    {
                                        "verdict": verdict,
                                        "reasoning": "fixed comparison of toy literal values",
                                    }
                                )
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    review = tmp_path / "review"
    review.mkdir()
    try:
        backend = BackendConfig(
            name="synthetic-context",
            type="api",
            model="fixture",
            format="openai",
            base_url=f"http://127.0.0.1:{server.server_port}",
            stream=False,
            max_tokens=64,
        )
        machine = _machine(
            review,
            mode=Mode.CI,
            provider=lambda: (
                [finding],
                [] if case == "missing_root" else _complete_excerpts(),
                Usage(),
                0.0,
            ),
        )
        machine.falsifier = RealFalsifier(
            backend=backend,
            diff_text=DIFF,
            local_fixture_context=prepared_context,
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(invoke_module, "_invoke_openai", shared_transport)
            verdict = machine.run()
        state = load_state(review / ".code-forge/state.json")
        if case in ("agree", "different", "missing_root"):
            assert len(captured) == 1
            assert shared_transport_calls == [True]
            texts = [item["text"] for item in captured[0]]
            assert texts[1] == "Active evidence (explicit local fixture)"
            assert texts[3] == "Host required context (not active references)"
            assert [json.loads(texts[i])["ref"] for i in (2, 4, 5)] == ["r:a", "r:b", "r:c"]
            assert json.loads(texts[2])["source_text"] == a.text
            assert json.loads(texts[4])["source_text"] == b.text
            assert json.loads(texts[5])["source_text"] == c.text
            assert "unrelated note" not in "".join(texts)
            stored = next(f for f in state.findings if f.id == finding.id)
            assert stored.disposition is (
                Disposition.CONFIRMED if case == "different" else Disposition.DISMISSED
            )
            assert verdict is (Verdict.PASS if case == "agree" else Verdict.FAIL)
            if case == "missing_root":
                assert state.consecutive_clean_rounds == 0
                for i in (1, 2, 3):
                    receipt = json.loads(
                        (review / ".code-forge/receipts" / f"receipt-c1p{i}.json").read_text()
                    )
                    assert receipt["code_excerpts"] == []
        else:
            assert captured == []
            # The budget refusal occurs at final transport admission, before any wire send.
            assert shared_transport_calls == ([True] if case == "budget" else [])
            assert verdict is Verdict.FAIL
            assert not state.converged and state.consecutive_clean_rounds == 0
            assert (
                next(f for f in state.findings if f.id == finding.id).disposition
                is Disposition.UNCERTAIN
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
