# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from code_forge import factories, llm_invoke
from code_forge.autofix import StubAutoFixer
from code_forge.backend import BackendConfig
from code_forge.baseline import ResolvedReview
from code_forge.disposition import Disposition
from code_forge.falsify import Falsifier
from code_forge.llm_invoke import FalsifyProtocolError, LLMResult, Usage
from code_forge.machine import Mode, StateMachine
from code_forge.outlet_c import run_outlet_c
from code_forge.review_send_admission import (
    ReviewSendLimits,
    review_send_admission,
)
from code_forge.state import StateFinding, Verdict, load_state
from tests._literal_excerpt_fixtures import BAD, DIFF, literal_envelope
from tests.test_review_send_admission import server  # noqa: F401

_BASE_CONTEXT = [
    "    if req is None:",
    "        return None",
]
_BASE_ADDED = [
    "    if req.limit <= 0:",
    "        return fallback(req)",
    "    cache[req.id] = True",
]
_BASE_TRAILING = "    return process(req)"
_BASE_START = 10
_BASE_OLD_COUNT = len(_BASE_CONTEXT) + 1
_BASE_POST_LINES = [*_BASE_CONTEXT, *_BASE_ADDED, _BASE_TRAILING]
_BASE_END = _BASE_START + len(_BASE_POST_LINES) - 1
_BASE_CLAIM_LINE = _BASE_START + len(_BASE_CONTEXT)
_PADDING_LINES = [f"# additional body context {i}" for i in range(20)]


def _build_sample(extra_lines: list[str] | None = None) -> dict:
    extra = list(extra_lines or [])
    post_lines = [*_BASE_POST_LINES, *extra]
    diff = "\n".join(
        [
            "diff --git a/pkg/service.py b/pkg/service.py",
            "index 1111111..2222222 100644",
            "--- a/pkg/service.py",
            "+++ b/pkg/service.py",
            f"@@ -{_BASE_START},{_BASE_OLD_COUNT} +{_BASE_START},{len(post_lines)} @@ def handle(req):",
            *(" " + line for line in _BASE_CONTEXT),
            *("+" + line for line in _BASE_ADDED),
            " " + _BASE_TRAILING,
            *("+" + line for line in extra),
            "",
        ]
    )
    sample = {
        "diff": diff,
        "excerpts": [
            {
                "file": "pkg/service.py",
                "start_line": _BASE_START,
                "end_line": _BASE_END,
                "content": "\n".join(_BASE_POST_LINES),
            }
        ],
        "worktree": [f"# pad {i}" for i in range(1, _BASE_START)] + post_lines,
    }
    if extra:
        sample["pad_excerpt"] = {
            "file": "pkg/service.py",
            "start_line": _BASE_END + 1,
            "end_line": _BASE_END + len(extra),
            "content": "\n".join(extra),
        }
    return sample


BASE_SAMPLE = _build_sample()
SAME_ANCHOR_DIFF = BASE_SAMPLE["diff"]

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

SHARED_EXCERPT = "\n".join(_BASE_ADDED[:2])
HISTORY_EXCERPT = "\n".join([_BASE_CONTEXT[1], _BASE_ADDED[0], _BASE_ADDED[1]])
VALID_EXCERPTS = BASE_SAMPLE["excerpts"]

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
    "line": _BASE_CLAIM_LINE,
    "description": "Zero limit bypasses quota accounting before fallback",
    "excerpt": SHARED_EXCERPT,
}

CLAIM_AUDIT = {
    "severity": "P2",
    "file": "pkg/service.py",
    "line": _BASE_CLAIM_LINE,
    "description": "Fallback branch omits rejected-request audit counter",
    "excerpt": SHARED_EXCERPT,
}

HISTORY_CLAIM = dict(
    CLAIM_QUOTA,
    severity="P3",
    line=_BASE_CLAIM_LINE,
    excerpt=HISTORY_EXCERPT,
)


class ClaimSelectiveFalsifier(Falsifier):
    def __init__(self, confirm_substring: str) -> None:
        self.confirm_substring = confirm_substring
        self.calls: list[tuple[str, str]] = []

    def falsify(self, finding: StateFinding, *, host_audit=None) -> Disposition:
        self.calls.append((finding.id, finding.description))
        if self.confirm_substring in finding.description:
            return Disposition.CONFIRMED
        return Disposition.DISMISSED


class SequenceFalsifier(Falsifier):
    def __init__(self, dispositions: list[Disposition]) -> None:
        if any(d in (Disposition.FIXED, Disposition.STYLE) for d in dispositions):
            raise ValueError("FIXED/STYLE are historical snapshot inputs, not falsifier verdicts")
        self.dispositions = list(dispositions)

    def falsify(self, finding: StateFinding, *, host_audit=None) -> Disposition:
        return self.dispositions.pop(0)


def _write_matching_worktree(wt: Path, sample: dict | None = None) -> None:
    sample = sample or BASE_SAMPLE
    (wt / "pkg").mkdir(parents=True, exist_ok=True)
    (wt / "pkg" / "service.py").write_text(
        "\n".join(sample["worktree"]) + "\n",
        encoding="utf-8",
    )
    (wt / "pkg" / "other.py").write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")


def _run_outlet_a_round(
    wt: Path,
    ordered_qodo_claims: list[dict],
    falsifier: Falsifier,
    *,
    grouped: bool = False,
    following_claims: list[dict] | None = None,
    following_rounds: list[list[dict]] | None = None,
    roomy_diff: bool = False,
    duplicate_padding: bool = False,
    clean_round_threshold: int = 1,
    historical_dispositions: dict[int, Disposition] | None = None,
) -> tuple[Verdict, dict, dict]:
    rounds = [ordered_qodo_claims]
    if following_claims is not None:
        rounds.append(following_claims)
    rounds.extend(following_rounds or [])
    extra: list[str] = []
    if roomy_diff or len(rounds) > 1 or duplicate_padding:
        extra = list(_PADDING_LINES)
        if duplicate_padding:
            extra[:0] = list(_BASE_ADDED[:2])
    sample = _build_sample(extra)
    _write_matching_worktree(wt, sample)
    diff = sample["diff"]
    excerpts = sample["excerpts"]
    if following_rounds is not None and extra:
        excerpts = [*excerpts, sample["pad_excerpt"]]
    clean = {"findings": [], "code_excerpts": excerpts}
    responses = [
        {"qodo": {"findings": claims, "code_excerpts": excerpts}, "expert": clean, "adversarial": clean}
        for claims in rounds
    ]
    resolved = ResolvedReview([Path("pkg/service.py")], "1111111", diff, "git")
    backend = BackendConfig("probe", "api", "probe-model", format="openai", max_tokens=1024)
    answer_iter = iter(batch[role] for batch in responses for role in ("qodo", "expert", "adversarial"))

    def fake_invoke(_prompt, **_kw):
        return LLMResult(content=next(answer_iter), usage=Usage(10, 10))

    with (
        patch.object(llm_invoke, "llm_invoke", fake_invoke),
        patch.object(factories, "_serial_passes_requested", return_value=True),
    ):
        provider = factories.build_l1_provider(
            "real", resolved, backend=backend, max_attempts=1, initial_delay_s=0.0
        )
        if grouped:
            provider = factories.build_grouped_l1_provider(
                "real",
                [{"name": "test", "resolved": resolved}],
                backend=backend,
                max_attempts=1,
                initial_delay_s=0.0,
            )
        sm = StateMachine(
            mode=Mode.LOCAL,
            falsifier=falsifier,
            autofixer=StubAutoFixer(),
            revert_fn=lambda _f: None,
            resolved_review=resolved,
            source_hash="outlet-a-sha",
            baseline_spec_repr="git:1111111",
            cwd=wt,
            registry={},
            l0_runner=lambda _r, _f: ([], []),
            l1_provider=provider,
            l2_runner=lambda *a, **kw: [],
            max_total_rounds=len(responses),
            clean_round_threshold=clean_round_threshold,
        )
        if historical_dispositions:
            real_run_l1 = sm._run_l1_phase

            def run_l1_with_historical_disposition():
                findings, excerpts = real_run_l1()
                disposition = historical_dispositions.get(sm._state.round)
                if disposition is not None:
                    assert len(findings) == 1
                    finding = findings[0]
                    assert finding.disposition is Disposition.CONFIRMED
                    # Test-only historical snapshot input: the falsifier still
                    # returned a valid verdict; FIXED/STYLE are state-machine
                    # history, not Falsifier.falsify outputs.
                    finding.disposition = disposition
                return findings, excerpts

            sm._run_l1_phase = run_l1_with_historical_disposition
        verdict = sm.run()

    state_json = json.loads((wt / ".code-forge" / "state.json").read_text(encoding="utf-8"))
    receipt_json = json.loads(
        (wt / ".code-forge" / "receipts" / "receipt-c1p1.json").read_text(encoding="utf-8")
    )
    return verdict, state_json, receipt_json


def test_same_claim_bad_excerpt_does_not_hide_bound_excerpt(tmp_path):
    bad = dict(CLAIM_QUOTA, excerpt="this line is absent")
    for index, pair in enumerate(([bad, CLAIM_QUOTA], [CLAIM_QUOTA, bad])):
        falsifier = ClaimSelectiveFalsifier(CLAIM_QUOTA["description"])
        _, state, receipt = _run_outlet_a_round(tmp_path / str(index), [*pair, CLAIM_QUOTA], falsifier)

        assert len(falsifier.calls) == 2
        assert len({fid for fid, _ in falsifier.calls}) == 2
        for report in (state, receipt):
            rows = [
                row
                for row in report["findings"]
                if row["source"] == "L1" and row["file"] == "pkg/service.py"
            ]
            assert sorted(row["disposition"] for row in rows) == ["CONFIRMED", "UNCERTAIN"]
            if report is state:
                assert len({row["fingerprint"] for row in rows}) == 1


@pytest.mark.parametrize("route", ["a", "a-grouped", "c-single", "c-multi"])
@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Retail", "retail"),
        ("retail", "Retail"),
        ("R  2", "R 2"),
        ("R 2", "R  2"),
        ("Retail", "Retail"),
    ],
)
def test_literal_response_routes(tmp_path, monkeypatch, route, left, right):
    claims = [
        dict(CLAIM_QUOTA, description=f'Unexpected label "{value}" in the fallback result.')
        for value in (left, right)
    ]
    falsifier = ClaimSelectiveFalsifier(f'"{right}"')
    if route.startswith("a"):
        _verdict, state, receipt = _run_outlet_a_round(
            tmp_path,
            claims,
            falsifier,
            grouped=route == "a-grouped",
        )
    else:
        multi = route == "c-multi"
        monkeypatch.setenv("FORGE_DIFF_CHUNK_THRESHOLD_KB", "0" if multi else "100")
        _write_matching_worktree(tmp_path)

        def spawn(pass_name, chunk):
            if "pkg/service.py" not in chunk:
                return json.dumps({"findings": [], "code_excerpts": OTHER_EXCERPTS})
            return json.dumps(
                {
                    "findings": claims if pass_name == "qodo" else [],
                    "code_excerpts": VALID_EXCERPTS,
                }
            )

        resolved = ResolvedReview(
            [Path("pkg/service.py"), Path("pkg/other.py")] if multi else [Path("pkg/service.py")],
            "1111111",
            SAME_ANCHOR_DIFF + (SECOND_FILE_DIFF if multi else ""),
            "git",
        )
        run_outlet_c(
            resolved_review=resolved,
            source_hash="literal-claims",
            cwd=tmp_path,
            spawn_fn=spawn,
            falsifier=falsifier,
            max_total_rounds=1,
            clean_round_threshold=1,
            l2_runner=lambda *a, **kw: [],
        )
        store = tmp_path / ".code-forge"
        state = json.loads((store / "state.json").read_text(encoding="utf-8"))
        receipt = json.loads((store / "receipts/receipt-c1p1.json").read_text(encoding="utf-8"))

    expected = {
        f"[qodo] {claim['description']}": (
            "CONFIRMED" if f'"{right}"' in claim["description"] else "DISMISSED"
        )
        for claim in claims
    }
    assert [description for _, description in falsifier.calls] == list(expected)
    ids = {fid for fid, _ in falsifier.calls}
    assert len(ids) == len(expected)
    for report in (state, receipt):
        rows = [
            row
            for row in report["findings"]
            if row["source"] == "L1" and row["file"] == "pkg/service.py"
        ]
        assert len(rows) == len(expected)
        assert {row["description"]: row["disposition"] for row in rows} == expected
        if left == right and route in {"a", "c-single"} and report is state:
            assert rows[0]["id"] == f"l1-qodo-{rows[0]['fingerprint']}"


@pytest.mark.parametrize(
    ("transition", "expected"),
    [
        ("narrow", "CLEAN"),
        ("widen", "CLEAN"),
        ("new-after-collision", "RESET"),
        ("new-after-singleton", "RESET"),
    ],
)
def test_literal_claim_identity_across_rounds(tmp_path, transition, expected):
    a = dict(CLAIM_QUOTA, severity="P3", description="Independent defect alpha")
    b = dict(CLAIM_AUDIT, severity="P3", description="Independent decoy beta")
    c = dict(CLAIM_QUOTA, severity="P3", description="Independent defect gamma")

    class TwoClaimFalsifier(Falsifier):
        def falsify(self, finding: StateFinding, *, host_audit=None) -> Disposition:
            return Disposition.DISMISSED if "beta" in finding.description else Disposition.CONFIRMED

    first, second = {
        "narrow": ([a, b], [a]),
        "widen": ([a], [a, b]),
        "new-after-collision": ([a, b], [c]),
        "new-after-singleton": ([a], [c]),
    }[transition]
    _, state, _ = _run_outlet_a_round(
        tmp_path,
        first,
        TwoClaimFalsifier(),
        following_claims=second,
    )
    assert len(state["round_history"]) == 2
    assert state["round_history"][0]["fixpoint"] == "RESET"
    surviving = [f for f in state["findings"] if f["source"] == "L1" and f["disposition"] == "CONFIRMED"]
    assert [f["description"] for f in surviving] == [
        f"[qodo] {(a if expected == 'CLEAN' else c)['description']}"
    ]
    assert state["round_history"][1]["fixpoint"] == expected


def test_literal_claim_line_jitter_within_excerpt_is_recurring(tmp_path):
    claim = dict(CLAIM_QUOTA, severity="P3")
    shifted = dict(claim, line=_BASE_CLAIM_LINE + 1)
    _, state, _ = _run_outlet_a_round(
        tmp_path,
        [claim],
        ClaimSelectiveFalsifier("Zero limit"),
        following_claims=[shifted],
    )
    assert len(state["round_history"]) == 2
    assert state["round_history"][0]["fixpoint"] == "RESET"
    assert state["round_history"][1]["fixpoint"] == "CLEAN"
    assert state["round_history"][0]["l1_fingerprints"] == state["round_history"][1]["l1_fingerprints"]
    surviving = [f for f in state["findings"] if f["source"] == "L1" and f["disposition"] == "CONFIRMED"]
    assert [f["description"] for f in surviving] == [f"[qodo] {claim['description']}"]


@pytest.mark.parametrize(
    "following",
    [
        pytest.param(
            {"line": _BASE_CLAIM_LINE + 1, "description": "Zero limit returns the wrong fallback value"},
            id="different-description",
        ),
        pytest.param(
            {"line": _BASE_CLAIM_LINE + 1, "excerpt": "        return fallback(req)"},
            id="different-excerpt",
        ),
        pytest.param({"line": _BASE_CLAIM_LINE + 1, "severity": "P2"}, id="different-severity"),
        pytest.param({"line": _BASE_CLAIM_LINE + 2}, id="outside-excerpt"),
    ],
)
def test_literal_claim_line_jitter_requires_same_claim_and_excerpt(tmp_path, following):
    claim = dict(CLAIM_QUOTA, severity="P3")
    _, state, _ = _run_outlet_a_round(
        tmp_path,
        [claim],
        ClaimSelectiveFalsifier("Zero limit"),
        following_claims=[dict(claim, **following)],
    )
    assert len(state["round_history"]) == 2
    assert state["round_history"][0]["fixpoint"] == "RESET"
    assert state["round_history"][1]["fixpoint"] == "RESET"


def test_literal_claim_duplicate_code_at_other_span_resets(tmp_path):
    claim = dict(CLAIM_QUOTA, severity="P3")
    _, state, _ = _run_outlet_a_round(
        tmp_path,
        [claim],
        ClaimSelectiveFalsifier("Zero limit"),
        following_claims=[dict(claim, line=_BASE_CLAIM_LINE + 1)],
        duplicate_padding=True,
    )
    assert len(state["round_history"]) == 2
    assert state["round_history"][0]["fixpoint"] == "RESET"
    assert state["round_history"][1]["fixpoint"] == "RESET"


def test_literal_claim_line_jitter_does_not_relax_prior_bucket_conflict(tmp_path):
    claim = dict(CLAIM_QUOTA, severity="P3")
    sibling = dict(claim, description="Zero limit skips fallback audit")
    _, state, _ = _run_outlet_a_round(
        tmp_path,
        [claim, sibling],
        ClaimSelectiveFalsifier("Zero limit"),
        following_claims=[dict(claim, line=_BASE_CLAIM_LINE + 1)],
    )
    assert len(state["round_history"]) == 2
    assert state["round_history"][0]["fixpoint"] == "RESET"
    assert state["round_history"][1]["fixpoint"] == "RESET"


def _claim(line=_BASE_CLAIM_LINE, severity="P3", **overrides):
    return dict(CLAIM_QUOTA, severity=severity, line=line, **overrides)


def _extra_claim(index, **overrides):
    return dict(
        CLAIM_QUOTA,
        severity="P3",
        line=_BASE_END + 1 + index,
        excerpt=_PADDING_LINES[index],
        **overrides,
    )


@pytest.mark.parametrize(
    ("middle", "last_line", "severity", "expected"),
    [
        ([[]], _BASE_CLAIM_LINE, "P3", ["RESET", "CLEAN", "CLEAN"]),
        ([[]], _BASE_CLAIM_LINE + 1, "P3", ["RESET", "CLEAN", "CLEAN"]),
        ([[], []], _BASE_CLAIM_LINE + 1, "P3", ["RESET", "CLEAN", "CLEAN", "CLEAN"]),
        (
            [
                [],
                [_extra_claim(0, description="Zero limit")],
            ],
            _BASE_CLAIM_LINE + 1,
            "P3",
            ["RESET", "CLEAN", "RESET", "CLEAN"],
        ),
        (
            [[_claim(description="Zero limit skips fallback audit")], []],
            _BASE_CLAIM_LINE + 1,
            "P3",
            ["RESET", "RESET", "CLEAN", "RESET"],
        ),
        (
            [[_claim(description="Zero limit skips fallback audit")], [_claim()], []],
            _BASE_CLAIM_LINE + 1,
            "P3",
            ["RESET", "RESET", "CLEAN", "CLEAN", "CLEAN"],
        ),
        ([], _BASE_CLAIM_LINE + 1, "P2", ["RESET", "RESET"]),
        ([[]], _BASE_CLAIM_LINE + 1, "P2", ["RESET", "CLEAN", "RESET"]),
    ],
    ids=[
        "same-line-after-empty",
        "one-empty",
        "two-empty",
        "unrelated",
        "conflict",
        "reconfirmed-after-conflict",
        "p2-direct",
        "p2-gap",
    ],
)
def test_literal_claim_line_jitter_round_gaps(tmp_path, middle, last_line, severity, expected):
    _, state, _ = _run_outlet_a_round(
        tmp_path,
        [_claim(severity=severity)],
        ClaimSelectiveFalsifier("Zero limit"),
        following_rounds=[*middle, [_claim(last_line, severity)]],
        clean_round_threshold=len(middle) + 3,
    )
    rows = state["round_history"]
    assert [row["fixpoint"] for row in rows] == expected
    if expected[-1] == "CLEAN":
        assert rows[-1]["clean_credit_action"] == "earned"
        last_reset = max(i for i, fixpoint in enumerate(expected) if fixpoint != "CLEAN")
        assert rows[-1]["clean_rounds_after"] == len(expected) - 1 - last_reset
    else:
        assert rows[-1]["clean_credit_action"] == "reset"
        assert rows[-1]["clean_rounds_after"] == 0


@pytest.mark.parametrize(
    ("base_offset", "middle", "last_offset", "expected"),
    [
        (-1, [0], 1, ["RESET", "CLEAN", "RESET"]),
        (-1, [None, 0], 1, ["RESET", "CLEAN", "CLEAN", "RESET"]),
        (-1, [0, 0, None], 1, ["RESET", "CLEAN", "CLEAN", "CLEAN", "RESET"]),
        (-1, ["FIXED", None], 0, ["RESET", "CLEAN", "CLEAN", "RESET"]),
        (-1, ["FIXED", -1, None], 0, ["RESET", "CLEAN", "RESET", "CLEAN", "CLEAN"]),
        (-1, ["DISMISSED", None], 0, ["RESET", "CLEAN", "CLEAN", "RESET"]),
        (-1, ["STYLE", None], 0, ["RESET", "CLEAN", "CLEAN", "RESET"]),
        (1, [0], -1, ["RESET", "CLEAN", "RESET"]),
    ],
    ids=[
        "chain",
        "chain-empty-gap",
        "chain-repeat-empty",
        "fixed",
        "fixed-reconfirmed",
        "dismissed",
        "style",
        "reverse-drift",
    ],
)
def test_literal_claim_line_jitter_history_barriers(
    tmp_path, base_offset, middle, last_offset, expected
):
    base_line = _BASE_CLAIM_LINE + base_offset
    rounds = [[dict(HISTORY_CLAIM, line=base_line)]]
    expected_dispositions = [Disposition.CONFIRMED]
    historical: dict[int, Disposition] = {}
    for item in middle:
        if item is None:
            rounds.append([])
            expected_dispositions.append(None)
        elif isinstance(item, int):
            rounds.append([dict(HISTORY_CLAIM, line=_BASE_CLAIM_LINE + item)])
            expected_dispositions.append(Disposition.CONFIRMED)
        else:
            disposition = Disposition[item]
            rounds.append([dict(HISTORY_CLAIM, line=base_line)])
            expected_dispositions.append(disposition)
            if disposition in (Disposition.FIXED, Disposition.STYLE):
                historical[len(rounds) - 1] = disposition
    rounds.append([dict(HISTORY_CLAIM, line=_BASE_CLAIM_LINE + last_offset)])
    expected_dispositions.append(Disposition.CONFIRMED)
    falsifier = SequenceFalsifier(
        [
            Disposition.CONFIRMED if d in (Disposition.FIXED, Disposition.STYLE) else d
            for d in expected_dispositions
            if d is not None
        ]
    )
    _, state, _ = _run_outlet_a_round(
        tmp_path,
        rounds[0],
        falsifier,
        following_rounds=rounds[1:],
        clean_round_threshold=len(rounds) + 1,
        historical_dispositions=historical,
    )
    rows = state["round_history"]
    assert [row["fixpoint"] for row in rows] == expected
    assert [row["clean_credit_action"] for row in rows] == [
        "earned" if fixpoint == "CLEAN" else "reset" for fixpoint in expected
    ]
    for row, disposition in zip(rows, expected_dispositions, strict=True):
        if disposition is None:
            assert not row.get("slice_candidate_dispositions")
        else:
            assert list(row["slice_candidate_dispositions"].values()) == [disposition.value]
    trailing = 0
    for fixpoint in reversed(expected):
        if fixpoint != "CLEAN":
            break
        trailing += 1
    assert rows[-1]["clean_rounds_after"] == trailing


def test_literal_claim_line_jitter_host_guards(tmp_path):
    claim = dict(CLAIM_QUOTA, severity="P3")
    shifted = dict(claim, line=_BASE_CLAIM_LINE + 1)
    calls = []
    original = StateMachine._slice_jitter_adjacent_lines

    def capture(self, findings, bucket_counts, history, slice_history):
        result = original(self, findings, bucket_counts, history, slice_history)
        calls.append((self, findings, bucket_counts, history, slice_history, result))
        return result

    with patch.object(StateMachine, "_slice_jitter_adjacent_lines", capture):
        _, state, _ = _run_outlet_a_round(
            tmp_path,
            [claim],
            ClaimSelectiveFalsifier("Zero limit"),
            following_rounds=[[], [shifted]],
            clean_round_threshold=6,
        )
    assert state["round_history"][-1]["clean_credit_action"] == "earned"
    machine, findings, bucket_counts, history, slice_history, control = next(
        call for call in calls if call[3]
    )
    assert control == [_BASE_CLAIM_LINE]
    real_row = history[-1]
    assert real_row["source_hash"] == machine.source_hash
    assert real_row["phase_status"]["l1"] == "returned"
    assert real_row["acquisition_failures"] == []
    assert real_row["clean_credit_action"] == "earned"
    assert original(machine, findings, bucket_counts, history, slice_history) == [_BASE_CLAIM_LINE]
    replacements = [
        ("source-hash", {"source_hash": "different-source"}),
        (
            "acquisition-failures",
            {
                "acquisition_failures": [
                    {
                        "id": "l1-qodo-invoke-fail",
                        "fingerprint": "invoke-fail-qodo",
                        "pass_name": "qodo",
                        "outcome": "unavailable",
                    }
                ]
            },
        ),
        ("evidence-rejected", {"clean_credit_action": "evidence_rejected"}),
        ("unavailable", {"clean_credit_action": "unavailable"}),
        ("l1-not-returned", {"phase_status": {**real_row["phase_status"], "l1": "failed"}}),
    ]
    for name, replacement in replacements:
        rows = [*history[:-1], {**real_row, **replacement}]
        assert original(machine, findings, bucket_counts, rows, slice_history) == [], name


@pytest.mark.parametrize("reconfirm", [False, True], ids=["without-reconfirm", "with-reconfirm"])
def test_literal_claim_line_jitter_protocol_failure_requires_reconfirmation(tmp_path, reconfirm):
    class BrokenFalsifier(Falsifier):
        def falsify(self, finding, *, host_audit=None):
            raise FalsifyProtocolError("invalid verdict", raw={})

    claim = dict(CLAIM_QUOTA, severity="P3")
    _, first, _ = _run_outlet_a_round(
        tmp_path,
        [claim],
        ClaimSelectiveFalsifier("Zero limit"),
        following_rounds=[],
        roomy_diff=True,
        clean_round_threshold=6,
    )
    fingerprint = first["round_history"][0]["l1_fingerprints"][0]
    verdict, protocol, _ = _run_outlet_a_round(
        tmp_path,
        [claim],
        BrokenFalsifier(),
        following_rounds=[],
        roomy_diff=True,
        clean_round_threshold=6,
    )
    assert verdict == Verdict.PENDING
    protocol_row = protocol["round_history"][-1]
    assert protocol_row["fixpoint"] == "INCOMPLETE"
    assert protocol_row["falsify_protocol_failures"] == [fingerprint]
    assert protocol_row["clean_credit_action"] == "interrupted"
    _, resumed, _ = _run_outlet_a_round(
        tmp_path,
        [claim] if reconfirm else [],
        ClaimSelectiveFalsifier("Zero limit"),
        following_rounds=[[], [dict(claim, line=_BASE_CLAIM_LINE + 1)]],
        roomy_diff=True,
        clean_round_threshold=6,
    )
    rows = resumed["round_history"]
    assert [row["fixpoint"] for row in rows] == [
        "RESET",
        "INCOMPLETE",
        "CLEAN",
        "CLEAN",
        "CLEAN" if reconfirm else "RESET",
    ]
    assert rows[-1]["clean_credit_action"] == ("earned" if reconfirm else "reset")
    assert rows[-1]["clean_rounds_after"] == (3 if reconfirm else 0)


def test_literal_claim_line_jitter_l1_not_run_blocks_skip(tmp_path):
    claim = dict(CLAIM_QUOTA, severity="P3")
    normal = ClaimSelectiveFalsifier("Zero limit")
    _run_outlet_a_round(
        tmp_path,
        [claim],
        normal,
        following_rounds=[],
        roomy_diff=True,
        clean_round_threshold=6,
    )
    with patch.object(StateMachine, "_run_l1_phase", side_effect=RuntimeError("no review")):
        with pytest.raises(RuntimeError, match="no review"):
            _run_outlet_a_round(
                tmp_path,
                [],
                normal,
                following_rounds=[],
                roomy_diff=True,
                clean_round_threshold=6,
            )
    failed_row = json.loads((tmp_path / ".code-forge" / "state.json").read_text())["round_history"][-1]
    assert failed_row["phase_status"]["l1"] == "not_run"
    assert failed_row["clean_credit_action"] == "unavailable"
    _, resumed, _ = _run_outlet_a_round(
        tmp_path,
        [dict(claim, line=_BASE_CLAIM_LINE + 1)],
        normal,
        following_rounds=[],
        roomy_diff=True,
        clean_round_threshold=6,
    )
    last = resumed["round_history"][-1]
    assert last["fixpoint"] == "RESET"
    assert last["clean_credit_action"] == "reset"
    assert last["clean_rounds_after"] == 0


def test_literal_claim_line_jitter_uncertain_barrier_resumes_after_hold(tmp_path):
    first = SequenceFalsifier([Disposition.CONFIRMED, Disposition.UNCERTAIN])
    _, first_state, _ = _run_outlet_a_round(
        tmp_path,
        [HISTORY_CLAIM],
        first,
        following_rounds=[[HISTORY_CLAIM]],
        clean_round_threshold=5,
    )
    first_rows = first_state["round_history"]
    assert [row["fixpoint"] for row in first_rows] == ["RESET", "RESET"]
    assert [row["clean_credit_action"] for row in first_rows] == ["reset", "reset"]
    assert [list(row["slice_candidate_dispositions"].values()) for row in first_rows] == [
        ["CONFIRMED"],
        ["UNCERTAIN"],
    ]
    resumed_falsifier = SequenceFalsifier([Disposition.CONFIRMED])
    _, resumed, _ = _run_outlet_a_round(
        tmp_path,
        [],
        resumed_falsifier,
        following_rounds=[[dict(HISTORY_CLAIM, line=_BASE_CLAIM_LINE + 1)]],
        clean_round_threshold=5,
    )
    rows = resumed["round_history"]
    assert [row["fixpoint"] for row in rows] == ["RESET", "RESET", "CLEAN", "RESET"]
    assert [row["clean_credit_action"] for row in rows] == ["reset", "reset", "earned", "reset"]
    assert not rows[2].get("slice_candidate_dispositions")
    assert list(rows[3]["slice_candidate_dispositions"].values()) == ["CONFIRMED"]


def test_legacy_bucket_only_snapshot_resumes_conservatively(tmp_path):
    claim = dict(CLAIM_QUOTA, severity="P3")
    # Use the real writer but with the pre-upgrade singleton classifier:
    # the round has a bucket disposition, not a claim-specific identity.
    with patch.object(StateMachine, "_slice_history_identity", staticmethod(lambda finding: None)):
        _run_outlet_a_round(tmp_path, [claim], ClaimSelectiveFalsifier("Zero limit"), roomy_diff=True)
    state_file = tmp_path / ".code-forge" / "state.json"
    (old_row,) = json.loads(state_file.read_text(encoding="utf-8"))["round_history"]
    assert "slice_candidate_dispositions" not in old_row
    assert "unsliced_dispositions" not in old_row
    assert list(old_row["dispositions"].values()) == ["CONFIRMED"]

    # Resume through StateMachine.run() on the same review; a bucket-only
    # record cannot authorize treating the exact claim as already adjudicated.
    rejudge = ClaimSelectiveFalsifier("Zero limit")
    _, resumed, _ = _run_outlet_a_round(tmp_path, [claim], rejudge, roomy_diff=True)
    assert len(rejudge.calls) == 1
    assert resumed["round_history"][0] == old_row
    assert resumed["round_history"][1]["fixpoint"] == "RESET"
    assert list(resumed["round_history"][1]["slice_candidate_dispositions"].values()) == ["CONFIRMED"]

    # The next resume has real exact history and must no longer reset
    # merely because the same low-density P3 was reported again.
    _, repeated, _ = _run_outlet_a_round(
        tmp_path, [claim], ClaimSelectiveFalsifier("Zero limit"), roomy_diff=True
    )
    assert repeated["round_history"][2]["fixpoint"] == "CLEAN"


@pytest.mark.parametrize("prior", ["legacy-dismissal", "exact-dismissal", "exact-hold"])
def test_resumed_sticky_dismissal_requires_exact_snapshot(tmp_path, monkeypatch, prior):
    from code_forge.hold import run_hold_ui

    claim = dict(CLAIM_QUOTA, severity="P3")
    path = tmp_path / ".code-forge" / "state.json"
    if prior == "legacy-dismissal":
        with patch.object(StateMachine, "_slice_history_identity", staticmethod(lambda finding: None)):
            _run_outlet_a_round(
                tmp_path, [claim], ClaimSelectiveFalsifier("never matches"), roomy_diff=True
            )
    elif prior == "exact-dismissal":
        _run_outlet_a_round(tmp_path, [claim], ClaimSelectiveFalsifier("never matches"), roomy_diff=True)
    else:

        class Uncertain(Falsifier):
            def falsify(self, finding: StateFinding, *, host_audit=None) -> Disposition:
                return Disposition.UNCERTAIN

        # Preserve the actual HOLD state, then record the human decision
        # using the real HOLD writer before loading it in a new machine.
        monkeypatch.setenv("FORGE_HOLD_NONINTERACTIVE", "1")
        _, held, _ = _run_outlet_a_round(tmp_path, [claim], Uncertain(), roomy_diff=True)
        assert any(f["disposition"] == "UNCERTAIN" for f in held["findings"])
        monkeypatch.delenv("FORGE_HOLD_NONINTERACTIVE")
        persisted = load_state(path)
        assert persisted is not None
        run_hold_ui(persisted, path, input_fn=lambda _: "d", output_fn=lambda _: None)
    before = json.loads(path.read_text(encoding="utf-8"))
    assert before["findings"][0]["disposition"] == "DISMISSED"
    assert ("slice_candidate_dispositions" in before["round_history"][-1]) == (
        prior != "legacy-dismissal"
    )

    rejudge = ClaimSelectiveFalsifier("Zero limit")
    _, resumed, _ = _run_outlet_a_round(tmp_path, [claim], rejudge, roomy_diff=True)
    assert len(rejudge.calls) == 1
    assert resumed["round_history"][:-1] == before["round_history"]
    expected = "CONFIRMED" if prior == "legacy-dismissal" else "DISMISSED"
    assert [f["disposition"] for f in resumed["findings"] if f["source"] == "L1"] == [expected]


def test_literal_excerpt_correction_admission_budget_denial_keeps_usage_and_escapes(server):  # noqa: F811
    def respond(_prompt, _number):
        return 200, (literal_envelope(BAD), "stop")

    limits = ReviewSendLimits(
        max_inflight=2,
        max_sends=1,
        max_output_tokens=128,
        max_request_bytes=1_000_000,
        deadline_s=15,
    )
    with server(respond) as (be, wire), review_send_admission(limits) as ctl:
        with pytest.raises(llm_invoke.LLMInvokeError) as exc:
            llm_invoke.llm_invoke(
                "review a.py",
                be,
                timeout_s=10,
                max_attempts=1,
                initial_delay_s=0,
                review_diff=DIFF,
            )
        assert exc.value.kind == "send_budget" and not exc.value.retryable
        assert getattr(exc.value, "review_pre_network", False) is True
        assert exc.value.usage is not None
        assert (exc.value.usage.input_tokens, exc.value.usage.output_tokens) == (18, 12)
        assert len(wire) == 1
        assert ctl.snapshot()["entered"] == ctl.snapshot()["settled"] == 1
