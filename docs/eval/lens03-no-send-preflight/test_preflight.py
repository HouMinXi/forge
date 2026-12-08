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
ENTRY = """
import runpy, sys

def deny_network(event, args):
    if event.startswith("socket."):
        raise RuntimeError("rehearsal attempted network access")

sys.addaudithook(deny_network)

if sys.argv[1] == "before-commit":
    import os, sqlite3

    def stop(action, arg, *_):
        if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
            os._exit(71)
        return sqlite3.SQLITE_OK

    connect = sqlite3.connect

    def connect_with_stop(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(stop)
        return db

    sqlite3.connect = connect_with_stop
elif sys.argv[1] == "before-publish":
    import os

    def stop(*args, **kwargs):
        os._exit(71)

    os.link = stop

sys.argv.pop(1)
runpy.run_path(sys.argv.pop(1), run_name="__main__")
"""


def invoke(directory, *args, schedule, wheel, stop_at="never"):
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            ENTRY,
            stop_at,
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


def artifact(name):
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"set {name} to run this offline check")
    return Path(value).resolve()


@pytest.fixture
def plan_artifacts():
    return artifact("LENS_SCHEDULE"), artifact("LENS_WHEEL")


@pytest.fixture
def fixture_db():
    return artifact("LENS_FIXTURE_DB")


@pytest.fixture
def cli(plan_artifacts):
    schedule_path, wheel_path = plan_artifacts

    def run(directory, *args, schedule=schedule_path, wheel=wheel_path, stop_at="never"):
        return invoke(directory, *args, schedule=schedule, wheel=wheel, stop_at=stop_at)

    return run


def status(cli, directory):
    r = cli(directory, "status")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.fixture
def ledger(tmp_path, cli):
    assert cli(tmp_path, "init").returncode == 0
    return tmp_path


def test_12_processes_one_claim_restart_reuses_neither_slot_nor_run(ledger, cli):
    first, second = (r["slot_sha256"] for r in status(cli, ledger)["slots"][:2])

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
    assert status(cli, ledger)["slots"][0]["reservation"] == "reserved"
    assert status(cli, ledger)["slots"][1]["reservation"] == "unrun"


def test_process_death_before_commit_does_not_leave_a_claim(ledger, cli):
    slot = status(cli, ledger)["slots"][0]["slot_sha256"]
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


def test_every_slot_stays_unknown_even_if_all_are_claimed(ledger, cli, plan_artifacts):
    before = status(cli, ledger)
    slots = preflight.read_plan(*plan_artifacts)
    for i, key in enumerate(slots):
        assert preflight.claim(ledger / preflight.DB_NAME, slots, key, f"{i:032x}")
    after = status(cli, ledger)
    assert [r["slot_sha256"] for r in before["slots"]] == [r["slot_sha256"] for r in after["slots"]]
    assert len(after["slots"]) == 200 and after["score_input"] is False
    assert all(
        (r["reservation"], r["status"], r["eligible_count"]) == ("reserved", "missing", None)
        for r in after["slots"]
    )
    assert after["outlets"] == {
        o: {"planned": 100, "missing": 100, "status": "not_computable"} for o in ("A", "C")
    }


def test_old_native_fixture_and_relabeled_receipt_cannot_enter(fixture_db, ledger, cli):
    first = status(cli, ledger)["slots"][0]["slot_sha256"]
    run = "d" * 32
    assert cli(ledger, "claim", first, run).returncode == 0

    def db_hash():
        return hashlib.sha256((ledger / preflight.DB_NAME).read_bytes()).hexdigest()

    before = db_hash()
    with sqlite3.connect(fixture_db.as_uri() + "?mode=ro", uri=True) as db:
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
    assert status(cli, ledger)["slots"][0]["eligible_count"] is None


def test_wrong_book_fails_closed(tmp_path, fixture_db, cli):
    replacement = tmp_path / preflight.DB_NAME
    replacement.write_bytes(fixture_db.read_bytes())
    wrong = cli(tmp_path, "status")
    assert wrong.returncode == 2 and "not this pinned rehearsal" in wrong.stderr


def test_wrong_plan_and_wheel_fail_closed(tmp_path, cli, plan_artifacts):
    schedule, _ = plan_artifacts
    wrong_plan = tmp_path / "schedule.json"
    wrong_plan.write_bytes(schedule.read_bytes() + b"\n")
    wrong_wheel = tmp_path / "wrong.whl"
    wrong_wheel.write_bytes(b"not a wheel")
    assert cli(tmp_path, "init", schedule=wrong_plan).returncode == 2
    assert cli(tmp_path, "init", wheel=wrong_wheel).returncode == 2
    assert not (tmp_path / preflight.DB_NAME).exists()


@pytest.mark.parametrize("stop_at", ["before-commit", "before-publish"])
def test_first_init_can_retry_after_process_death(tmp_path, cli, stop_at):
    assert cli(tmp_path, "init", stop_at=stop_at).returncode == 71
    assert not (tmp_path / preflight.DB_NAME).exists()
    assert cli(tmp_path, "status").returncode == 2
    result = cli(tmp_path, "init")
    assert result.returncode == 0, result.stderr
    assert len(status(cli, tmp_path)["slots"]) == 200


def test_competing_initializers_publish_once(tmp_path, cli):
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(cli, tmp_path, "init") for _ in range(2)]
        assert sorted(job.result().returncode for job in jobs) == [0, 2]
    assert len(status(cli, tmp_path)["slots"]) == 200
    assert list(tmp_path.iterdir()) == [tmp_path / preflight.DB_NAME]


def test_import_rejects_even_without_any_artifacts(tmp_path):
    result = invoke(
        tmp_path,
        "import-receipt",
        str(tmp_path / "missing.json"),
        schedule=tmp_path / "missing-schedule",
        wheel=tmp_path / "missing-wheel",
    )
    assert result.returncode == 2
    assert "no artifact was read" in result.stderr
    assert not list(tmp_path.iterdir())
