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


def _cancelled():
    from .llm_invoke import InvocationCancelledError

    error = InvocationCancelledError()
    error.review_pre_network = True
    return error


def _deadline():
    from .llm_invoke import SendDeadlineError

    error = SendDeadlineError()
    error.review_pre_network = True
    return error


def _denied(reason):
    from .llm_invoke import LLMInvokeError

    error = LLMInvokeError("review send admission: " + reason, retryable=False, kind="send_budget")
    error.review_pre_network = True
    return error


@dataclass(frozen=True)
class ReviewSendLimits:
    max_inflight: int
    max_sends: int
    max_output_tokens: int
    max_request_bytes: int
    deadline_s: float
    max_speculative_sends: int = 0

    def __post_init__(self):
        for value in (self.max_inflight, self.max_sends, self.max_output_tokens, self.max_request_bytes):
            if type(value) is not int or value < 1:
                raise ValueError("review send limits require positive integers")
        if (
            type(self.max_speculative_sends) is not int
            or not 0 <= self.max_speculative_sends <= self.max_sends
        ):
            raise ValueError("invalid speculative send limit")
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

    def unique(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError("duplicate key")
            out[key] = value
        return out

    try:
        body = json.loads(data, object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError):
        raise _denied("invalid encoded request") from None
    if type(body) is not dict:
        raise _denied("invalid encoded request")
    caps = [body[key] for key in ("max_tokens", "max_completion_tokens") if key in body]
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
        self._settled = self._active = self._peak = 0
        self._cancelled = self._review_complete = False
        self._entered_at_cancel = None

    def begin_review(self):
        with self._condition:
            if self._cancelled:
                raise _cancelled()
            if self._active or any(self._waiting.values()):
                raise _denied("previous review work is still active")
            self._review_complete = False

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

    def _check(self, deadline, gate):
        if self._cancelled:
            raise _cancelled()
        if gate is not None:
            from .llm_invoke import InvocationCancelledError

            try:
                gate.check_open()
            except InvocationCancelledError as error:
                error.review_pre_network = True
                raise
        if min(self.deadline, deadline) <= time.monotonic():
            raise _deadline()

    def sleep_or_cancel(self, delay, gate):
        end = time.monotonic() + max(0.0, delay)
        with self._condition:
            while True:
                self._check(self.deadline, gate)
                if sum(self._reserved.values()) >= self.limits.max_sends:
                    raise _denied("reservation budget exhausted")
                left = end - time.monotonic()
                if left <= 0:
                    return
                self._condition.wait(timeout=min(left, 0.05, max(0.0, self.deadline - time.monotonic())))

    def reserve(self, lane, request, deadline, gate):
        if lane not in self._waiting:
            raise _denied("unknown task lane")
        size, cap, identity = _encoded_cost(request, self.limits.max_request_bytes)
        token = object()
        with self._condition:
            waiting = self._waiting[lane]
            waiting.append(token)
            try:
                while True:
                    self._check(deadline, gate)
                    speculative = lane == "falsify" and not self._review_complete
                    if (
                        sum(self._reserved.values()) >= self.limits.max_sends
                        or self._body_bytes + size > self.limits.max_request_bytes
                        or self._output_tokens + cap > self.limits.max_output_tokens
                        or (speculative and self._speculative >= self.limits.max_speculative_sends)
                    ):
                        raise _denied("reservation budget exhausted")
                    if (
                        self._active < self.limits.max_inflight
                        and waiting[0] is token
                        and (lane == "review" or not self._waiting["review"])
                    ):
                        self._reserved[lane] += 1
                        self._body_bytes += size
                        self._output_tokens += cap
                        self._speculative += int(speculative)
                        self._active += 1
                        self._peak = max(self._peak, self._active)
                        return _Grant(self, lane, deadline, gate, identity)
                    # The controller wakes its own waiters immediately. The
                    # independent grouped gate may close without notifying us.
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
            owner._check(self.deadline, self.gate)
            if self.gate is not None:
                from .llm_invoke import InvocationCancelledError

                try:
                    self.gate.admit()
                except InvocationCancelledError as error:
                    error.review_pre_network = True
                    raise
            left = min(self.deadline, owner.deadline) - time.monotonic()
            if left <= 0:
                raise _deadline()
            owner._entered[self.lane] += 1
            self.entered = True
            return left

    def close(self):
        owner = self.owner
        with owner._condition:
            if not self.closed:
                self.closed = True
                owner._active -= 1
                owner._settled += 1
                owner._condition.notify_all()


@dataclass(frozen=True)
class _Binding:
    controller: ReviewSendController
    lane: str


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
def admission_lane(lane):
    binding = _ACTIVE.get()
    if binding is None:
        yield
        return
    token = _ACTIVE.set(_Binding(binding.controller, lane))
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


def reserve_physical_send(request, deadline, gate=None):
    binding = _ACTIVE.get()
    if binding is None:
        return None
    scope = _SCOPE.get()
    if scope is None or scope.grant is not None:
        raise _denied("physical send scope missing or already reserved")
    end = min(deadline, scope.deadline) if scope.deadline is not None else deadline
    scope.grant = binding.controller.reserve(binding.lane, request, end, gate)
    return scope.grant


def open_reserved(grant, opener, request):
    """Enter immediately before the physical boundary; own response cleanup."""
    scope = _SCOPE.get()
    if scope is None or scope.grant is not grant:
        raise _denied("missing reserved physical scope")
    if _request_identity(request, request.data) != grant.identity:
        raise _denied("encoded request changed after reservation")
    timeout = grant.enter()
    try:
        result = opener(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        scope.response = error
        raise
    else:
        scope.response = result
        return result
