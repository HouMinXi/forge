"""Evidence range tests on a tiny synthetic repository only."""

import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from code_forge.frozen_source import FrozenSource, FrozenSourceError


def git_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
    )
    return env


def git(repo, *args):
    return (
        subprocess.check_output(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            env=git_env(),
            timeout=10,
        )
        .decode()
        .strip()
    )


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    (tmp_path / "one.txt").write_bytes(b'  a\r\n\t"b"\nlast')
    (tmp_path / "two.txt").write_bytes(b"other\n")
    (tmp_path / "alias.txt").write_bytes(b'  a\r\n\t"b"\nlast')
    (tmp_path / "link").symlink_to("one.txt")
    (tmp_path / "empty").write_bytes(b"")
    (tmp_path / "bad").write_bytes(b"\xff")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "synthetic source ranges")
    return tmp_path


def reader(repo, *, cache=1024):
    return FrozenSource(
        repo,
        "fixture",
        git(repo, "rev-parse", "HEAD^{tree}"),
        blob_limit=1024,
        cache_limit=cache,
        git_timeout=5,
    )


def test_exact_bytes_and_eof(repo):
    source = reader(repo)
    first = source.read("one.txt", 1, 2)
    assert first.raw == b'  a\r\n\t"b"\n'
    assert first.start_byte == 0
    assert first.end_byte == len(first.raw)
    last = source.read("one.txt", 3, 3)
    assert last.raw == b"last"
    assert source.recover(first.span) == first
    with pytest.raises(FrozenSourceError, match="line range outside frozen blob"):
        source.read("one.txt", 4, 4)
    with pytest.raises(FrozenSourceError, match="line range outside frozen blob"):
        source.read("empty", 1, 1)
    with pytest.raises(FrozenSourceError, match="line range outside frozen blob"):
        source.read("two.txt", 2, 2)


def test_blob_cache_never_substitutes_path_identity(repo):
    source = reader(repo)
    one = source.read("one.txt", 1, 1)
    calls = source.git_calls
    alias = source.read("alias.txt", 1, 1)
    assert one.raw == alias.raw and one.span != alias.span
    assert source.blob_reads == 1
    assert source.git_calls == calls + 1  # path looked up again
    with pytest.raises(FrozenSourceError, match="blob does not belong"):
        source.read("two.txt", 1, 1, expected_blob=one.span.blob_oid)
    with pytest.raises(FrozenSourceError, match="ordinary file"):
        source.read("link", 1, 1)
    with pytest.raises(FrozenSourceError, match="missing or ambiguous tree entry"):
        source.read("ONE.txt", 1, 1)
    with pytest.raises(FrozenSourceError, match="source span digest mismatch"):
        source.recover(replace(one.span, source_digest="wrong"))


def test_frozen_tree_not_worktree(repo):
    source = reader(repo)
    span = source.read("one.txt", 1, 1)
    (repo / "one.txt").write_text("new")
    assert source.recover(span.span).raw == b"  a\r\n"
    git(repo, "add", "one.txt")
    git(repo, "commit", "-qm", "change worktree")
    with pytest.raises(FrozenSourceError, match="scope"):
        reader(repo).recover(span.span)


@pytest.mark.parametrize("path", ["./one.txt", "../one.txt", "/one.txt", "one.txt/", "a//b", "bad"])
def test_unaccepted_paths_and_invalid_bytes(repo, path):
    match = "span is not UTF-8" if path == "bad" else "exact Git path required"
    with pytest.raises(FrozenSourceError, match=match):
        reader(repo).read(path, 1, 1)


def test_zero_cache_and_bound(repo):
    source = reader(repo, cache=0)
    assert not hasattr(source, "blob_bytes")
    source.read("one.txt", 1, 1)
    source.read("one.txt", 1, 1)
    assert source.blob_reads == 2
    assert source.cache_bytes == 0
    small = reader(repo, cache=40)
    small.read("one.txt", 1, 1)
    small.read("two.txt", 1, 1)
    assert small.cache_bytes <= 40


def test_fixture_source_to_passive_binding(repo):
    import hashlib
    import json

    from code_forge.evidence_binding import bind
    from code_forge.numbered_response import CompletionReceipt, ResponseLimits, parse_numbered_response
    from code_forge.visible_evidence import RegisteredEvidence, VisibilityError, verify_body

    source = reader(repo)
    a = source.read("one.txt", 1, 1)
    b = source.read("one.txt", 2, 3)
    entries = (
        RegisteredEvidence("demo:a", a, 0, 0, "user"),
        RegisteredEvidence("demo:b", b, 0, 1, "user"),
    )
    groups = (("pair", frozenset({a.span, b.span})),)
    blocks = [{"type": "text", "text": json.dumps(item.expected_block())} for item in entries]
    body = json.dumps({"messages": [{"role": "user", "content": blocks}]}).encode()
    menu = verify_body(body, "demo", entries, body_limit=8192, required_groups=groups)

    response = json.dumps(
        {
            "findings": [
                {
                    "description": "example claim",
                    "severity": "P2",
                    "evidence_refs": ["demo:a"],
                    "primary_ref": "demo:a",
                },
                {
                    "description": "other claim",
                    "severity": "P2",
                    "evidence_refs": ["old:b"],
                    "primary_ref": "old:b",
                },
            ],
            "code_excerpts": [],
        }
    ).encode()
    receipt = CompletionReceipt(
        physical_send_id="fixture-attempt",
        response_send_id="fixture-attempt",
        response_sha256=hashlib.sha256(response).hexdigest(),
        request_body_digest=menu.body_digest,
        http_complete=True,
        choice_index=0,
        expected_choice_index=0,
        finish_reason="stop",
        refused_or_filtered=False,
        tool_call=False,
        streaming=True,
        done_frame=True,
        stop_sequence_configured=False,
        verified_transport=True,
    )
    envelope = parse_numbered_response(response, receipt, ResponseLimits(8192, 8, 10, 10, 64))
    result = bind(envelope, menu)
    good, bad = result.bindings
    assert good.bound and good.primary == a.span and good.required_context == {b.span}
    assert source.recover(good.primary).raw == a.raw
    assert not bad.bound and result.unresolved
    assert json.loads(envelope.original_root_fields) == {"code_excerpts": []}

    # A different body with the helper omitted cannot retain this group's menu.
    cropped = json.dumps({"messages": [{"role": "user", "content": blocks[:1]}]}).encode()
    with pytest.raises(VisibilityError, match="incomplete group"):
        verify_body(cropped, "demo", entries[:1], body_limit=8192, required_groups=groups)


def test_git_environment_is_isolated_from_ambient_config(monkeypatch):
    captured = []

    def fake_run(command, **kwargs):
        captured.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, stdout=b"tree\n", stderr=b"")

    monkeypatch.setattr("code_forge.frozen_source.subprocess.run", fake_run)
    monkeypatch.setenv("GIT_DIR", "/nonexistent/redirected")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/tmp/hostile-gitconfig")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "0")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:http")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("FIXTURE_SECRET", "do-not-forward")
    for isolated in (False, True):
        captured.clear()
        FrozenSource(
            Path("/tmp/example"),
            "fixture",
            "a" * 40,
            blob_limit=10,
            cache_limit=10,
            git_timeout=1,
            isolated_git=isolated,
        )
        env = captured[0]
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_ALLOW_PROTOCOL"] == ""
        assert env["LC_ALL"] == "C"
        assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
        assert env["GIT_NO_LAZY_FETCH"] == "1"
        assert env["GIT_OPTIONAL_LOCKS"] == "0"
        assert "GIT_DIR" not in env
        if isolated:
            assert "FIXTURE_SECRET" not in env
        else:
            assert env.get("FIXTURE_SECRET") == "do-not-forward"


def test_reader_ignores_ambient_git_environment(repo, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(repo / "not-a-repo"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo / "elsewhere"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(repo / "missing-config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "0")
    source = reader(repo)
    assert source.read("one.txt", 1, 1).raw == b"  a\r\n"


def test_oversized_blob_rejected(repo):
    (repo / "big.txt").write_bytes(b"x" * 1025)
    git(repo, "add", "big.txt")
    git(repo, "commit", "-qm", "big")
    with pytest.raises(FrozenSourceError, match="blob exceeds limit"):
        reader(repo).read("big.txt", 1, 1)


def test_cache_eviction_reloads_evicted_blob(repo):
    source = reader(repo, cache=50)
    first = source.read("one.txt", 1, 1)
    assert source.cache_bytes > 0
    source.read("two.txt", 1, 1)
    assert source.cache_bytes <= 50
    reads = source.blob_reads
    assert source.read("one.txt", 1, 1).raw == first.raw
    assert source.blob_reads == reads + 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"repo_scope": ""},
        {"tree_oid": "not-an-oid"},
        {"blob_limit": 0},
        {"blob_limit": True},
        {"cache_limit": -1},
        {"cache_limit": True},
        {"git_timeout": 0},
        {"git_timeout": -1},
    ],
)
def test_invalid_constructor_arguments(repo, overrides):
    values = {
        "repo": repo,
        "repo_scope": "fixture",
        "tree_oid": git(repo, "rev-parse", "HEAD^{tree}"),
        "blob_limit": 1024,
        "cache_limit": 1024,
        "git_timeout": 5,
    }
    values.update(overrides)
    with pytest.raises(FrozenSourceError):
        FrozenSource(**values)


def test_non_tree_object_rejected(repo):
    commit = git(repo, "rev-parse", "HEAD")
    with pytest.raises(FrozenSourceError, match="not a tree"):
        FrozenSource(repo, "fixture", commit, blob_limit=1024, cache_limit=1024, git_timeout=5)
    with pytest.raises(FrozenSourceError, match="local object read failed"):
        FrozenSource(repo, "fixture", "0" * 40, blob_limit=1024, cache_limit=1024, git_timeout=5)
