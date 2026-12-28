# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Trusted in-process, opt-in review send admission.

One controller binds the final encoded OpenAI POST to a non-refundable
reservation, prioritizes queued L1 work, and holds a slot through response
consumption/settlement. Neither a reservation nor entry proves remote receipt.
The existing transport/host audit still owns wire capture and provider usage.
No environment or CLI input enables this controller.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from hashlib import sha256
import json
import math
import threading
import time
import urllib.error

from .backend import VALID_OUTCAP_KEYS


def mark_review_pre_network(error):
    """Mark an exception as rejected before any network entry."""
    error.review_pre_network = True
    return error


def is_review_pre_network(error):
    return getattr(error, "review_pre_network", False) is True


def mark_review_speculation_deferred(error):
    """Mark an untouched speculative attempt as eligible for one barrier retry."""
    error.review_speculation_deferred = True
    return error


def is_review_speculation_deferred(error):
    return getattr(error, "review_speculation_deferred", False) is True


def _cancelled():
    from .llm_invoke import InvocationCancelledError

    return mark_review_pre_network(InvocationCancelledError())


def _deadline():
    from .llm_invoke import SendDeadlineError

    return mark_review_pre_network(SendDeadlineError())


def _denied(reason):
    from .llm_invoke import LLMInvokeError

    error = LLMInvokeError("review send admission: " + reason, retryable=False, kind="send_budget")
    return mark_review_pre_network(error)


@dataclass(frozen=True)
class ReviewProtection:
    """Declared hard L1 partition for one review generation."""

    sends: int
    output_tokens: int
    request_bytes: int

    def __post_init__(self):
        if any(
            type(n) is not int or n < 1 for n in (self.sends, self.output_tokens, self.request_bytes)
        ):
            raise ValueError("review protection requires positive integer budgets")


@dataclass
class SpeculativeTask:
    """Private lifetime of a single early logical adjudication."""

    reserved: int = 0


def _deferred():
    return mark_review_speculation_deferred(_denied("speculative admission deferred until L1 barrier"))


@dataclass(frozen=True)
class ReviewSendLimits:
    max_inflight: int
    max_sends: int
    max_output_tokens: int
    max_request_bytes: int
    deadline_s: float
    max_speculative_sends: int = 0
    review_protection: ReviewProtection | None = None
    speculative_pipeline: bool = False

    def __post_init__(self):
        for value in (self.max_inflight, self.max_sends, self.max_output_tokens, self.max_request_bytes):
            if type(value) is not int or value < 1:
                raise ValueError("review send limits require positive integers")
        if (
            type(self.max_speculative_sends) is not int
            or not 0 <= self.max_speculative_sends <= self.max_sends
        ):
            raise ValueError("invalid speculative send limit")
        if type(self.speculative_pipeline) is not bool:
            raise ValueError("speculative_pipeline must be bool")
        if self.review_protection is not None:
            p = self.review_protection
            if type(p) is not ReviewProtection or (
                p.sends > self.max_sends
                or p.output_tokens > self.max_output_tokens
                or p.request_bytes > self.max_request_bytes
            ):
                raise ValueError("review protection must fit the total budgets")
        if self.max_speculative_sends and self.review_protection is None:
            raise ValueError("speculative sends require explicit review protection")
        if self.speculative_pipeline and not self.max_speculative_sends:
            raise ValueError("speculative pipeline requires a positive speculative send budget")
        if (
            type(self.deadline_s) not in (int, float)
            or not 0 < self.deadline_s <= 86400
            or not math.isfinite(self.deadline_s)
        ):
            raise ValueError("review send deadline must be finite and positive")


def _request_identity(request, data):
    if request.get_method() != "POST" or type(data) is not bytes:
        raise _denied("bounded encoded POST required")
    return (sha256(request.full_url.encode("utf-8")).digest(), sha256(data).digest())


def _encoded_cost(request, max_bytes):
    data = request.data
    if request.get_method() != "POST" or type(data) is not bytes or not 0 < len(data) <= max_bytes:
        raise _denied("bounded encoded POST required")
    from .llm_invoke import _refuse_duplicate_keys

    try:
        body = json.loads(data, object_pairs_hook=_refuse_duplicate_keys)
    except (ValueError, UnicodeError, RecursionError):
        raise _denied("invalid encoded request") from None
    if type(body) is not dict:
        raise _denied("invalid encoded request")
    if "n" in body and (type(body["n"]) is not int or body["n"] != 1):
        raise _denied("OpenAI n must be omitted or integer 1")
    caps = [body[key] for key in sorted(VALID_OUTCAP_KEYS) if key in body]
    if len(caps) != 1 or type(caps[0]) is not int or caps[0] <= 0:
        raise _denied("one explicit positive output cap required")
    return len(data), caps[0], _request_identity(request, data)


class ReviewSendController:
    """Shared state: short condition lock; never held across socket or audit I/O."""

    def __init__(self, limits: ReviewSendLimits):
        self.limits = limits
        self.deadline = time.monotonic() + limits.deadline_s
        self._condition = threading.Condition()
        self._waiting = {"review": deque(), "falsify": deque()}
        self._reserved = {"review": 0, "falsify": 0}
        self._entered = {"review": 0, "falsify": 0}
        self._body_bytes = self._output_tokens = self._speculative = 0
        self._lane_bytes = {"review": 0, "falsify": 0}
        self._lane_tokens = {"review": 0, "falsify": 0}
        self._active_by_lane = {"review": 0, "falsify": 0}
        self._review_started = self._speculation_aborted = False
        self._review_remaining = None
        self._deferred = 0
        self._initial_speculation_deferred = False
        self._speculative_entered = 0
        self._entered_at_speculation_abort = None
        self._settled = self._active = self._peak = 0
        self._cancelled = self._review_complete = False
        self._entered_at_cancel = None

    def begin_review(self):
        with self._condition:
            if self._cancelled:
                raise _cancelled()
            if self._active or any(self._waiting.values()):
                raise _denied("previous review work is still active")
            if self.limits.review_protection is not None and self._review_started:
                raise _denied("protected review scope is single-generation")
            self._review_started = True
            self._review_complete = False

    def task_reserved(self, task):
        with self._condition:
            return task.reserved > 0

    def set_review_remaining(self, count):
        """Conservative physical capacity floor: three passes per unfolded group."""
        if type(count) is not int or count < 0:
            raise ValueError("invalid remaining L1 task count")
        with self._condition:
            self._review_remaining = count
            self._condition.notify_all()

    def abort_speculation(self):
        """Observe fatal acquisition before declaration-order exception selection."""
        with self._condition:
            if not self._speculation_aborted:
                self._speculation_aborted = True
                self._entered_at_speculation_abort = self._entered["falsify"]
            self._condition.notify_all()

    def finish_review(self):
        with self._condition:
            if self._cancelled:
                raise _cancelled()
            self._review_complete = True
            self._condition.notify_all()

    def cancel(self):
        with self._condition:
            if not self._cancelled:
                self._cancelled = True
                self._entered_at_cancel = sum(self._entered.values())
            self._condition.notify_all()

    def _defer_initial(self, error=None):
        """Under the condition lock, stop new speculation and retain the cause."""
        self._deferred += 1
        self._initial_speculation_deferred = True
        if error is None:
            return _deferred()
        return mark_review_speculation_deferred(error)

    def _can_defer_untouched(self, task, now):
        return (
            task is not None
            and task.reserved == 0
            and not self._cancelled
            and not self._speculation_aborted
            and now < self.deadline
        )

    def classify_unreserved_deadline(self, task, error):
        """Handle a trusted pre-network timeout even before reserve() is reached."""
        from .llm_invoke import SendDeadlineError

        if task is None or not isinstance(error, SendDeadlineError):
            return
        with self._condition:
            if not is_review_speculation_deferred(error) and self._can_defer_untouched(
                task, time.monotonic()
            ):
                self._defer_initial(error)

    def can_resubmit_untouched(self, task):
        """Recheck round eligibility at the ordinary barrier before enqueuing."""
        with self._condition:
            return self._review_complete and self._can_defer_untouched(task, time.monotonic())

    def _check(self, deadline, gate, lane=None, task=None):
        if self._cancelled or (lane == "falsify" and self._speculation_aborted):
            raise _cancelled()
        if gate is not None:
            from .llm_invoke import InvocationCancelledError

            try:
                gate.check_open()
            except InvocationCancelledError as error:
                mark_review_pre_network(error)
                raise
        now = time.monotonic()
        if min(self.deadline, deadline) <= now:
            error = _deadline()
            if self._can_defer_untouched(task, now):
                self._defer_initial(error)
            raise error

    def sleep_or_cancel(self, delay, gate, lane=None):
        end = time.monotonic() + max(0.0, delay)
        with self._condition:
            while True:
                self._check(self.deadline, gate, lane)
                if sum(self._reserved.values()) >= self.limits.max_sends:
                    raise _denied("reservation budget exhausted")
                left = end - time.monotonic()
                if left <= 0:
                    return
                self._condition.wait(timeout=min(left, 0.05, max(0.0, self.deadline - time.monotonic())))

    def reserve(self, lane, request, deadline, gate, task=None):
        if lane not in self._waiting:
            raise _denied("unknown task lane")
        size, cap, identity = _encoded_cost(request, self.limits.max_request_bytes)
        token = object()
        with self._condition:
            waiting = self._waiting[lane]
            waiting.append(token)
            try:
                while True:
                    self._check(deadline, gate, lane, task)
                    speculative = lane == "falsify" and not self._review_complete
                    if speculative and task is None:
                        # Task-less falsification has no deferral lifetime and
                        # cannot carry the L1 inflight reservation floor.
                        raise _denied("speculative falsification requires a speculative task")
                    # An untouched early job must not jump the ordinary queue
                    # after the barrier opens. Once an initial speculative
                    # attempt is deferred, stop allocating new early initial
                    # reservations; older admitted recoveries remain eligible.
                    if (
                        task is not None
                        and task.reserved == 0
                        and (self._review_complete or self._initial_speculation_deferred)
                    ):
                        raise self._defer_initial()
                    protection = self.limits.review_protection
                    if (
                        sum(self._reserved.values()) >= self.limits.max_sends
                        or self._body_bytes + size > self.limits.max_request_bytes
                        or self._output_tokens + cap > self.limits.max_output_tokens
                    ):
                        raise _denied("reservation budget exhausted")
                    if (
                        lane == "review"
                        and protection is not None
                        and (
                            self._reserved[lane] + 1 > protection.sends
                            or self._lane_bytes[lane] + size > protection.request_bytes
                            or self._lane_tokens[lane] + cap > protection.output_tokens
                        )
                    ):
                        raise _denied("protected L1 partition exhausted")
                    # Charge reviewer work to its own hard partition. Early
                    # falsification can consume only the unprotected remainder
                    # of each dimension, even when L1 has not sent yet.
                    speculative_blocked = speculative and (
                        self._speculative >= self.limits.max_speculative_sends
                        or protection is None
                        or self._reserved[lane] + 1 > self.limits.max_sends - protection.sends
                        or self._lane_bytes[lane] + size
                        > self.limits.max_request_bytes - protection.request_bytes
                        or self._lane_tokens[lane] + cap
                        > self.limits.max_output_tokens - protection.output_tokens
                        or (
                            task is not None
                            and (
                                self._review_remaining is None
                                or self._active_by_lane["falsify"] + self._review_remaining
                                >= self.limits.max_inflight
                            )
                        )
                    )
                    available = (
                        self._active < self.limits.max_inflight
                        and waiting[0] is token
                        and (lane == "review" or not self._waiting["review"])
                    )
                    if speculative_blocked and task is None:
                        raise _denied("speculative reservation budget exhausted")
                    if (
                        speculative
                        and task is not None
                        and task.reserved == 0
                        and (speculative_blocked or not available)
                    ):
                        # No POST and no reservation: an untouched logical call
                        # can be submitted once at the ordinary barrier.
                        raise self._defer_initial()
                    if not speculative_blocked and available:
                        self._reserved[lane] += 1
                        self._body_bytes += size
                        self._output_tokens += cap
                        self._lane_bytes[lane] += size
                        self._lane_tokens[lane] += cap
                        self._speculative += int(speculative)
                        self._active += 1
                        self._active_by_lane[lane] += 1
                        self._peak = max(self._peak, self._active)
                        if task is not None:
                            task.reserved += 1
                        return _Grant(self, lane, deadline, gate, identity)
                    # After any reservation, never restart the logical call.
                    # Recovery waits for spare allowance or the full barrier,
                    # within its original deadline.
                    self._condition.wait(
                        timeout=min(0.05, max(0.0, min(deadline, self.deadline) - time.monotonic()))
                    )
            finally:
                waiting.remove(token)
                self._condition.notify_all()

    def snapshot(self):
        with self._condition:
            entered = sum(self._entered.values())
            return {
                "reserved": sum(self._reserved.values()),
                "entered": entered,
                "reserved_by_lane": dict(self._reserved),
                "entered_by_lane": dict(self._entered),
                "request_bytes_reserved": self._body_bytes,
                "output_tokens_reserved": self._output_tokens,
                "speculative_reserved": self._speculative,
                "speculative_entered": self._speculative_entered,
                "falsify_entered_at_speculation_abort": self._entered_at_speculation_abort,
                "post_speculation_abort_entries": 0
                if self._entered_at_speculation_abort is None
                else self._entered["falsify"] - self._entered_at_speculation_abort,
                "deferred_before_reservation": self._deferred,
                "request_bytes_by_lane": dict(self._lane_bytes),
                "output_tokens_by_lane": dict(self._lane_tokens),
                "speculation_aborted": self._speculation_aborted,
                "settled": self._settled,
                "active": self._active,
                "peak_active": self._peak,
                "waiting_by_lane": {lane: len(q) for lane, q in self._waiting.items()},
                "cancelled": self._cancelled,
                "entered_at_cancel": self._entered_at_cancel,
                "post_cancel_entries": 0
                if self._entered_at_cancel is None
                else entered - self._entered_at_cancel,
            }


class _Grant:
    def __init__(self, owner, lane, deadline, gate, identity):
        self.owner, self.lane, self.deadline, self.gate = owner, lane, deadline, gate
        self.identity = identity
        self.entered = self.closed = False

    def enter(self):
        owner = self.owner
        with owner._condition:
            if self.entered or self.closed:
                raise _denied("grant already consumed")
            owner._check(self.deadline, self.gate, self.lane)
            left = min(self.deadline, owner.deadline) - time.monotonic()
            if left <= 0:
                raise _deadline()
            if self.gate is not None:
                from .llm_invoke import InvocationCancelledError

                try:
                    self.gate.admit()
                except InvocationCancelledError as error:
                    mark_review_pre_network(error)
                    raise
            # Deadline and gate checks precede the gate counter; once admitted,
            # the local entry count is recorded in the same lock boundary.
            owner._entered[self.lane] += 1
            if self.lane == "falsify" and not owner._review_complete:
                owner._speculative_entered += 1
            self.entered = True
            return left

    def check_open(self):
        owner = self.owner
        with owner._condition:
            if not self.entered or self.closed:
                raise _denied("grant is not open")
            owner._check(self.deadline, self.gate, self.lane)
            left = min(self.deadline, owner.deadline) - time.monotonic()
            if left <= 0:
                raise _deadline()
            return left

    def close(self):
        owner = self.owner
        with owner._condition:
            if not self.closed:
                self.closed = True
                owner._active -= 1
                owner._active_by_lane[self.lane] -= 1
                owner._settled += 1
                owner._condition.notify_all()


@dataclass(frozen=True)
class _Binding:
    controller: ReviewSendController
    lane: str
    task: SpeculativeTask | None = None


_ACTIVE: ContextVar[_Binding | None] = ContextVar("review_send_admission", default=None)
_SCOPE: ContextVar[_SendScope | None] = ContextVar("review_physical_send_scope", default=None)


@contextmanager
def review_send_admission(limits: ReviewSendLimits):
    """Explicit trusted scope; caller owns lifetime and may inspect snapshot."""
    if _ACTIVE.get() is not None:
        raise ValueError("nested review send admission is not supported")
    controller = ReviewSendController(limits)
    token = _ACTIVE.set(_Binding(controller, "review"))
    try:
        yield controller
    finally:
        controller.cancel()
        _ACTIVE.reset(token)


def capture_admission():
    return _ACTIVE.get()


def run_with_admission(binding, function, *args):
    if binding is None:
        return function(*args)
    token = _ACTIVE.set(binding)
    try:
        return function(*args)
    finally:
        _ACTIVE.reset(token)


@contextmanager
def admission_lane(lane, task=None):
    binding = _ACTIVE.get()
    if binding is None:
        yield
        return
    token = _ACTIVE.set(_Binding(binding.controller, lane, task))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


class _SendScope:
    def __init__(self):
        self.grant = None
        self.deadline = None
        self.response = None


def physical_send_scope(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        if _ACTIVE.get() is None:
            return function(*args, **kwargs)
        scope = _SendScope()
        token = _SCOPE.set(scope)
        primary = None
        try:
            return function(*args, **kwargs)
        except BaseException as error:  # noqa: BLE001 - preserve the active primary
            primary = error
            raise
        finally:
            try:
                if scope.response is not None:
                    try:
                        scope.response.close()
                    except BaseException:
                        # Preserve the active acquisition failure. The local
                        # slot must be settled even when cleanup itself fails.
                        if primary is None:
                            raise
            finally:
                if scope.grant is not None:
                    scope.grant.close()
                _SCOPE.reset(token)

    return wrapped


def set_physical_deadline(deadline):
    if _ACTIVE.get() is not None:
        scope = _SCOPE.get()
        if scope is None:
            raise _denied("missing physical send scope")
        scope.deadline = deadline


_ACTIVE_RESERVATION_BLOCKED: ContextVar = ContextVar("_ACTIVE_RESERVATION_BLOCKED", default=None)


@contextmanager
def reservation_blocked_check(check):
    """Recheck a caller-supplied block under the reservation condition lock."""
    token = _ACTIVE_RESERVATION_BLOCKED.set(check)
    try:
        yield
    finally:
        _ACTIVE_RESERVATION_BLOCKED.reset(token)


class _ReservationGate:
    """Combine the send gate with a reservation-time block predicate."""

    __slots__ = ("_gate", "_blocked")

    def __init__(self, gate, blocked):
        self._gate = gate
        self._blocked = blocked

    def check_open(self):
        if self._gate is not None:
            self._gate.check_open()
        self._blocked()

    def admit(self):
        if self._gate is not None:
            return self._gate.admit()
        return None


def reserve_physical_send(request, deadline, gate=None):
    binding = _ACTIVE.get()
    if binding is None:
        return None
    scope = _SCOPE.get()
    if scope is None or scope.grant is not None:
        raise _denied("physical send scope missing or already reserved")
    blocked = _ACTIVE_RESERVATION_BLOCKED.get()
    if blocked is not None:
        gate = _ReservationGate(gate, blocked)
    end = min(deadline, scope.deadline) if scope.deadline is not None else deadline
    scope.grant = binding.controller.reserve(binding.lane, request, end, gate, binding.task)
    return scope.grant


def enter_reserved(grant, request):
    """Validate the final encoded request and enter the granted boundary."""
    scope = _SCOPE.get()
    if scope is None or scope.grant is not grant:
        raise _denied("missing reserved physical scope")
    if _request_identity(request, request.data) != grant.identity:
        raise _denied("encoded request changed after reservation")
    return grant.enter()


def _open_scope(grant, opener, request, timeout):
    scope = _SCOPE.get()
    if scope is None or scope.grant is not grant:
        raise _denied("missing reserved physical scope")
    try:
        result = opener(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        scope.response = error
        raise
    else:
        scope.response = result
        return result


def open_reserved(grant, opener, request):
    """Enter immediately before the physical boundary; own response cleanup."""
    timeout = enter_reserved(grant, request)
    return _open_scope(grant, opener, request, timeout)


def open_entered(grant, opener, request):
    """Open after the caller already entered the granted boundary.

    Rechecks the grant's deadline/gate under the controller lock so callers
    cannot skip the final admission check between entering and opening.
    """
    timeout = grant.check_open()
    if _request_identity(request, request.data) != grant.identity:
        raise _denied("encoded request changed after reservation")
    return _open_scope(grant, opener, request, timeout)
