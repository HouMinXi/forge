import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import preflight

HERE = Path(__file__).resolve().parent
WHEEL = Path(os.environ["LENS_WHEEL"])
FIXTURE_DB = Path(os.environ["LENS_FIXTURE_DB"])
SCHEDULE = Path(os.environ["LENS_SCHEDULE"])
ENTRY = """
import runpy, sys

def deny_network(event, args):
    if event.startswith("socket."):
        raise RuntimeError("rehearsal attempted network access")

sys.addaudithook(deny_network)
runpy.run_path(sys.argv.pop(1), run_name="__main__")
"""


def cli(directory, *args, schedule=SCHEDULE, wheel=WHEEL):
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            ENTRY,
            str(HERE / "preflight.py"),
            "--schedule",
            str(schedule),
            "--wheel",
            str(wheel),
            "--directory",
            str(directory),
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=12,
    )


def status(directory):
    r = cli(directory, "status")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.fixture
def ledger(tmp_path):
    assert cli(tmp_path, "init").returncode == 0
    return tmp_path


def test_12_processes_one_claim_restart_reuses_neither_slot_nor_run(ledger):
    first, second = (r["slot_sha256"] for r in status(ledger)["slots"][:2])

    def contend(i):
        run = f"{i:032x}"
        return run, cli(ledger, "claim", first, run).returncode

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(contend, range(1, 13)))
    assert sorted(rc for _, rc in outcomes) == [0] + [3] * 11
    winner = next(run for run, rc in outcomes if rc == 0)
    assert cli(ledger, "claim", first, "a" * 32).returncode == 3
    assert cli(ledger, "claim", second, winner).returncode == 3
    assert cli(ledger, "init").returncode == 2
    assert status(ledger)["slots"][0]["reservation"] == "reserved"
    assert status(ledger)["slots"][1]["reservation"] == "unrun"


def test_process_death_before_commit_does_not_leave_a_claim(ledger):
    slot = status(ledger)["slots"][0]["slot_sha256"]
    db_path = ledger / preflight.DB_NAME
    code = """
import sqlite3, sys, os
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("BEGIN IMMEDIATE")
db.execute("INSERT INTO reservation VALUES (?, ?)", sys.argv[2:4])
os._exit(71)
"""
    r = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(db_path), slot, "b" * 32])
    assert r.returncode == 71
    assert cli(ledger, "claim", slot, "c" * 32).returncode == 0


def test_every_slot_stays_unknown_even_if_all_are_claimed(ledger):
    before = status(ledger)
    slots = preflight.read_plan(SCHEDULE, WHEEL)
    for i, key in enumerate(slots):
        assert preflight.claim(ledger / preflight.DB_NAME, slots, key, f"{i:032x}")
    after = status(ledger)
    assert [r["slot_sha256"] for r in before["slots"]] == [r["slot_sha256"] for r in after["slots"]]
    assert len(after["slots"]) == 200 and after["score_input"] is False
    assert all(
        (r["reservation"], r["status"], r["eligible_count"]) == ("reserved", "missing", None)
        for r in after["slots"]
    )
    assert after["outlets"] == {
        o: {"planned": 100, "missing": 100, "status": "not_computable"} for o in ("A", "C")
    }


def test_old_native_fixture_and_relabeled_receipt_cannot_enter(ledger):
    first = status(ledger)["slots"][0]["slot_sha256"]
    run = "d" * 32
    assert cli(ledger, "claim", first, run).returncode == 0

    def db_hash():
        return hashlib.sha256((ledger / preflight.DB_NAME).read_bytes()).hexdigest()

    before = db_hash()
    with sqlite3.connect(FIXTURE_DB.as_uri() + "?mode=ro", uri=True) as db:
        (raw,) = db.execute("SELECT witness FROM record WHERE witness IS NOT NULL").fetchone()
    old, spoof = ledger / "old.json", ledger / "relabeled.json"
    old.write_bytes(raw)
    altered = json.loads(raw)
    altered.update(
        schema=preflight.SCOPE,
        slot_sha256=first,
        run_id=run,
        schedule_sha256=preflight.PLAN,
        runtime_sha256=preflight.WHEEL,
    )
    spoof.write_text(json.dumps(altered))
    for artifact in (old, spoof, ledger / "does-not-exist"):
        result = cli(ledger, "import-receipt", str(artifact))
        assert result.returncode == 2
        assert "no artifact was read" in result.stderr
    assert db_hash() == before
    assert status(ledger)["slots"][0]["eligible_count"] is None


def test_wrong_book_wrong_plan_wrong_wheel_fail_closed(tmp_path):
    replacement = tmp_path / preflight.DB_NAME
    replacement.write_bytes(FIXTURE_DB.read_bytes())
    wrong = cli(tmp_path, "status")
    assert wrong.returncode == 2 and "not this pinned rehearsal" in wrong.stderr
    replacement.unlink()
    wrong_plan = tmp_path / "schedule.json"
    wrong_plan.write_bytes(SCHEDULE.read_bytes() + b"\n")
    wrong_wheel = tmp_path / "wrong.whl"
    wrong_wheel.write_bytes(b"not a wheel")
    assert cli(tmp_path, "init", schedule=wrong_plan).returncode == 2
    assert cli(tmp_path, "init", wheel=wrong_wheel).returncode == 2
    assert not replacement.exists()
