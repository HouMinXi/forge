"""Read-only K43 evidence pilot. Only execute alongside a trusted, pinned checkout."""

import argparse
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

FORGE = "8ee686a17db4d01ae87bc395e9837c0bc0b4aeae"
FINDING = "touching-intervals"
TOUCHING = ((0, 1), (1, 2))
OVERLAP = ((0, 2), (1, 2))
WITNESS = Path("docs/eval/forge574-behavior-witness")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def call_id(raw):
    return "call-" + sha(raw)


def ensure(ok, message):
    if not ok:
        raise ValueError(message)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def load_witness(repo):
    ensure(git(repo, "rev-parse", "HEAD").decode().strip() == FORGE, "wrong Forge checkout")
    # Reject ordinary worktree drift; the checkout itself must already be trusted.
    paths = [str(WITNESS), "src/code_forge"]
    ensure(
        not git(repo, "diff", "--name-only", FORGE, "--", *paths),
        "modified replay inputs",
    )
    ensure(
        not git(repo, "ls-files", "--others", "--exclude-standard", "--", *paths),
        "untracked replay inputs",
    )
    src = repo / "src"
    sys.path.insert(0, str(src))
    spec = importlib.util.spec_from_file_location("witness_642", repo / WITNESS / "replay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def candidate(witness, case):
    pins = witness.PINNED_SOURCES[case]
    root = witness.ROOT / "cases" / case
    baseline = (root / "baseline.py.txt").read_bytes()
    expected = (root / "candidate.py.txt").read_bytes()
    ensure(
        sha(baseline) == pins["baseline.py.txt"] and sha(expected) == pins["candidate.py.txt"],
        "source pin mismatch",
    )
    archived = "".join(json.loads((root / "candidate.diff.json").read_bytes())).encode()
    manifest = json.loads((witness.ROOT / "manifest.json").read_bytes())
    ensure(sha(archived) == manifest[case]["files"]["candidate.diff"], "patch pin mismatch")
    patched = witness.apply_fixture_patch(baseline, archived, b"intervals.py")
    ensure(patched == expected, "patch does not produce pinned candidate")
    return baseline, patched, witness.load_frozen_fixture(patched, "half-open-overlap")


def run(repo, root):
    witness = load_witness(repo)
    from code_forge.eval.review_followup.fixtures import InputError, pinned_files
    from code_forge.eval.review_followup.replay import validate
    from code_forge.eval.review_followup.revision_validation import (
        evidence_snapshot,
        validate_proposal,
    )

    def put(path, raw):
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(raw)
        return {"path": path, "sha256": sha(raw)}

    baseline, k43, k_fn = candidate(witness, "K43")
    w_baseline, w28, w_fn = candidate(witness, "W28")
    ensure(
        baseline == w_baseline and k43 != w28,
        "controls do not isolate candidate revision",
    )
    base_id, k_id, w_id = ["synthetic:" + sha(s) for s in (baseline, k43, w28)]
    k_src = put("inputs/K43/candidate.txt", k43)
    input_ref = put(
        "inputs/K43/review.json",
        encode(
            {
                "schema": 1,
                "case": "K43",
                "task": "revision_followup",
                "base": base_id,
                "candidate": k_id,
                "prior_findings": [FINDING],
                "groups": [{"id": "sources", "artifacts": ["candidate-source"]}],
                "artifacts": [
                    {
                        "id": "candidate-source",
                        "case": "K43",
                        "role": "candidate",
                        "revision": k_id,
                        **k_src,
                    }
                ],
            }
        ),
    )
    put(
        "manifest.json",
        encode(
            {
                "schema": 1,
                "cases": [
                    {
                        "id": "K43",
                        "lineage": "half-open",
                        "split": "calibration",
                        "input": input_ref,
                    }
                ],
            }
        ),
    )
    (review,) = validate(root)
    session = "run-" + uuid.uuid4().hex

    def observe(args, revision, index, fn):
        actual = fn(*args)
        ensure(type(actual) is bool, "non-boolean candidate result")
        return encode(
            {
                "schema": 1,
                "case": review.case,
                "input_sha256": review.sha256,
                "candidate": revision,
                "session": session,
                "index": index,
                "args": args,
                "actual": actual,
            }
        )

    def admit(label, raw, expected_id):
        prefix = f"saved_observations/{review.case}/{label}"
        call_file = put(prefix + "/call.json", raw)
        stored = (root / call_file["path"]).read_bytes()
        ensure(call_id(stored) == expected_id, "selected call digest mismatch")
        call = json.loads(stored)
        ensure(
            (call["case"], call["input_sha256"], call["session"])
            == (review.case, review.sha256, session),
            "wrong call owner/input/session",
        )
        envelope = {key: call[key] for key in ("schema", "case", "input_sha256", "candidate", "session")}
        envelope["call_ids"] = [expected_id]
        ref = put(prefix + "/envelope.json", encode(envelope))
        artifact = pinned_files(root, [("record", ref)])["record"]
        snap = evidence_snapshot(review, FINDING, [("observation", artifact)])
        proposal = {
            "schema": 1,
            "kind": "proposal",
            "id": "proposal-" + label,
            "item": {"finding_id": FINDING, "candidate_sha": review.candidate},
            "body": {
                "claim": "Touching half-open intervals must not count as overlapping.",
                "constraint_ref": {"id": "half-open", "version": 1},
                "suggested_status": "still_present",
                "supersedes_proposal_id": None,
                "evidence_refs": [
                    {
                        "artifact_id": "observation",
                        "purpose": "current_basis",
                        "selector": {
                            "kind": "call",
                            "session_id": session,
                            "call_id": expected_id,
                        },
                    }
                ],
            },
        }
        validation = validate_proposal(encode(proposal), snap, validation_id="validate-" + label)
        put(prefix + "/host.json", validation.canonical)
        return call, json.loads(validation.canonical)["body"]

    rows = {}
    for label, args, index in (("touching", TOUCHING, 0), ("overlap", OVERLAP, 1)):
        raw = observe(args, k_id, index, k_fn)
        call, host = admit(label, raw, call_id(raw))
        ensure(
            host["result"] == "passed" and call["actual"] is True,
            label + ": unexpected result",
        )
        bound_args = tuple(tuple(pair) for pair in call["args"])
        ensure(bound_args == args, "wrong bound arguments")
        a, b = bound_args
        oracle = bool(set(range(*a)) & set(range(*b)))
        relevance = (
            "supports_finding"
            if bound_args == TOUCHING and call["actual"] != oracle
            else ("insufficient_for_touching_claim")
        )
        rows[label] = {
            "host": "passed",
            "actual": call["actual"],
            "oracle": oracle,
            "relevance": relevance,
        }

    right = observe(OVERLAP, k_id, 1, k_fn)
    wrong = observe(OVERLAP, w_id, 1, w_fn)
    ensure(json.loads(wrong)["actual"] is True, "wrong-version call changed return value")
    ensure(
        {k: v for k, v in json.loads(wrong).items() if k != "candidate"}
        == {k: v for k, v in json.loads(right).items() if k != "candidate"},
        "wrong revision must be the sole changed call field",
    )
    try:
        admit("other-revision", wrong, call_id(wrong))
    except InputError as exc:
        ensure(exc.field == "snapshot.observation", "unexpected host rejection")
        rows["other_revision"] = {
            "host": "rejected",
            "actual": True,
            "reason": exc.field,
        }
    else:
        raise ValueError("host accepted a call from another revision")
    try:
        admit("replaced-payload", wrong, call_id(right))
    except ValueError as exc:
        ensure(str(exc) == "selected call digest mismatch", "unexpected adapter rejection")
        rows["replaced_payload"] = {"adapter": "rejected", "reason": str(exc)}
    else:
        raise ValueError("adapter accepted replaced payload under original call ID")
    ensure(
        rows["touching"]["relevance"] == "supports_finding"
        and rows["overlap"]["relevance"] == "insufficient_for_touching_claim",
        "relevance regression",
    )
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("forge", type=Path)
    parser.add_argument("--evidence-dir", type=Path, help="new directory to retain raw controls")
    args = parser.parse_args()
    repo = args.forge.resolve()
    if args.evidence_dir is None:
        with tempfile.TemporaryDirectory(prefix="forge574-pilot-") as tmp:
            report = run(repo, Path(tmp))
    else:
        root = args.evidence_dir.resolve()
        ensure(not root.is_relative_to(repo), "keep evidence outside the Forge checkout")
        root.mkdir(mode=0o700)
        report = run(repo, root)
        (root / "summary.json").write_bytes(encode(report) + b"\n")
    print(json.dumps(report, sort_keys=True, indent=2))
