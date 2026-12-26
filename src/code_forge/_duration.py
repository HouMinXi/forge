# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Shared elapsed-duration validation for accounting."""

import math


def _observed_duration(value: object) -> float | None:
    """Only plain, finite elapsed times can enter accounting."""
    if type(value) not in (int, float):
        return None
    try:
        duration = float(value)
    except OverflowError:
        return None
    return duration if math.isfinite(duration) and duration >= 0.0 else None


def _failure_duration(error: Exception) -> float | None:
    """Normalize failure duration, keeping unobserved default zero unavailable."""
    duration = _observed_duration(getattr(error, "duration_s", None))
    if duration == 0.0:
        from .llm_invoke import LLMInvokeError

        if isinstance(error, LLMInvokeError) and not getattr(error, "_duration_observed", False):
            return None
    return duration
