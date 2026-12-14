# SPDX-License-Identifier: Apache-2.0
"""Generate a runnable bundle via the real L1 factory, native audit, and receipt writer."""

import io
import json
from pathlib import Path
import sys

import pytest

from code_forge import invocation_send_audit, llm_invoke
from code_forge.backend import BackendConfig
from code_forge.evidence_replay import ADAPTER, PROFILE, SCHEMA, _git, digest, json_bytes
from code_forge.factories import build_l1_provider
from code_forge.invocation_audit import AttemptRecorder
from code_forge.invocation_review import OrdinaryReviewAudit
from code_forge.state import Verdict
from tests import test_writer_schema_raw_retention as helpers

LINE = helpers.LINE
PATH = "control.txt"


def store(root, name, data):
    (root / name).write_bytes(data)
    return {"path": name, **digest(data)}


def json_store(root, name, data):
    return store(root, name, json_bytes(data))


def ref(entry, prefix):
    return {prefix + "_" + key: value for key, value in entry.items()}


def _verified_producer(checkout, *, expected=None):
    checkout = checkout.resolve()
    if Path(_git(checkout, "rev-parse", "--show-toplevel").decode().rstrip("\n")) != checkout:
        raise ValueError("expected the root of the producer checkout")
    revision = _git(checkout, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    if expected is not None and revision != expected:
        raise ValueError("producer revision changed during capture")
    if _git(checkout, "-c", "core.fsmonitor=false", "status", "--porcelain=v1", "--untracked-files=no"):
        raise ValueError("producer checkout has tracked changes")

    package = checkout / "src/code_forge"
    launcher = checkout / "docs/eval/evidence-replay/capture_fixture.py"
    script = launcher.with_name("_capture_fixture_host.py")
    helper = checkout / "tests/test_writer_schema_raw_retention.py"
    if Path(__file__).resolve() != script or Path(helpers.__file__).resolve() != helper:
        raise ValueError("producer script or helper outside checkout")
    paths = {launcher, script, helper}
    for name, module in tuple(sys.modules.items()):
        if name == "code_forge" or name.startswith("code_forge."):
            source = getattr(module, "__file__", None)
            path = Path(source).resolve() if source else None
            if path is None or not path.is_relative_to(package) or path.suffix != ".py":
                raise ValueError("producer import outside checkout")
            paths.add(path)

    # Check raw file bytes against HEAD too. A clean status alone can hide
    # local index flags or filters, and an ignored module is not part of HEAD.
    files = sorted(str(path.relative_to(checkout)) for path in paths)
    cap = 128 * 1024
    tree = _git(
        checkout, "--literal-pathspecs", "ls-tree", "-z", revision, "--", *files, stdout_limit=cap
    )
    objects = {}
    for row in tree.split(b"\0")[:-1]:
        meta, name = row.split(b"\t", 1)
        mode, kind, oid = meta.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ValueError("producer source is not a regular tracked file")
        objects[name.decode("utf-8")] = oid
    if set(objects) != set(files):
        raise ValueError("producer source is not in the fixed revision")
    observed = _git(checkout, "hash-object", "--no-filters", "--", *files, stdout_limit=cap).splitlines()
    if observed != [objects[name] for name in files]:
        raise ValueError("producer source bytes differ from the fixed revision")
    return revision


def capture_pair(output, *, checkout=None):
    """The fixture adapter knows the only original response fed to this pass."""
    output = output.resolve()
    checkout = checkout or Path(__file__).resolve().parents[3]
    producer = _verified_producer(checkout)
    output.mkdir(mode=0o700)
    repo = output / "source"
    repo.mkdir()
    _git(repo, "init", "-q", "--template=", "--object-format=sha1")

    def commit(data, name):
        (repo / PATH).write_bytes(data)
        _git(repo, "add", PATH)
        _git(
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            name,
        )
        return _git(repo, "rev-parse", "HEAD").decode().strip()

    base, head = commit(b"value = 1;\n", "base"), commit(LINE.encode(), "candidate")
    raw_patch = _git(
        repo,
        "--attr-source=" + head,
        "--literal-pathspecs",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--no-renames",
        "--diff-algorithm=myers",
        "--no-indent-heuristic",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--full-index",
        "-U3",
        base,
        head,
        "--",
        PATH,
    )
    diff = raw_patch.decode()

    def oid(spec):
        return _git(repo, "rev-parse", spec).decode().strip()

    json_store(
        output,
        "git-subject.json",
        {
            "repository_id": "fixture/evidence-replay",
            "object_format": "sha1",
            "base_commit": base,
            "base_tree": oid(base + "^{tree}"),
            "head_commit": head,
            "head_tree": oid(head + "^{tree}"),
            "files": [
                {
                    "path": PATH,
                    "change_kind": "modified",
                    "base_mode": "100644",
                    "head_mode": "100644",
                    "base_blob": oid(base + ":" + PATH),
                    "head_blob": oid(head + ":" + PATH),
                    "head_sha256": digest(LINE.encode())["sha256"],
                }
            ],
        },
    )
    allowed_blobs = {oid(base + ":" + PATH), oid(head + ":" + PATH)}
    active = [True]
    external = []

    def tripwire(event, args):
        if active[0] and event == "subprocess.Popen":
            exe, argv, cwd, _env = args
            if (
                exe == "git"
                and len(argv) == 5
                and argv[:3] == ["git", "--no-replace-objects", "cat-file"]
                and argv[3] in ("-s", "blob")
                and argv[4] in allowed_blobs
                and cwd is not None
                and Path(cwd) in (repo, output / "run-1", output / "run-2")
            ):
                return
        if active[0] and event.startswith(
            (
                "socket.connect",
                "socket.sendto",
                "socket.getaddrinfo",
                "subprocess.Popen",
                "os.fork",
                "os.system",
                "os.exec",
            )
        ):
            external.append(event)
            raise AssertionError("fixture I/O forbidden")

    sys.addaudithook(tripwire)
    artifacts = []
    try:
        for number in (1, 2):
            root = output / f"run-{number}"
            root.mkdir()
            artifacts.append((root, _capture(root, raw_patch, diff, number)))
    finally:
        active[0] = False
    assert not external
    _verified_producer(checkout, expected=producer)
    for root, capture in artifacts:
        _bundle(root, raw_patch, producer, *capture)
    return repo


def _capture(root, raw_patch, diff, number):
    seen = {}

    class Response(io.BytesIO):
        status = 200
        headers = {}
        read1 = io.BytesIO.read

    class FakeTransport:
        def open(self, request, *, timeout):
            assert request.full_url == "https://fixture.invalid/v1/chat/completions"
            actual = json.loads(request.data)["messages"][0]["content"]
            role = next(
                (
                    role
                    for role, fragment in (
                        ("qodo", "structural code reviewer"),
                        ("expert", "senior engineer"),
                        ("adversarial", "adversarial QE"),
                    )
                    if f"You are a {fragment}" in actual
                ),
                None,
            )
            if "FROZEN_SOURCE_DATA" in actual:
                value = {"findings": [], "code_excerpts": []}
            else:
                assert role is not None and role not in seen
                value = helpers._envelope(PATH, helpers.WRONG if role == "qodo" else LINE)
                if role == "qodo":
                    value["findings"] = [
                        {
                            "file": PATH,
                            "line": 1,
                            "severity": "P2",
                            "excerpt": LINE.rstrip("\n"),
                            "description": f"Fixture candidate {number}",
                        },
                        {
                            "file": PATH,
                            "line": 1,
                            "severity": "P2",
                            "excerpt": "not in source",
                            "description": "Unsupported sibling",
                        },
                    ]
            raw = "\n " + json.dumps(value, indent=2) + "\r\n"
            wire = json_bytes(
                {
                    "choices": [{"message": {"content": raw}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 3},
                }
            )
            if role and "FROZEN_SOURCE_DATA" not in actual:
                seen[role] = actual, raw, wire
            return Response(wire)

    def refuse(*args, **kwargs):
        raise AssertionError("unexpected network bypass")

    with pytest.MonkeyPatch.context() as mp:
        original_transport = llm_invoke._invoke_openai
        originals = (
            helpers.reviewer_json.validate_reviewer_json,
            helpers.factories.require_l1_excerpt_evidence,
            helpers.verify.validate_excerpts_against_diff,
        )
        mp.setattr(helpers, "_diff", lambda _: diff)
        machine, *_ = helpers._case(root, mp, failed_role="qodo")
        mp.setattr(machine, "_resolve_trusted_gate_data", lambda: {})
        mp.setattr(machine, "_source_root", lambda: root.parent / "source")
        mp.setattr(llm_invoke, "_invoke_openai", original_transport)
        mp.setattr(helpers.reviewer_json, "validate_reviewer_json", originals[0])
        mp.setattr(helpers.factories, "require_l1_excerpt_evidence", originals[1])
        mp.setattr(helpers.verify, "validate_excerpts_against_diff", originals[2])
        mp.setenv("FORGE_L1_SERIAL", "1")
        mp.setenv("OFFLINE_CAPTURE_KEY", "synthetic-only")
        backend = BackendConfig(
            name="offline",
            type="api",
            format="openai",
            model="fixture",
            base_url="https://fixture.invalid/v1",
            stream=False,
            api_key_env="OFFLINE_CAPTURE_KEY",
        )
        machine.l1_provider = build_l1_provider(
            "real", machine.resolved_review, backend=backend, max_attempts=1, initial_delay_s=0
        )
        review = OrdinaryReviewAudit(source=diff, environ={"XDG_STATE_HOME": str(root / "audit")})
        machine.invocation_audit = review
        mp.setattr(invocation_send_audit.urllib.request, "build_opener", lambda *_: FakeTransport())
        mp.setattr(llm_invoke.urllib.request, "urlopen", refuse)
        try:
            assert machine.run() is Verdict.FAIL
            assert machine._state.consecutive_clean_rounds == 0
        finally:
            review.finalize()

    prompt, raw, wire = seen["qodo"]
    receipts, attempted = helpers._read(root)
    (failed,) = [r for r in receipts if r.get("excerpt_validation_errors")]
    (rejected,) = attempted
    assert failed["pass"] == 1 and failed["pass_status"] == "schema_fail"
    assert rejected["pass_name"] == "qodo" and rejected["payload"]["raw_response"] == raw
    audit = next((root / "audit").glob("**/invocations-v2"))
    (run,) = [item for item in audit.iterdir() if item.is_dir()]
    record = AttemptRecorder.reopen_scoped(audit, run.name)
    assert record.audit_complete
    assert record.input_manifest["exact_diff_sha256"] == digest(raw_patch)["sha256"]
    (physical,) = [
        a
        for a in record.attempts
        if a.context.pass_name == "qodo" and a.context.parent_logical_id is None
    ]
    (raw_ref,) = physical.raw_refs
    assert not raw_ref.partial and (run / ("raw-" + raw_ref.artifact_id)).read_bytes() == wire

    # The caller rechecks producer provenance before writing completion metadata.
    return record, physical, prompt, raw


def _bundle(root, raw_patch, producer, record, physical, prompt, raw):
    # Git identity cache is prepared by the fixture before entering L1.
    identities = json.loads((root.parent / "git-subject.json").read_bytes())
    patch = store(root, "subject.patch", raw_patch)
    subject = identities | {"patch": patch | {"scope_paths": [PATH], "render_profile": PROFILE}}
    capture = ADAPTER | {
        "producer_revision": producer,
        "run_id": record.run_id,
        "call_id": physical.attempt_id,
        "pass_name": "qodo",
        "attempt_index": 1,
        "complete": True,
    }
    identity = digest(json_bytes(subject))["sha256"]
    prompt_ref = store(root, "prompt.utf8", prompt.encode())
    response_ref = store(root, "reply.utf8", raw.encode())
    request_ref = json_store(
        root,
        "request.json",
        {
            "capture": capture,
            "subject_sha256": identity,
            "patch": digest(raw_patch),
            "prompt": digest(prompt.encode()),
        },
    )
    original_pass = {"integrity": "incomplete", "rejection_code": "pass_excerpt_evidence_failed"}
    diag_ref = json_store(root, "pass-validation.json", {"capture": capture, **original_pass})
    binding_ref = json_store(
        root,
        "attempt-binding.json",
        {
            "schema_version": SCHEMA,
            "capture": capture,
            "subject_sha256": identity,
            "files": {
                r["path"]: {"sha256": r["sha256"], "bytes": r["bytes"]}
                for r in (patch, prompt_ref, response_ref, request_ref, diag_ref)
            },
        },
    )
    json_store(
        root,
        "manifest.json",
        {
            "schema_version": SCHEMA,
            "capture": capture,
            "subject": subject,
            "host_binding": ref(binding_ref, "record"),
            "request": ref(request_ref, "record")
            | ref(prompt_ref, "prompt")
            | {"subject_patch_sha256": patch["sha256"]},
            "response": response_ref | {"capture_kind": "complete-model-content-utf8"},
            "original_pass": original_pass | ref(diag_ref, "diagnostic"),
        },
    )
