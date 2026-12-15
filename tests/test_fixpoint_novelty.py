# SPDX-License-Identifier: Apache-2.0
"""LOCAL fixpoint: a round is clean when it brings nothing new, not when
it brings nothing.

Measured 2026-09-06 on two LOCAL reviews of the same branch (state files
under tests/fixtures/fixpoint/). R3 ran six rounds, clean count never
above 0. Of 28 fingerprints that were ever CONFIRMED/UNCERTAIN, 24 were
seen live in exactly one round; only 3 changed disposition across
rounds. That is not a judge flipping on the same finding, it is three
L1 passes at non-zero temperature drawing a different sample of the
diff every round. Under clause (a) -- "any CONFIRMED fingerprint absent
from the prior round resets the counter" -- a review of a large diff
cannot terminate: each round's sample is new relative to the round
before, by construction.

The clause now asks whether the fingerprint is new relative to EVERY
prior round of this review, not just the last one. A finding that was
CONFIRMED in round 1, absent in round 2 and back in round 3 is not new;
it was already counted, and if it was not fixed the severity tiers
below still hold the review open. What no longer resets the counter is
the mere act of L1 re-sampling something it already reported.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_forge.disposition import Disposition
from code_forge.llm_invoke import Usage
from code_forge.state import CorruptedStateError, StateFinding, load_state
from tests.test_runtime_machine import _make_sm

FIX = Path(__file__).parent / "fixtures" / "fixpoint"


def _F(fp: str, d: Disposition, sev: str = "P3") -> StateFinding:
    return StateFinding(
        id=fp,
        fingerprint=fp,
        source="L1",
        disposition=d,
        file="a.py",
        line_range=[1, 1],
        description="%s: %s" % (sev, fp),
        excerpt="x0 = 1\n",
    )


class _Keep:
    def falsify(self, f):
        return f.disposition


_BIG_DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,60 +1,60 @@\n" + "".join(
    "-x%d = %d\n+x%d = %d\n" % (i, i, i, i + 1) for i in range(60)
)


def _sm_with_sequence(tmp_path, seq, threshold=3, cap=12):
    # A 120-line diff so that a handful of P3 findings sit under the
    # density threshold (0.15/line); _make_sm's one-line diff would turn
    # any two P3s into a CYCLE_RESTART and hide the clause under test.
    sm = _make_sm(tmp_path, git_diff=_BIG_DIFF)
    # This fixture supplies findings, not acquisition evidence. Keep the
    # pure fixpoint/density loop outside receipt-active earned policy;
    # real receipt-active RESET is covered in test_resume_receipt_provenance.
    sm.coverage_l1_active = False
    sm.coverage_exempt_patterns = ["f.py"]
    sm.falsifier = _Keep()
    i = {"n": 0}

    def l1():
        k = i["n"]
        i["n"] += 1
        return (seq[k] if k < len(seq) else [], [], Usage(), 0.0)

    sm.l1_provider = l1
    sm.clean_round_threshold = threshold
    sm.max_total_rounds = cap
    return sm


@pytest.mark.parametrize("order", ["normal", "swapped"])
@pytest.mark.parametrize(
    "case", ["reversion", "recurring-sibling", "new-sibling", "prior-style-sibling"]
)
def test_cross_slice_history_is_per_claim(tmp_path, case, order):
    d = Disposition
    if case == "reversion":
        rounds = [[("A", d.FIXED), ("B", d.CONFIRMED)], [("A", d.CONFIRMED), ("B", d.CONFIRMED)]]
        expected = "RESET"
    elif case == "recurring-sibling":
        rounds = [[("B", d.CONFIRMED)], [("A", d.FIXED)], [("A", d.FIXED), ("B", d.CONFIRMED)]]
        expected = "CLEAN"
    elif case == "new-sibling":
        rounds = [[("A", d.CONFIRMED)], [("A", d.CONFIRMED), ("B", d.CONFIRMED)]]
        expected = "RESET"
    else:
        rounds = [[("A", d.STYLE)], [("A", d.STYLE), ("B", d.CONFIRMED)]]
        expected = "RESET"

    seq = []
    for round_index, claims in enumerate(rounds):
        observed = []
        if (order == "swapped") != bool(round_index % 2):
            claims = list(reversed(claims))
        for offset, (claim, verdict) in enumerate(claims, 1):
            finding = _F("shared-anchor", verdict)
            finding.id = f"qodo-1-slice-group{offset + 10 * round_index}"
            finding.description = f"P3: independent claim {claim}"
            observed.append(finding)
        seq.append(observed)
    sm = _sm_with_sequence(tmp_path, seq, cap=len(rounds))
    sm.run()
    recovered = load_state(tmp_path / ".code-forge" / "state.json")
    assert recovered is not None
    assert recovered.round_history[-1]["fixpoint"] == expected
    # Both claims stay distinct on disk, without changing the legacy
    # fingerprint summary used by other readers.
    assert len(recovered.round_history[-1]["slice_candidate_dispositions"]) == 2
    assert recovered.round_history[-1]["dispositions"] == {"shared-anchor": "CONFIRMED"}
    assert {f.description: f.disposition for f in recovered.findings} == {
        f"P3: independent claim {claim}": verdict for claim, verdict in rounds[-1]
    }


@pytest.mark.parametrize("prior_sliced", [True, False], ids=["sliced", "ordinary"])
@pytest.mark.parametrize("terminal", [Disposition.DISMISSED, Disposition.STYLE])
def test_unsliced_l1_terminal_inheritance(tmp_path, prior_sliced, terminal):
    prior = _F("shared-anchor", terminal)
    if prior_sliced:
        prior.id = "qodo-1-slice-group1"
        prior.description = "P3: different prior claim"
    current = _F("shared-anchor", Disposition.CONFIRMED)
    sm = _sm_with_sequence(tmp_path, [[prior], [current]], cap=2)
    sm.run()
    recovered = load_state(tmp_path / ".code-forge" / "state.json")
    assert recovered is not None
    assert len(recovered.round_history) == 2
    assert recovered.round_history[0]["dispositions"] == {"shared-anchor": terminal.value}
    assert recovered.findings[0].disposition is (Disposition.CONFIRMED if prior_sliced else terminal)


@pytest.mark.parametrize("old_snapshot", [False, True], ids=["new-snapshot", "old-draft-snapshot"])
def test_unsliced_l1_inheritance_after_mixed_snapshot(tmp_path, old_snapshot):
    old_sliced = _F("shared-anchor", Disposition.STYLE)
    old_sliced.id = "qodo-1-slice-chunk1"
    old_ordinary = _F("shared-anchor", Disposition.DISMISSED)
    sm = _make_sm(tmp_path)
    sm.coverage_l1_active = False
    sm._state.findings = [old_ordinary, old_sliced]
    sm._append_round_snapshot(0, [], [old_ordinary, old_sliced])
    row = sm._state.round_history[0]
    assert row["dispositions"] == {"shared-anchor": "STYLE"}
    if old_snapshot:
        row.pop("unsliced_dispositions", None)
    # A gap leaves the persisted snapshot as the only evidence.
    sm._state.findings = []
    current = _F("shared-anchor", Disposition.CONFIRMED)
    sm._apply_dismissed_stickiness([current])
    assert current.disposition is (Disposition.CONFIRMED if old_snapshot else Disposition.DISMISSED)


def test_sliced_live_state_cannot_override_unsliced_history(tmp_path):
    old_ordinary = _F("shared-anchor", Disposition.CONFIRMED)
    sm = _make_sm(tmp_path)
    sm.coverage_l1_active = False
    sm._state.findings = [old_ordinary]
    sm._append_round_snapshot(0, [], [old_ordinary])
    live_sliced = _F("shared-anchor", Disposition.DISMISSED)
    live_sliced.id = "qodo-1-slice-group1"
    sm._state.findings = [live_sliced]
    current = _F("shared-anchor", Disposition.CONFIRMED)
    sm._apply_dismissed_stickiness([current])
    assert current.disposition is Disposition.CONFIRMED


@pytest.mark.parametrize("prior_sliced", [True, False], ids=["sliced", "ordinary"])
def test_unsliced_promotion_uses_only_unsliced_history(tmp_path, prior_sliced):
    old = _F("shared-anchor", Disposition.UNCERTAIN)
    if prior_sliced:
        old.id = "qodo-1-slice-group1"
    sm = _make_sm(tmp_path)
    sm.coverage_l1_active = False
    sm._state.findings = [old]
    sm._state.fix_attempts[old.fingerprint] = sm.max_fix_attempts
    sm._append_round_snapshot(0, [], [old])
    current = _F("shared-anchor", Disposition.CONFIRMED)
    sm._apply_promotion_stickiness([current])
    assert current.disposition is (Disposition.CONFIRMED if prior_sliced else Disposition.UNCERTAIN)


@pytest.mark.parametrize(
    "prior_unsliced", [None, Disposition.CONFIRMED, Disposition.FIXED], ids=["new", "recurring", "fixed"]
)
def test_unsliced_l1_fixpoint_uses_unsliced_history(tmp_path, prior_unsliced):
    sliced = _F("shared-anchor", Disposition.CONFIRMED)
    sliced.id = "qodo-1-slice-group1"
    sliced.description = "P3: different sliced claim"
    old = [sliced]
    if prior_unsliced is not None:
        old.append(_F("shared-anchor", prior_unsliced))
    current = _F("shared-anchor", Disposition.CONFIRMED)
    sm = _sm_with_sequence(tmp_path, [old, [current]], cap=2)
    sm.run()
    recovered = load_state(tmp_path / ".code-forge" / "state.json")
    assert recovered is not None
    assert len(recovered.round_history) == 2
    assert recovered.round_history[0]["dispositions"] == {"shared-anchor": "CONFIRMED"}
    assert recovered.findings[0].disposition is Disposition.CONFIRMED
    expected = "CLEAN" if prior_unsliced is Disposition.CONFIRMED else "RESET"
    assert recovered.round_history[-1]["fixpoint"] == expected


def test_unsliced_inheritance_resumes_in_new_process(tmp_path):
    sliced = _F("shared-anchor", Disposition.STYLE)
    sliced.id = "qodo-1-slice-chunk1"
    ordinary = _F("shared-anchor", Disposition.DISMISSED)
    # Leave a gap so current findings cannot mask loss of persisted history.
    _sm_with_sequence(tmp_path, [[sliced, ordinary], []], cap=2).run()
    state_path = tmp_path / ".code-forge" / "state.json"
    saved = load_state(state_path)
    assert saved is not None and not saved.findings
    assert saved.round_history[0]["dispositions"] == {"shared-anchor": "STYLE"}
    assert saved.round_history[0]["unsliced_dispositions"] == {"shared-anchor": "DISMISSED"}
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; "
            "from tests.test_fixpoint_novelty import _F, _sm_with_sequence, Disposition; "
            "finding = _F('shared-anchor', Disposition.CONFIRMED); "
            "_sm_with_sequence(Path(sys.argv[1]), [[finding]], cap=1).run()",
            str(tmp_path),
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        check=True,
        timeout=20,
    )
    resumed = load_state(state_path)
    assert resumed is not None
    assert len(resumed.round_history) == 3
    assert resumed.findings[0].disposition is Disposition.DISMISSED


@pytest.mark.parametrize("old_mixed", [False, True], ids=["empty-round", "old-mixed-round"])
def test_unsliced_dismissal_cannot_cross_ambiguous_snapshot(tmp_path, old_mixed):
    dismissed = _F("shared-anchor", Disposition.DISMISSED)
    other = _F("shared-anchor", Disposition.CONFIRMED)
    other.id = "qodo-1-slice-chunk1"
    other.description = "P3: different sliced claim"
    _sm_with_sequence(tmp_path, [[dismissed], [other] if old_mixed else []], cap=2).run()
    path = tmp_path / ".code-forge" / "state.json"
    saved = json.loads(path.read_text())
    assert len(saved["round_history"]) == 2
    assert saved["round_history"][0]["dispositions"] == {"shared-anchor": "DISMISSED"}
    middle = saved["round_history"][1]
    assert middle["dispositions"] == ({"shared-anchor": "CONFIRMED"} if old_mixed else {})
    if old_mixed:
        assert middle["slice_candidate_dispositions"]
        del middle["unsliced_dispositions"]
    saved.update(findings=[], dispositions={})
    path.write_text(json.dumps(saved))

    current = _F("shared-anchor", Disposition.CONFIRMED)
    _sm_with_sequence(tmp_path, [[current]], cap=1).run()
    resumed = load_state(path)
    assert resumed is not None and len(resumed.round_history) == 3
    expected = Disposition.CONFIRMED if old_mixed else Disposition.DISMISSED
    assert resumed.findings[0].disposition is expected


def test_unsliced_lookup_rejects_null_protocol_history_in_legacy_row(tmp_path):
    old = _F("shared-anchor", Disposition.UNCERTAIN)
    _sm_with_sequence(tmp_path, [[old]], cap=1).run()
    path = tmp_path / ".code-forge" / "state.json"
    saved = json.loads(path.read_text())
    saved["round_history"][0].update(
        falsify_protocol_failures=None, unsliced_falsify_protocol_failures=["shared-anchor"]
    )
    path.write_text(json.dumps(saved))

    current = _F("shared-anchor", Disposition.CONFIRMED)
    with pytest.raises(CorruptedStateError, match="invalid falsifier protocol failure identity"):
        _sm_with_sequence(tmp_path, [[current]], cap=1).run()


def _replay_live_sets(state_path: Path) -> list[list[str]]:
    """The per-round set of fingerprints that were CONFIRMED or UNCERTAIN,
    straight from a real state.json round_history."""
    d = json.loads(state_path.read_text())
    return [
        [k for k, v in r["dispositions"].items() if v in ("CONFIRMED", "UNCERTAIN")]
        for r in d["round_history"]
    ]


def test_resampled_finding_is_not_new():
    """Round 0 reports A, round 1 reports B (A absent), round 2 reports A
    again. Clause (a) under the old reading: round 2 has a CONFIRMED
    fingerprint not in round 1 -> RESET. A was already counted in round
    0; it is not new to this review."""
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    seq = [
        [_F("A", Disposition.CONFIRMED)],
        [_F("B", Disposition.CONFIRMED)],
        [_F("A", Disposition.CONFIRMED)],
    ]
    sm = _sm_with_sequence(tmp, seq, cap=3)
    sm.run()
    hist = sm._state.round_history
    # round 2: A is recurring (seen in round 0), P3, below density ->
    # severity tier says CLEAN, not RESET-for-novelty
    assert hist[2]["fixpoint"] != "RESET", hist[2]


def test_genuinely_new_finding_still_resets():
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    seq = [
        [_F("A", Disposition.CONFIRMED)],
        [_F("A", Disposition.CONFIRMED)],
        [_F("A", Disposition.CONFIRMED), _F("Z", Disposition.CONFIRMED)],
    ]
    sm = _sm_with_sequence(tmp, seq, cap=3)
    sm.run()
    assert sm._state.round_history[2]["fixpoint"] == "RESET"


def test_p1_recurring_still_holds_the_review_open():
    """Novelty is one clause; severity is another. A P1 that keeps
    coming back is RESET every time regardless."""
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    seq = [[_F("A", Disposition.CONFIRMED, "P1")]] * 4
    sm = _sm_with_sequence(tmp, seq, cap=4)
    sm.run()
    assert all(r["fixpoint"] == "RESET" for r in sm._state.round_history)
    assert sm._state.consecutive_clean_rounds == 0


def test_real_r3_sequence_is_also_genuinely_open():
    """Honest result: the six-round R3 run, replayed, still RESETs every
    round under the new clause. Each of its rounds brought fingerprints
    the review had never dispositioned (5/7/7/2/2/5). What the review
    was measuring there was real: L1 kept finding new things in 500
    fresh lines, and three of them were defects. The novelty clause
    does not make that go away, and must not."""
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    sets = _replay_live_sets(FIX / "a4-r3-oscillation.json")
    assert len(sets) == 6
    seq = [[_F(fp, Disposition.CONFIRMED) for fp in s] for s in sets]
    sm = _sm_with_sequence(tmp, seq, cap=6)
    sm.run()
    assert all(r["fixpoint"] == "RESET" for r in sm._state.round_history)


def test_resampling_alone_converges():
    """What the clause DOES fix: a diff with a fixed set of P3 findings
    {A B C D} that L1 samples 2-of-4 each round. Old clause: every
    round has a CONFIRMED absent from the previous round -> RESET
    forever. New clause: once all four have been seen, no round brings
    anything new, and the P3 tier lets the counter climb."""
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    A, B, C, D = (
        lambda: _F("A", Disposition.CONFIRMED),
        lambda: _F("B", Disposition.CONFIRMED),
        lambda: _F("C", Disposition.CONFIRMED),
        lambda: _F("D", Disposition.CONFIRMED),
    )
    seq = [[A(), B()], [C(), D()], [A(), C()], [B(), D()], [A(), D()], [B(), C()]]
    sm = _sm_with_sequence(tmp, seq, threshold=3, cap=6)
    sm.run()
    fx = [r["fixpoint"] for r in sm._state.round_history]
    assert fx[0] == "RESET" and fx[1] == "RESET"  # A B, then C D: new
    assert all(f != "RESET" for f in fx[2:]), fx  # nothing new after
    assert sm._state.consecutive_clean_rounds >= 3


def test_real_r2_sequence_is_genuinely_open():
    """R2 by contrast: round 2 brought 11 new live fingerprints out of
    12. Novelty is real there; the counter must not move."""
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    sets = _replay_live_sets(FIX / "a4-r2-oscillation.json")
    seq = [[_F(fp, Disposition.CONFIRMED) for fp in s] for s in sets]
    sm = _sm_with_sequence(tmp, seq, cap=3)
    sm.run()
    assert all(r["fixpoint"] == "RESET" for r in sm._state.round_history)
