"""Read-only reconciliation of a saved local wire parity run."""

import argparse
import json
from pathlib import Path

from replay import digest, encoded
from wire_parity import ARMS, MAX_BODY, compare, freeze, unique_fields

CONTROLS = {
    "role-only": [],
    "missing-caller": [{"slot": ("B", "failure"), "reason": "evidence.callers"}],
    "settings-drift": [{"slot": ("B", "failure"), "reason": "settings"}],
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def read(root, name, limit):
    path = root / name
    require(not path.is_symlink() and path.is_file(), f"{name}: missing or not a regular file")
    with path.open("rb") as file:
        raw = file.read(limit + 1)
    require(0 < len(raw) <= limit, f"{name}: invalid length")
    return raw


def equal(actual, expected, reason):
    # Do not let Python's bool/int equality conflate a count with a flag.
    require(encoded(actual) == encoded(expected), reason)


def verify(root):
    raw_plan = read(root, "plan.json", 256 * 1024)
    plan = freeze()
    require(raw_plan == encoded(plan), "plan.json: differs from the pinned fixture")
    report = json.loads(read(root, "parity-report.json", 256 * 1024), object_pairs_hook=unique_fields)
    require(isinstance(report, dict), "report must be an object")
    equal(report.get("plan_sha256"), digest(raw_plan), "report plan fingerprint mismatch")
    slots = [[arm, task] for task in plan["ordered_tasks"] for arm in ARMS]
    controls = report.get("controls")
    require(isinstance(controls, dict) and controls.keys() == CONTROLS.keys(), "control set mismatch")
    interrupted = False
    passed_controls = {}
    recorded_files = set()
    counts = {}

    for name, expected in CONTROLS.items():
        control = controls[name]
        require(isinstance(control, dict), f"{name}: control must be an object")
        status = control.get("status")
        require(
            status in (("not_started",) if interrupted else ("interrupted", "complete")),
            f"{name}: invalid control order or status",
        )
        captures = control.get("captures")
        require(
            isinstance(captures, list) and len(captures) <= len(slots), f"{name}: invalid capture count"
        )
        if status == "not_started":
            require(not captures, f"{name}: captures for a control that did not start")
        records = []
        for index, item in enumerate(captures):
            filename = f"{name}-{index:02d}.request.json"
            require(isinstance(item, dict), f"{name}: invalid capture record")
            equal(item.get("file"), filename, f"{name}: unexpected capture filename")
            equal(item.get("slot"), slots[index], f"{filename}: slot or send order mismatch")
            require(isinstance(item.get("path"), str), f"{filename}: missing receiver path")
            raw = read(root, filename, MAX_BODY)
            equal(item.get("bytes"), len(raw), f"{filename}: byte count mismatch")
            equal(item.get("sha256"), digest(raw), f"{filename}: SHA-256 mismatch")
            records.append((tuple(item["slot"]), item["path"], raw))
            recorded_files.add(filename)

        if status == "interrupted":
            failure = control.get("failure")
            require(isinstance(failure, dict), f"{name}: missing interruption record")
            require(
                failure.get("stage")
                in ("invoke", "request_read", "capture_write", "cancelled", "capture"),
                f"{name}: unknown interruption stage",
            )
            stage = failure["stage"]
            if stage in ("invoke", "request_read", "capture_write"):
                count = len(captures)
                possible = slots[count : count + 1]
                if stage == "invoke" and count:
                    possible = [slots[count - 1], *possible]
                require(failure.get("slot") in possible, f"{name}: interruption slot mismatch")
            else:
                require("slot" not in failure, f"{name}: unexpected interruption slot")
        else:
            require("failure" not in control, f"{name}: failure on non-interrupted control")

        comparison = compare(plan, records)
        for key in ("expected_requests", "observed_requests", "violations"):
            equal(control.get(key), comparison[key], f"{name}: {key} differs from captured bytes")
        control_passed = status == "complete" and comparison["violations"] == expected
        equal(control.get("control_passed"), control_passed, f"{name}: incorrect control verdict")
        passed_controls[name] = control_passed
        interrupted |= status == "interrupted"
        counts[name] = len(captures)

    require(
        {path.name for path in root.glob("*.request.json")} == recorded_files, "unlisted request file"
    )
    complete = not interrupted
    passed = complete and all(passed_controls.values())
    equal(report.get("complete"), complete, "incorrect batch completeness")
    equal(report.get("passed"), passed, "incorrect batch verdict")
    for name in CONTROLS:
        equal(
            controls[name].get("eligible_for_attribution"),
            passed and name == "role-only",
            f"{name}: incorrect attribution eligibility",
        )
    return {"evidence_consistent": True, "complete": complete, "passed": passed, "captures": counts}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        result = verify(args.directory)
    except (OSError, ValueError, RecursionError) as exc:
        print(json.dumps({"evidence_consistent": False, "error": str(exc)}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0 if result["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
