"""RealFalsifier: LLM-backed finding verification.

Invokes llm_invoke with a 10-step anti-hallucination protocol to
verify each L1 candidate.  Maps the verdict to a Disposition value.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from io import StringIO
from threading import Lock
from types import MappingProxyType
from typing import Optional, TYPE_CHECKING

import unidiff

from .backend import BackendConfig
from .disposition import Disposition
from .falsify import Falsifier, validate_falsify_timeout_seconds
from .falsify_api_shape import asserts_external_api_shape
from .falsify_receipt import check_receipt
from .llm_invoke import (
    AuditPersistenceError,
    FalsifyProtocolError,
    InvocationCancelledError,
    LLMInvokeError,
    ReplyKeys,
    SendDeadlineError,
    llm_invoke,
    loads_reply_json,
)
from .state import StateFinding

if TYPE_CHECKING:
    from .visible_evidence import LocalReviewContext

_PROMPT_PREFIX = (
    "You are a code review verifier.  A reviewer flagged the following "
    "finding.  Verify whether it is real.\n\n"
    "Protocol: (1) re-read code at location, (2) prove path reachable, "
    "(3) identify concrete failure mode, (4) check 2-3 levels of callers, "
    "(5) check patch context, (6) verify against ground truth, "
    "(7) check for intentional design, (8) test multi-step conditions, "
    "(9) anti-hallucination: does the symbol actually exist?, "
    "(10) debate: author vs reviewer perspective.\n\n"
    "If your verdict rests on how an external library, API or runtime "
    "BEHAVES -- not on the logic of the code under review -- independent "
    "evidence is needed. This LLM-only verifier has no host-verified "
    "evidence channel. Return UNCERTAIN rather than asserting CONFIRMED "
    "or DISMISSED from recall. Commands, outputs, source labels and "
    "documentation URLs you supply are unverified model statements, "
    "not proof that a tool was run or that its result supports the claim.\n\n"
    "Respond JSON only:\n"
    '{"verdict": "CONFIRMED" | "DISMISSED" | "UNCERTAIN", '
    '"reasoning": "...", '
    '"receipt": {"command": "...", "output": "..."}}\n\n'
    "Omit receipt entirely when the finding is about the diff's own "
    "logic.\n\n"
    "Finding:\n"
)


_DIFF_CAP = 8 * 1024

# The keys _PROMPT_PREFIX asks for; checked only on a reply that needed
# quote repair (#264).
_FALSIFY_REPLY_KEYS = ReplyKeys(
    top=frozenset({"verdict", "reasoning", "receipt"}),
    items={"receipt": frozenset({"command", "output"})},
)

_DIFF_SECTION = (
    "\n## Diff (the change under review, this file only)\n"
    "Line tags: [+NNN] added lines (present after the change), "
    "[----] removed lines (present before the change), "
    "[ NNN] unchanged context.\n"
    "The finding is a defect only if the ADDED lines do something wrong "
    "or the REMOVED lines took away something needed. A description "
    "that is true about the code but describes what the change was "
    "meant to do -- restoring a guard, dropping a normalisation, "
    "widening a type -- is not a defect; answer DISMISSED and say why "
    "the change is the intended direction.\n\n"
)


_READERS_SECTION = (
    "\n## Still referenced after the change\n"
    "Identifiers the diff removes from this file that other code in the "
    "post-change tree still reads. A removed parameter, attribute or "
    "function with live readers is the shape of a regression; one with "
    "none is the shape of a cleanup. Locations tagged (test) are test "
    "files: a surviving test call is evidence the contract was public, "
    "not evidence production code depends on it.\n\n"
)


def _readers_for_file(rows, path: str) -> str:
    """Rows from RemovedSymbolReaders for this finding's file, one line
    each, or "" when there are none (which keeps the prompt identical to
    the no-context form so the A4-0 number can be re-run)."""
    if not rows or not path:
        return ""
    lines = []
    for r in rows:
        if getattr(r, "source", "") != "removed-symbol-readers":
            continue
        if r.file != path:
            continue
        lines.append("- %s: %s reader(s): %s" % (r.entity, r.downstream, r.dependents))
        # The lines behind the addresses (A4-0c).
        snippets = getattr(r, "snippets", None) or {}
        enclosing = getattr(r, "enclosing", None) or {}
        for loc, text in snippets.items():
            head = enclosing.get(loc)
            lines.append(
                "    %s%s\n        %s" % (loc, ("  [in %s]" % head) if head else "", text.strip())
            )
    return "\n".join(lines) + "\n" if lines else ""


class _ChangedFileContext:
    """Lazy immutable path and raw-frame projections for the original diff."""

    def __init__(self, diff_text: str):
        self._diff_text = diff_text
        self._lock = Lock()
        self._paths: tuple[str, ...] | None = None
        self._frame_offsets: Mapping[str, tuple[tuple[int, int], ...]] | None = None

    def paths_for(self, diff_text: str) -> tuple[str, ...] | None:
        if type(diff_text) is not str or diff_text is not self._diff_text:
            return None
        from .diff import changed_files_in_order

        with self._lock:
            if self._paths is None:
                self._paths = tuple(changed_files_in_order(diff_text))
            return self._paths

    def section_for(self, diff_text: str, path: str) -> str | None:
        """Slice this file's original frames; None means use the uncached splitter."""
        if type(diff_text) is not str or diff_text is not self._diff_text or type(path) is not str:
            return None
        from .diff import iter_diff_sections

        with self._lock:
            if self._frame_offsets is None:
                offsets: dict[str, list[tuple[int, int]]] = {}
                start = 0
                for member, frame in iter_diff_sections(diff_text):
                    end = start + len(frame)
                    # The existing iterator promises verbatim, ordered frames.
                    # If that contract changes, use the original splitter
                    # rather than slicing unverified coordinates.
                    if not diff_text.startswith(frame, start):
                        return None
                    if member is not None:
                        offsets.setdefault(member, []).append((start, end))
                    start = end
                if start != len(diff_text):
                    return None
                self._frame_offsets = MappingProxyType(
                    {member: tuple(spans) for member, spans in offsets.items()}
                )
            spans = self._frame_offsets.get(path, ())
        # Every finding still obtains its own section, annotation and excerpt.
        # Do not retain any duplicated section strings or parsed hunks.
        return "".join(diff_text[start:end] for start, end in spans)


def _other_changed_files(
    diff_text: Optional[str], anchored: str, *, _context: _ChangedFileContext | None = None
) -> list[str]:
    """Files the same diff changes besides the one the finding names.

    The judge only sees hunks for the anchored file. Without even the names
    of the rest, a defect that depends on another file looks like a complete
    change and gets dismissed. Names only: the hunks stay out of the prompt.
    """
    if not diff_text:
        return []
    from .diff import changed_files_in_order

    paths = _context.paths_for(diff_text) if _context is not None else None
    if paths is None:
        paths = changed_files_in_order(diff_text)
    return [path for path in paths if path != anchored]


def _clip_diff_line(text: str) -> str:
    """Keep long source lines from displacing all neighboring evidence."""
    limit = _DIFF_CAP // 4
    if len(text) <= limit:
        return text
    notice = " ... [line truncated]\n"
    return text[: limit - len(notice)] + notice


def _anchored_diff_excerpt(section: str, text: str, line_range: Optional[list[int]]) -> str:
    """Select a continuous hunk excerpt using parsed coordinates, never source tags."""
    if (
        not isinstance(line_range, (list, tuple))
        or len(line_range) != 2
        or any(type(value) is not int for value in line_range)
        or not 0 < line_range[0] <= line_range[1]
    ):
        return ""
    try:
        files = unidiff.PatchSet(section)
    except unidiff.errors.UnidiffParseError:
        return ""

    rendered = list(StringIO(text))
    for file in files:
        for hunk in file:
            cursor = hunk.target_start
            pivot = None
            for line in hunk:
                if line.diff_line_no is None:
                    continue
                coordinate = line.target_line_no if line.target_line_no is not None else cursor
                if line.target_line_no is not None:
                    cursor = line.target_line_no + 1
                if not line_range[0] <= coordinate <= line_range[1]:
                    continue
                if pivot is None or line.target_line_no is not None:
                    pivot = line.diff_line_no - 1
                if line.target_line_no is not None:
                    break
            if pivot is None:
                continue
            first = hunk[0].diff_line_no - 1
            stop = first + len(hunk)
            header = _clip_diff_line(rendered[first - 1])
            notice = (
                "\n... [diff excerpt truncated to %d characters; omitted diff text; "
                "cited range and hunks may be incomplete]\n" % _DIFF_CAP
            )
            budget = _DIFF_CAP - len(header) - len(notice)
            selected = {pivot: _clip_diff_line(rendered[pivot])}
            size = len(selected[pivot])
            left, right = pivot, pivot + 1
            while left > first or right < stop:
                for index in (left - 1 if left > first else None, right if right < stop else None):
                    if index is None:
                        continue
                    value = _clip_diff_line(rendered[index])
                    if size + len(value) > budget:
                        break
                    selected[index] = value
                    size += len(value)
                    left = min(left, index)
                    right = max(right, index + 1)
                else:
                    continue
                break
            return header + "".join(selected[key] for key in sorted(selected)) + notice
    return ""


def _diff_for_file(
    diff_text: Optional[str],
    path: str,
    line_range: Optional[list[int]] = None,
    *,
    _context: _ChangedFileContext | None = None,
) -> str:
    """Annotated hunks for one file, or "" when the file has none."""
    if not diff_text or not path:
        return ""
    from .diff import annotate_diff_lines, split_diff_for_files

    section = _context.section_for(diff_text, path) if _context is not None else None
    if section is None:
        section = split_diff_for_files(diff_text, [path])
    if not section:
        return ""
    text = annotate_diff_lines(section)
    if len(text) > _DIFF_CAP:
        anchored = _anchored_diff_excerpt(section, text, line_range)
        if anchored:
            return anchored
        notice = (
            "\n... [anchor unavailable; cited code not located; prefix truncated to %d characters; "
            "omitted diff text]\n" % _DIFF_CAP
        )
        text = text[: _DIFF_CAP - len(notice)] + notice
    return text


@dataclass(frozen=True, slots=True)
class FalsificationObservation:
    """Detached metadata for the falsifier result, not the final gate decision."""

    fingerprint: str
    file: str
    line_range: tuple[int, ...]
    disposition: Disposition


def _parse_local_fixture_reply(text: object) -> object:
    """Parse one fixed local fixture reply with strict reply-JSON rules."""
    if not isinstance(text, str):
        raise FalsifyProtocolError("invalid explicit local fixture verdict", raw=None)
    try:
        response = loads_reply_json(text)
    except ValueError as exc:
        raise FalsifyProtocolError("invalid explicit local fixture verdict", raw=None) from exc
    # loads_reply_json bounds nesting and refuses duplicate keys. Reject the
    # non-finite constants Python's json module accepts by default.
    pending = [response]
    while pending:
        item = pending.pop()
        if isinstance(item, float) and not math.isfinite(item):
            raise FalsifyProtocolError("invalid explicit local fixture verdict", raw=None)
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return response


class RealFalsifier(Falsifier):
    def __init__(
        self,
        backend: Optional[BackendConfig] = None,
        diff_text: Optional[str] = None,
        context_rows=None,
        *,
        observer: Callable[[FalsificationObservation], object] | None = None,
        falsify_timeout_s: int = 0,
        falsify_idle_timeout_s: int = 0,
        local_fixture_context: LocalReviewContext | None = None,
        strict_single_reply: bool = False,
        patch_boundaries: dict[str, str] | None = None,
    ):
        # Trusted in-process callers only. No config, model, or CLI input can
        # enable this internal observer; it must be safe to call concurrently.
        self._observer = observer
        self._backend = backend
        self._local_fixture_context = local_fixture_context
        if local_fixture_context is not None and (strict_single_reply or patch_boundaries):
            raise ValueError("daily review cannot use local fixture context")
        self._strict_single_reply = strict_single_reply
        # Only the isolated daily caller retains private falsification evidence.
        self.daily_replies: dict[str, str] = {}
        self._patch_boundaries = dict(patch_boundaries or {})
        self._falsify_timeout_s = validate_falsify_timeout_seconds(
            falsify_timeout_s, "falsify_timeout_s"
        )
        self._falsify_idle_timeout_s = validate_falsify_timeout_seconds(
            falsify_idle_timeout_s, "falsify_idle_timeout_s"
        )
        # FactRows from context sources (RemovedSymbolReaders today). The
        # A4-0 misses that remained were refactor-shaped changes whose
        # wrongness lives in a reader the hunk does not show; this hands
        # the judge those readers. Empty/None: prompt unchanged.
        self._context_rows = list(context_rows) if context_rows else []
        # The diff under review. Without it the falsifier judges a
        # sentence about the code rather than the code: Phase 59-A2
        # measured 8/20 agreement on a frozen set, and seven of the ten
        # clean-side misses were confirmations of findings that
        # described the upstream fix as a defect. None keeps the old
        # prompt byte-for-byte so that number can be re-run.
        self._diff_text = diff_text
        # Only the ordered names and raw frame offsets are shared.
        # Each finding still slices and annotates its own raw hunks; no live
        # source, anchor, rendered prompt or verdict is shared.
        self._changed_file_context = (
            _ChangedFileContext(diff_text) if type(diff_text) is str and diff_text else None
        )

    def configuration(self) -> dict:
        """Return a named snapshot of the configuration that defines this falsifier.

        Speculative callers compare snapshots to detect configuration changes
        and clone the same settings without reaching into private fields.
        """
        return {
            "backend": self._backend,
            "diff_text": self._diff_text,
            "context_rows": tuple(self._context_rows),
            "falsify_timeout_s": self._falsify_timeout_s,
            "falsify_idle_timeout_s": self._falsify_idle_timeout_s,
            "observer": self._observer,
            "local_fixture_context": self._local_fixture_context,
            "strict_single_reply": self._strict_single_reply,
            "patch_boundaries": dict(self._patch_boundaries),
        }

    def clone(self) -> RealFalsifier:
        """Return a fresh falsifier carrying an isolated copy of the configuration."""
        return RealFalsifier(
            backend=deepcopy(self._backend),
            diff_text=self._diff_text,
            context_rows=deepcopy(self._context_rows),
            observer=self._observer,
            falsify_timeout_s=self._falsify_timeout_s,
            falsify_idle_timeout_s=self._falsify_idle_timeout_s,
            local_fixture_context=self._local_fixture_context,
            strict_single_reply=self._strict_single_reply,
            patch_boundaries=deepcopy(self._patch_boundaries),
        )

    def _effective_backend(self) -> Optional[BackendConfig]:
        be = self._backend
        if be is None or self._falsify_timeout_s <= 0:
            return be
        return replace(be, timeout_s=self._falsify_timeout_s)

    def falsify(self, finding: StateFinding, *, host_audit=None) -> Disposition:
        result = self._falsify(finding, host_audit=host_audit)
        if self._observer is not None:
            try:
                self._observer(
                    FalsificationObservation(
                        finding.fingerprint,
                        finding.file,
                        tuple(finding.line_range),
                        result,
                    )
                )
            except Exception:  # noqa: BLE001, S110
                # Optional reporting cannot replace a result that was already
                # decided. Do not log the exception, which can contain raw data.
                pass
        return result

    def _falsify(self, finding: StateFinding, *, host_audit=None) -> Disposition:
        prompt = (
            _PROMPT_PREFIX
            + "File: "
            + finding.file
            + "\n"
            + "Lines: "
            + str(finding.line_range)
            + "\n"
            + "Description: "
            + finding.description
            + "\n"
        )
        if finding.file in self._patch_boundaries:
            prompt += "\nReview scope: " + self._patch_boundaries[finding.file] + "\n"
        hunks = _diff_for_file(
            self._diff_text, finding.file, finding.line_range, _context=self._changed_file_context
        )
        if hunks:
            prompt += _DIFF_SECTION + hunks
        others = _other_changed_files(self._diff_text, finding.file, _context=self._changed_file_context)
        if others:
            listing = "\n".join(others)
            prompt += (
                "\n## Other files changed in the same diff\n"
                "The finding is anchored to the file above, but the change "
                "also touches the files listed here. A defect can depend on "
                "one of them; their contents are not shown.\n"
                "%s\n" % listing
            )
        readers = _readers_for_file(self._context_rows, finding.file)
        if readers:
            prompt += _READERS_SECTION + readers
        # LLMInvokeError deliberately propagates. Returning UNCERTAIN here
        # would make an unreachable backend indistinguishable from a
        # finding the verifier genuinely could not decide, and the
        # convergence check treats any UNCERTAIN as a reason to reset the
        # clean-round counter. A run whose backend is down would then
        # grind to max_total_rounds learning nothing. llm_invoke already
        # owns the retry budget; exhausting it is an infrastructure
        # outcome, and the caller routes it as one.
        effective_be = self._effective_backend()
        invoke_extra: dict = {}
        if self._falsify_timeout_s > 0:
            invoke_extra["timeout_s"] = self._falsify_timeout_s
            invoke_extra["shared_deadline_s"] = float(self._falsify_timeout_s)
        if self._falsify_idle_timeout_s > 0:
            invoke_extra["idle_timeout_s"] = self._falsify_idle_timeout_s
        if host_audit is not None:
            invoke_extra["host_audit"] = host_audit
        if self._local_fixture_context is None:
            if self._strict_single_reply:
                invoke_extra.update(strict_response=True, max_attempts=1, _no_continuation=True)
            result = llm_invoke(
                prompt,
                backend=effective_be,
                expected_keys=frozenset({"verdict", "reasoning"}),
                reply_keys=_FALSIFY_REPLY_KEYS,
                **invoke_extra,
            )
            response = result.content
            if self._strict_single_reply:
                if result.is_truncated or not result.raw_response:
                    raise FalsifyProtocolError("incomplete daily falsification response")
                try:
                    decision = self.replay_daily(finding, result.raw_response)
                except ValueError as exc:
                    raise FalsifyProtocolError("invalid daily falsification response") from exc
                self.daily_replies[finding.id] = result.raw_response
                return decision
        else:
            # The explicit context path is confined to a local, fixed-reply
            # test. It never resolves credentials or enters model routing.
            from .llm_invoke import _invoke_openai
            from .visible_evidence import LocalReviewContext, VisibilityError

            if (
                type(self._local_fixture_context) is not LocalReviewContext
                or effective_be is None
                or effective_be.type != "api"
                or effective_be.format != "openai"
                or effective_be.stream
                or host_audit is not None
                or self._falsify_idle_timeout_s
            ):
                raise FalsifyProtocolError("unsupported explicit local context transport", raw=None)
            try:
                prepared = self._local_fixture_context.prepare(
                    prompt,
                    finding_id=finding.id,
                    file=finding.file,
                    line_range=finding.line_range,
                    excerpt=finding.excerpt,
                )
            except VisibilityError as exc:
                raise FalsifyProtocolError(
                    "explicit local required context incomplete", raw=None
                ) from exc
            # Use the same physical send scope without entering model routing.
            try:
                text, _ = _invoke_openai(
                    prepared,
                    effective_be,
                    "fixture-not-a-secret",
                    min(5, self._falsify_timeout_s or 5),
                )
            except TimeoutError as exc:
                raise FalsifyProtocolError(
                    "explicit local fixture transport timed out", raw=None
                ) from exc
            except FalsifyProtocolError:
                raise
            except (InvocationCancelledError, SendDeadlineError, AuditPersistenceError):
                raise
            except LLMInvokeError as exc:
                if getattr(exc, "kind", None) == "send_budget":
                    raise
                raise FalsifyProtocolError("explicit local fixture transport failed", raw=None) from exc
            response = _parse_local_fixture_reply(text)

        return self._decision(finding, response)

    @staticmethod
    def replay_daily(finding: StateFinding, raw: str) -> Disposition:
        """Reapply the host's verdict rules to one strict, original reply."""
        from .llm_invoke import _decode_reply

        response = _decode_reply(raw, None, True) if isinstance(raw, str) else None
        if (
            not isinstance(response, dict)
            or response.get("verdict") not in ("CONFIRMED", "DISMISSED", "UNCERTAIN")
            or not isinstance(response.get("reasoning"), str)
            or not response["reasoning"].strip()
        ):
            raise ValueError("invalid daily falsification response")
        return RealFalsifier._decision(finding, response)

    @staticmethod
    def _decision(finding: StateFinding, response) -> Disposition:
        if not isinstance(response, dict):
            raise FalsifyProtocolError(
                "falsifier returned non-dict content for %s" % finding.fingerprint, raw=response
            )

        if "verdict" not in response:
            raise FalsifyProtocolError(
                "falsifier response lacks 'verdict' for %s" % finding.fingerprint, raw=response
            )
        verdict_str = response["verdict"]
        if verdict_str == "FIXED":
            # FIXED is a Disposition member but not a falsifier verdict
            # (only the verify path may set it). Same protocol violation
            # as an unknown string; a plain ValueError here would escape
            # machine.py's infra arms and abort the whole review.
            raise FalsifyProtocolError(
                "falsifier returned FIXED for %s; only verify may set it" % finding.fingerprint,
                raw=response,
            )
        try:
            disposition = Disposition(verdict_str)
        except (ValueError, TypeError) as err:
            raise FalsifyProtocolError(
                "falsifier verdict %r not in Disposition for %s" % (verdict_str, finding.fingerprint),
                raw=response,
            ) from err

        # #369: API signatures/symbol availability need independently checked
        # evidence. This LLM-only path has no host-verified evidence channel;
        # a model-authored receipt or citation cannot supply that provenance.
        # Keep the change bounded to confirmation of recognised shape claims.
        if disposition == Disposition.CONFIRMED and any(
            asserts_external_api_shape(text) for text in (finding.description, response.get("reasoning"))
        ):
            finding.falsify_reasoning = (
                "external API-shape claim without host-verified evidence -- unverified; "
                "model-authored receipts and citations do not establish provenance"
            )
            return Disposition.UNCERTAIN

        # Keep the structural receipt checker compatible, but make the trust
        # decision at the LLM boundary: its command/output/source fields are
        # model-authored, not evidence of host execution. The recognised claim
        # set is unchanged. No trusted evidence input exists in this path yet.
        # Both confirmation and dismissal already require evidence here; a
        # fabricated dismissal can hide a real defect just as a confirmation
        # can manufacture one. Preserve UNCERTAIN and internal-logic verdicts.
        if disposition in (Disposition.CONFIRMED, Disposition.DISMISSED):
            # The verifier can introduce the unsupported premise in its own
            # reasoning. Inspect both model-authored fields with the same
            # existing classifier; receipt shape supplies no host provenance.
            if any(
                check_receipt(text, response).needs_receipt
                for text in (finding.description, response.get("reasoning"))
                if isinstance(text, str)
            ):
                finding.falsify_reasoning = (
                    "library-behaviour claim without host-verified evidence -- unverified; "
                    "model-authored receipts and citations do not establish provenance"
                )
                return Disposition.UNCERTAIN

        reason = response.get("reasoning")
        finding.falsify_reasoning = reason if isinstance(reason, str) else None
        return disposition
