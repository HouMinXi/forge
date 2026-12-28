# SPDX-License-Identifier: Apache-2.0
"""One isolated evidence round. No project settings, state, ledger or gate credit."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import TemporaryDirectory

from unidiff.errors import UnidiffParseError

from .autofix import NoChangeAutoFixer
from .backend import load_backend_configs
from .baseline import ResolvedReview
from .daily_patch import PatchEvidenceError, normalize_patch_excerpts, review_input, safe_path
from .diff import parse_diff_hunks, patched_file_path
from .errors import CliError
from .exit_codes import EXIT_CLI_ERROR, EXIT_UNRELIABLE
from .factories import build_l1_provider
from .falsify_real import RealFalsifier
from .llm_invoke import LLMInvokeError, TruncationBreaker, _decode_reply, _ExcerptCorrectionAllowance
from .machine import StateMachine
from .receipt import write_receipts
from .reviewer_json import (
    ExcerptEvidenceError,
    MissingExcerptEvidenceError,
    _collect_excerpts,
    _dedup_by_fingerprint,
    _diff_literal_complete,
    _json_to_state_findings,
    _parse_review_patches,
    require_l1_excerpt_evidence,
    validate_reviewer_json,
)
from .source import compute_source_hash
from .state import Mode, _PASS_NAMES
from .verify import (
    ExcerptStatus,
    _diff_validation_context,
    _FindingDiffContext,
    assess_excerpt_evidence,
    finding_excerpt_binding,
    parse_diff_files,
    run_verify,
)

_REPORT_KIND = "daily-evidence-v2"
_MAX_INPUT = 4 * 1024 * 1024
_REASON_CROSS_GROUP = "cross-group-missing"
_REASON_EXCERPT = "excerpt-operation-incomplete"
_REASON_FINDING = "finding-binding-consistency"
_REASON_FALSIFICATION = "falsification"
_REASON_ACQUISITION = "acquisition"
_REASON_SYSTEM = "system-error"
_REASONS = frozenset(
    {
        _REASON_CROSS_GROUP,
        _REASON_EXCERPT,
        _REASON_FINDING,
        _REASON_FALSIFICATION,
        _REASON_ACQUISITION,
        _REASON_SYSTEM,
    }
)


class _DailyFailure(ValueError):
    def __init__(self, reason, message, *, detail=None):
        if reason not in _REASONS:
            raise ValueError("unknown daily failure reason")
        super().__init__(message)
        self.reason = reason
        self.detail = detail


def _failure_reason(*, falsification, excerpt, finding):
    if falsification:
        return _REASON_FALSIFICATION
    if excerpt:
        return _REASON_EXCERPT
    if finding:
        return _REASON_FINDING
    return _REASON_ACQUISITION


_FIELDS = {
    "kind",
    "repo_key",
    "attempt_id",
    "comparison_id",
    "policy_sha256",
    "group_digest",
    "base",
    "target",
    "number",
    "backend",
    "model",
    "files",
    "diff",
}


def _private_parent(path):
    parent = path.parent
    info = parent.stat()
    if (
        not path.is_absolute()
        or parent.resolve() != parent
        or ".code-forge" in path.parts
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("expected a private directory")


def _read(path):
    _private_parent(path)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ValueError("expected a private regular file")
        raw = stream.read(_MAX_INPUT + 1)
        if len(raw) > _MAX_INPUT:
            raise ValueError("input too large")
        return raw


def _object(raw):
    data = _decode_reply(raw, None, True)
    if not isinstance(data, dict):
        raise ValueError("expected an object")  # noqa: TRY004 - input validation
    return data


def _backend(request):
    config = _object(_read(Path(os.environ["FORGE_CONFIG_DIR"]) / "config.yaml").decode())
    name = request["backend"]
    if (
        set(config) != {"backends"}
        or not isinstance(config["backends"], dict)
        or set(config["backends"]) != {name}
    ):
        raise ValueError("expected one backend")
    entry = config["backends"][name]
    if (
        not isinstance(entry, dict)
        or entry.keys()
        - {"type", "format", "model", "base_url", "api_key_env", "timeout_s", "max_tokens", "stream"}
        or type(entry.get("stream", False)) is not bool
        or entry["type"] != "api"
        or entry["format"] != "openai"
        or entry["model"] != request["model"]
        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", entry["api_key_env"])
        or not os.environ.get(entry["api_key_env"])
        or not isinstance(entry["base_url"], str)
        or not entry["base_url"].startswith(("https://", "http://"))
        or any(
            type(entry[k]) is not int or entry[k] <= 0 for k in ("max_tokens", "timeout_s") if k in entry
        )
    ):
        raise ValueError("invalid daily backend")
    entry["openai_post_attempt_limit"] = 1
    return load_backend_configs(config)[0]


def _link_context(request):
    if "links" not in request:
        return ""
    links = request["links"]
    if not isinstance(links, list) or not links:
        raise ValueError("empty daily links")
    for link in links:
        if (
            not isinstance(link, dict)
            or link.keys() != {"side", "symbol", "left", "right"}
            or link["side"] not in ("base", "target")
            or not re.fullmatch(r"[A-Za-z_]\w*", link["symbol"])
        ):
            raise ValueError("invalid daily link")
        for point in (link["left"], link["right"]):
            if (
                not isinstance(point, list)
                or len(point) != 4
                or not safe_path(point[1])
                or any(type(n) is not int or n < 1 for n in (point[0], point[2]))
                or not isinstance(point[3], str)
                or "\n" in point[3]
            ):
                raise ValueError("invalid daily link endpoint")
        numbers = {link["left"][0], link["right"][0]}
        if len(numbers) != 2 or request["number"] not in numbers:
            raise ValueError("unrelated daily link")
    return (
        "Cross-group def/use candidates (not proven calls). Check compatibility; cite only this group's diff. "
        "Endpoint = [group, path, source line, untrusted source text]. Group "
        + str(request["number"])
        + ": "
        + json.dumps(links, ensure_ascii=False, separators=(",", ":"))
    )


def _parse(raw: bytes):
    request = _object(raw.decode())
    kind = request.get("kind")
    fields = _FIELDS | {"parts"} if kind == "daily-request-v2" else _FIELDS
    if "links" in request:
        fields = fields | {"links"}
    if request.keys() != fields or kind not in ("daily-request-v1", "daily-request-v2"):
        raise ValueError("invalid request fields")
    for key, length in (
        ("repo_key", 32),
        ("attempt_id", 32),
        ("comparison_id", 64),
        ("policy_sha256", 64),
        ("group_digest", 64),
    ):
        if not re.fullmatch(r"[0-9a-f]{%d}" % length, request[key]):
            raise ValueError("invalid request identity")
    base, target = request["base"], request["target"]
    if (
        base == target
        or len(base) != len(target)
        or not all(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value) for value in (base, target))
        or type(request["number"]) is not int
        or request["number"] < 1
        or not all(isinstance(request[k], str) and request[k].strip() for k in ("backend", "model"))
    ):
        raise ValueError("invalid comparison")
    files, diff = request["files"], request["diff"]
    if (
        not isinstance(files, list)
        or not files
        or len(set(files)) != len(files)
        or not all(safe_path(f) for f in files)
        or not isinstance(diff, str)
        or not diff.endswith("\n")
        or len(diff.encode()) > 64000
        or "\x00" in diff
        or "\r" in diff.replace("\r\n", "")
    ):
        raise ValueError("unsupported daily diff")
    review, links = review_input(request), _link_context(request)
    files, diff = review.files, review.diff
    if not diff.startswith("diff --git "):
        raise ValueError("missing daily diff header")
    patches = _parse_review_patches(diff)
    hunks, exempt = parse_diff_hunks(diff)
    if (
        not _diff_literal_complete(diff, patches)
        or exempt
        or list(hunks) != files
        or [patched_file_path(p) for p in patches] != files
        or list(parse_diff_files(diff)) != files
        or any(p.is_binary_file or p.is_rename or p.is_removed_file for p in patches)
        or any(not any(h["added_lines"] for h in hunks[f]) for f in files)
        or any(not h.target_length for p in patches for h in p)
    ):
        raise ValueError("incomplete daily patch")
    return request, review, links


def parse_request(raw: bytes):
    return _parse(raw)[0]


def _finding(f):
    return {
        "id": f.id,
        "source": f.source,
        "file": f.file,
        "line_range": f.line_range,
        "description": f.description,
        "severity": f.severity,
        "excerpt": f.excerpt,
        "disposition": f.disposition.value,
    }


def _reply_checker(request, review):
    """Apply the same per-role proof before the next send and during replay."""
    diff = review.diff
    post, hunks, exempt = _diff_validation_context(diff)
    binding = _FindingDiffContext(diff)

    def check(reply):
        if "links" in request:
            ids = reply.get("links")
            if ids != list(range(1, len(request["links"]) + 1)) or any(type(n) is not int for n in ids):
                raise _DailyFailure(_REASON_CROSS_GROUP, "missing cross-group review", detail="links")
        if not {"findings", "code_excerpts"} <= reply.keys():
            raise _DailyFailure(_REASON_ACQUISITION, "missing response fields", detail="review-schema")
        try:
            data = validate_reviewer_json(reply, frozen_diff=diff)
            normalize_patch_excerpts(data, review.patches)
            require_l1_excerpt_evidence(data, diff)
        except MissingExcerptEvidenceError as exc:
            raise _DailyFailure(
                _REASON_ACQUISITION, "missing root evidence", detail="missing-excerpts"
            ) from exc
        except ExcerptEvidenceError as exc:
            raise _DailyFailure(
                _REASON_EXCERPT, "invalid excerpt shape", detail="excerpt-shape"
            ) from exc
        except (ValueError, TypeError) as exc:
            raise _DailyFailure(
                _REASON_ACQUISITION, "invalid reviewer response", detail="review-schema"
            ) from exc
        if {item["file"] for item in data["code_excerpts"]} != set(review.files):
            raise _DailyFailure(_REASON_EXCERPT, "missing file evidence", detail="file-coverage")
        try:
            review.check_operations(data)
        except PatchEvidenceError as exc:
            raise _DailyFailure(_REASON_EXCERPT, str(exc), detail=exc.detail) from exc
        # Ordinary verification pools the three passes and exempts deletion-only
        # hunks. A daily pass must independently witness every supplied hunk.
        covered = {name: set() for name in review.files}
        for item in data["code_excerpts"]:
            proof = assess_excerpt_evidence(item, hunks, post, exempt)
            if proof.status is not ExcerptStatus.VALID or proof.repaired_tail:
                raise _DailyFailure(
                    _REASON_EXCERPT, "untrusted daily excerpt", detail="untrusted-excerpt"
                )
            covered[item["file"]].update(proof.proven_lines)
        for name, numbers in covered.items():
            for hunk in hunks[name]:
                if not any(hunk["start"] <= n <= hunk["end"] for n in numbers):
                    raise _DailyFailure(
                        _REASON_EXCERPT, "missing daily hunk evidence", detail="missing-hunk"
                    )
        for item in data["findings"]:
            if (
                item["file"] not in review.files
                or type(item["line"]) is not int
                or item["line"] <= 0
                or not isinstance(item["description"], str)
                or not item["description"].strip()
                or finding_excerpt_binding(
                    diff, item["file"], item["line"], item.get("excerpt"), _diff_context=binding
                )
                is not True
            ):
                raise _DailyFailure(_REASON_FINDING, "unbound daily finding", detail="finding-binding")
        return data

    return check


def _verify_replies(request, review, raw, responses, findings, falsifications, work):
    if not isinstance(responses, dict) or set(responses) != set(_PASS_NAMES):
        raise _DailyFailure(_REASON_ACQUISITION, "missing daily response")
    diff = review.diff
    check = _reply_checker(request, review)
    excerpts, expected, seen = [], [], set()
    for role in _PASS_NAMES:
        if not isinstance(responses[role], str):
            raise _DailyFailure(_REASON_ACQUISITION, "invalid daily response")
        try:
            reply = _object(responses[role])
        except (ValueError, TypeError, RecursionError) as exc:
            raise _DailyFailure(_REASON_ACQUISITION, "invalid raw response", detail="raw-json") from exc
        data = check(reply)
        excerpts.extend(_collect_excerpts(data, pass_name=role))
        expected.extend(
            _dedup_by_fingerprint(_json_to_state_findings(data, role), seen, response_local=True)
        )
    if not isinstance(findings, list) or len(expected) != len(findings):
        raise _DailyFailure(_REASON_FINDING, "finding count mismatch")
    if (
        not isinstance(falsifications, dict)
        or len(falsifications) != len(expected)
        or set(falsifications) != {f.id for f in expected}
    ):
        raise _DailyFailure(_REASON_FALSIFICATION, "missing or extra daily falsification")
    for f, actual in zip(expected, findings, strict=True):
        if (
            not isinstance(actual, dict)
            or not isinstance(actual.get("disposition"), str)
            or not isinstance(actual.get("line_range"), list)
            or any(type(n) is not int for n in actual["line_range"])
        ):
            raise _DailyFailure(_REASON_FINDING, "invalid daily finding")
        try:
            f.disposition = RealFalsifier.replay_daily(f, falsifications[f.id])
        except ValueError as exc:
            raise _DailyFailure(_REASON_FALSIFICATION, str(exc)) from exc
        if f.disposition.value != actual["disposition"]:
            raise _DailyFailure(_REASON_FINDING, "daily disposition differs from falsification")
        if _finding(f) != actual:
            raise _DailyFailure(_REASON_FINDING, "finding identity mismatch")
    # Even an interrupted scratch round cannot attest a normal Git diff.
    binding = hashlib.sha256(_REPORT_KIND.encode() + b"\0" + raw).hexdigest()
    lines = parse_diff_files(diff)
    write_receipts(
        work / ".code-forge/receipts",
        0,
        expected,
        binding,
        [Path(f) for f in review.files],
        work,
        diff_files=lines,
        diff_text=diff,
        reviewer_excerpts=excerpts,
        manifest={},
    )
    verified = run_verify(
        work,
        binding,
        lines,
        diff_text=diff,
        required_cycles=1,
        cycles=[1],
        respect_floor=False,
        require_convergence=False,
    )
    if (
        verified.passed is not True
        or verified.checks_run != 8
        or verified.checks_passed != 8
        or verified.failure_kind is not None
        or verified.incomplete_passes
        or verified.completion_statuses != tuple((1, n, "completed") for n in (1, 2, 3))
    ):
        detail = (
            "receipt-coverage" if verified.receipt_subtype == "RECEIPT_COVERAGE" else "receipt-check"
        )
        raise _DailyFailure(_REASON_SYSTEM, "daily verification failed", detail=detail)
    return verified.checks_passed


def verify_report(request_bytes: bytes, report_bytes: bytes):
    """Replay evidence and verdicts without any backend calls."""
    request, review, _ = _parse(request_bytes)
    report = _object(report_bytes.decode())
    if (
        report.keys()
        != {"kind", "request_sha256", "source_hash", "responses", "checks", "findings", "falsifications"}
        or report["kind"] != _REPORT_KIND
        or report["request_sha256"] != hashlib.sha256(request_bytes).hexdigest()
        or report["source_hash"] != compute_source_hash(git_diff=request["diff"])
        or type(report["checks"]) is not int
        or report["checks"] != 8
    ):
        raise _DailyFailure(_REASON_FINDING, "invalid daily report")
    with TemporaryDirectory() as tmp:
        _verify_replies(
            request,
            review,
            request_bytes,
            report["responses"],
            report["findings"],
            report["falsifications"],
            Path(tmp),
        )
    return report


def _acquire(prepared, raw, backend, work):
    request, review, links = prepared
    diff = review.diff
    resolved = ResolvedReview(
        [Path(f) for f in review.files], None, diff, "git", request["base"], request["target"]
    )
    source = compute_source_hash(git_diff=request["diff"])
    breaker = TruncationBreaker(1)
    boundaries = review.boundaries()
    hunks, _ = parse_diff_hunks(diff)
    ranges = {file: [[h["start"], h["end"]] for h in blocks] for file, blocks in hunks.items()}
    context = [
        review.context,
        *boundaries.values(),
        "Every reviewer must independently quote ALL files below, including ordinary files alongside "
        "patch documents. Include at least one exact code_excerpts entry in EACH listed interval, "
        "including deletion hunks with surviving context. For ordinary files quote exact post-image "
        "lines without diff markers; for a deletion-only hunk quote its surviving context. For patch "
        "documents follow the literal header and fragment rules above. Across the three passes, "
        "quotes must cover at least 60% of the supplied target lines in files with open findings. "
        "Use contiguous verbatim blocks. Count lines after JSON decoding; preserve indentation "
        "and never use ellipses. Required files and inclusive ranges: "
        + json.dumps(ranges, ensure_ascii=False, separators=(",", ":")),
    ]
    if os.environ.get("FORGE_DAILY_LANGUAGE") == "zh-CN":
        context.append(
            "Write each finding's description as a complete Simplified Chinese technical review. "
            "Use these six section labels in this exact order: "
            "\u3010\u6807\u9898\u3011, \u3010\u89e6\u53d1\u6761\u4ef6\u3011, "
            "\u3010\u4ee3\u7801\u4f9d\u636e\u3011, \u3010\u5f71\u54cd\u3011, "
            "\u3010\u4fee\u590d\u5efa\u8bae\u3011, \u3010\u9a8c\u8bc1\u65b9\u6cd5\u3011. "
            "After \u3010\u6807\u9898\u3011 give a short, precise title. In "
            "\u3010\u4ee3\u7801\u4f9d\u636e\u3011 cite the relevant identifiers, control flow, "
            "or data flow. Preserve engineering depth and code annotations. Keep source "
            "identifiers and verbatim excerpts accurate. Separate inferred risks from "
            "observed or reproduced behavior. Do not impose a three-sentence or character "
            "limit. Do not invent facts or evidence. Keep identifiers, paths, excerpts and "
            "all quoted evidence verbatim; do not change the JSON schema or severity labels."
        )
    if links:
        expected_links = list(range(1, len(request["links"]) + 1))
        context.extend(
            [
                links,
                'Root JSON MUST include the exact field "links": '
                + json.dumps(expected_links, separators=(",", ":"))
                + ". This attests that you checked each listed cross-group link in order.",
            ]
        )
        for path in review.files:
            boundaries[path] = boundaries.get(path, "") + "\n" + links
    provider = build_l1_provider(
        "auto",
        resolved,
        backend=backend,
        max_attempts=1,
        strict_raw_json=True,
        literal_patch_documents=bool(review.patches),
        check_raw_reply=_reply_checker(request, review),
        split_context="\n".join(context),
        continuation_breaker=breaker,
        excerpt_allowance=_ExcerptCorrectionAllowance(0),
        normalize_reply=lambda data: normalize_patch_excerpts(data, review.patches),
    )
    machine = StateMachine(
        mode=Mode.CI,
        resolved_review=resolved,
        source_hash=source,
        baseline_spec_repr=request["base"],
        cwd=work,
        registry={},
        autofixer=NoChangeAutoFixer(),
        revert_fn=lambda f: None,
        l1_provider=provider,
        falsifier=RealFalsifier(
            backend=backend, diff_text=diff, strict_single_reply=True, patch_boundaries=boundaries
        ),
    )
    try:
        findings, _ = machine._run_l1_phase()
    except _DailyFailure:
        raise
    except ValueError as exc:
        raise _DailyFailure(_REASON_ACQUISITION, "invalid raw response", detail="raw-json") from exc
    if (
        provider.reviewer_responses != dict.fromkeys(_PASS_NAMES, 1)
        or breaker.count
        or provider.acquisition_failures
        or provider.attempted_excerpts
        or provider.raw_observations
        or provider.correction_observations
        or provider.unavailable_rejected_passes
        or machine._state.infra_errors
        or machine._falsify_failed_findings
        or machine._falsify_protocol_findings
        or any(f.source != "L1" or f.error or f.evidence_downgrade for f in findings)
        or len(provider.pending_raw_responses) != len(_PASS_NAMES)
    ):
        excerpt_rejected = bool(provider.excerpt_rejections) or any(
            cause == "evidence" for cause in provider.unavailable_rejected_causes.values()
        )
        reason = _failure_reason(
            falsification=bool(machine._falsify_protocol_findings or machine._falsify_failed_findings),
            excerpt=excerpt_rejected,
            finding=any(f.evidence_downgrade for f in findings),
        )
        detail = None
        if machine._falsify_protocol_findings:
            detail = "verdict-protocol"
        elif machine._falsify_failed_findings:
            detail = "verdict-failure"
        raise _DailyFailure(reason, "incomplete daily acquisition", detail=detail)
    responses = {row["pass_name"]: row["raw_response"] for row in provider.pending_raw_responses}
    rows = [_finding(f) for f in findings]
    replies = machine.falsifier.daily_replies
    checks = _verify_replies(request, review, raw, responses, rows, replies, work)
    return {
        "kind": _REPORT_KIND,
        "falsifications": replies,
        "request_sha256": hashlib.sha256(raw).hexdigest(),
        "source_hash": source,
        "responses": responses,
        "findings": rows,
        "checks": checks,
    }


def run(path: Path, digest: str, output: Path) -> int:
    try:
        raw = _read(path)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("request changed")
        prepared = _parse(raw)
        request = prepared[0]
        backend = _backend(request)
        _private_parent(output)
        output.mkdir(mode=0o700)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        OverflowError,
        UnidiffParseError,
        CliError,
        RecursionError,
    ):
        print("code-forge: invalid daily inputs or destination", file=sys.stderr)
        return EXIT_CLI_ERROR
    try:
        with TemporaryDirectory(dir=output) as tmp:
            report = _acquire(prepared, raw, backend, Path(tmp))
        payload = json.dumps(report, allow_nan=False).encode()
        dest = output / "report.json"
        fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        published = False
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
            published = True
        finally:
            if not published:
                dest.unlink(missing_ok=True)
    except _DailyFailure as exc:
        reason, detail = exc.reason, exc.detail
    except LLMInvokeError as exc:
        reason = _REASON_ACQUISITION
        detail = {
            "truncated": "provider-truncated",
            "empty": "provider-empty",
            "no_json": "provider-json",
            "conn": "provider-connection",
            "refusal": "provider-refusal",
        }.get(exc.kind if type(exc.kind) is str else "", "provider-failure")
        if exc.is_timeout:
            detail = "provider-timeout"
    except Exception:  # noqa: BLE001 - never echo private provider or validation errors
        reason, detail = _REASON_SYSTEM, None
    else:
        return 0
    # Readers bind the last stderr line. Keep the finer host-owned code separate.
    if detail:
        print(f"code-forge: daily evidence [detail={detail}]", file=sys.stderr)
    print(f"code-forge: incomplete daily evidence [reason={reason}]", file=sys.stderr)
    return EXIT_UNRELIABLE
