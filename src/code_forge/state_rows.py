# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Host round-row shape: the authority fields and the product projection.

A leaf module: it imports nothing from this package. `state` re-exports the
host-row helpers it uses, and `state_preserved` (which `state` imports at
module level) imports the projection from here, so both bind the same function
object.
"""

from __future__ import annotations

HOST_ROUND_FIELDS = frozenset(
    {
        "clean_credit_action",
        "phase_status",
        "acquisition_failures",
        "reset_observed",
        "source_hash",
        "reviewed_repositories",
    }
)


def is_host_round(row: dict) -> bool:
    """Presence of any authority field prevents legacy interpretation."""
    return bool(HOST_ROUND_FIELDS.intersection(row)) or bool(
        {
            "evidence_rejections",
            "preserve_basis",
            "untrusted_fingerprints",
            "local_contract_sha256",
        }.intersection(row)
    )


def validate_product_row_fingerprints(row: dict) -> set[str]:
    """Validate and return the product-row fingerprint collision set."""
    collisions = set()
    for name in ("l0", "l2", "e2e", "rulepack"):
        values = row.get(f"{name}_fingerprints", [])
        if not isinstance(values, list) or any(not isinstance(fp, str) for fp in values):
            raise ValueError(f"invalid {name}_fingerprints list")
        collisions.update(values)
    return collisions


def validate_product_row_shapes(row: dict) -> tuple[set[str], list, dict]:
    """Validate the product-row fingerprint/failure/disposition shapes."""
    collisions = validate_product_row_fingerprints(row)
    failures = row.get("acquisition_failures", [])
    if not isinstance(failures, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("fingerprint"), str) for item in failures
    ):
        raise ValueError("invalid acquisition_failures list")
    dispositions = row.get("dispositions", {})
    if not isinstance(dispositions, dict):
        raise TypeError("invalid dispositions map")
    return collisions, failures, dispositions


def _project_product_row(row: dict) -> dict | None:
    """One finalized product snapshot as the fixpoint sees it, or None."""
    if not is_host_round(row):
        return row
    if row["clean_credit_action"] == "pending" or "dispositions" not in row:
        return None
    row = dict(row)
    collisions, failures, dispositions = validate_product_row_shapes(row)
    synthetic = {item["fingerprint"] for item in failures} - collisions
    row["dispositions"] = {fp: disp for fp, disp in dispositions.items() if fp not in synthetic}
    return row
