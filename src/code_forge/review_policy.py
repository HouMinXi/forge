# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Review evidence policy shared by configuration and hook installation."""

REVIEW_POLICIES = ("forge", "six-lens", "either")


class InvalidReviewPolicy(ValueError):
    """Raised when gate.yaml review_policy is not an explicit legal value."""


def validate_review_policy(value: object) -> str:
    """Accept only the three explicit review_policy strings."""
    if not isinstance(value, str) or value not in REVIEW_POLICIES:
        raise InvalidReviewPolicy(
            "review_policy must be one of %s, got: %r" % (", ".join(REVIEW_POLICIES), value)
        )
    return value


def review_policy_from_config(gate_config: dict) -> str:
    """Read review_policy from an already validated gate config.

    Validation lives in load_gate_config (and validate_review_policy for
    direct callers); this helper only applies the default for an absent key.
    """
    return gate_config.get("review_policy", "forge")
