# SPDX-License-Identifier: Apache-2.0
"""Read-only projection of the terminal round's freshly written L1 receipts."""

from dataclasses import dataclass
import re

from .state import PassOutcome, State, Verdict, _PASS_NAMES

L1_CHECKLIST_VERDICTS = frozenset({Verdict.FAIL, Verdict.ESCALATED})
L1_RECOVERY_FRESH_REVIEW = "fresh-review-for-new-verdict"
L1_RECOVERY_SUPPLEMENT = "manual-supplement-candidate-only"

_MISSING = frozenset({"timeout", "error", "schema_fail", "incomplete"})
_REASON = "verified-resume-identity-unavailable"


@dataclass(frozen=True)
class RecordedL1Receipts:
    cycle: int
    source_hash: str
    # Only receipt status and presence of a host-recorded response digest.
    passes: tuple[tuple[str, bool], ...]
    receipt_digests: dict[str, str] | None = None

    def checklist(self, state: State) -> dict | None:
        if self.cycle != state.round + 1 or self.source_hash != state.source_hash:
            return None
        retained, missing, unknown = [], {}, []
        for name, (status, has_response) in zip(_PASS_NAMES, self.passes, strict=True):
            if status in _MISSING:
                missing[name] = status
            elif status == PassOutcome.COMPLETED.value and has_response:
                retained.append(name)
            else:
                unknown.append(name)
        if not missing:
            return None
        return {
            "cycle": self.cycle,
            "retainedPasses": retained,
            "missingPasses": missing,
            "unknownPasses": unknown,
            "selectiveRerun": "not-authorized",
            "reason": _REASON,
        }


def capture_l1_receipts(cycle: int, source_hash: str, rows: list[dict]) -> RecordedL1Receipts | None:
    """Capture only the complete writer batch, in canonical pass order."""
    if type(cycle) is not int or cycle < 1 or type(source_hash) is not str or not source_hash:
        return None
    if len(rows) != len(_PASS_NAMES):
        return None
    observed = []
    for number, row in enumerate(rows, 1):
        status = row.get("pass_status")
        digest = row.get("reviewer_response_sha256")
        if (
            type(row.get("pass")) is not int
            or row["pass"] != number
            or type(row.get("cycle")) is not int
            or row["cycle"] != cycle
            or row.get("diff_sha256") != source_hash
            or type(status) is not str
            or status not in {outcome.value for outcome in PassOutcome}
        ):
            return None
        observed.append((status, type(digest) is str and bool(re.fullmatch("[0-9a-f]{64}", digest))))
    return RecordedL1Receipts(cycle, source_hash, tuple(observed))


def valid_l1_checklist(value) -> bool:
    """Reject unknown fields, duplicate identities and noncanonical statuses."""
    if type(value) is not dict or value.keys() != {
        "cycle",
        "retainedPasses",
        "missingPasses",
        "unknownPasses",
        "selectiveRerun",
        "reason",
    }:
        return False
    retained, missing, unknown = (value[k] for k in ("retainedPasses", "missingPasses", "unknownPasses"))
    if (
        type(value["cycle"]) is not int
        or value["cycle"] < 1
        or value["selectiveRerun"] != "not-authorized"
        or value["reason"] != _REASON
        or type(retained) is not list
        or type(unknown) is not list
        or type(missing) is not dict
        or not missing
        or not all(type(reason) is str and reason in _MISSING for reason in missing.values())
        or retained != [name for name in _PASS_NAMES if name in retained]
        or unknown != [name for name in _PASS_NAMES if name in unknown]
    ):
        return False
    all_passes = [*retained, *missing, *unknown]
    return len(all_passes) == len(_PASS_NAMES) and set(all_passes) == set(_PASS_NAMES)
