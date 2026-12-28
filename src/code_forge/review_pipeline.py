# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Bounded early *raw* falsification of a committed group prefix.

The ordinary post-L1 adjudicator remains the sole consumer and publisher.
Only the exact API RealFalsifier without an observer and the native grouped
provider can opt in. No model-reported state may schedule a job.
"""

from __future__ import annotations

from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, fields, is_dataclass
import queue
import threading

from .review_send_admission import (
    SpeculativeTask,
    admission_lane,
    capture_admission,
    is_review_speculation_deferred,
    reservation_blocked_check,
    run_with_admission,
)
from .state import _PASS_NAMES


_ACTIVE_PIPELINE = ContextVar("review_speculative_pipeline", default=None)
L1_PASSES_PER_GROUP = len(_PASS_NAMES)
MAX_SPECULATIVE_WORKERS = 1024
_MISSING = object()


@contextmanager
def pipeline_context(pipeline):
    token = _ACTIVE_PIPELINE.set(pipeline)
    try:
        yield
    finally:
        _ACTIVE_PIPELINE.reset(token)


def current_pipeline():
    return _ACTIVE_PIPELINE.get()


def _signature(finding):
    # All RealFalsifier candidate-owned input, plus exact observation identity
    # and evidence fields needed by the ordinary adjudicator.
    return (
        finding.id,
        finding.fingerprint,
        finding.source,
        finding.file,
        tuple(finding.line_range),
        finding.description,
        finding.excerpt,
        finding.severity,
        finding.disposition,
    )


def _freeze(value):
    """Comparable, mutation-isolated snapshot of nested configuration values."""
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return value
    if isinstance(value, dict):
        return tuple(
            sorted(
                ((_freeze(key), _freeze(item)) for key, item in value.items()),
                key=lambda pair: repr(pair[0]),
            )
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return tuple(sorted((_freeze(item) for item in value), key=repr))
    if is_dataclass(value) and not isinstance(value, type):
        return (
            type(value).__qualname__,
            tuple((field.name, _freeze(getattr(value, field.name))) for field in fields(value)),
        )
    return value


def _snapshot_field(snapshot, name, default=_MISSING):
    if snapshot is None:
        return default
    if isinstance(snapshot, dict):
        return snapshot.get(name, default)
    return getattr(snapshot, name, default)


def _public_configuration(falsifier):
    getter = getattr(falsifier, "configuration", None)
    if callable(getter):
        return getter()
    return None


_FALSIFIER_FIELD_DEFAULTS = {
    "backend": None,
    "diff_text": "",
    "context_rows": (),
    "falsify_timeout_s": 0,
    "falsify_idle_timeout_s": 0,
    "observer": None,
    "local_fixture_context": None,
    "strict_single_reply": False,
    "patch_boundaries": None,
}


def _falsifier_fields(falsifier):
    snapshot = _public_configuration(falsifier)
    result = {}
    for name, default in _FALSIFIER_FIELD_DEFAULTS.items():
        value = _snapshot_field(snapshot, name, _MISSING)
        if value is _MISSING:
            value = getattr(falsifier, "_" + name, default)
        if name == "patch_boundaries" and value is None:
            value = {}
        if name == "context_rows" and value is None:
            value = ()
        result[name] = value
    return result


def _is_fatal_worker_exception(exc):
    if isinstance(exc, MemoryError):
        return True
    if not isinstance(exc, Exception):
        return True
    from .llm_invoke import LLMInvokeError

    return not isinstance(exc, (LLMInvokeError, RuntimeError))


@dataclass
class _Job:
    original: object
    frozen: object
    signature: tuple
    future: Future
    task: SpeculativeTask | None


class SpeculativePipeline:
    def __init__(self, controller, falsifier, workers, provider=None):
        if type(workers) is not int or not 1 <= workers <= MAX_SPECULATIVE_WORKERS:
            raise ValueError("speculative pipeline workers must be a positive bounded integer")
        self.controller = controller
        self.falsifier = falsifier
        self._provider = provider
        self._falsifier_input = self._configuration(falsifier)
        self._raw_falsifier = self._clone_falsifier(falsifier)
        self._workers = min(workers, controller.limits.max_inflight, controller.limits.max_sends)
        self._binding = capture_admission()
        self._queue = queue.SimpleQueue()
        self._threads = []
        self._lock = threading.RLock()
        self._jobs = {}
        self._pending = []
        self._groups = 0
        self._folded = 0
        self._early = 0
        self._active_early = 0
        self._initial_deferred = False
        self._aborted = False
        self._finished = False
        self._closed = False
        self._refill_failure = None
        self._context_blocked_ids = frozenset()

    @staticmethod
    def _configuration(falsifier):
        snapshot = _public_configuration(falsifier)
        if snapshot is not None:
            return _freeze(snapshot)
        return _freeze(_falsifier_fields(falsifier))

    @staticmethod
    def _clone_falsifier(falsifier):
        clone = getattr(falsifier, "clone", None)
        if callable(clone):
            return clone()
        from .falsify_real import RealFalsifier

        fields = _falsifier_fields(falsifier)
        return RealFalsifier(
            backend=deepcopy(fields["backend"]),
            diff_text=fields["diff_text"],
            context_rows=deepcopy(fields["context_rows"]),
            observer=fields["observer"],
            falsify_timeout_s=fields["falsify_timeout_s"],
            falsify_idle_timeout_s=fields["falsify_idle_timeout_s"],
            local_fixture_context=fields["local_fixture_context"],
            strict_single_reply=fields["strict_single_reply"],
            patch_boundaries=deepcopy(fields["patch_boundaries"]),
        )

    def _check_configuration(self):
        if self._configuration(self.falsifier) != self._falsifier_input:
            raise RuntimeError("speculative falsifier configuration changed before barrier")
        if self._provider is not None:
            plain = getattr(
                self._provider,
                "ordered_group_plain_prefix_body",
                getattr(self._provider, "_ordered_group_plain_prefix_body", None),
            )
            if plain is not self._provider._body:
                raise RuntimeError("speculative provider body changed before barrier")

    def _check_context_blocked(self, finding_id):
        # The blocked set is an immutable frozenset replaced under the pipeline
        # lock. Reading it here must not take self._lock: reservation callbacks
        # run under the controller condition lock while fold_group holds
        # self._lock and calls into the controller (ABBA).
        if finding_id in self._context_blocked_ids:
            raise RuntimeError("context-blocked candidate cannot be sent")

    def _check_blocked_reserved(self, blocked):
        if not blocked:
            return
        for job in self._jobs.values():
            if (
                job.original.id in blocked
                and job.task is not None
                and self.controller.task_reserved(job.task)
            ):
                raise RuntimeError("context-blocked candidate already reserved a speculative send")

    def start_groups(self, count):
        if type(count) is not int or count < 1:
            raise ValueError("group count must be positive")
        if self._groups:
            raise RuntimeError("group pipeline already started")
        required = L1_PASSES_PER_GROUP * count
        if self.controller.limits.review_protection.sends < required:
            raise ValueError("protected review sends cannot cover initial grouped passes")
        self._groups = count
        self.controller.set_review_remaining(required)

    def fold_group(self, prefix, findings, *, context_blocked_ids=frozenset()):
        blocked = frozenset(context_blocked_ids)
        with self._lock:
            if prefix != self._folded + 1 or prefix > self._groups:
                raise RuntimeError("non-prefix speculative group completion")
            self._folded = prefix
            self.controller.set_review_remaining(L1_PASSES_PER_GROUP * (self._groups - prefix))
            if blocked:
                self._context_blocked_ids |= blocked
                self._check_blocked_reserved(blocked)
            self._pending.extend(
                f for f in findings if f.source == "L1" and f.id not in self._context_blocked_ids
            )
            self._check_configuration()
            self._replenish()

    def _replenish(self):
        """Under the pipeline lock, refill spare logical seats on completion."""
        remaining = L1_PASSES_PER_GROUP * (self._groups - self._folded)
        if self._aborted or self._finished or self._closed or self._initial_deferred or remaining == 0:
            return
        if self._pending:
            self._pending = [f for f in self._pending if f.id not in self._context_blocked_ids]
        count = min(
            self._workers - self._active_early,
            self.controller.limits.max_inflight - remaining - self._active_early,
            self.controller.limits.max_speculative_sends - self._early,
            len(self._pending),
        )
        for _ in range(max(0, count)):
            self._early += 1
            self._active_early += 1
            self._submit(self._pending.pop(0), early=True)

    def fatal_observed(self):
        # Close physical admission before waiting on the bookkeeping lock.
        self.controller.abort_speculation()
        with self._lock:
            self._aborted = True

    def finish_acquisition(self):
        """Idempotently close early acquisition and surface any refill failure."""
        with self._lock:
            self._finished = True
            if self._refill_failure is not None:
                raise self._refill_failure

    def _submit(self, finding, *, early):
        signature = _signature(finding)
        frozen = deepcopy(finding)
        job = _Job(finding, frozen, signature, Future(), SpeculativeTask() if early else None)
        with self._lock:
            if self._closed:
                raise RuntimeError("speculative pipeline is closed")
            self._jobs[id(finding)] = job
            self._queue.put(job)
            if len(self._threads) < min(self._workers, len(self._jobs)):
                thread = threading.Thread(target=self._worker, name="forge-early-falsify", daemon=True)
                self._threads.append(thread)
                thread.start()
        return job

    def _worker(self):
        while True:
            job = self._queue.get()
            if job is None:
                return
            if not job.future.set_running_or_notify_cancel():
                continue

            def invoke(job=job):
                with admission_lane("falsify", job.task):
                    with reservation_blocked_check(lambda: self._check_context_blocked(job.original.id)):
                        verdict = self._raw_falsifier.falsify(job.frozen)
                    # RealFalsifier's only candidate write is the reasoning.
                    # Do not publish it until the ordinary barrier consumer.
                    return verdict, job.frozen.falsify_reasoning

            deferred = False
            try:
                with self._lock:
                    blocked = job.original.id in self._context_blocked_ids
                if blocked:
                    raise RuntimeError("context-blocked candidate cannot be sent")
                result = run_with_admission(self._binding, invoke)
            except BaseException as exc:  # noqa: BLE001 - preserve ordered escape at barrier
                self.controller.classify_unreserved_deadline(job.task, exc)
                deferred = is_review_speculation_deferred(exc)
                if not deferred and _is_fatal_worker_exception(exc):
                    self.fatal_observed()
                job.future.set_exception(exc)
            else:
                job.future.set_result(result)
            finally:
                if job.task is not None:
                    with self._lock:
                        self._active_early -= 1
                        self._initial_deferred |= deferred
                        try:
                            self._replenish()
                        except BaseException as error:  # noqa: BLE001 - escape on coordinator
                            self._refill_failure = error
                            self._aborted = True
                            self.controller.abort_speculation()

    def prepare(self, candidates, *, context_blocked_ids=frozenset()):
        """Admit exactly the final native sequence; no folded duplicate replay."""
        self.finish_acquisition()
        blocked = frozenset(context_blocked_ids)
        with self._lock:
            self._context_blocked_ids |= blocked
            self._check_blocked_reserved(blocked)
        self._check_configuration()
        if not self._jobs:
            return False
        admitted = {id(f): f for f in candidates}
        for key, job in self._jobs.items():
            f = admitted.get(key)
            if f is not job.original or _signature(f) != job.signature:
                raise RuntimeError("speculative finding identity changed before barrier")
        # finish_review() has closed the early opportunity for every untouched
        # job. Classify those attempts before submitting their ordinary work.
        # Both deferred and never-submitted jobs enter the same final-order
        # queue, while already-reserved jobs are never replayed or joined here.
        for f in candidates:
            if f.source in ("INFRA", "UNTRUSTED"):
                continue
            if f.id in self._context_blocked_ids:
                continue
            job = self._jobs.get(id(f))
            if job is None:
                self._submit(f, early=False)
            elif job.task is not None and job.task.reserved == 0:
                # No first reservation can cross the finished review barrier.
                # Wait only for the untouched attempt's local classification;
                # keep non-deferral exceptions for the ordinary adjudicator.
                exc = job.future.exception()
                if is_review_speculation_deferred(exc) and self.controller.can_resubmit_untouched(
                    job.task
                ):
                    self._submit(f, early=False)
        return True

    def verdict(self, finding):
        job = self._jobs[id(finding)]
        if finding is not job.original or _signature(finding) != job.signature:
            raise RuntimeError("speculative finding identity changed before consumption")
        result, reasoning = job.future.result()
        finding.falsify_reasoning = reasoning
        return result

    def close(self, *, aborted):
        if aborted:
            self.controller.cancel()
        with self._lock:
            self._closed = True
            for job in self._jobs.values():
                if aborted:
                    job.future.cancel()
            for _ in self._threads:
                self._queue.put(None)
        # A normal caller consumed all jobs. Fatal/SIGINT must not block on
        # already-entered socket I/O. Daemon workers cannot admit after cancel.
        if not aborted:
            for thread in self._threads:
                thread.join()


def make_pipeline(provider, falsifier, workers, invocation_audit):
    binding = capture_admission()
    if binding is None or not binding.controller.limits.speculative_pipeline:
        return None
    from .factories import _L1Call
    from .falsify_real import RealFalsifier

    if type(falsifier) is not RealFalsifier:
        return None
    fields = _falsifier_fields(falsifier)
    backend = fields["backend"]
    review_backend = getattr(provider, "ordered_group_backend", None)
    plain_prefix_body = getattr(provider, "ordered_group_plain_prefix_body", None)
    if (
        type(provider) is not _L1Call
        or invocation_audit is not None
        or fields["observer"] is not None
        or fields["local_fixture_context"] is not None
        or fields["strict_single_reply"]
        or fields["patch_boundaries"]
        or plain_prefix_body is not provider._body
        or backend is None
        or getattr(backend, "type", None) != "api"
        or getattr(backend, "format", None) != "openai"
        or review_backend is None
        or getattr(review_backend, "type", None) != "api"
        or getattr(review_backend, "format", None) != "openai"
    ):
        return None
    return SpeculativePipeline(binding.controller, falsifier, workers, provider)
