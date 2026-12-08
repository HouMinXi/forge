"""Rehearse reservations using frozen metadata only. Not a live dispatcher or importer."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

PLAN = "245f00b41884bce0e311e0fb65eda73e82fb0a4f0e8d5ff7ef927b475eb86554"
WHEEL = "771e003323ee58170456764c08457aca5cc28dff9cd45b23e271ab14434a7691"
WIP = "2c2e5646f9d8b54cde7ad5e114938b94510e2095"
BASE = "1aa99ed446bfbaed897a40f28c97a0ed7c3ccdf2"
SCOPE = "lens03.offline-no-send.v1"
DB_NAME = "rehearsal.sqlite3"
RUN = re.compile("[0-9a-f]{32}")
IDENTITY = (SCOPE, PLAN, WHEEL, WIP)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def read_plan(schedule, wheel):
    raw = schedule.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == PLAN, "wrong schedule bytes")
    with wheel.open("rb") as stream:
        require(
            hashlib.file_digest(stream, "sha256").hexdigest() == WHEEL,
            "wrong wheel bytes",
        )
    obj = json.loads(raw)
    require(
        obj["dispatch_authorized_by_file"] is False
        and obj["backend_pin"] is None
        and obj["forge_head"] == BASE,
        "wrong rehearsal scope",
    )
    pairs = obj["ordered_pairs"]
    slots = obj["slots"]
    expected = [(p, o, s) for p in pairs for o in ("A", "C") for s in ("bug", "fix")]
    require(
        len(set(pairs)) == len(pairs) == 50
        and len({s["slot_sha256"] for s in slots}) == len(slots) == 200
        and [(s["pair"], s["outlet"], s["side"]) for s in slots] == expected,
        "wrong frozen slot set or order",
    )
    for s in slots:
        data = {k: v for k, v in s.items() if k != "slot_sha256"}
        encoded = (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()
        require(
            s["arm"] == "off"
            and type(s["replicate"]) is int
            and s["replicate"] == 1
            and hashlib.sha256(encoded).hexdigest() == s["slot_sha256"],
            "wrong frozen slot digest or arm",
        )
    return {s["slot_sha256"]: s for s in slots}


@contextmanager
def connection(path, *, write):
    require(
        path.is_file() and not path.is_symlink(),
        "rehearsal ledger missing or symlinked",
    )
    mode = "rw" if write else "ro"
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=" + mode, uri=True, isolation_level=None)
    try:
        if write:
            db.execute("PRAGMA synchronous=EXTRA")
        require(
            db.execute("PRAGMA journal_mode").fetchone() == ("delete",),
            "wrong journal mode",
        )
        yield db
    finally:
        db.close()


def pinned(db):
    require(
        db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name").fetchall()
        == [("identity",), ("reservation",)]
        and db.execute("SELECT scope, plan, wheel, wip FROM identity").fetchall() == [IDENTITY],
        "ledger is not this pinned rehearsal",
    )


def initialize(path):
    # Stage on the same filesystem. A killed initializer may leave its own
    # staging directory, but cannot leave a partial ledger at the public name.
    with TemporaryDirectory(prefix=f".{path.name}-", dir=path.parent) as staging:
        staged = Path(staging) / path.name
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with connection(staged, write=True) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE identity (scope TEXT, plan TEXT, wheel TEXT, wip TEXT)")
            db.execute("INSERT INTO identity VALUES (?, ?, ?, ?)", IDENTITY)
            db.execute(
                "CREATE TABLE reservation (slot TEXT PRIMARY KEY NOT NULL, run TEXT UNIQUE NOT NULL)"
            )
            db.commit()

        # Unlike replace(), link() never overwrites an existing destination.
        # Publish only after SQLite has committed and closed the staged file.
        os.link(staged, path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def claim(path, slots, slot, run):
    require(slot in slots and RUN.fullmatch(run), "invalid slot or run")
    with connection(path, write=True) as db:
        db.execute("BEGIN IMMEDIATE")
        pinned(db)
        try:
            db.execute("INSERT INTO reservation VALUES (?, ?)", (slot, run))
        except sqlite3.IntegrityError:
            return False
        db.commit()
    return True


def observations(path, slots):
    with connection(path, write=False) as db:
        db.execute("BEGIN")
        pinned(db)
        reserved = dict(db.execute("SELECT slot, run FROM reservation"))
    require(
        all(s in slots and RUN.fullmatch(r) for s, r in reserved.items()),
        "invalid stored reservation",
    )
    return [
        {
            **{k: slot[k] for k in ("slot_sha256", "outlet", "pair", "side")},
            "reservation": "reserved" if key in reserved else "unrun",
            "status": "missing",
            "eligible_count": None,
        }
        for key, slot in slots.items()
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "status"):
        sub.add_parser(command)
    reserve = sub.add_parser("claim")
    reserve.add_argument("slot")
    reserve.add_argument("run")
    reject = sub.add_parser("import-receipt")
    reject.add_argument("receipt", type=Path)
    args = parser.parse_args()
    path = args.directory / DB_NAME
    try:
        if args.command == "import-receipt":
            raise ValueError("receipt import disabled in no-send rehearsal; no artifact was read")
        slots = read_plan(args.schedule, args.wheel)
        if args.command == "init":
            initialize(path)
            result = {"initialized": True}
        elif args.command == "claim":
            accepted = claim(path, slots, args.slot, args.run)
            if not accepted:
                print("slot or run already reserved", file=sys.stderr)
                return 3
            result = {"reserved": True, "dispatch_enabled": False}
        else:
            rows = observations(path, slots)
            missing = Counter(r["outlet"] for r in rows if r["status"] == "missing")
            result = {
                "scope": SCOPE,
                "dispatch_enabled": False,
                "receipt_import_enabled": False,
                "score_input": False,
                "pins": dict(
                    zip(("scope", "schedule_sha256", "wheel_sha256", "wip"), IDENTITY, strict=True)
                ),
                "outlets": {
                    o: {
                        "planned": 100,
                        "missing": missing[o],
                        "status": "not_computable",
                    }
                    for o in ("A", "C")
                },
                "slots": rows,
            }
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
