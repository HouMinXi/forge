# SPDX-License-Identifier: Apache-2.0
"""An opt-in L1 supplement grants a single local POST, never review credit."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest, digest
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time
from urllib.request import build_opener, getproxies

from .state import _PASS_NAMES

TOKEN_RE = re.compile(r"[0-9a-f]{32}")
MAX_BOUND_FILE = 16 * 1024 * 1024


class Refused(ValueError):
    """No supplemental send was authorized."""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _request_tag(key, backend, request):
    if request.get_method() != "POST" or type(request.data) is not bytes:
        raise Refused("unbound HTTP request")
    metadata = _json([backend, request.full_url, sorted(request.header_items()), getproxies()]).encode()
    return digest(key, metadata + b"\x00" + request.data, "sha256").hex()


def _bounded_digest(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise Refused("origin artifacts unavailable")
        raw = stream.read(MAX_BOUND_FILE + 1)
    if len(raw) > MAX_BOUND_FILE:
        raise Refused("origin artifacts unavailable")
    return sha256(raw).hexdigest()


def receipt_digests(cwd, cycle):
    return {
        str(number): _bounded_digest(
            cwd / ".code-forge" / "receipts" / f"receipt-c{cycle}p{number}.json"
        )
        for number in range(1, 4)
    }


def _store(cwd: Path, *, create=False):
    if not hasattr(os, "getuid"):
        raise Refused("L1 supplement requires POSIX")
    from .invocation_host import _user_state_roots

    review_state = cwd / ".code-forge"
    root = _user_state_roots(os.environ)[0].with_name("l1-supplements-v1")
    if review_state.resolve() != review_state or root.resolve() != root or root.is_relative_to(cwd):
        raise Refused("noncanonical or in-worktree state directory")
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Refused("supplement store is not private")
    path = root / "local.sqlite3"
    if create:
        fd = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        os.close(fd)
    dbinfo = path.lstat()
    if not stat.S_ISREG(dbinfo.st_mode) or dbinfo.st_uid != os.getuid() or dbinfo.st_mode & 0o077:
        raise Refused("supplement registry is not private")
    workspace = cwd.stat()
    authority = [
        str(root),
        info.st_dev,
        info.st_ino,
        dbinfo.st_dev,
        dbinfo.st_ino,
        str(cwd),
        workspace.st_dev,
        workspace.st_ino,
    ]
    db = sqlite3.connect(f"{path.as_uri()}?mode=rw", timeout=1.0, uri=True)
    try:
        db.execute("PRAGMA synchronous=FULL")
        if create:
            with db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS grants ("
                    "id TEXT PRIMARY KEY, details TEXT NOT NULL, spent INTEGER NOT NULL DEFAULT 0)"
                )
    except BaseException:
        db.close()
        raise
    return db, authority


@dataclass
class OriginCapture:
    """Only the first locally admitted send in each lane of the current round."""

    cycle: int = 0
    tags: dict[str, str] = field(default_factory=dict)
    key: bytes = field(default_factory=lambda: secrets.token_bytes(32), repr=False)

    def begin(self, cycle):
        self.cycle = cycle
        self.tags = {}

    def observer(self, role):
        def record(backend, request, cause):
            if cause == "redirect-response":
                # Keep the refusal sticky even if another recovery edge runs.
                self.tags[role] = ""
            elif cause == "initial" and role not in self.tags:
                try:
                    self.tags[role] = _request_tag(self.key, backend, request)
                except (ValueError, TypeError, OSError):
                    # Optional origin recording cannot alter the ordinary send.
                    self.tags[role] = ""

        return record

    def seal(self, cwd, diff, state_digest, snapshot, bound_receipts, state):
        checklist = snapshot.checklist(state)
        if (
            not checklist
            or snapshot.cycle != self.cycle
            or len(checklist["retainedPasses"]) != 2
            or len(checklist["missingPasses"]) != 1
            or set(self.tags) != set(_PASS_NAMES)
            or not all(self.tags.values())
        ):
            return None
        role = next(iter(checklist["missingPasses"]))
        if (
            _bounded_digest(cwd / ".code-forge" / "state.json") != state_digest
            or receipt_digests(cwd, self.cycle) != bound_receipts
        ):
            return None
        db, authority = _store(cwd, create=True)
        token = secrets.token_hex(16)
        with closing(db), db:
            db.execute(
                "INSERT INTO grants(id, details) VALUES (?, ?)",
                (
                    token,
                    _json(
                        {
                            "authority": authority,
                            "cycle": self.cycle,
                            "diff": sha256(diff.encode()).hexdigest(),
                            "state": state_digest,
                            "receipts": bound_receipts,
                            "role": role,
                            "redirect_policy": "deny",
                            "tag": self.tags[role],
                            "key": self.key.hex(),
                        }
                    ),
                ),
            )
        return token


@dataclass(frozen=True)
class SupplementResult:
    status: str
    pass_name: str | None = None
    candidates: list | None = None

    @property
    def exit_code(self):
        return {"received": 0, "refused": 2, "outcome-unknown": 1}[self.status]

    def document(self):
        return {
            "l1Supplement": self.status,
            "pass": self.pass_name,
            "unadjudicatedFindings": self.candidates,
            "reviewCredit": False,
        }


class Supplement:
    def __init__(self, cwd, token, diff, *, read_current_diff):
        self.cwd, self.token, self.diff = cwd, token, diff
        self.read_current_diff = read_current_diff
        self.claimed = False
        self.row = self._lookup()

    def _validate(self, authority, row):
        if (
            row.get("redirect_policy") != "deny"
            or row["authority"] != authority
            or sha256(self.diff.encode()).hexdigest() != row["diff"]
            or self.read_current_diff() != self.diff
            or _bounded_digest(self.cwd / ".code-forge" / "state.json") != row["state"]
            or receipt_digests(self.cwd, row["cycle"]) != row["receipts"]
        ):
            raise Refused("origin no longer matches")
        if row["role"] not in _PASS_NAMES:
            raise Refused("invalid lane")

    def _lookup(self):
        if not TOKEN_RE.fullmatch(self.token):
            raise Refused("invalid origin")
        db, authority = _store(self.cwd)
        with closing(db):
            result = db.execute("SELECT details, spent FROM grants WHERE id=?", (self.token,)).fetchone()
            if result is None:
                raise Refused("origin unavailable")
            if result[1]:
                return None
            row = json.loads(result[0])
            self._validate(authority, row)
            return row

    def claim(self, backend, request):
        if self.claimed or not self.row:
            raise Refused("claim unavailable")
        if not compare_digest(
            _request_tag(bytes.fromhex(self.row["key"]), backend, request), self.row["tag"]
        ):
            raise Refused("request differs from original")
        db, authority = _store(self.cwd)
        with closing(db), db:
            self._validate(authority, self.row)
            changed = db.execute(
                "UPDATE grants SET spent=1 WHERE id=? AND details=? AND spent=0",
                (self.token, _json(self.row)),
            )
            if changed.rowcount != 1:
                raise Refused("claim unavailable")
        self.claimed = True

    def invoke(self, prompts, backend):
        from .llm_invoke import (
            _CORRECTION_READ_POLICY,
            _CorrectionReadPolicy,
            _OpenAIPostBudget,
            _invoke_openai_impl,
            effective_invoke_timeout_s,
        )
        from .invocation_redirect import _NoRedirect
        from .reviewer_json import require_l1_excerpt_evidence, validate_reviewer_json

        if self.row is None:
            return SupplementResult("outcome-unknown")
        role = self.row["role"]
        from .review_send_admission import capture_admission

        if capture_admission() is not None:
            # This one-shot transport has its own opener and would bypass the
            # shared reservation/scope boundary. Refuse without claiming.
            return SupplementResult("refused", role)
        owner = self
        budget = _OpenAIPostBudget(1)
        opener = build_opener(_NoRedirect())

        class Transport:
            def open(self, request, *, deadline):
                budget.check(request)
                if deadline <= time.monotonic():
                    raise Refused("expired before claim")
                owner.claim(backend.name, request)
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise TimeoutError()
                return budget.open(opener, request, timeout=timeout)

            def response_capture(self, _response):
                return None

        try:
            key = os.environ.get(backend.api_key_env or "", "")
            if not key:
                raise Refused("credentials unavailable")
            limit = min(effective_invoke_timeout_s(backend, None), 60)
            policy_token = _CORRECTION_READ_POLICY.set(
                _CorrectionReadPolicy(deadline=time.monotonic() + limit)
            )
            try:
                content, _ = _invoke_openai_impl(
                    prompts[role],
                    backend,
                    key,
                    limit,
                    _audit_transport=Transport(),
                )
            finally:
                _CORRECTION_READ_POLICY.reset(policy_token)
            valid = validate_reviewer_json(content, frozen_diff=self.diff)
            require_l1_excerpt_evidence(valid, self.diff)
        except Exception:  # noqa: BLE001 - do not leak route, secrets, or provider body
            return SupplementResult("outcome-unknown" if self.claimed else "refused", role)
        return SupplementResult("received", role, valid["findings"])
