"""Offline regression oracles for identity across Forge review boundaries."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from code_forge import factories, llm_invoke, outlet_c
from code_forge.backend import BackendConfig
from code_forge.baseline import ResolvedReview
from code_forge.llm_invoke import LLMResult, Usage
from code_forge.disposition import Disposition
from code_forge.falsify import Falsifier
from code_forge.state import StateFinding

SAME_ANCHOR_DIFF = "\n".join(
    [
        "diff --git a/pkg/service.py b/pkg/service.py",
        "index 1111111..2222222 100644",
        "--- a/pkg/service.py",
        "+++ b/pkg/service.py",
        "@@ -10,3 +10,6 @@ def handle(req):",
        "     if req is None:",
        "         return None",
        "+    if req.limit <= 0:",
        "+        return fallback(req)",
        "+    cache[req.id] = True",
        "     return process(req)",
        "",
    ]
)

SECOND_FILE_DIFF = "\n".join(
    [
        "diff --git a/pkg/other.py b/pkg/other.py",
        "index 3333333..4444444 100644",
        "--- a/pkg/other.py",
        "+++ b/pkg/other.py",
        "@@ -1,2 +1,3 @@",
        " x = 1",
        "+y = 2",
        " z = 3",
        "",
    ]
)

SHARED_EXCERPT = "    if req.limit <= 0:\n        return fallback(req)"

VALID_EXCERPTS = [
    {
        "file": "pkg/service.py",
        "start_line": 10,
        "end_line": 15,
        "content": (
            "    if req is None:\n"
            "        return None\n"
            "    if req.limit <= 0:\n"
            "        return fallback(req)\n"
            "    cache[req.id] = True\n"
            "    return process(req)"
        ),
    }
]

OTHER_EXCERPTS = [
    {
        "file": "pkg/other.py",
        "start_line": 1,
        "end_line": 3,
        "content": "x = 1\ny = 2\nz = 3",
    }
]

CLAIM_QUOTA = {
    "severity": "P1",
    "file": "pkg/service.py",
    "line": 12,
    "description": "Zero limit bypasses quota accounting before fallback",
    "excerpt": SHARED_EXCERPT,
}

CLAIM_AUDIT = {
    "severity": "P2",
    "file": "pkg/service.py",
    "line": 12,
    "description": "Fallback branch omits rejected-request audit counter",
    "excerpt": SHARED_EXCERPT,
}


class ClaimSelectiveFalsifier(Falsifier):
    def __init__(self, confirm_substring: str) -> None:
        self.confirm_substring = confirm_substring
        self.calls: list[tuple[str, str]] = []

    def falsify(self, finding: StateFinding, *, host_audit=None) -> Disposition:
        self.calls.append((finding.id, finding.description))
        if self.confirm_substring in finding.description:
            return Disposition.CONFIRMED
        return Disposition.DISMISSED


def _write_matching_worktree(wt: Path) -> None:
    (wt / "pkg").mkdir(parents=True, exist_ok=True)
    (wt / "pkg" / "service.py").write_text(
        "\n".join(
            [f"# pad {i}" for i in range(1, 10)]
            + [
                "    if req is None:",
                "        return None",
                "    if req.limit <= 0:",
                "        return fallback(req)",
                "    cache[req.id] = True",
                "    return process(req)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (wt / "pkg" / "other.py").write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")


@pytest.mark.parametrize("provider", ["grouped-a", "chunked-c"])
@pytest.mark.parametrize("case", ["distinct", "reversed", "exact-repeat"])
def test_overlapping_slices_do_not_confuse_claims(tmp_path, monkeypatch, provider, case):
    _write_matching_worktree(tmp_path)
    monkeypatch.chdir(tmp_path)
    subject = Path("pkg/service.py")
    resolved = ResolvedReview([subject], "1111111", SAME_ANCHOR_DIFF, "git")
    repeat = case == "exact-repeat"
    first = CLAIM_QUOTA if case == "reversed" else CLAIM_AUDIT
    second = CLAIM_AUDIT if repeat or case == "reversed" else CLAIM_QUOTA
    first_payload = {"findings": [first], "code_excerpts": VALID_EXCERPTS}
    second_payload = {"findings": [second], "code_excerpts": VALID_EXCERPTS}
    empty = {"findings": [], "code_excerpts": VALID_EXCERPTS}
    calls = []
    if provider == "grouped-a":
        replies = iter([first_payload, empty, empty, second_payload, empty, empty])

        def reply(*args, **kwargs):
            calls.append(1)
            return LLMResult(content=next(replies), usage=Usage(10, 10))

        backend = BackendConfig("probe", "api", "probe-model", format="openai", max_tokens=1024)
        with (
            patch.object(llm_invoke, "llm_invoke", side_effect=reply),
            patch.object(factories, "_serial_passes_requested", return_value=True),
        ):
            run = factories.build_grouped_l1_provider(
                "real",
                [{"name": name, "resolved": resolved} for name in ("first", "second")],
                backend=backend,
                max_attempts=1,
                initial_delay_s=0.0,
            )
            rows, _, _, _ = run()
        ids = [f.id for f in rows if f.source == "L1"]
        descriptions = [f.description for f in rows if f.source == "L1"]
    else:
        # Production splitting normally partitions by file; inject an overlapping
        # partition to exercise the reducer, not to claim the splitter emits it.
        monkeypatch.setenv("FORGE_DIFF_CHUNK_THRESHOLD_KB", "0")
        monkeypatch.setattr(outlet_c, "_split_diff_by_file", lambda _diff: [SAME_ANCHOR_DIFF] * 2)

        def spawn(pass_name, _diff):
            calls.append(pass_name)
            if pass_name != "qodo":
                return json.dumps(empty)
            return json.dumps(first_payload if calls.count("qodo") == 1 else second_payload)

        l2 = ClaimSelectiveFalsifier("Zero limit bypasses quota")
        outlet_c.run_outlet_c(
            resolved_review=resolved,
            source_hash="cross-slice-probe",
            cwd=tmp_path,
            spawn_fn=spawn,
            falsifier=l2,
            max_total_rounds=1,
            clean_round_threshold=1,
            l2_runner=lambda *a, **kw: [],
        )
        ids = [finding_id for finding_id, _ in l2.calls]
        descriptions = [desc for _, desc in l2.calls]
        state = json.loads((tmp_path / ".code-forge/state.json").read_text())
        receipt = json.loads((tmp_path / ".code-forge/receipts/receipt-c1p1.json").read_text())
        expected_by_id = {
            finding_id: "CONFIRMED" if "Zero limit bypasses quota" in desc else "DISMISSED"
            for finding_id, desc in l2.calls
        }
        assert {row["id"]: row["disposition"] for row in state["findings"]} == expected_by_id
        assert [row["disposition"] for row in receipt["findings"]] == [
            expected_by_id[finding_id] for finding_id in ids
        ]
        assert calls.count("qodo") == 2
    assert len(calls) == 6
    expected = [f"[qodo] {CLAIM_AUDIT['description']}"]
    if not repeat:
        expected.append(f"[qodo] {CLAIM_QUOTA['description']}")
    assert sorted(descriptions) == sorted(expected)

    assert len(set(ids)) == len(ids), ids
