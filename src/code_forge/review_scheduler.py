# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Ordered, bounded acquisition scheduling, independent of reviewers and State.

The caller owns transport admission, work context, and commit/receipt effects.
A completed out-of-order task is not a committed prefix. Fatal task outcomes
stop replenishment immediately but escape in declaration order; already
admitted work is fenced by the caller's cancellation gate, not joined here.
"""

from __future__ import annotations

import contextvars
import queue
import threading
from collections.abc import Callable
from typing import TypeVar

_T = TypeVar("_T")


def run_ordered_window(
    count: int,
    limit: int,
    execute: Callable[[int], _T],
    fold: Callable[[int, _T], None],
    *,
    stop_admission: Callable[[], bool],
    gate_cancelled: Callable[[], bool],
    cancel_admissions: Callable[[], object],
    seal: Callable[[], None],
    thread_name_prefix: str,
    on_fatal_observed: Callable[[], None] | None = None,
) -> None:
    """Run a bounded prefix window and fold results on the coordinator thread.

    Context installation, teardown and sealing are caller-owned. The execute
    callback owns its entire task lifetime, including its context; any escape
    becomes an ordered outcome. The first task retains its normal classification
    even if the stop condition trips between caller preflight and scheduling.
    """
    if count < 1 or limit < 1:
        raise ValueError("ordered window needs positive count and limit")
    caller_context = contextvars.copy_context()
    work_q: queue.SimpleQueue[int | None] = queue.SimpleQueue()
    done_q: queue.SimpleQueue[tuple[int, str, object]] = queue.SimpleQueue()
    cancel_flag = threading.Event()

    def worker() -> None:
        while not cancel_flag.is_set() and not gate_cancelled():
            index = work_q.get()
            if index is None or cancel_flag.is_set():
                return
            try:
                result = caller_context.copy().run(execute, index)
                done_q.put((index, "ok", result))
            except BaseException as exc:  # noqa: BLE001 - preserve identity for coordinator
                done_q.put((index, "err", exc))

    workers = [
        threading.Thread(target=worker, name=f"{thread_name_prefix}-{i}", daemon=True)
        for i in range(min(limit, count))
    ]
    outcomes: dict[int, tuple[str, object]] = {}
    inflight_count = 0
    next_to_submit = 0
    folded_cursor = 0
    stop_latch = False
    fatal_notified = False

    def notify_fatal():
        nonlocal fatal_notified
        if not fatal_notified and on_fatal_observed is not None:
            fatal_notified = True
            on_fatal_observed()

    def replenish() -> None:
        nonlocal inflight_count, next_to_submit, stop_latch
        while (
            not stop_latch
            and not cancel_flag.is_set()
            and next_to_submit < count
            and inflight_count < limit
            and next_to_submit < folded_cursor + limit
        ):
            if next_to_submit and stop_admission():
                stop_latch = True
                break
            work_q.put(next_to_submit)
            inflight_count += 1
            next_to_submit += 1

    primary: BaseException | None = None
    try:
        for thread in workers:
            thread.start()
        replenish()
        while inflight_count > 0:
            try:
                index, kind, payload = done_q.get(timeout=0.05)
            except queue.Empty:
                continue
            inflight_count -= 1
            outcomes[index] = (kind, payload)
            if kind == "err":
                stop_latch = True
                notify_fatal()

            while folded_cursor in outcomes:
                o_kind, o_payload = outcomes[folded_cursor]
                if o_kind == "err":
                    assert isinstance(o_payload, BaseException)
                    raise o_payload
                fold(folded_cursor, o_payload)  # type: ignore[arg-type]
                folded_cursor += 1
                if stop_admission():
                    stop_latch = True
            replenish()
    except BaseException as exc:
        primary = exc
        # A fold/preflight error or SIGINT is also a fatal observation. Fence
        # speculative admissions before the caller's send gate/lease cleanup.
        try:
            notify_fatal()
        except BaseException:  # noqa: BLE001, S110 - preserve the active escape
            pass
        raise
    finally:
        # Do not replace a worker or fold failure with a teardown error.
        def cleanup(name: str, action: Callable[[], object]) -> None:
            nonlocal primary
            try:
                action()
            except BaseException as error:  # noqa: BLE001 - retain the first exception
                if primary is None:
                    primary = error
                    raise
                try:
                    BaseException.add_note(primary, f"{name} also failed: {type(error).__name__}")
                except BaseException:  # noqa: BLE001, S110 - diagnostics must not mask the failure
                    pass

        try:
            cleanup("cancel_admissions", cancel_admissions)
        finally:
            cancel_flag.set()
            try:
                cleanup("seal", seal)
            finally:
                for _ in workers:
                    work_q.put(None)
