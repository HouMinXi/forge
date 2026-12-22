# SPDX-License-Identifier: Apache-2.0
"""Run the standalone replay against host-generated capture fixtures."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys

import pytest

from code_forge import evidence_replay
from code_forge.evidence_replay import _candidate, _lf_lines, _strict, digest, json_bytes, replay

_REPO = Path(__file__).resolve().parents[1]
_DOCS_FILES = ("capture_fixture.py", "_capture_fixture_host.py")


def _reject_links(root):
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in (*dirs, *files):
            path = Path(current) / name
            if path.is_symlink():
                raise RuntimeError(f"producer fixture link is not supported: {path}")


def _copy_file(source, destination, root):
    if source.is_symlink():
        raise RuntimeError(f"producer fixture link is not supported: {source}")
    resolved = source.resolve()
    if not resolved.is_relative_to(root.resolve()) or not resolved.is_file():
        raise RuntimeError(f"producer fixture source escapes snapshot: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(resolved, destination)


def _copy_tree(source, destination):
    source = source.resolve()
    if not source.is_relative_to(_REPO.resolve()) or not source.is_dir():
        raise RuntimeError(f"producer fixture source escapes snapshot: {source}")
    _reject_links(source)
    shutil.copytree(
        source,
        destination,
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    _reject_links(destination)


def _docs_root():
    local = _REPO / "docs/eval/evidence-replay"
    if local.is_dir():
        return local, _REPO
    if _REPO.name == "mutants" and (_REPO / "mutation_child_env.py").is_file():
        parent = _REPO.parent / "docs/eval/evidence-replay"
        if parent.is_dir():
            return parent, _REPO.parent
    raise RuntimeError("producer docs/eval/evidence-replay is missing")


@pytest.fixture(scope="module")
def producer_repo(tmp_path_factory):
    repo = tmp_path_factory.mktemp("evidence-replay-producer") / "repo"
    repo.mkdir()
    _copy_tree(_REPO / "src/code_forge", repo / "src/code_forge")
    for relative in ("tests/__init__.py", "tests/test_writer_schema_raw_retention.py"):
        _copy_file(_REPO / relative, repo / relative, _REPO)
    docs, docs_parent = _docs_root()
    for name in _DOCS_FILES:
        _copy_file(docs / name, repo / "docs/eval/evidence-replay" / name, docs_parent)
    evidence_replay._git(repo, "init", "-q", "--template=", "--object-format=sha1")
    evidence_replay._git(
        repo,
        "add",
        "--",
        "src/code_forge",
        "tests/__init__.py",
        "tests/test_writer_schema_raw_retention.py",
        "docs/eval/evidence-replay",
    )
    evidence_replay._git(
        repo,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "fixture snapshot",
    )
    return repo


@pytest.fixture(scope="module")
def captures(tmp_path_factory, producer_repo):
    root = tmp_path_factory.mktemp("evidence-replay") / "capture"
    result = _run_capture(producer_repo, root, producer_repo / "src", producer_repo)
    assert result.returncode == 0, result.stderr.decode()
    return root, root / "source"


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_bytes(json_bytes(value))


def edit_ref(item, data, *, sha="sha256", size="bytes"):
    current = digest(data)
    item[sha], item[size] = current["sha256"], current["bytes"]


def resave_manifest(root, value):
    write(root / "manifest.json", value)


def replace_bound_body(root, raw):
    # Explicitly constructs a separate synthetic malformed envelope control.
    # Wrong-attempt controls never rewrite or replace this binding.
    (root / "reply.utf8").write_bytes(raw)
    binding_file = root / "attempt-binding.json"
    binding = read(binding_file)
    binding["files"]["reply.utf8"] = digest(raw)
    write(binding_file, binding)
    m = read(root / "manifest.json")
    edit_ref(m["response"], raw)
    edit_ref(m["host_binding"], binding_file.read_bytes(), sha="record_sha256", size="record_bytes")
    resave_manifest(root, m)


def test_host_replay_and_cli_are_repeatable(captures):
    root, repo = captures
    app = [sys.executable, "-m", "code_forge.evidence_replay", str(root / "run-1"), str(repo)]
    before = {p: digest(p.read_bytes()) for p in root.rglob("*") if p.is_file()}
    one, two = (subprocess.run(app, capture_output=True, check=False) for _ in range(2))
    assert one.returncode == two.returncode == 3
    assert one.stdout == two.stdout
    report = json.loads(one.stdout)
    assert report["review_credit"] is False and report["original_pass"] == "incomplete"
    assert report["status"] == "processed"
    assert [(c["index"], c["status"]) for c in report["candidates"]] == [
        (0, "pending_semantic_review"),
        (1, "rejected"),
    ]
    second = replay(root / "run-2", repo)
    assert len({c["id"] for r in (report, second) for c in r["candidates"]}) == 4
    first = report["candidates"][0]
    subject = read(root / "run-1" / "manifest.json")["subject"]
    assert first["head_blob"] == subject["files"][0]["head_blob"]
    assert first["end_line"] >= first["line"]
    assert {p: digest(p.read_bytes()) for p in root.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    ("file", "section", "sha", "size"),
    [
        ("reply.utf8", "response", "sha256", "bytes"),
        ("pass-validation.json", "original_pass", "diagnostic_sha256", "diagnostic_bytes"),
    ],
)
def test_recomputed_outer_index_cannot_rebind_a_different_attempt(
    captures, tmp_path, file, section, sha, size
):
    root, repo = captures
    copied = shutil.copytree(root / "run-1", tmp_path / "copy")
    binding = (copied / "attempt-binding.json").read_bytes()
    alternate = (root / "run-2" / file).read_bytes()
    assert alternate != (copied / file).read_bytes()
    (copied / file).write_bytes(alternate)
    m = read(copied / "manifest.json")
    edit_ref(m[section], alternate, sha=sha, size=size)
    resave_manifest(copied, m)
    assert (copied / "attempt-binding.json").read_bytes() == binding
    report = replay(copied, repo)
    assert report["status"] == "rejected" and report["candidates"] == [] and not report["review_credit"]


def test_missing_binding_is_unavailable(captures, tmp_path):
    root, repo = captures
    copied = shutil.copytree(root / "run-1", tmp_path / "copy")
    (copied / "attempt-binding.json").unlink()
    assert replay(copied, repo)["status"] == "unavailable"


def test_symlink_rejected_even_when_bytes_match(captures, tmp_path):
    root, repo = captures
    copied = shutil.copytree(root / "run-1", tmp_path / "copy")
    (copied / "reply.utf8").unlink()
    (copied / "reply.utf8").symlink_to(root / "run-1" / "reply.utf8")
    assert replay(copied, repo)["status"] == "rejected"


@pytest.mark.parametrize(
    "raw",
    [
        b'{"findings": [], "extra": NaN}',
        b'{"findings": [], "extra": 1e999}',
        b'{"findings": [], "extra": {"x": 1, "x": 2}}',
        b'{"findings": [], "extra": "\\ud800"}',
        b'{"findings":[}',
    ],
)
def test_bad_envelope_rejected_even_with_matching_binding(captures, tmp_path, raw):
    root, repo = captures
    copied = shutil.copytree(root / "run-1", tmp_path / "copy")
    replace_bound_body(copied, raw)
    report = replay(copied, repo)
    assert report["status"] == "rejected" and report["candidates"] == []


def test_candidate_anchors_and_byte_sensitive_evidence():
    capture = {"run_id": "r", "call_id": "c", "pass_name": "qodo", "attempt_index": 1}
    row = {
        "file": "x.py",
        "line": 1,
        "severity": "P2",
        "description": "Fixture",
        "excerpt": "\ufeffvalue\t \r\nunchanged",
    }
    source = {"x.py": ("a" * 40, _lf_lines("\ufeffvalue\t \r\nunchanged"))}
    added = {("x.py", 1): "\ufeffvalue\t "}
    accepted = _candidate(row, 0, capture, source, added)
    assert accepted["status"] == "pending_semantic_review"
    assert accepted["end_line"] == 2 and accepted["head_blob"] == "a" * 40
    assert _candidate(None, 0, capture, source, added)["id"] == accepted["id"]
    for wrong in ("value\t \r\nunchanged", "\ufeffvalue\t \nunchanged", "\ufeffvalue\t\r\nunchanged"):
        assert (
            _candidate(row | {"excerpt": wrong}, 0, capture, source, added)["reason"] == "quote_mismatch"
        )
    for line in (True, 1.0, 0, -1):
        assert _candidate(row | {"line": line}, 0, capture, source, added)["status"] == "rejected"
    assert _candidate(row | {"line": 2}, 0, capture, source, added)["reason"] == "anchor_not_added"
    assert (
        _candidate(row, 0, capture, source, added)["id"]
        != _candidate(row, 1, capture, source, added)["id"]
    )


def test_depth_bound():
    with pytest.raises(ValueError):
        _strict(b"[" * 270 + b"0" + b"]" * 270)


def _rebind_fixture_copy(root, paths, manifest):
    binding_file = root / "attempt-binding.json"
    binding = read(binding_file)
    for path in paths:
        binding["files"][path] = digest((root / path).read_bytes())
    write(binding_file, binding)
    edit_ref(
        manifest["host_binding"], binding_file.read_bytes(), sha="record_sha256", size="record_bytes"
    )
    resave_manifest(root, manifest)


def test_prompt_must_match_the_actual_frozen_diff_render(captures, tmp_path):
    root, repo = captures
    copied = shutil.copytree(root / "run-1", tmp_path / "copy")
    manifest = read(copied / "manifest.json")
    prompt = (copied / "prompt.utf8").read_bytes().replace(b"+value", b"+other")
    assert prompt != (copied / "prompt.utf8").read_bytes()
    (copied / "prompt.utf8").write_bytes(prompt)
    req_file = copied / "request.json"
    req = read(req_file)
    req["prompt"] = digest(prompt)
    write(req_file, req)
    edit_ref(manifest["request"], prompt, sha="prompt_sha256", size="prompt_bytes")
    edit_ref(manifest["request"], req_file.read_bytes(), sha="record_sha256", size="record_bytes")
    _rebind_fixture_copy(copied, ("request.json", "prompt.utf8"), manifest)
    assert replay(copied, repo)["status"] == "rejected"


def test_completed_pass_never_emits_recovered_candidates(captures, tmp_path):
    root, repo = captures
    copied = shutil.copytree(root / "run-1", tmp_path / "copy")
    manifest = read(copied / "manifest.json")
    diag_path = copied / "pass-validation.json"
    diag = read(diag_path) | {"integrity": "complete", "rejection_code": None}
    write(diag_path, diag)
    manifest["original_pass"].update(integrity="complete", rejection_code=None)
    edit_ref(
        manifest["original_pass"],
        diag_path.read_bytes(),
        sha="diagnostic_sha256",
        size="diagnostic_bytes",
    )
    _rebind_fixture_copy(copied, ("pass-validation.json",), manifest)
    assert replay(copied, repo) == {
        "schema_version": "forge-offline-candidate-sidecar-v1",
        "review_credit": False,
        "status": "not_applicable",
        "original_pass": "complete",
        "candidates": [],
    }


def test_replay_ignores_changed_worktree_and_local_diff_config(captures):
    root, repo = captures
    bundle = root / "run-1"
    expected = replay(bundle, repo)
    file = repo / "control.txt"
    before = file.read_bytes()
    try:
        file.write_bytes(b"dirty checkout: not the captured commit\n")
        evidence_replay._git(repo, "config", "diff.noprefix", "true")
        assert replay(bundle, repo) == expected
    finally:
        file.write_bytes(before)
        evidence_replay._git(repo, "config", "--unset", "diff.noprefix")


@pytest.mark.parametrize("reason", ["timeout", "truncated", "unknown_disposition"])
def test_non_quote_failure_never_recovers_same_bound_candidates(captures, tmp_path, reason):
    root, repo = captures
    origin = root / "run-1"
    assert replay(origin, repo)["candidates"][0]["status"] == "pending_semantic_review"
    copied = shutil.copytree(origin, tmp_path / "copy")
    manifest = read(copied / "manifest.json")
    diag_path = copied / "pass-validation.json"
    write(diag_path, read(diag_path) | {"rejection_code": reason})
    manifest["original_pass"]["rejection_code"] = reason
    edit_ref(
        manifest["original_pass"],
        diag_path.read_bytes(),
        sha="diagnostic_sha256",
        size="diagnostic_bytes",
    )
    _rebind_fixture_copy(copied, ("pass-validation.json",), manifest)
    assert (copied / "reply.utf8").read_bytes() == (origin / "reply.utf8").read_bytes()
    assert replay(copied, repo) == {
        "schema_version": "forge-offline-candidate-sidecar-v1",
        "review_credit": False,
        "status": "unavailable",
        "reason": "capture_or_profile_unavailable",
        "candidates": [],
    }


@pytest.mark.parametrize(("fd", "size"), [(1, 2 * 1024 * 1024 + 1), (2, 16 * 1024 + 1)])
def test_git_diff_output_overflow_fails_closed_and_reaps(captures, monkeypatch, fd, size):
    root, repo = captures
    spawn = subprocess.Popen
    injected = []
    errors = []
    git = evidence_replay._git

    def start(command, **kwargs):
        if "diff" not in command:
            return spawn(command, **kwargs)
        # A fast producer that overflows a pipe and then stays alive; an
        # ordinary timeout must not be what rejects the capture.
        command = [
            sys.executable,
            "-c",
            f"import os,time; os.write({fd}, b'x' * {size}); time.sleep(30)",
        ]
        process = spawn(command, **kwargs)
        injected.append(process)
        return process

    def observe(*args, **kwargs):
        try:
            return git(*args, **kwargs)
        except evidence_replay.Unavailable as exc:
            errors.append(str(exc))
            raise

    monkeypatch.setattr(evidence_replay.subprocess, "Popen", start)
    monkeypatch.setattr(evidence_replay, "_git", observe)
    report = replay(root / "run-1", repo)
    assert errors == ["git output exceeds fixture profile"]
    assert len(injected) == 1 and injected[0].returncode == -signal.SIGKILL
    assert report["status"] == "unavailable"
    assert report["candidates"] == [] and report["review_credit"] is False


def test_host_replay_final_lf_does_not_add_a_source_line(captures, tmp_path):
    root, repo = captures
    copied = shutil.copytree(root / "run-1", tmp_path / "copy")
    reply = read(copied / "reply.utf8")
    head_bytes = (repo / "control.txt").read_bytes()
    excerpt = reply["findings"][0]["excerpt"]
    assert head_bytes == (excerpt + "\n").encode()
    reply["findings"][0]["excerpt"] = excerpt + "\n"
    replace_bound_body(copied, json_bytes(reply))
    report = replay(copied, repo)
    accepted, rejected = report["candidates"]
    assert accepted["status"] == "pending_semantic_review"
    assert accepted["line"] == accepted["end_line"] == 1
    assert accepted["quote_sha256"] == digest(head_bytes)["sha256"]
    assert rejected["status"] == "rejected"
    assert report["original_pass"] == "incomplete" and report["review_credit"] is False

    reply["findings"][0]["excerpt"] += "\n"
    replace_bound_body(copied, json_bytes(reply))
    assert replay(copied, repo)["candidates"][0]["reason"] == "quote_mismatch"


@pytest.mark.parametrize(
    ("source", "quote", "end"),
    [
        pytest.param("value\n", "value\n", 1, id="terminated"),
        pytest.param("value\n\n", "value\n\n", 2, id="real-blank-line"),
        pytest.param("value\n \n", "value\n \n", 2, id="real-whitespace-line"),
        pytest.param("value\n", "value\n\n", None, id="phantom-blank-line"),
        pytest.param("value", "value", 1, id="unterminated"),
        pytest.param("value", "value\n", None, id="invented-terminator"),
    ],
)
def test_candidate_quote_final_line_contract(source, quote, end):
    capture = {"run_id": "r", "call_id": "c", "pass_name": "qodo", "attempt_index": 1}
    finding = {"file": "x.py", "line": 1, "severity": "P2", "description": "Fixture", "excerpt": quote}
    row = _candidate(finding, 0, capture, {"x.py": ("a" * 40, _lf_lines(source))}, {("x.py", 1)})
    if end is None:
        assert row["status"] == "rejected" and row["reason"] == "quote_mismatch"
        assert "end_line" not in row
    else:
        assert row["status"] == "pending_semantic_review" and row["end_line"] == end


def _run_capture(checkout, output, *python_roots):
    env = os.environ | {
        "PYTHONPATH": os.pathsep.join(map(str, python_roots)),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    script = checkout / "docs/eval/evidence-replay/capture_fixture.py"
    return subprocess.run(
        [sys.executable, str(script), str(output)],
        cwd=checkout,
        env=env,
        capture_output=True,
        check=False,
        timeout=25,
    )


def test_capture_refuses_forge_imported_from_another_tree(tmp_path, producer_repo):
    foreign = tmp_path / "other" / "src"
    shutil.copytree(
        producer_repo / "src/code_forge",
        foreign / "code_forge",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    output = tmp_path / "capture"
    result = _run_capture(producer_repo, output, foreign, producer_repo)
    assert result.returncode != 0
    assert b"producer import outside checkout" in result.stderr
    assert not output.exists()


def test_capture_refuses_dirty_producer_checkout(tmp_path, producer_repo):
    checkout = tmp_path / "dirty"
    shutil.copytree(producer_repo, checkout, symlinks=True)
    script = checkout / "docs/eval/evidence-replay/capture_fixture.py"
    with script.open("ab") as out:
        out.write(b"\n# Worktree-only producer change\n")
    output = tmp_path / "capture"
    result = _run_capture(checkout, output, checkout / "src", checkout)
    assert result.returncode != 0
    assert b"producer checkout has tracked changes" in result.stderr
    assert not output.exists()


@pytest.mark.parametrize(
    "record", ["manifest.json", "attempt-binding.json"], ids=["manifest", "binding"]
)
def test_missing_completion_marker_is_unavailable(captures, tmp_path, record):
    root, repo = captures
    copied = shutil.copytree(root / "run-1", tmp_path / "copy")
    data = read(copied / record)
    del data["capture"]["complete"]
    write(copied / record, data)
    if record == "attempt-binding.json":
        manifest = read(copied / "manifest.json")
        edit_ref(
            manifest["host_binding"],
            (copied / record).read_bytes(),
            sha="record_sha256",
            size="record_bytes",
        )
        resave_manifest(copied, manifest)
    report = replay(copied, repo)
    assert report["status"] == "unavailable"
    assert report["candidates"] == [] and report["review_credit"] is False


def test_capture_ignores_existing_bytecode_cache(tmp_path, producer_repo):
    source = producer_repo / "src/code_forge/evidence_replay.py"
    old_cache = tmp_path / "existing-cache"
    events = tmp_path / "reads.log"
    hook = tmp_path / "sitecustomize.py"
    hook.write_text(
        "import os, sys\n"
        "def watch(event, args):\n"
        "    if event == 'open' and isinstance(args[0], str):\n"
        "        path = args[0]\n"
        "        if path == os.environ['PROBE_SOURCE'] or (\n"
        "            path.startswith(os.environ['PROBE_OLD_CACHE'] + '/')\n"
        "            and 'code_forge/evidence_replay.' in path and path.endswith('.pyc')\n"
        "        ):\n"
        "            with open(os.environ['PROBE_EVENTS'], 'a') as log:\n"
        "                log.write(path + '\\n')\n"
        "sys.addaudithook(watch)\n"
    )
    env = os.environ | {
        "PYTHONPATH": os.pathsep.join(map(str, (tmp_path, producer_repo / "src", producer_repo))),
        "PYTHONPYCACHEPREFIX": str(old_cache),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PROBE_SOURCE": str(source),
        "PROBE_OLD_CACHE": str(old_cache),
        "PROBE_EVENTS": str(events),
    }
    # Populate an ordinary, valid cache; no modified bytecode is needed to
    # observe whether the collector reads a pre-existing cache.
    subprocess.run([sys.executable, "-m", "py_compile", str(source)], env=env, check=True, timeout=10)
    assert len(list(old_cache.rglob("evidence_replay.*.pyc"))) == 1
    events.unlink(missing_ok=True)
    output = tmp_path / "capture"
    script = producer_repo / "docs/eval/evidence-replay/capture_fixture.py"
    result = subprocess.run(
        [sys.executable, str(script), str(output)],
        env=env,
        cwd=producer_repo,
        capture_output=True,
        check=False,
        timeout=25,
    )
    assert result.returncode == 0, result.stderr.decode()
    observed = events.read_text().splitlines()
    assert str(source) in observed
    assert not any(path.endswith(".pyc") for path in observed)
    assert read(output / "run-1" / "manifest.json")["capture"]["complete"] is True


def test_capture_refuses_preloaded_forge(tmp_path, producer_repo):
    output = tmp_path / "capture"
    script = producer_repo / "docs/eval/evidence-replay/capture_fixture.py"
    env = os.environ | {
        "PYTHONPATH": os.pathsep.join(map(str, (producer_repo / "src", producer_repo))),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    command = "import code_forge, runpy, sys; path = sys.argv.pop(1); runpy.run_path(path, run_name='__main__')"
    result = subprocess.run(
        [sys.executable, "-c", command, str(script), str(output)],
        env=env,
        cwd=producer_repo,
        capture_output=True,
        check=False,
        timeout=25,
    )
    assert result.returncode != 0
    assert b"producer modules already imported" in result.stderr
    assert not output.exists()
