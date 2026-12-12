# SPDX-License-Identifier: Apache-2.0
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from urllib.request import Request

import pytest

from code_forge.l1_supplement import OriginCapture, Refused, Supplement, receipt_digests
from code_forge.review_recovery import RecordedL1Receipts
from code_forge.state import State

pytestmark = pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX private local store")


@pytest.fixture
def origin(tmp_path, monkeypatch):
    cwd = tmp_path / "repo"
    receipts = cwd / ".code-forge" / "receipts"
    receipts.mkdir(parents=True)
    state_path = receipts.parent / "state.json"
    state_path.write_bytes(b"isolated terminal state bytes")
    for index in range(1, 4):
        (receipts / f"receipt-c1p{index}.json").write_text(f"record-{index}")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    request = Request(
        "http://127.0.0.1/v1/chat/completions",
        data=b"exact prepared bytes",
        headers={"Authorization": "Bearer synthetic-test-key"},
    )
    capture = OriginCapture()
    capture.begin(1)
    for role in ("qodo", "expert", "adversarial"):
        capture.observer(role)("fixture", request, "initial")
    snapshot = RecordedL1Receipts(
        1, "legacy", (("completed", True), ("completed", True), ("error", False))
    )
    state = State(source_hash="legacy")
    token = capture.seal(
        cwd,
        "+new row\n",
        hashlib.sha256(state_path.read_bytes()).hexdigest(),
        snapshot,
        receipt_digests(cwd, 1),
        state,
    )
    assert token
    return cwd, token, request


def load(origin, diff="+new row\n", path=None):
    cwd, token, _ = origin
    return Supplement(path or cwd, token, diff, read_current_diff=lambda: diff)


def test_claim_consumed_before_request_and_cross_connection(origin):
    first = load(origin)
    contender = load(origin)
    first.claim("fixture", origin[2])
    with pytest.raises(Refused):
        contender.claim("fixture", origin[2])
    assert load(origin).row is None


def test_copied_workspace_cannot_use_grant(tmp_path, origin):
    other = tmp_path / "copy"
    shutil.copytree(origin[0], other)
    with pytest.raises(Refused):
        load(origin, path=other)


def test_reject_changed_request_before_spending(origin):
    grant = load(origin)
    wrong = Request(
        "http://127.0.0.1/v1/chat/completions", data=origin[2].data, headers={"Authorization": "other"}
    )
    with pytest.raises(Refused):
        grant.claim("fixture", wrong)
    assert load(origin).row is not None
    grant.claim("fixture", origin[2])
    assert load(origin).row is None


def test_private_store_does_not_retain_request_or_key(tmp_path, origin):
    path = tmp_path / "state" / "code-forge" / "l1-supplements-v1" / "local.sqlite3"
    data = path.read_bytes()
    assert b"synthetic-test-key" not in data and b"exact prepared bytes" not in data
    assert path.stat().st_mode & 0o077 == 0
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM grants").fetchone() == (1,)


def test_same_legacy_hash_does_not_admit_trailing_space(origin):
    from code_forge.source import compute_source_hash

    one, two = "+new row\n", "+new row \n"
    assert compute_source_hash(git_diff=one) == compute_source_hash(git_diff=two)
    with pytest.raises(Refused):
        load(origin, diff=two)


def test_changed_receipt_does_not_consume_original(origin):
    grant = load(origin)
    (origin[0] / ".code-forge" / "receipts" / "receipt-c1p1.json").write_bytes(b"newer review")
    with pytest.raises(Refused):
        grant.claim("fixture", origin[2])


def test_process_exit_after_claim_before_transport(origin):
    script = r"""
import os, sys
from pathlib import Path
from urllib.request import Request
from code_forge.l1_supplement import Supplement
diff = "+new row\n"
grant = Supplement(Path(sys.argv[1]), sys.argv[2], diff, read_current_diff=lambda: diff)
grant.claim("fixture", Request(
    "http://127.0.0.1/v1/chat/completions",
    data=b"exact prepared bytes",
    headers={"Authorization": "Bearer synthetic-test-key"},
))
os._exit(17)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(origin[0]), origin[1]],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 17, result.stderr
    assert load(origin).row is None


def test_old_grant_without_redirect_policy_is_refused(tmp_path, origin):
    import json
    from contextlib import closing

    path = tmp_path / "state" / "code-forge" / "l1-supplements-v1" / "local.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        details = json.loads(conn.execute("SELECT details FROM grants").fetchone()[0])
        details.pop("redirect_policy")
        conn.execute("UPDATE grants SET details=?", (json.dumps(details),))
    with pytest.raises(Refused):
        load(origin)
