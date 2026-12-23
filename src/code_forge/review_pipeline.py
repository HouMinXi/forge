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
from dataclasses import dataclass
import queue
import threading

from .review_send_admission import (
    SpeculativeTask,
    admission_lane,
    capture_admission,
    run_with_admission,
)


_ACTIVE_PIPELINE = ContextVar("review_speculative_pipeline", default=None)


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


@dataclass
class _Job:
    original: object
    frozen: object
    signature: tuple
    future: Future
    task: SpeculativeTask | None


class SpeculativePipeline:
    def __init__(self, controller, falsifier, workers):
        self.controller = controller
        self.falsifier = falsifier
        from .falsify_real import RealFalsifier

        self._falsifier_input = deepcopy(self._configuration(falsifier))
        backend, diff, rows, total_timeout, idle_timeout, *_ = self._falsifier_input
        self._raw_falsifier = RealFalsifier(
            backend=backend,
            diff_text=diff,
            context_rows=rows,
            falsify_timeout_s=total_timeout,
            falsify_idle_timeout_s=idle_timeout,
        )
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

    @staticmethod
    def _configuration(falsifier):
        return (
            falsifier._backend,
            falsifier._diff_text,
            falsifier._context_rows,
            falsifier._falsify_timeout_s,
            falsifier._falsify_idle_timeout_s,
            falsifier._observer,
            getattr(falsifier, "_local_fixture_context", None),
            falsifier._strict_single_reply,
            falsifier._patch_boundaries,
        )

    def _check_configuration(self):
        if self._configuration(self.falsifier) != self._falsifier_input:
            raise RuntimeError("speculative falsifier configuration changed before barrier")

    def start_groups(self, count):
        if self._groups:
            raise RuntimeError("group pipeline already started")
        if self.controller.limits.review_protection.sends < 3 * count:
            raise ValueError("protected review sends cannot cover initial grouped passes")
        self._groups = count
        self.controller.set_review_remaining(3 * count)

    def fold_group(self, prefix, findings):
        with self._lock:
            if prefix != self._folded + 1 or prefix > self._groups:
                raise RuntimeError("non-prefix speculative group completion")
            self._folded = prefix
            self.controller.set_review_remaining(3 * (self._groups - prefix))
            self._pending.extend(f for f in findings if f.source == "L1")
            self._check_configuration()
            self._replenish()

    def _replenish(self):
        """Under the pipeline lock, refill spare logical seats on completion."""
        remaining = 3 * (self._groups - self._folded)
        if self._aborted or self._finished or self._closed or self._initial_deferred or remaining == 0:
            return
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
                    verdict = self._raw_falsifier.falsify(job.frozen)
                    # RealFalsifier's only candidate write is the reasoning.
                    # Do not publish it until the ordinary barrier consumer.
                    return verdict, job.frozen.falsify_reasoning

            deferred = False
            try:
                result = run_with_admission(self._binding, invoke)
            except BaseException as exc:  # noqa: BLE001 - preserve ordered escape at barrier
                self.controller.classify_unreserved_deadline(job.task, exc)
                deferred = getattr(exc, "review_speculation_deferred", False) is True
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

    def prepare(self, candidates):
        """Admit exactly the final native sequence; no folded duplicate replay."""
        self.finish_acquisition()
        if not self._jobs:
            return False
        self._check_configuration()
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
            job = self._jobs.get(id(f))
            if job is None:
                self._submit(f, early=False)
            elif job.task is not None and job.task.reserved == 0:
                # No first reservation can cross the finished review barrier.
                # Wait only for the untouched attempt's local classification;
                # keep non-deferral exceptions for the ordinary adjudicator.
                exc = job.future.exception()
                if getattr(
                    exc, "review_speculation_deferred", False
                ) is True and self.controller.can_resubmit_untouched(job.task):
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

    backend = getattr(falsifier, "_backend", None)
    review_backend = getattr(provider, "_ordered_group_backend", None)
    if (
        type(provider) is not _L1Call
        or type(falsifier) is not RealFalsifier
        or invocation_audit is not None
        or falsifier._observer is not None
        or getattr(falsifier, "_local_fixture_context", None) is not None
        or falsifier._strict_single_reply
        or falsifier._patch_boundaries
        or getattr(provider, "_ordered_group_plain_prefix_body", None) is not provider._body
        or backend is None
        or backend.type != "api"
        or backend.format != "openai"
        or review_backend is None
        or review_backend.type != "api"
        or review_backend.format != "openai"
    ):
        return None
    return SpeculativePipeline(binding.controller, falsifier, workers)
