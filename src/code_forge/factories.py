# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""STATE-10 falsifier + autofixer + revert_fn factories.

Centralizes "which impl do we instantiate" decisions so cli.py stays
declarative and Phase 4 can swap impls without touching the CLI.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from contextvars import ContextVar, copy_context
from copy import deepcopy
from dataclasses import dataclass
import threading
from functools import partial
from pathlib import Path
from typing import Callable

from . import _env_flags
from ._duration import _observed_duration, _failure_duration
from .autofix import AutoFixer, FixOutcome, NoChangeAutoFixer
from .baseline import ResolvedReview
from .disposition import Disposition
from .falsify import Falsifier, StubFalsifier
from . import progress
from .e2e_check import run_e2e_check
from .mutation import run_mutation
from .mutation_config import DEFAULT_MUTATION_TIMEOUT, DEFAULT_TEST_TIMEOUT
from .reviewer_json import (
    GroupedReviewAttempt,
    ReviewGroupScope,
    _requires_l1_excerpts,
    require_l1_excerpt_evidence,
    _json_to_state_findings,
    _strip_fence,
)
from .state import StateFinding, record_provider_failure, provider_failure_snapshot
from .review_send_admission import capture_admission, run_with_admission


_RAW_RESPONSE_REFUSED = object()


def _admissible_raw_value(value: object) -> bool:
    """Admit only bounded built-in data the existing audit writer can encode."""
    active: set[int] = set()

    def visit(item, depth):
        if depth > 128:
            return False
        kind = type(item)
        if kind is int:
            try:
                json.dumps(item)
            except ValueError:
                return False
            return True
        if kind is str or kind is float or kind is bool or kind is type(None):
            return True
        if (kind is not list and kind is not dict) or id(item) in active:
            return False
        active.add(id(item))
        try:
            if kind is dict:
                return all(type(key) is str and visit(child, depth + 1) for key, child in item.items())
            return all(visit(child, depth + 1) for child in item)
        finally:
            active.remove(id(item))

    return visit(value, 0)


def _snapshot_raw_response(response):
    """Keep parsed transport data independent of validator mutation."""
    if not _admissible_raw_value(response):
        return _RAW_RESPONSE_REFUSED
    return deepcopy(response) if isinstance(response, dict) else response


def _assess_raw_response(response) -> tuple[dict | None, bool]:
    """Separate safe audit data from whether a rejected dict was acquired."""
    if response is _RAW_RESPONSE_REFUSED:
        return None, False
    if type(response) is dict:
        return (response if _admissible_raw_value(response) else None), True
    from .llm_invoke import loads_reply_json

    try:
        data = loads_reply_json(_strip_fence(response))
    except (ValueError, TypeError):
        return None, False
    if type(data) is not dict:
        return None, False
    return (data if _admissible_raw_value(data) else None), True


def _raw_response_data(response) -> dict | None:
    """Return safely encodable dict audit data, tolerating optional decode failure."""
    return _assess_raw_response(response)[0]


def _pass_token_line(backend_name: str, pass_name: str, usage) -> str:
    """Progress line for one L1 pass.

    A caching backend reports input_tokens as the uncached delta only,
    so the cached count rides along when present -- otherwise a full
    cache hit reads as a near-empty prompt in the log.
    """
    if usage.cached_input_tokens > 0:
        return "[%s:%s] %d in / %d out tokens (%d cached)\n" % (
            backend_name,
            pass_name,
            usage.input_tokens,
            usage.output_tokens,
            usage.cached_input_tokens,
        )
    return "[%s:%s] %d in / %d out tokens\n" % (
        backend_name,
        pass_name,
        usage.input_tokens,
        usage.output_tokens,
    )


def build_falsifier(
    engine: str,
    backend=None,
    diff_text=None,
    context_rows=None,
    *,
    falsify_timeout_s: int = 0,
    falsify_idle_timeout_s: int = 0,
) -> Falsifier:
    """STATE-10 engine factory.

    engine = "auto": try RealFalsifier import; fall back to stub if absent.
    engine = "stub": always StubFalsifier.
    engine = "real": RealFalsifier (falsify_real.py); NotImplementedError only if
        that import genuinely fails.
    """

    if engine == "stub":
        return StubFalsifier()
    if engine == "auto":
        try:
            from .falsify_real import RealFalsifier  # noqa: F401

            return RealFalsifier(
                backend=backend,
                diff_text=diff_text,
                context_rows=context_rows,
                falsify_timeout_s=falsify_timeout_s,
                falsify_idle_timeout_s=falsify_idle_timeout_s,
            )
        except ImportError:
            return StubFalsifier()
    if engine == "real":
        try:
            from .falsify_real import RealFalsifier

            return RealFalsifier(
                backend=backend,
                diff_text=diff_text,
                context_rows=context_rows,
                falsify_timeout_s=falsify_timeout_s,
                falsify_idle_timeout_s=falsify_idle_timeout_s,
            )
        except ImportError:
            raise NotImplementedError(
                "--falsification-engine=real requires falsify_real.py "
                "(import failed). Use "
                "--falsification-engine=auto or =stub."
            ) from None
    raise ValueError("unknown engine: %r (expected auto|stub|real)" % engine)


def build_autofixer(resolved: ResolvedReview) -> AutoFixer:
    """v2.0 returns StubAutoFixer; non-git wraps to prevent PARSE_FAIL.

    R2-M1: non-git mode wraps StubAutoFixer in _NonGitSafeAutoFixer
    to convert PARSE_FAIL -> NO_CHANGE, preventing revert_fn from
    being invoked (which would raise NotImplementedError per B1).
    """
    base = NoChangeAutoFixer()
    if resolved.mode_hint == "non-git":
        return _NonGitSafeAutoFixer(base)
    return base


class _NonGitSafeAutoFixer(AutoFixer):
    """R2-M1 wrapper: convert PARSE_FAIL -> NO_CHANGE in non-git mode.

    Prevents StateMachine from calling revert_fn (which raises
    NotImplementedError per B1 in non-git mode). Behavior:
      - PARSE_FAIL -> NO_CHANGE (consumes fix budget; no revert call)
      - SUCCESS / NO_CHANGE / EXCEPTION pass through unchanged

    R3-7: fix signature byte-equal to AutoFixer ABC.
    """

    def __init__(self, inner: AutoFixer):
        super().__init__()
        self._inner = inner

    def fix(self, finding: StateFinding, mode_hint: str) -> FixOutcome:
        """Wrap inner fix; convert PARSE_FAIL to NO_CHANGE."""
        outcome = self._inner.fix(finding, mode_hint)
        if outcome == FixOutcome.PARSE_FAIL:
            return FixOutcome.NO_CHANGE
        return outcome


def build_revert_fn(resolved: ResolvedReview, cwd: Path) -> Callable[[StateFinding], None]:
    """Build revert_fn for StateMachine constructor.

    Dispatches on resolved.mode_hint:
      "git"     -> git restore <file>
      "non-git" -> NotImplementedError (B1: v2.0 limitation)
    """
    if resolved.mode_hint == "git":
        return _make_git_restore(cwd)
    if resolved.mode_hint == "non-git":
        return _make_snapshot_restore(cwd, resolved)
    raise ValueError("unknown mode_hint: %r" % resolved.mode_hint)


def _make_git_restore(
    cwd: Path,
) -> Callable[[StateFinding], None]:
    """Git mode revert: restore file to index version."""

    def _revert(finding: StateFinding) -> None:
        from .git import git_subprocess_env

        subprocess.run(
            ["git", "restore", "--", finding.file],
            cwd=str(cwd),
            check=True,
            env=git_subprocess_env(keep_index=True),
        )

    return _revert


def _make_snapshot_restore(cwd: Path, resolved: ResolvedReview) -> Callable[[StateFinding], None]:
    """B1: non-git revert NOT supported in v2.0.

    02-03 Snapshot stores content_hash only, not raw content.
    revert_fn raises NotImplementedError unconditionally.
    """

    def _revert(finding: StateFinding) -> None:
        raise NotImplementedError(
            "non-git autofix revert is not supported in v2.0 "
            "(02-03 Snapshot stores content_hash, not raw content). "
            "Use git mode for autofix, or configure autofixer to "
            "avoid PARSE_FAIL outcomes in non-git mode. "
            "Tracked as v2.x candidate."
        )

    return _revert


@dataclass(frozen=True)
class _MissingMutmutRunner:
    """Report mutation availability when the factory cannot find mutmut."""

    cwd: Path | None

    def __call__(
        self,
        diff_files: list[str],
        baseline_cmd: list[str],
        *,
        baseline_timeout: int = DEFAULT_TEST_TIMEOUT,
        timeout: int = DEFAULT_MUTATION_TIMEOUT,
        also_copy: list[str] | None = None,
        max_children: int | None = None,
        memory_limit_bytes: int | None = None,
    ) -> tuple[list[StateFinding], list[str]]:
        if not diff_files:
            return ([], [])

        from .mutation_dispatch import group_by_adapter, other_adapter_note

        grouped = group_by_adapter(diff_files)
        py_files = grouped.get("python-mutmut", [])
        other = [key for key in grouped if key and key != "python-mutmut"]
        if not py_files:
            if other:
                fingerprint = "mutation-other-adapter"
                file = diff_files[0]
                description = other_adapter_note(diff_files, root=self.cwd or Path.cwd())
            else:
                fingerprint = "mutation-no-adapter"
                file = ""
                description = "no registered mutation adapter for this diff"
            return (
                [
                    StateFinding(
                        id="MUTATION_SKIPPED",
                        fingerprint=fingerprint,
                        source="MUTANT",
                        disposition=Disposition.DISMISSED,
                        file=file,
                        line_range=[],
                        description=description,
                    )
                ],
                [],
            )
        findings = [
            StateFinding(
                id="MUTATION_SKIPPED",
                fingerprint="mutation-unavailable",
                source="MUTANT",
                disposition=Disposition.CONFIRMED,
                file="",
                line_range=[],
                description="mutmut not installed, mutation measurement unavailable",
            )
        ]
        infra_errors = ["mutmut not found on PATH"]
        return (findings, infra_errors)


def build_l2_runner(*, cwd: Path | None = None) -> Callable:
    """Build l2_runner (mutation testing) callable.

    Returns a callable with signature:
        (diff_files: list[str], baseline_cmd: list[str], *, baseline_timeout=DEFAULT_TEST_TIMEOUT,
         timeout=DEFAULT_MUTATION_TIMEOUT, also_copy=None, max_children=None, memory_limit_bytes=None)
        -> tuple[list[StateFinding], list[str]]

    If mutmut is not on PATH, returns a callable that reports adapter skips
    or unavailable Python mutation.

    The returned callable delegates to run_mutation from the mutation
    module when mutmut is available.
    """
    if shutil.which("mutmut") is None:
        return _MissingMutmutRunner(cwd)

    # mutmut is available, delegate to run_mutation
    return run_mutation if cwd is None else partial(run_mutation, cwd=cwd)


def build_e2e_checker() -> Callable:
    """Build e2e_checker callable for R3 coverage heuristic.

    Returns a callable with signature:
        (diff_text: str, repo_root: Path)
        -> tuple[list[StateFinding], list[str]]

    Unlike build_l2_runner, there is no external-binary availability check:
    e2e_check has no soft dependency (unidiff is a hard dep already used by
    diff.py). The factory returns run_e2e_check directly.

    The factory exists for symmetry with build_l2_runner so plan 03-03 can
    inject it into the state machine the same way as l2_runner, and a future
    variant (e.g. with config loading) can be swapped without touching
    machine.py.
    """
    return run_e2e_check


@dataclass(frozen=True)
class _ExcerptRejection:
    owner_token: object
    pass_name: str
    original: dict
    payload_json: str
    diff_text: str


class _L1Call:
    """A review pass that is called like a function and keeps its own audit.

    Rejected evidence and diagnostic observations live in separate host
    attributes. Retaining a response does not by itself reject a round.
    """

    def __init__(self, body, *, audited_body=None):
        self._body = body
        self._audited_body = audited_body
        self.attempted_excerpts: list[dict] = []
        self.raw_observations: list[dict] = []
        # Correction diagnostics live on their own lane. `raw_observations` is
        # read by machine's purity gates as "this round is not a pure
        # evidence-rejection round", so mixing the two would silently downgrade
        # an `evidence_rejected` round and can raise CorruptedStateError once the
        # same source hash already holds an earned clean cycle.
        self.correction_observations: list[dict] = []
        self.pending_raw_responses: list[dict] = []
        self.pass_usage: list[dict] | None = None
        self.unavailable_rejected_passes: set[str] = set()
        self.unavailable_rejected_causes: dict[str, str] = {}
        self.acquisition_failures: list[StateFinding] = []
        self.host_captures: list[dict] = []
        self.is_stub_l1 = False
        self._excerpt_invocation = object()
        self._excerpt_rejections: tuple[_ExcerptRejection, ...] = ()
        self._ordered_group_backend = None
        self._ordered_group_plain_prefix_body = None
        # C3 rule 2a: received reviewer responses per pass in this
        # invocation, counted at the producer before validation (any
        # outcome). None means the producer recorded nothing.
        self.reviewer_responses: dict[str, int] | None = None

    @property
    def ordered_group_backend(self):
        """Backend advertised for ordered grouped prefix admission, if any."""
        return self._ordered_group_backend

    @property
    def ordered_group_plain_prefix_body(self):
        """Exact native body that commits only ordinary deduplicated candidates."""
        return self._ordered_group_plain_prefix_body

    def _set_ordered_group_capability(self, backend, plain_prefix_body):
        self._ordered_group_backend = backend
        self._ordered_group_plain_prefix_body = plain_prefix_body

    def record_reviewer_response(self, pass_name: str) -> None:
        """Count one received reviewer response for `pass_name`."""
        from .state import _PASS_NAMES

        if pass_name not in _PASS_NAMES:
            return
        if self.reviewer_responses is None:
            self.reviewer_responses = {}
        self.reviewer_responses[pass_name] = self.reviewer_responses.get(pass_name, 0) + 1

    def record_excerpt_rejection(
        self, error: Exception, pass_name: str, attempted: dict, *, diff_text: str
    ) -> None:
        """Observe only the actual typed catch, bound to its retained payload."""
        from .reviewer_json import ExcerptEvidenceError
        from .state import _PASS_NAMES

        if (
            not isinstance(error, ExcerptEvidenceError)
            or pass_name not in _PASS_NAMES
            or type(attempted) is not dict
            or not _admissible_raw_value(attempted)
        ):
            return
        self._excerpt_rejections += (
            _ExcerptRejection(
                self._excerpt_invocation,
                pass_name,
                attempted,
                json.dumps(attempted, sort_keys=True, separators=(",", ":")),
                diff_text,
            ),
        )

    @property
    def unavailable_rejected_evidence(self) -> bool:
        return bool(self.unavailable_rejected_passes)

    @property
    def excerpt_invocation(self) -> object:
        """The current invocation's token: a new object on every call; rejections record it."""
        return self._excerpt_invocation

    @property
    def excerpt_rejections(self) -> tuple[_ExcerptRejection, ...]:
        """Typed excerpt rejections observed in the current invocation, as stored (read-only).

        The same tuple object is returned until the next record or call, so a
        caller can bind a snapshot to it by identity.
        """
        return self._excerpt_rejections

    @property
    def supports_invocation_audit(self) -> bool:
        # Grouped/stub producers share this class but not this consumer route.
        return self._audited_body is not None

    def __call__(self) -> tuple:
        return self._invoke()

    def call_with_audit(self, round_view) -> tuple:
        if self._audited_body is None:
            raise ValueError("producer has no ordinary audit route")
        try:
            return self._invoke(round_view)
        except BaseException as primary:  # noqa: BLE001 - mark, never replace the primary
            round_view.note_escape(primary)
            raise

    def _invoke(self, round_view=None) -> tuple:
        self._excerpt_invocation = object()
        self._excerpt_rejections = ()
        self.attempted_excerpts = []
        self.pass_usage = None
        self.raw_observations = []
        self.correction_observations = []
        self.pending_raw_responses = []
        self.acquisition_failures = []
        self.host_captures = []
        self.unavailable_rejected_passes = set()
        self.unavailable_rejected_causes = {}
        self.reviewer_responses = None
        result = self._body(self) if round_view is None else self._audited_body(self, round_view)
        # Snapshot before attaching observations: grouped calls may already
        # carry child audit data, which must never reference itself.
        observations: dict[str, list[dict]] = {}
        for finding in self.acquisition_failures:
            observations.setdefault(finding.fingerprint, []).append(
                {
                    "description": finding.description,
                    "provider_failure": provider_failure_snapshot(finding.provider_failure),
                }
            )
        for finding in self.acquisition_failures:
            original = observations[finding.fingerprint]
            if len(original) > 1:
                if finding.provider_failure is None:
                    finding.provider_failure = {}
                finding.provider_failure["observations"] = original
        return result


_MAX_CONCURRENT_API_GROUPS = 2
_CONCURRENT_GROUP_DISPATCH: ContextVar[bool] = ContextVar("_CONCURRENT_GROUP_DISPATCH", default=False)
_ACTIVE_GROUP_BREAKER_LEASE: ContextVar["_GroupBreakerLease | None"] = ContextVar(
    "_ACTIVE_GROUP_BREAKER_LEASE", default=None
)
_ACTIVE_TRUNCATION_LEASE: ContextVar["_InvocationTruncationLease | None"] = ContextVar(
    "_ACTIVE_TRUNCATION_LEASE", default=None
)


def _serial_passes_requested() -> bool:
    """True when FORGE_L1_SERIAL asks for one L1 pass at a time.

    Explicit opt-in only: an unset or unrecognised value keeps the default
    parallel dispatch, so no existing caller changes behaviour.
    """
    return _env_flags.requested(os.environ, "FORGE_L1_SERIAL")


def _grouped_api_concurrency_enabled() -> bool:
    """Enable two-group API dispatch by default, with an explicit escape hatch."""
    value = os.environ.get("FORGE_L1_GROUP_CONCURRENCY")
    return value is None or _env_flags.truthy(value)


class _GroupBreakerLease:
    """Per-invocation, per-group sink for TimeoutCircuitBreaker callbacks.

    `seal()` permanently closes the lease and detaches `_target = None` on stack
    unwind (never reverting to passthrough), so late responses from orphaned
    threads cannot mutate the real breaker.
    """

    __slots__ = ("_events", "_lock", "_passthrough", "_sealed", "_target")

    def __init__(self, target, *, passthrough: bool) -> None:
        self._target = target
        self._passthrough = passthrough
        self._sealed = False
        self._events: list[str] = []
        self._lock = threading.Lock()

    def record(self, method_name: str) -> None:
        with self._lock:
            if self._sealed:
                return
            if not self._passthrough:
                self._events.append(method_name)
                return
            if self._target is not None:
                getattr(self._target, method_name)()

    def pop_events(self) -> list[str]:
        with self._lock:
            if self._sealed:
                return []
            events = list(self._events)
            self._events.clear()
            return events

    def seal(self) -> None:
        with self._lock:
            self._sealed = True
            self._events.clear()
            self._target = None


class _ScopedBreakerProxy:
    """Stateless proxy routing TimeoutCircuitBreaker callbacks to the active lease."""

    __slots__ = ()

    def record_timeout(self) -> None:
        lease = _ACTIVE_GROUP_BREAKER_LEASE.get()
        if lease is not None:
            lease.record("record_timeout")

    def record_other_error(self) -> None:
        lease = _ACTIVE_GROUP_BREAKER_LEASE.get()
        if lease is not None:
            lease.record("record_other_error")

    def record_success(self) -> None:
        lease = _ACTIVE_GROUP_BREAKER_LEASE.get()
        if lease is not None:
            lease.record("record_success")


class _InvocationTruncationLease:
    """Per-invocation gate for TruncationBreaker (`continuation_breaker`).

    `seal()` freezes read views and detaches `_target = None` without raising
    `TruncationBreakerError`, so cancellation is never misrecorded as a breaker
    trip while late responses cannot mutate the caller's TruncationBreaker.
    """

    __slots__ = ("_frozen_count", "_frozen_tripped", "_lock", "_sealed", "_target", "threshold")

    def __init__(self, target) -> None:
        self._target = target
        self.threshold = target.threshold
        self._frozen_count = 0
        self._frozen_tripped = False
        self._sealed = False
        self._lock = threading.Lock()

    def record_truncation(self) -> None:
        with self._lock:
            if self._sealed:
                return
            # The in-memory update and seal share this short critical section.
            if self._target is not None:
                self._target.record_truncation()

    @property
    def count(self) -> int:
        with self._lock:
            if self._sealed or self._target is None:
                return self._frozen_count
            return self._target.count

    @property
    def tripped(self) -> bool:
        with self._lock:
            if self._sealed or self._target is None:
                return self._frozen_tripped
            return self._target.tripped

    def check_tripped(self) -> None:
        with self._lock:
            if self._sealed or self._target is None:
                return
            self._target.check_tripped()

    def seal(self) -> None:
        with self._lock:
            if not self._sealed and self._target is not None:
                self._frozen_count = self._target.count
                self._frozen_tripped = self._target.tripped
            self._sealed = True
            self._target = None


class _ScopedTruncationBreakerProxy:
    """Routes TruncationBreaker access through the active invocation lease."""

    __slots__ = ("_serial_lease", "threshold")

    def __init__(self, threshold: int) -> None:
        self.threshold = threshold
        self._serial_lease: _InvocationTruncationLease | None = None

    def _active_lease(self) -> _InvocationTruncationLease | None:
        lease = _ACTIVE_TRUNCATION_LEASE.get()
        return lease if lease is not None else self._serial_lease

    def record_truncation(self) -> None:
        lease = self._active_lease()
        if lease is not None:
            lease.record_truncation()

    @property
    def count(self) -> int:
        lease = self._active_lease()
        return lease.count if lease is not None else 0

    @property
    def tripped(self) -> bool:
        lease = self._active_lease()
        return lease.tripped if lease is not None else False

    def check_tripped(self) -> None:
        lease = self._active_lease()
        if lease is not None:
            lease.check_tripped()


def _evidence_only_diff(resolved, reviewed_repositories, backend) -> str | None:
    """The one frozen evidence string a correction may be judged against.

    Ordinary and grouped review already carry a real git diff. Joint review
    passes a display context with repository headings, so its evidence is the
    canonical scoped diff rebuilt from the trusted mapping. Anything else —
    a CLI backend, an unsupported format, a missing diff — returns None, which
    keeps the whole correction path inert.
    """
    if backend is None or getattr(backend, "type", None) != "api":
        return None
    if getattr(backend, "format", None) not in {"openai", "anthropic", "vertex"}:
        return None
    if reviewed_repositories:
        from .receipt_scope import repository_scope

        try:
            scoped, _manifest = repository_scope(reviewed_repositories)
        except (ValueError, TypeError):
            return None
        return scoped or None
    return getattr(resolved, "git_diff", None) or None


def assemble_l1_role_prompts(
    diff_text: str,
    *,
    conventions_digest: str = "",
    post_image: str = "",
    graph_impact_context: str = "",
    contract_spec: str = "",
    focus_spec: str = "",
    manifest_spec: str = "",
    split_context: str = "",
    context_sources_text: str = "",
    review_lenses: bool = False,
    change_analysis_text: str = "",
    literal_patch_documents: bool = False,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Pure native three-role prompt assembly shared with the local wire probe."""
    from .reviewer_json import (
        L1_JSON_ENCODING_GUIDANCE,
        PATCH_DOCUMENT_JSON_CONTRACT,
        REVIEW_JSON_CONTRACT,
    )

    pass_configs = [
        ("qodo", "structural code reviewer: correctness and logic errors"),
        ("expert", "senior engineer: SOLID, architecture, security"),
        ("adversarial", "adversarial QE: assume bugs exist"),
    ]

    # -- Build all prompts before execution -------------------------
    # The three passes differ by one role sentence and share everything
    # else, so the shared body is built ONCE and every prompt opens with
    # those identical bytes. Backends cache on a common leading prefix:
    # emitting the role first broke that prefix at character zero and made
    # each pass pay full price for the same diff and post-image.
    from .diff import annotated_diff_prompt_block

    annotated_diff = annotated_diff_prompt_block(diff_text)

    shared = PATCH_DOCUMENT_JSON_CONTRACT if literal_patch_documents else REVIEW_JSON_CONTRACT
    if review_lenses:
        from .lenses import LENS_BLOCK

        shared += LENS_BLOCK
    shared += L1_JSON_ENCODING_GUIDANCE
    if manifest_spec:
        shared += "\n" + manifest_spec.strip() + "\n"
    if post_image:
        shared += "\n## Post-Image (current file content)\n" + post_image + "\n"
    if conventions_digest:
        shared += "\n## Conventions Digest\n" + conventions_digest + "\n"
    if graph_impact_context:
        shared += "\n## Blast Radius Context\n" + graph_impact_context + "\n"
    if context_sources_text:
        # Phase 59-B2: facts from context_sources.gather (MCP servers
        # and the like). Empty text adds nothing, so every prompt
        # built before this parameter existed is byte-identical.
        shared += "\n## Context Sources\n" + context_sources_text + "\n"
    if contract_spec:
        shared += "\n## Design Intent\n" + contract_spec + "\n"
    if focus_spec:
        shared += (
            "\n## Review Focus\n"
            + focus_spec
            + "\nPrioritize findings in these areas; in your response, "
            + "state whether each area was checked.\n"
        )
    if split_context:
        shared += "\n## Split Review Context\n" + split_context + "\n"
    if change_analysis_text:
        shared += "\n## Behaviour Under Review\n" + change_analysis_text + "\n"
    shared += annotated_diff

    prompts = [shared + "\nYou are a " + role + ". Review this diff.\n" for _pn, role in pass_configs]
    if review_lenses:
        # The selection line is the only per-pass lens byte, so it goes
        # after the role sentence and the shared prefix stays shared.
        from .lenses import selection_line

        prompts = [p + selection_line(pn) for p, (pn, _role) in zip(prompts, pass_configs, strict=True)]

    return pass_configs, prompts


def build_l1_provider(
    engine: str,
    resolved: "ResolvedReview",
    backend=None,
    conventions_digest: str = "",
    post_image: str = "",
    graph_impact_context: str = "",
    contract_spec: str = "",
    focus_spec: str = "",
    manifest_spec: str = "",
    breaker=None,
    max_attempts: int = 5,
    initial_delay_s: float = 2.0,
    continuation_breaker=None,
    split_context: str = "",
    context_sources_text: str = "",
    reviewed_repositories: dict[str, str] | None = None,
    retry_timeout: bool = False,
    pass_stagger_s: float = 0.0,
    review_lenses: bool = False,
    excerpt_allowance=None,
    change_analysis_text: str = "",
    *,
    strict_raw_json: bool = False,
    literal_patch_documents: bool = False,
    check_raw_reply: Callable[[dict], dict] | None = None,
    normalize_reply: Callable[[dict], None] | None = None,
) -> "_L1Call":
    """Build l1_provider. Returns (findings, excerpts, Usage, duration_s) 4-tuple.

    Args:
        engine: falsification engine name (e.g. "auto", "stub").
        resolved: resolved review with git_diff and source_files.
        backend: BackendConfig for llm_invoke, or None for default.
        conventions_digest: compact naming conventions for reviewer context (D11).
        post_image: current content of changed files for excerpt verification (D11).
        graph_impact_context: blast-radius impact table for reviewer context.
        contract_spec: cross-repo contract reference for reviewer context.
        manifest_spec: rendered environment manifest block for reviewer context.
        review_lenses: when True, the lens block follows the JSON contract and
            each pass ends with its lens selection line. The caller passes the
            trusted switch (cli._load_trusted_review_lenses); False adds nothing.
    """
    from .llm_invoke import Usage

    if engine == "stub":

        def _stub_body(call) -> tuple:
            call.pass_usage = []
            return ([], [], Usage(), 0.0)

        # Trusted setup marker: the user explicitly asked for no L1
        # review (--falsification-engine stub). The gate exempts this
        # path BECAUSE the setup is trusted, never because receipts came
        # back empty -- an empty result from a REAL producer is evidence
        # loss and must not be exempted.
        stub = _L1Call(_stub_body)
        stub.is_stub_l1 = True
        return stub

    from .llm_invoke import (
        InvalidJSONResponseError,
        LLMInvokeError,
        SendDeadlineError,
        _decode_reply,
        llm_invoke,
    )
    from .reviewer_json import (
        REVIEW_REPLY_KEYS,
        ExcerptEvidenceError,
        MissingExcerptEvidenceError,
        _collect_excerpts,
        _dedup_by_fingerprint,
        validate_reviewer_json,
    )

    def _provider(call, audit_round=None) -> tuple:
        call.pass_usage = []
        diff_text = resolved.git_diff or ""
        # One frozen evidence string for this provider, and one allowance shared
        # by every pass in it. A grouped parent passes its own allowance down so
        # the whole review cannot exceed eight added requests.
        from .llm_invoke import _ExcerptCorrectionAllowance

        review_diff = _evidence_only_diff(resolved, reviewed_repositories, backend)
        allowance = excerpt_allowance if excerpt_allowance is not None else _ExcerptCorrectionAllowance()
        # Attempted evidence for THIS invocation: raw reviewer responses
        # whose excerpts failed validation, tagged with the loop-owned
        # pass name. Kept as an attribute so the 4-tuple contract is
        # unchanged while the machine can hand the attempts to the
        # receipt writer for a durable audit artifact.
        all_attempted: list[dict] = []
        call.attempted_excerpts = all_attempted
        if not diff_text:
            return ([], [], Usage(), 0.0)

        pass_configs, prompts = assemble_l1_role_prompts(
            diff_text,
            conventions_digest=conventions_digest,
            post_image=post_image,
            graph_impact_context=graph_impact_context,
            contract_spec=contract_spec,
            focus_spec=focus_spec,
            manifest_spec=manifest_spec,
            split_context=split_context,
            context_sources_text=context_sources_text,
            review_lenses=review_lenses,
            change_analysis_text=change_analysis_text,
            literal_patch_documents=literal_patch_documents,
        )

        supplement = getattr(call, "supplement", None)
        if supplement is not None:
            return supplement.invoke(
                dict(zip((name for name, _ in pass_configs), prompts, strict=True)), backend
            )
        origin = getattr(call, "supplement_origin", None)
        if origin is not None and audit_round is not None:
            origin.begin(audit_round.round_index + 1)

        # Resolve immutable pass views before staggering or concurrent work.
        pass_scopes = audit_round.l1_scopes(max_attempts) if audit_round is not None else None

        # -- Execute passes ---------------------------------------------
        # CLI backends use a module-global _active_proc that is not
        # thread-safe; keep serial for those.
        is_cli = backend is None or backend.type == "cli"
        # One pass at a time is also reachable on request: the passes share the
        # invocation audit owner, whose lock wait is bounded, and losing that lock
        # refuses the whole session, not just the pass that lost it. CLI stays
        # serial for its own reason.
        # Daily rounds are all-or-nothing: validate before starting the next pass.
        serial = strict_raw_json or is_cli or _serial_passes_requested()

        def _run_pass(idx):
            if origin is not None and audit_round is not None:
                from .invocation_send_audit import observe_original_send

                token = observe_original_send.set(origin.observer(pass_configs[idx][0]))
                try:
                    return _invoke_pass(idx)
                finally:
                    observe_original_send.reset(token)
            return _invoke_pass(idx)

        def _invoke_pass(idx):
            # Serial passes have nothing to stagger. Parallel API passes share
            # one backend, so their starts are staggered -- when
            # retry.l1_pass_stagger_s is above its 0.0 default.
            if not serial:
                delay = idx * float(pass_stagger_s or 0.0)
                if delay > 0:
                    time.sleep(delay)
            pn = pass_configs[idx][0]
            progress.emit("pass %s: calling %s" % (pn, backend.name if backend else "unknown"))
            r = llm_invoke(
                prompts[idx],
                backend=backend,
                max_attempts=max_attempts,
                initial_delay_s=initial_delay_s,
                continuation_breaker=continuation_breaker,
                retry_timeout=retry_timeout,
                l1_evidence_required=not strict_raw_json
                and _requires_l1_excerpts(diff_text, reviewed_repositories=reviewed_repositories),
                **({"strict_response": True, "_no_continuation": True} if strict_raw_json else {}),
                reply_keys=REVIEW_REPLY_KEYS,
                review_diff=review_diff,
                _excerpt_allowance=allowance,
                **({"host_audit": pass_scopes[idx]} if pass_scopes is not None else {}),
            )
            for record in getattr(r, "excerpt_diagnostics", ()) or ():
                call.correction_observations.append(dict(record, pass_name=pn))
            if r.usage.input_tokens > 0 or r.usage.output_tokens > 0 or r.usage.cached_input_tokens > 0:
                bname = backend.name if backend else "unknown"
                sys.stderr.write(_pass_token_line(bname, pn, r.usage))
            return r

        pass_results = []
        _parallel_wall = 0.0
        if serial:
            for i in range(len(pass_configs)):
                if strict_raw_json:
                    result = _run_pass(i)
                    raw = result.raw_response
                    if result.is_truncated or not isinstance(raw, str):
                        raise ValueError("missing or invalid raw reviewer object")
                    reply = _decode_reply(raw, None, True)
                    if not isinstance(reply, dict):
                        raise ValueError("missing or invalid raw reviewer object")
                    if check_raw_reply is not None:
                        check_raw_reply(reply)
                    pass_results.append(result)
                    continue
                try:
                    pass_results.append(_run_pass(i))
                except Exception as exc:  # noqa: BLE001  any failure of one
                    # pass becomes an INFRA finding below; it must not take
                    # the other passes down with it
                    if pass_scopes is not None:
                        from .invocation_review import strict_failure

                        if isinstance(exc, MemoryError) or strict_failure(pass_scopes[i], exc):
                            raise
                    pass_results.append(exc)
        elif _CONCURRENT_GROUP_DISPATCH.get() and pass_scopes is None:
            import queue

            _t0 = time.monotonic()
            n_passes = len(pass_configs)
            slots: list[object] = [None] * n_passes
            kinds: list[str] = [""] * n_passes
            done_passes: queue.SimpleQueue[int] = queue.SimpleQueue()

            def _pass_worker(idx: int) -> None:
                try:
                    slots[idx] = _run_pass(idx)
                    kinds[idx] = "ok"
                except BaseException as exc:  # noqa: BLE001
                    slots[idx] = exc
                    kinds[idx] = "err"
                finally:
                    done_passes.put(idx)

            threads = [
                threading.Thread(
                    target=copy_context().run,
                    args=(_pass_worker, i),
                    name=f"forge-c1-pass-{i}",
                    daemon=True,
                )
                for i in range(n_passes)
            ]
            started_threads = []
            for i, t in enumerate(threads):
                try:
                    t.start()
                except BaseException as exc:  # noqa: BLE001 - report as pass failure
                    slots[i] = exc
                    kinds[i] = "err"
                    done_passes.put(i)
                    if not isinstance(exc, Exception):
                        for rest in range(i + 1, n_passes):
                            slots[rest] = exc
                            kinds[rest] = "err"
                            done_passes.put(rest)
                        break
                else:
                    started_threads.append(t)
            settled = 0
            while settled < n_passes:
                try:
                    done_passes.get(timeout=0.05)
                    settled += 1
                except queue.Empty:
                    continue
            for t in started_threads:
                t.join()
            for i in range(n_passes):
                item = slots[i]
                if kinds[i] == "err" and not isinstance(item, Exception):
                    raise item  # type: ignore[misc]
                pass_results.append(item)
            _parallel_wall = time.monotonic() - _t0
        else:
            from concurrent.futures import ThreadPoolExecutor

            _t0 = time.monotonic()
            with ThreadPoolExecutor(
                max_workers=len(pass_configs),
            ) as pool:
                binding = capture_admission()
                futures = [
                    pool.submit(copy_context().run, run_with_admission, binding, _run_pass, i)
                    for i in range(len(pass_configs))
                ]
                for i, f in enumerate(futures):
                    try:
                        pass_results.append(f.result())
                    except Exception as exc:  # noqa: BLE001  any failure of
                        # one pass becomes an INFRA finding below; it must
                        # not take the other passes down with it
                        if pass_scopes is not None:
                            from .invocation_review import strict_failure

                            if isinstance(exc, MemoryError) or strict_failure(pass_scopes[i], exc):
                                raise
                        pass_results.append(exc)
            _parallel_wall = time.monotonic() - _t0

        # -- Fold results in fixed order --------------------------------
        all_candidates = []
        all_excerpts = []
        seen = set()
        total_input = 0
        total_output = 0
        total_cached = 0
        total_duration = 0.0

        for i, (pass_name, _role) in enumerate(pass_configs):
            pr = pass_results[i]
            if pass_scopes is not None and pass_scopes[i].strict_failed:
                from .llm_invoke import AuditPersistenceError

                if isinstance(pr, BaseException):
                    raise pr
                # Prefer an actual failed sibling's primary over a synthesized
                # group stop, after all submitted work has settled.
                for result in pass_results:
                    if isinstance(result, BaseException):
                        raise result
                raise AuditPersistenceError() from None
            if audit_round is not None and isinstance(pr, Exception):
                from .invocation_review import failure_label

                diagnostic = failure_label(pr)
            else:
                diagnostic = pr
            if not isinstance(pr, Exception) or isinstance(pr, InvalidJSONResponseError):
                call.record_reviewer_response(pass_name)
            observed_usage = (
                pr.observed_usage
                if isinstance(pr, LLMInvokeError)
                else pr.usage
                if not isinstance(pr, Exception)
                else None
            )
            known_fields = getattr(
                observed_usage,
                "known_fields",
                (
                    {"input_tokens", "output_tokens", "cached_input_tokens"}
                    if observed_usage is not None
                    else set()
                ),
            )
            available = {"input_tokens", "output_tokens", "cached_input_tokens"} <= known_fields
            observed_duration = (
                _failure_duration(pr)
                if isinstance(pr, Exception)
                else _observed_duration(getattr(pr, "duration_s", None))
            )
            call.pass_usage.append(
                {
                    "pass_name": pass_name,
                    "input": observed_usage.input_tokens if "input_tokens" in known_fields else None,
                    "output": observed_usage.output_tokens if "output_tokens" in known_fields else None,
                    "cached": observed_usage.cached_input_tokens
                    if "cached_input_tokens" in known_fields
                    else None,
                    "duration_s": observed_duration,
                    "available": available,
                }
            )
            if observed_usage is not None:
                total_input += observed_usage.input_tokens
                total_output += observed_usage.output_tokens
                total_cached += observed_usage.cached_input_tokens

            if isinstance(pr, LLMInvokeError):
                if isinstance(pr, InvalidJSONResponseError):
                    call.raw_observations.append(
                        {"raw_response": pr.raw_response, "pass_name": pass_name}
                    )
                display_diagnostic = diagnostic
                if audit_round is not None and isinstance(pr, SendDeadlineError):
                    display_diagnostic = "send deadline expired before this attempt entered network I/O"
                print(
                    "code-forge: L1 pass '%s' failed: %s" % (pass_name, display_diagnostic),
                    file=sys.stderr,
                )
                from .disposition import Disposition
                from .state import StateFinding

                all_candidates.append(
                    StateFinding(
                        id="l1-%s-invoke-fail" % pass_name,
                        fingerprint="invoke-fail-%s" % pass_name,
                        source="INFRA",
                        disposition=Disposition.CONFIRMED,
                        file="<llm-invoke>",
                        line_range=[0, 0],
                        description="L1 invoke failed: %s: %s"
                        % (backend.name if backend else "unknown", diagnostic),
                        is_timeout=pr.is_timeout,
                    )
                )
                record_provider_failure(
                    all_candidates[-1],
                    pr,
                    **({"include_private_details": False} if audit_round is not None else {}),
                )
                call.acquisition_failures.append(all_candidates[-1])
                # Bound to this handling, not to the persisted id and fingerprint,
                # which repeat for the same pass across rounds. The report view
                # reads this list; a reloaded state does not have it, so a
                # record that only matches by id and fingerprint is not dropped.
                # Only a transport exception supplies a wire HTTP status.
                # An exit code, backend output, or log text alone is not provenance.
                from urllib.error import HTTPError

                cause = pr.__cause__
                http_status = (
                    cause.code
                    if type(cause) is HTTPError
                    and type(cause.code) is int
                    and cause.code == pr.exit_code
                    else None
                )
                call.host_captures.append(
                    {
                        "id": all_candidates[-1].id,
                        "fingerprint": all_candidates[-1].fingerprint,
                        "kind": pr.kind if type(pr.kind) is str else "",
                        "description": all_candidates[-1].description,
                        "is_timeout": all_candidates[-1].is_timeout,
                        "http_status": http_status,
                    }
                )
                if breaker is not None and getattr(pr, "kind", None) != "cancelled":
                    if pr.is_timeout:
                        breaker.record_timeout()
                    else:
                        breaker.record_other_error()
                total_duration += observed_duration or 0.0
                continue

            if isinstance(pr, Exception):
                print(
                    "code-forge: L1 pass '%s' UNEXPECTED: %s: %s"
                    % (
                        pass_name,
                        "provider failure" if audit_round is not None else type(pr).__name__,
                        diagnostic,
                    ),
                    file=sys.stderr,
                )
                from .disposition import Disposition
                from .state import StateFinding

                all_candidates.append(
                    StateFinding(
                        id="l1-%s-invoke-fail" % pass_name,
                        fingerprint="invoke-fail-%s" % pass_name,
                        source="INFRA",
                        disposition=Disposition.CONFIRMED,
                        file="<llm-invoke>",
                        line_range=[0, 0],
                        description="L1 invoke failed: %s: %s: %s"
                        % (
                            backend.name if backend else "unknown",
                            "provider failure" if audit_round is not None else type(pr).__name__,
                            diagnostic,
                        ),
                    )
                )
                call.acquisition_failures.append(all_candidates[-1])
                call.host_captures.append(
                    {
                        "id": all_candidates[-1].id,
                        "fingerprint": all_candidates[-1].fingerprint,
                        "kind": "unexpected",
                        "description": all_candidates[-1].description,
                        "is_timeout": all_candidates[-1].is_timeout,
                    }
                )
                if breaker is not None:
                    breaker.record_other_error()
                total_duration += observed_duration or 0.0
                continue

            result = pr
            response = result.content
            total_duration += observed_duration or 0.0

            original_exact_dict = type(response) is dict
            raw_snapshot = _snapshot_raw_response(response)
            try:
                validated = validate_reviewer_json(
                    response,
                    frozen_diff=diff_text if reviewed_repositories is None else None,
                )
                require_l1_excerpt_evidence(
                    validated, diff_text, reviewed_repositories=reviewed_repositories
                )
                if reviewed_repositories is not None:
                    from .receipt_scope import validate_scoped_paths

                    validate_scoped_paths(validated, reviewed_repositories)
            except ValueError as exc:
                from .disposition import Disposition
                from .state import StateFinding

                # A response whose evidence failed to check out is not a
                # dead backend. Raising CONFIRMED/INFRA zeroes the
                # consecutive-clean-round counter every round the backend
                # repeats the same coordinate habit, so the run never
                # reaches the clean-round threshold however good the code is.
                # Findings survive below as UNTRUSTED audit data.
                if not isinstance(exc, ExcerptEvidenceError):
                    all_candidates.append(
                        StateFinding(
                            id=f"l1-{pass_name}-schema-fail",
                            fingerprint=f"schema-fail-{pass_name}",
                            source="INFRA",
                            disposition=Disposition.CONFIRMED,
                            file="<schema-validation>",
                            receipt_subtype="RECEIPT_SCHEMA",
                            line_range=[0, 0],
                            description=(
                                "schema validation failed: invalid reviewer response"
                                if audit_round is not None or strict_raw_json
                                else f"schema validation failed: {exc}"
                            ),
                        )
                    )
                # Preserve the exact attempted payload as audit data with
                # loop-owned pass attribution -- never as accepted
                # evidence, never repaired. The writer stores it in a
                # dedicated artifact so the raw excerpt text survives.
                raw_data, parsed_dict_seen = _assess_raw_response(raw_snapshot)
                # An excerpt that fails to check out is audit data, kept
                # below as UNTRUSTED. A missing applicable pass is also
                # incomplete evidence, independently of other passes'
                # accepted excerpts. It requires no invented code finding.
                missing_exempt = isinstance(
                    exc, MissingExcerptEvidenceError
                ) and not _requires_l1_excerpts(diff_text, reviewed_repositories=reviewed_repositories)
                if not missing_exempt:
                    # The machine reports a generic attempted-evidence gate;
                    # retain the first validation cause in stderr. Keep this
                    # diagnostic out of all evidence and clean-credit lanes.
                    rejection_kind = (
                        "missing-excerpts"
                        if isinstance(exc, MissingExcerptEvidenceError)
                        else "evidence"
                        if isinstance(exc, ExcerptEvidenceError)
                        else "schema"
                    )
                    detail = "invalid reviewer response"
                    if audit_round is None and not strict_raw_json:
                        raw_detail = str(exc)
                        detail = ascii(raw_detail[:500])[1:-1]
                        if len(raw_detail) > 500 or len(detail) > 500:
                            detail = detail[:500] + " [truncated]"
                    print(
                        f"code-forge: L1 pass '{pass_name}' reviewer response rejected "
                        f"({rejection_kind}): {detail}",
                        file=sys.stderr,
                    )
                    if raw_data is not None:
                        attempted = dict(raw_data)
                        attempted["pass_name"] = pass_name
                        all_attempted.append(attempted)
                        call.record_excerpt_rejection(exc, pass_name, attempted, diff_text=diff_text)
                    elif original_exact_dict or parsed_dict_seen:
                        call.unavailable_rejected_passes.add(pass_name)
                        call.unavailable_rejected_causes[pass_name] = (
                            "evidence" if isinstance(exc, ExcerptEvidenceError) else "schema"
                        )
                if raw_data is None and raw_snapshot is not _RAW_RESPONSE_REFUSED:
                    if _admissible_raw_value(raw_snapshot):
                        call.raw_observations.append(
                            {"raw_response": deepcopy(raw_snapshot), "pass_name": pass_name}
                        )
                # Retain valid-shaped findings from a response whose
                # excerpts failed validation as UNTRUSTED audit data: the
                # candidate may still point at a real defect, and dropping
                # it would hide the attempt. It is not CONFIRMED and never
                # reaches semantic falsification as a code defect.
                if isinstance(raw_data, dict) and isinstance(raw_data.get("findings"), list):
                    for sf in _json_to_state_findings(
                        raw_data,
                        pass_name,
                        backend=backend.name if backend else None,
                    ):
                        sf.source = "UNTRUSTED"
                        sf.id = "l1-%s-untrusted-%s" % (pass_name, sf.fingerprint)
                        all_candidates.append(sf)
                if breaker is not None:
                    breaker.record_other_error()
                continue

            if normalize_reply is not None:
                normalize_reply(validated)
            if breaker is not None:
                breaker.record_success()
            # The truncation breaker is monotonic by design: the fold
            # never resets it, so a backend that always truncates but
            # always recovers still trips the run-level threshold and
            # gets operator attention.

            all_excerpts.extend(_collect_excerpts(validated, pass_name=pass_name))

            # Coverage guard: when the pass reports zero findings,
            # verify that excerpts cover every changed file before
            # accepting it as a genuine clean pass. A truncated
            # response can parse as valid JSON with findings==[]
            # and partial excerpts, producing a false-green verdict.
            if len(validated["findings"]) == 0 and diff_text:
                from .verify import parse_diff_files

                changed = set(parse_diff_files(diff_text).keys())
                covered = {exc.get("file", "") for exc in validated.get("code_excerpts", [])}
                covered.discard("")

                def _normalize(p: str) -> str:
                    p = p.replace("\\", "/")
                    if p.startswith("./"):
                        p = p[2:]
                    if p.startswith("/"):
                        p = p.lstrip("/")
                    return p

                norm_covered = {_normalize(c) for c in covered}
                uncovered = []
                for cf in changed:
                    ncf = _normalize(cf)
                    # Exact normalized match
                    if ncf in norm_covered:
                        continue
                    # Basename fallback: match only when unambiguous
                    bn = os.path.basename(ncf)
                    bn_matches = [c for c in norm_covered if os.path.basename(c) == bn]
                    if len(bn_matches) == 1:
                        continue
                    # Suffix match: cross-repo absolute paths
                    matched = False
                    for nc in norm_covered:
                        if nc.endswith("/" + ncf) or ncf.endswith("/" + nc):
                            matched = True
                            break
                    if matched:
                        continue
                    uncovered.append(cf)

                if uncovered:
                    desc_files = ", ".join(uncovered[:3])
                    if len(uncovered) > 3:
                        desc_files += " (and %d more)" % (len(uncovered) - 3)
                    from .disposition import Disposition
                    from .state import StateFinding

                    all_candidates.append(
                        StateFinding(
                            id="l1-%s-incomplete-coverage" % pass_name,
                            fingerprint=("incomplete-coverage-%s" % pass_name),
                            source="INFRA",
                            disposition=Disposition.CONFIRMED,
                            file="<coverage-guard>",
                            receipt_subtype="RECEIPT_COVERAGE",
                            line_range=[0, 0],
                            description=(
                                "L1 pass '%s' returned 0 findings but "
                                "excerpts do not cover: %s" % (pass_name, desc_files)
                            ),
                        )
                    )
                    continue

            # Retain accepted text until the writer checks physical source.
            # This pending lane does not carry rejection/completion authority.
            raw_response = getattr(result, "raw_response", None)
            if type(raw_response) is str:
                call.pending_raw_responses.append({"raw_response": raw_response, "pass_name": pass_name})

            all_candidates.extend(
                _dedup_by_fingerprint(
                    _json_to_state_findings(
                        validated,
                        pass_name,
                        backend=backend.name if backend else None,
                    ),
                    seen,
                    response_local=True,
                )
            )
        if not serial:
            total_duration = _parallel_wall
        return (
            all_candidates,
            all_excerpts,
            Usage(total_input, total_output, total_cached),
            total_duration,
        )

    return _L1Call(_provider, audited_body=_provider)


def build_grouped_l1_provider(
    engine: str,
    group_specs: list[dict],
    **shared_kwargs,
) -> "Callable":
    """Build one L1 provider that fans a review out over per-group providers.

    Each spec is a dict: name, resolved (ResolvedReview carrying the group's
    slice of the diff), post_image, conventions_digest, split_context.
    Everything else (backend, contract_spec, graph_impact_context, ...) is
    shared and passed straight through to build_l1_provider.

    machine.py sees one provider either way, so cycle-counter semantics are
    unchanged: a clean round is one where every group's three passes came
    back clean. Groups run SEQUENTIALLY -- CLI backends share a module-global
    _active_proc and parallel groups would corrupt it. Findings are merged
    and deduplicated by fingerprint: a defect sitting on a group boundary
    gets reported once, not twice.
    """
    from .llm_invoke import (
        _ACTIVE_INVOCATION_SEND_GATE,
        _ExcerptCorrectionAllowance,
        _InvocationSendGate,
    )

    group_concurrency = shared_kwargs.pop("group_concurrency", None)
    backend = shared_kwargs.get("backend")
    caller_breaker = shared_kwargs.pop("breaker", None)
    caller_continuation_breaker = shared_kwargs.pop("continuation_breaker", None)
    root_allowance = shared_kwargs.pop("excerpt_allowance", None) or _ExcerptCorrectionAllowance()

    breaker_proxy = _ScopedBreakerProxy() if caller_breaker is not None else None
    truncation_proxy = (
        _ScopedTruncationBreakerProxy(caller_continuation_breaker.threshold)
        if caller_continuation_breaker is not None
        else None
    )

    providers = [
        (
            ReviewGroupScope(
                name=spec["name"],
                diff_sha256=hashlib.sha256((spec["resolved"].git_diff or "").encode()).hexdigest(),
                source_files=tuple(str(f) for f in spec["resolved"].source_files),
            ),
            build_l1_provider(
                engine,
                spec["resolved"],
                post_image=spec.get("post_image", ""),
                conventions_digest=spec.get("conventions_digest", ""),
                split_context=spec.get("split_context", ""),
                excerpt_allowance=root_allowance,
                breaker=breaker_proxy,
                continuation_breaker=truncation_proxy,
                **shared_kwargs,
            ),
        )
        for spec in group_specs
    ]

    def _fold_group_into_call(
        call,
        index: int,
        scope: ReviewGroupScope,
        provider: _L1Call,
        result_tuple: tuple,
        seen: set,
        all_findings: list,
        all_excerpts: list,
        totals: list,
        dedup_fn,
    ) -> None:
        findings, excerpts, usage, duration = result_tuple
        call.pass_usage.extend(dict(row, group=scope.name) for row in provider.pass_usage)
        call.acquisition_failures.extend(provider.acquisition_failures)
        call.host_captures.extend(provider.host_captures)
        all_findings.extend(dedup_fn(findings, seen, scope=f"group{index}"))
        all_excerpts.extend(excerpts)
        call.attempted_excerpts.extend(
            GroupedReviewAttempt(attempted, scope) for attempted in provider.attempted_excerpts
        )
        call.raw_observations.extend(
            GroupedReviewAttempt(observation, scope) for observation in provider.raw_observations
        )
        call.correction_observations.extend(
            GroupedReviewAttempt(observation, scope) for observation in provider.correction_observations
        )
        call.pending_raw_responses.extend(
            GroupedReviewAttempt(response, scope) for response in provider.pending_raw_responses
        )
        call.unavailable_rejected_passes.update(provider.unavailable_rejected_passes)
        for name, cause in provider.unavailable_rejected_causes.items():
            prior = call.unavailable_rejected_causes.get(name)
            call.unavailable_rejected_causes[name] = cause if prior in (None, cause) else "mixed"
        totals[0] += usage.input_tokens
        totals[1] += usage.output_tokens
        totals[2] += usage.cached_input_tokens
        totals[3] += duration

    def _composite(call):
        call.pass_usage = []
        from .llm_invoke import Usage  # lazy, same as _provider
        from .reviewer_json import _dedup_across_slices  # lazy, same as _provider

        all_findings: list = []
        all_excerpts: list = []
        call.attempted_excerpts = []
        call.correction_observations = []
        seen: set = set()
        totals = [0, 0, 0, 0.0]

        group_parallel_enabled = (
            _grouped_api_concurrency_enabled() if group_concurrency is None else bool(group_concurrency)
        )
        parallel_groups = (
            group_parallel_enabled
            and not _serial_passes_requested()
            and engine != "stub"
            and backend is not None
            and getattr(backend, "type", None) == "api"
            and len(providers) > 1
        )

        # Let the normal provider classify a pre-tripped breaker for every
        # pass without a send. Skipping all groups would look like clean L1.
        pretripped = getattr(caller_continuation_breaker, "tripped", False)
        if not parallel_groups or pretripped:
            send_gate = _InvocationSendGate()
            call._last_send_gate = send_gate
            serial_lease = (
                _GroupBreakerLease(caller_breaker, passthrough=True)
                if caller_breaker is not None
                else None
            )
            serial_trunc_lease = (
                _InvocationTruncationLease(caller_continuation_breaker)
                if caller_continuation_breaker is not None
                else None
            )
            if truncation_proxy is not None:
                truncation_proxy._serial_lease = serial_trunc_lease
            lease_tok = _ACTIVE_GROUP_BREAKER_LEASE.set(serial_lease)
            sg_tok = _ACTIVE_INVOCATION_SEND_GATE.set(send_gate)
            try:
                for index, (scope, provider) in enumerate(providers, start=1):
                    res = provider()
                    _fold_group_into_call(
                        call,
                        index,
                        scope,
                        provider,
                        res,
                        seen,
                        all_findings,
                        all_excerpts,
                        totals,
                        _dedup_across_slices,
                    )
            finally:
                send_gate.cancel()
                if serial_lease is not None:
                    serial_lease.seal()
                if serial_trunc_lease is not None:
                    serial_trunc_lease.seal()
                if truncation_proxy is not None:
                    truncation_proxy._serial_lease = None
                _ACTIVE_INVOCATION_SEND_GATE.reset(sg_tok)
                _ACTIVE_GROUP_BREAKER_LEASE.reset(lease_tok)
        else:
            from .review_scheduler import run_ordered_window
            from .review_pipeline import current_pipeline
            from contextlib import contextmanager

            send_gate = _InvocationSendGate()
            call._last_send_gate = send_gate
            group_leases: list[_GroupBreakerLease | None] = [
                _GroupBreakerLease(caller_breaker, passthrough=False)
                if caller_breaker is not None
                else None
                for _ in providers
            ]
            parallel_trunc_lease = (
                _InvocationTruncationLease(caller_continuation_breaker)
                if caller_continuation_breaker is not None
                else None
            )

            _t0 = time.monotonic()
            pipeline = current_pipeline()
            if pipeline is not None:
                pipeline.start_groups(len(providers))

            @contextmanager
            def group_context(index):
                tok_c1 = _CONCURRENT_GROUP_DISPATCH.set(True)
                tok_sg = _ACTIVE_INVOCATION_SEND_GATE.set(send_gate)
                tok_bl = _ACTIVE_GROUP_BREAKER_LEASE.set(group_leases[index])
                tok_tl = _ACTIVE_TRUNCATION_LEASE.set(parallel_trunc_lease)
                try:
                    yield
                finally:
                    _ACTIVE_TRUNCATION_LEASE.reset(tok_tl)
                    _ACTIVE_GROUP_BREAKER_LEASE.reset(tok_bl)
                    _ACTIVE_INVOCATION_SEND_GATE.reset(tok_sg)
                    _CONCURRENT_GROUP_DISPATCH.reset(tok_c1)

            binding = capture_admission()

            def execute(index):
                with group_context(index):
                    return run_with_admission(binding, providers[index][1])

            def fold(index, result):
                lease = group_leases[index]
                if lease is not None and caller_breaker is not None:
                    for method_name in lease.pop_events():
                        getattr(caller_breaker, method_name)()
                scope, provider = providers[index]
                prior = len(all_findings)
                _fold_group_into_call(
                    call,
                    index + 1,
                    scope,
                    provider,
                    result,
                    seen,
                    all_findings,
                    all_excerpts,
                    totals,
                    _dedup_across_slices,
                )
                if pipeline is not None:
                    pipeline.fold_group(index + 1, all_findings[prior:])

            def stop_admission():
                return caller_continuation_breaker is not None and getattr(
                    caller_continuation_breaker, "tripped", False
                )

            def seal():
                for lease in group_leases:
                    if lease is not None:
                        lease.seal()
                if parallel_trunc_lease is not None:
                    parallel_trunc_lease.seal()

            run_ordered_window(
                len(providers),
                _MAX_CONCURRENT_API_GROUPS,
                execute,
                fold,
                stop_admission=stop_admission,
                gate_cancelled=lambda: send_gate.snapshot()["cancelled"],
                cancel_admissions=send_gate.cancel,
                seal=seal,
                thread_name_prefix="forge-c1-group",
                on_fatal_observed=pipeline.fatal_observed if pipeline is not None else None,
            )

            totals[3] = time.monotonic() - _t0

        # C3 rule 2g: a grouped review never reports a response count, so
        # every grouped pass stays ineligible. Do not sum the children.
        call.reviewer_responses = None
        return (
            all_findings,
            all_excerpts,
            Usage(totals[0], totals[1], totals[2]),
            totals[3],
        )

    composite = _L1Call(_composite)
    composite.is_stub_l1 = engine == "stub"
    # This exact native body commits only ordinary, deduplicated candidates.
    # Evidence-aware variants or wrappers must opt out until their prefix has
    # a host-owned proof of eligibility for sending.
    composite._set_ordered_group_capability(
        backend if engine != "stub" else None,
        _composite if engine != "stub" else None,
    )
    return composite
