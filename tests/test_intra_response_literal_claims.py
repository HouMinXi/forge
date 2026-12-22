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
from code_forge.llm_invoke import LLMResult, Usage
from code_forge.machine import Mode, StateMachine
from code_forge.outlet_c import run_outlet_c
from code_forge.state import StateFinding, Verdict, load_state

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


def _run_outlet_a_round(
    wt: Path,
    ordered_qodo_claims: list[dict],
    falsifier: Falsifier,
    *,
    grouped: bool = False,
    following_claims: list[dict] | None = None,
    roomy_diff: bool = False,
) -> tuple[Verdict, dict, dict]:
    _write_matching_worktree(wt)
    clean = {"findings": [], "code_excerpts": VALID_EXCERPTS}
    payloads = {
        "qodo": {"findings": ordered_qodo_claims, "code_excerpts": VALID_EXCERPTS},
        "expert": clean,
        "adversarial": clean,
    }
    diff = SAME_ANCHOR_DIFF
    responses = [payloads]
    if roomy_diff or following_claims is not None:
        padding = [f"# additional body context {i}" for i in range(20)]
        diff = diff.replace("+10,6", "+10,26") + "".join(f"+{line}\n" for line in padding)
        with (wt / "pkg" / "service.py").open("a") as stream:
            stream.writelines(f"{line}\n" for line in padding)
    if following_claims is not None:
        responses.append(
            dict(payloads, qodo={"findings": following_claims, "code_excerpts": VALID_EXCERPTS})
        )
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
            clean_round_threshold=1,
        )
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
