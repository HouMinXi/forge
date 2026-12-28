# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Preserved host-round validation, split out of state.py (user decision D-v11-1).

state.py imports and re-exports every name defined here.
This module must not import `state` at module level (state imports it); the
row projection it needs comes from the leaf module `state_rows`, which both
modules import, so there is one definition and no call-time import.
"""

from __future__ import annotations

import re

from .disposition import Disposition
from .errors import CorruptedStateError
from .state_rows import _project_product_row


_PRESERVED_III_FP = re.compile(r"^(?:schema-fail|incomplete-coverage)-(?:qodo|expert|adversarial)$")
_RECEIPT_AUDIT_FP = re.compile(r"^receipt-[0-9a-f]{12}$")
_MUTATION_INFRA_FP = "mutation-evidence-error"


def _validate_preserved_dispositions(row: dict, prior: list[dict]) -> None:
    """Q2=(iii) cause: a preserved row must name a schema/coverage cause.

    The snapshot must name at least one CONFIRMED schema-fail/incomplete-coverage
    fingerprint that L1 observed this round. Every other open disposition must
    be credit-neutral: an UNCERTAIN receipt audit row, the mutation infra
    diagnostic, or (M4) a recurring CONFIRMED fingerprint that the fixpoint's
    own clauses would not reset on: seen in an earlier product snapshot, not a
    FIXED->CONFIRMED reversion against the previous one, and not a first
    confirmation after a falsifier protocol observation. Severity is not
    persisted, so P0-P2 refusal is the machine's counterfactual fixpoint
    (`_schema_coverage_credit_preserve`); this loader refuses every new
    CONFIRMED and every other UNCERTAIN disposition.
    """
    disps = row["dispositions"]
    l1 = row.get("l1_fingerprints")
    if not isinstance(l1, list):
        l1 = []
    causes = [
        fp
        for fp, disp in disps.items()
        if _PRESERVED_III_FP.match(fp) and disp == Disposition.CONFIRMED.value and fp in l1
    ]
    if not causes:
        raise CorruptedStateError("preserved host round lacks Q2=(iii) schema/coverage disposition")
    try:
        history = [projected for past in prior if (projected := _project_product_row(past)) is not None]
    except (AttributeError, TypeError, ValueError) as exc:
        raise CorruptedStateError("invalid preserved host round history") from exc
    previous = history[-1].get("dispositions", {}) if history else {}
    open_values = {Disposition.CONFIRMED.value, Disposition.UNCERTAIN.value}
    recurring = set()
    for fp, disp in disps.items():
        if disp not in open_values or fp in causes:
            continue
        if fp == _MUTATION_INFRA_FP:
            continue
        if _RECEIPT_AUDIT_FP.match(fp) and disp == Disposition.UNCERTAIN.value:
            continue
        try:
            recurring_confirmed = _recurring_confirmed(fp, history, previous)
        except (AttributeError, TypeError) as exc:
            raise CorruptedStateError("invalid preserved host round history") from exc
        if disp == Disposition.CONFIRMED.value and recurring_confirmed:
            recurring.add(fp)
            continue
        raise CorruptedStateError("preserved host round lacks (iii)-only product dispositions")

    if "preserve_basis" not in row:
        return  # Phase 6 compatibility; load_state warns once per load.
    if any(not isinstance(fp, str) or not fp for fp in l1):
        raise CorruptedStateError("invalid preserve basis L1 fingerprints")
    basis = row["preserve_basis"]
    if not isinstance(basis, dict) or set(basis) != {
        "version",
        "causes",
        "companions",
        "counterfactual",
        "recurring",
        "density_passed",
    }:
        raise CorruptedStateError("invalid preserve basis shape")
    if type(basis["version"]) is not int or basis["version"] != 1:
        raise CorruptedStateError("invalid preserve basis version")
    for name in ("causes", "companions"):
        values = basis[name]
        if (
            not isinstance(values, list)
            or any(not isinstance(fp, str) or not fp for fp in values)
            or len(values) != len(set(values))
        ):
            raise CorruptedStateError("invalid preserve basis fingerprints")
    if set(basis["causes"]) != set(causes):
        raise CorruptedStateError("preserve basis causes disagree with dispositions")
    companions = set(basis["companions"])
    if (
        "untrusted_fingerprints" not in row
        or not companions.issubset(set(l1))
        or companions.intersection(disps)
        or companions != set(row["untrusted_fingerprints"]) - set(disps)
    ):
        raise CorruptedStateError("preserve basis companions disagree with snapshot")
    if (
        not isinstance(basis["recurring"], dict)
        or set(basis["recurring"]) != recurring
        or any(tier != "P3" for tier in basis["recurring"].values())
    ):
        raise CorruptedStateError("preserve basis recurring severity is not credit-neutral")
    if basis["counterfactual"] not in ("CLEAN", "INCOMPLETE") or (
        (basis["counterfactual"] == "INCOMPLETE") != (row.get("l2_infra_error") is True)
    ):
        raise CorruptedStateError("preserve basis counterfactual disagrees with L2 observation")
    if basis["density_passed"] is not True:
        raise CorruptedStateError("preserve basis density check did not pass")


def _recurring_confirmed(fp: str, history: list[dict], previous: dict) -> bool:
    """Mirror fixpoint clauses (a), (b) and the protocol rule for one fingerprint."""
    if not any(
        fp in past.get("dispositions", {}) and fp not in past.get("untrusted_fingerprints", [])
        for past in history
    ):
        return False
    if previous.get(fp) == Disposition.FIXED.value:
        return False
    confirmed_before = any(
        past.get("dispositions", {}).get(fp) == Disposition.CONFIRMED.value for past in history
    )
    protocol_before = any(fp in past.get("falsify_protocol_failures", []) for past in history)
    return confirmed_before or not protocol_before
