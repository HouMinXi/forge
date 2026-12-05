"""Run the package's four synthetic fixtures only; offline, no dependencies."""

import hashlib
import itertools
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# Execution is limited to the eight source images from the fixed sample.
PINNED_SOURCES = {
    "D24": {
        "baseline.py.txt": "589b6a86b78ca28eb66925f544d222482f151f14fd4c8176c147b177c639b43b",
        "candidate.py.txt": "8e18ebf508b1adcf7c3509a965677244c8bf9e7c9c93f568db5d32851c0b3b1a",
    },
    "K43": {
        "baseline.py.txt": "ee82fe23a7486272c57780eb43e4af47209daafbffeefa3c558f7d2663e8914e",
        "candidate.py.txt": "4e97ae642167f94fa33e0838d1951c3fc699879c347859a33d803c2f72f14515",
    },
    "Q67": {
        "baseline.py.txt": "589b6a86b78ca28eb66925f544d222482f151f14fd4c8176c147b177c639b43b",
        "candidate.py.txt": "ffcbcc1a591883d36a9f05542b51a80fbc0a6c6b2846922d0e64eeca6a0a19c7",
    },
    "W28": {
        "baseline.py.txt": "ee82fe23a7486272c57780eb43e4af47209daafbffeefa3c558f7d2663e8914e",
        "candidate.py.txt": "0f265d326c62f3d77844c073cf5e92c6e503f5570e72ec46af95e85fc15c122b",
    },
}


def load_frozen_fixture(src, contract):
    # Only the package's fixed fixture files are interpreted. The namespace
    # contains the built-ins used by these synthetic fixtures, no imports.
    scope = {
        "__builtins__": {
            "bool": bool,
            "tuple": tuple,
            "max": max,
            "min": min,
            "str": str,
            "frozenset": frozenset,
            "iter": iter,
            "next": next,
        }
    }
    exec(compile(src, "<frozen synthetic fixture>", "exec"), scope)  # noqa: S102
    return scope["overlaps" if contract == "half-open-overlap" else "choose_size"]


def overlap_domain():
    bounds = range(5)
    intervals = list(itertools.combinations(bounds, 2))
    for a, b in itertools.product(intervals, repeat=2):
        # Independent oracle, expressed as set intersection, not either predicate.
        yield (a, b), bool(set(range(*a)) & set(range(*b))), [list(a), list(b)]


def paper_domain():
    names = ("letter", "a4", "legal")
    for n in range(4):
        for requested in itertools.permutations(names, n):
            for m in range(4):
                for supported in itertools.combinations(names, m):
                    # Oracle expressed as ranking over the intersecting set.
                    ranks = {size: i for i, size in enumerate(requested)}
                    targets = set(ranks).intersection(supported)
                    expected = min(targets, key=ranks.get) if targets else None
                    yield (requested, frozenset(supported)), expected, [list(requested), list(supported)]


def main():
    manifest = json.loads((ROOT / "manifest.json").read_bytes())
    if manifest.keys() != PINNED_SOURCES.keys():
        raise SystemExit("unexpected case set")
    report = {}
    for case, metadata in manifest.items():
        files = metadata["files"]
        if set(files) != {"baseline.py.txt", "candidate.py.txt", "candidate.diff"}:
            raise SystemExit(f"unexpected file set: {case}")
        if any(files[name] != pin for name, pin in PINNED_SOURCES[case].items()):
            raise SystemExit(f"source pin mismatch: {case}")
        checked = {}
        for name, expected_hash in files.items():
            path = ROOT / "cases" / case / name
            data = (
                "".join(json.loads(path.with_suffix(".diff.json").read_bytes())).encode()
                if name == "candidate.diff"
                else path.read_bytes()
            )
            if hashlib.sha256(data).hexdigest() != expected_hash:
                raise SystemExit(f"sha256 mismatch: {case}/{name}")
            checked[name] = data
        contract = metadata["contract"]
        orig = load_frozen_fixture(checked["baseline.py.txt"], contract)
        head = load_frozen_fixture(checked["candidate.py.txt"], contract)
        mismatches = []
        count = 0
        for args, expected, serial in (
            overlap_domain() if contract == "half-open-overlap" else paper_domain()
        ):
            count += 1
            old, new = orig(*args), head(*args)
            if type(old) is not type(expected) or old != expected:
                raise SystemExit(f"baseline failed: {case} {serial}")
            if type(new) is not type(expected) or new != expected:
                mismatches.append({"args": serial, "oracle": expected, "old": old, "new": new})
        if bool(mismatches) != metadata["expect_difference"]:
            raise SystemExit(f"unexpected witness outcome: {case}")
        report[case] = {"cases": count, "mismatches": len(mismatches), "witnesses": mismatches}
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
