# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Tests for optional six-lens review policy and credentials."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from code_forge.exit_codes import EXIT_CLI_ERROR, EXIT_FAIL, EXIT_PASS
from tests._git_env import REPOSITORY_ENV

CREDENTIAL_NAME = "code-forge-six-lens.json"


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return result.stdout.strip()


def _init_repo(path: Path, monkeypatch) -> None:
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "--template=")
    _git(path, "config", "user.name", "Fixture")
    _git(path, "config", "user.email", "fixture@example.invalid")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "base.py").write_text("x = 1\n", encoding="utf-8")
    _git(path, "add", "base.py")
    _git(path, "commit", "-q", "-m", "base")
    (path / "base.py").write_text("x = 2\n", encoding="utf-8")
    _git(path, "add", "base.py")


def _head_and_tree(path: Path) -> tuple[str, str]:
    head = _git(path, "rev-parse", "HEAD")
    tree = _git(path, "write-tree")
    return head, tree


def _lenses() -> dict:
    lenses = {}
    for index in range(1, 7):
        report = "lens %d report\n" % index
        lenses["L%d" % index] = {
            "reviewer": "context-%d" % index,
            "verdict": "pass",
            "open": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
            "report": report,
            "sha256": hashlib.sha256(report.encode("utf-8")).hexdigest(),
        }
    return lenses


def _credential(path: Path, **overrides) -> dict:
    head, tree = _head_and_tree(path)
    data = {
        "version": 1,
        "base": head,
        "tree": tree,
        "lenses": _lenses(),
    }
    data.update(overrides)
    return data


def _write_credential(path: Path, data, *, raw: bytes | None = None) -> Path:
    git_dir = Path(_git(path, "rev-parse", "--absolute-git-dir"))
    credential = git_dir / CREDENTIAL_NAME
    if raw is not None:
        credential.write_bytes(raw)
    else:
        credential.write_text(json.dumps(data), encoding="utf-8")
    return credential


def _run_verify(monkeypatch, cwd: Path, argv: list[str]) -> tuple[int, str, str]:
    from code_forge.cli import main

    monkeypatch.chdir(cwd)
    monkeypatch.setattr(sys, "argv", ["code-forge", "verify", *argv])
    out = io.StringIO()
    err = io.StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        code = main()
    return code, out.getvalue(), err.getvalue()


class TestSixLensCredential:
    def test_credential_rejects_non_object_and_non_string_structures(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        for value in ([], "text", 1, None):
            _write_credential(tmp_path, value)
            assert not verify_six_lens(tmp_path).passed
        for field, bad in (
            ("version", "1"),
            ("base", 1),
            ("tree", None),
            ("lenses", []),
        ):
            data = _credential(tmp_path, **{field: bad})
            _write_credential(tmp_path, data)
            assert not verify_six_lens(tmp_path).passed
        for field in ("reviewer", "report", "sha256"):
            lenses = _lenses()
            lenses["L1"][field] = 1
            _write_credential(tmp_path, _credential(tmp_path, lenses=lenses))
            assert not verify_six_lens(tmp_path).passed
        for bad_lenses in ({}, None):
            _write_credential(tmp_path, _credential(tmp_path, lenses=bad_lenses))
            assert not verify_six_lens(tmp_path).passed
        for bad_lens in (None, [], "text"):
            lenses = _lenses()
            lenses["L1"] = bad_lens
            _write_credential(tmp_path, _credential(tmp_path, lenses=lenses))
            assert not verify_six_lens(tmp_path).passed
        for bad_open in (None, [], "0"):
            lenses = _lenses()
            lenses["L1"]["open"] = bad_open
            _write_credential(tmp_path, _credential(tmp_path, lenses=lenses))
            assert not verify_six_lens(tmp_path).passed
        for field in ("base", "tree"):
            data = _credential(tmp_path)
            data[field] = data[field] + "\n"
            _write_credential(tmp_path, data)
            result = verify_six_lens(tmp_path)
            assert not result.passed
            expected = "full commit hash" if field == "base" else "full tree hash"
            assert expected in result.reason
        from code_forge.six_lens import _FULL_SHA_RE, _SHA256_RE

        assert _FULL_SHA_RE.match("a" * 40 + "\n") is None
        assert _SHA256_RE.match("a" * 64 + "\n") is None

    def test_review_policy_rejects_non_string_and_wrong_case(self):
        from code_forge.review_policy import validate_review_policy

        for value in (None, "", 1, True, [], {}, "FORGE"):
            with pytest.raises(ValueError):
                validate_review_policy(value)

    def test_repository_env_matches_independent_test_inventory(self):
        from code_forge.git import _GIT_REPOSITORY_ENV

        assert _GIT_REPOSITORY_ENV == set(REPOSITORY_ENV)

    def test_git_environment_preserves_config_but_not_repo_overrides(self, tmp_path, monkeypatch):
        from code_forge.git import git_output

        for name in REPOSITORY_ENV:
            monkeypatch.setenv(name, "/foreign")
        monkeypatch.setenv("GIT_INDEX_FILE", "/foreign/index")
        config = tmp_path / "gitconfig"
        config.write_text("[user]\n\tname = test\n", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "test")
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "/ceiling")
        monkeypatch.setenv("GIT_DISCOVERY_ACROSS_FILESYSTEM", "true")
        seen = {}

        def fake_run(argv, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(argv, 0, b"value\n", b"")

        monkeypatch.setattr("code_forge.git.subprocess.run", fake_run)
        assert git_output(tmp_path, "rev-parse") == "value"
        assert REPOSITORY_ENV.isdisjoint(seen["env"])
        assert "GIT_INDEX_FILE" not in seen["env"]
        assert seen["env"]["GIT_CONFIG_GLOBAL"] == str(config)
        assert seen["env"]["GIT_CONFIG_COUNT"] == "1"
        assert seen["env"]["GIT_CONFIG_KEY_0"] == "user.name"
        assert seen["env"]["GIT_CONFIG_VALUE_0"] == "test"
        assert seen["env"]["GIT_CEILING_DIRECTORIES"] == "/ceiling"
        assert seen["env"]["GIT_DISCOVERY_ACROSS_FILESYSTEM"] == "true"

    def test_valid_credential_passes(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path))
        result = verify_six_lens(tmp_path)
        assert result.passed is True
        assert "six-lens" in result.reason

    def test_verify_ignores_repo_dir_env_and_rejects_foreign_index(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        candidate = tmp_path / "candidate"
        external = tmp_path / "external"
        _init_repo(candidate, monkeypatch)
        _init_repo(external, monkeypatch)
        _write_credential(candidate, _credential(candidate))
        monkeypatch.setenv("GIT_DIR", str(external / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(external))
        assert verify_six_lens(candidate).passed is True

        # Stage the candidate's HEAD tree in the external index: its blobs all
        # exist in the candidate object store, so write-tree succeeds and the
        # rejection is the stable tree mismatch, not a missing-object accident.
        (external / "base.py").write_text("x = 1\n", encoding="utf-8")
        _git(external, "add", "base.py")
        monkeypatch.setenv("GIT_INDEX_FILE", str(external / ".git" / "index"))
        result = verify_six_lens(candidate)
        assert not result.passed
        assert "tree does not match staged tree" in result.reason

    def test_missing_credential_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "missing" in result.reason

    def test_missing_report_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        del data["lenses"]["L3"]["report"]
        _write_credential(tmp_path, data)
        assert verify_six_lens(tmp_path).passed is False

    def test_tampered_report_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        data["lenses"]["L2"]["report"] = "tampered\n"
        _write_credential(tmp_path, data)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "sha256" in result.reason

    def test_staged_change_invalidates_credential(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path))
        (tmp_path / "base.py").write_text("x = 3\n", encoding="utf-8")
        _git(tmp_path, "add", "base.py")
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "tree" in result.reason

    def test_head_change_invalidates_credential(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path))
        _git(tmp_path, "commit", "-q", "-m", "advance")
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "base" in result.reason

    def test_duplicate_reviewer_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        data["lenses"]["L2"]["reviewer"] = data["lenses"]["L1"]["reviewer"]
        _write_credential(tmp_path, data)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "reviewer" in result.reason

    def test_duplicate_report_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        shared = data["lenses"]["L1"]["report"]
        data["lenses"]["L2"]["report"] = shared
        data["lenses"]["L2"]["sha256"] = hashlib.sha256(shared.encode("utf-8")).hexdigest()
        _write_credential(tmp_path, data)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "report" in result.reason

    @pytest.mark.parametrize("mutation", ["duplicate-key", "nan", "infinity", "not-json", "bad-utf8"])
    def test_strict_json_rejections(self, tmp_path, monkeypatch, mutation):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        valid = json.dumps(_credential(tmp_path))
        if mutation == "duplicate-key":
            raw = valid.replace('{"version": 1,', '{"version": 1, "version": 1,', 1).encode()
        elif mutation == "nan":
            raw = valid.replace('"version": 1', '"version": NaN', 1).encode()
        elif mutation == "infinity":
            raw = valid.replace('"version": 1', '"version": Infinity', 1).encode()
        elif mutation == "not-json":
            raw = b"not json"
        else:
            raw = b"\xff\xfe"
        _write_credential(tmp_path, None, raw=raw)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        if mutation in ("nan", "infinity"):
            assert "illegal JSON number" in result.reason
        elif mutation == "duplicate-key":
            assert "duplicate JSON key" in result.reason
        else:
            assert "strict JSON" in result.reason

    @pytest.mark.parametrize("version", [True, 1.0, 2, "1", None])
    def test_version_must_be_strict_integer_one(self, tmp_path, monkeypatch, version):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path, version=version))
        assert verify_six_lens(tmp_path).passed is False

    @pytest.mark.parametrize(
        "value",
        [True, False, -1, 1.5, 0.0, "0", None],
    )
    def test_open_counts_must_be_nonnegative_strict_integers(self, tmp_path, monkeypatch, value):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        data["lenses"]["L1"]["open"]["P1"] = value
        _write_credential(tmp_path, data)
        assert verify_six_lens(tmp_path).passed is False

    def test_nonzero_open_count_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        data["lenses"]["L1"]["open"]["P2"] = 1
        _write_credential(tmp_path, data)
        assert verify_six_lens(tmp_path).passed is False

    def test_non_pass_verdict_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        data["lenses"]["L1"]["verdict"] = "fail"
        _write_credential(tmp_path, data)
        assert verify_six_lens(tmp_path).passed is False

    def test_missing_lens_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        del data["lenses"]["L6"]
        _write_credential(tmp_path, data)
        assert verify_six_lens(tmp_path).passed is False

    def test_extra_lens_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        data["lenses"]["L7"] = dict(data["lenses"]["L1"], reviewer="extra", report="extra")
        _write_credential(tmp_path, data)
        assert verify_six_lens(tmp_path).passed is False

    @pytest.mark.parametrize("where", ["top", "lens", "open"])
    def test_extra_or_missing_keys_fail(self, tmp_path, monkeypatch, where):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        if where == "top":
            data["extra"] = 1
        elif where == "lens":
            data["lenses"]["L1"]["extra"] = 1
        else:
            del data["lenses"]["L1"]["open"]["P3"]
        _write_credential(tmp_path, data)
        assert verify_six_lens(tmp_path).passed is False

    def test_open_extra_key_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        data["lenses"]["L1"]["open"]["P4"] = 0
        _write_credential(tmp_path, data)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "open must contain exactly" in result.reason

    @pytest.mark.parametrize("field", ["reviewer", "report"])
    def test_blank_reviewer_or_report_fails(self, tmp_path, monkeypatch, field):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        data["lenses"]["L1"][field] = "   "
        _write_credential(tmp_path, data)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "non-empty" in result.reason

    def test_non_git_directory_fails(self, tmp_path):
        from code_forge.six_lens import verify_six_lens

        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "not a git repository" in result.reason

    @pytest.mark.parametrize("field", ["base", "tree"], ids=["base", "tree"])
    @pytest.mark.parametrize(
        "value",
        ["abc", "A" * 40, "g" * 40],
        ids=["short", "uppercase", "non-hex"],
    )
    def test_malformed_hash_fails(self, tmp_path, monkeypatch, field, value):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        data[field] = value
        _write_credential(tmp_path, data)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        expected = "full commit hash" if field == "base" else "full tree hash"
        assert expected in result.reason

    def test_directory_credential_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        git_dir = Path(_git(tmp_path, "rev-parse", "--absolute-git-dir"))
        (git_dir / CREDENTIAL_NAME).mkdir()
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "regular file" in result.reason

    def test_exact_size_boundary_passes(self, tmp_path, monkeypatch):
        from code_forge.six_lens import MAX_CREDENTIAL_BYTES, verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        valid = json.dumps(_credential(tmp_path)).encode("utf-8")
        raw = valid + b" " * (MAX_CREDENTIAL_BYTES - len(valid))
        assert len(raw) == MAX_CREDENTIAL_BYTES
        _write_credential(tmp_path, None, raw=raw)
        assert verify_six_lens(tmp_path).passed is True

    def test_symlink_credential_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        git_dir = Path(_git(tmp_path, "rev-parse", "--absolute-git-dir"))
        real = tmp_path / "real.json"
        real.write_text(json.dumps(_credential(tmp_path)), encoding="utf-8")
        (git_dir / CREDENTIAL_NAME).symlink_to(real)
        assert verify_six_lens(tmp_path).passed is False

    def test_oversized_credential_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import MAX_CREDENTIAL_BYTES, verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        valid = json.dumps(_credential(tmp_path)).encode("utf-8")
        raw = valid + b" " * (MAX_CREDENTIAL_BYTES + 1 - len(valid))
        assert len(raw) == MAX_CREDENTIAL_BYTES + 1
        _write_credential(tmp_path, None, raw=raw)
        assert verify_six_lens(tmp_path).passed is False

    def test_no_head_baseline_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        for name in tuple(os.environ):
            if name.startswith("GIT_"):
                monkeypatch.delenv(name)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        tmp_path.mkdir(exist_ok=True)
        _git(tmp_path, "init", "-q", "--template=")
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        _git(tmp_path, "add", "a.py")
        data = {
            "version": 1,
            "base": "0" * 40,
            "tree": _git(tmp_path, "write-tree"),
            "lenses": _lenses(),
        }
        _write_credential(tmp_path, data)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "HEAD" in result.reason

    def test_unmerged_index_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        branch = _git(tmp_path, "branch", "--show-current")
        _git(tmp_path, "commit", "-q", "-m", "ours")
        _git(tmp_path, "checkout", "-q", "-b", "other", "HEAD~1")
        (tmp_path / "base.py").write_text("x = 3\n", encoding="utf-8")
        _git(tmp_path, "add", "base.py")
        _git(tmp_path, "commit", "-q", "-m", "theirs")
        _git(tmp_path, "checkout", "-q", branch)
        merge = subprocess.run(
            ["git", "merge", "other"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert merge.returncode != 0
        data = {
            "version": 1,
            "base": _git(tmp_path, "rev-parse", "HEAD"),
            "tree": "0" * 40,
            "lenses": _lenses(),
        }
        _write_credential(tmp_path, data)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "unmerged" in result.reason

    def test_write_tree_os_error_is_diagnosed(self, tmp_path, monkeypatch):
        from code_forge import six_lens

        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path))
        with patch.object(six_lens, "write_tree", side_effect=OSError("disk down")):
            result = six_lens.verify_six_lens(tmp_path)
        assert result.passed is False
        assert "staged tree unavailable: disk down" in result.reason

    def test_recursion_error_is_rejected(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        raw = b'{"a":' + b"[" * 5000 + b"]" * 5000 + b"}"
        _write_credential(tmp_path, None, raw=raw)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "strict JSON" in result.reason

    def test_lone_surrogate_is_rejected(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        valid = json.dumps(_credential(tmp_path))
        raw = valid.replace('"report": "lens 1 report\\n"', '"report": "\\ud800"', 1).encode("utf-8")
        _write_credential(tmp_path, None, raw=raw)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "Unicode" in result.reason

    def test_duplicate_key_error_does_not_echo_key(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        valid = json.dumps(_credential(tmp_path))
        # An invented property name tests diagnostic redaction, not secret storage.
        duplicate_name = "fixture-duplicate-property-marker"
        raw = valid.replace(
            '{"version": 1,',
            '{"version": 1, "%s": 1, "%s": 2,' % (duplicate_name, duplicate_name),
            1,
        ).encode("utf-8")
        assert raw.count(duplicate_name.encode("utf-8")) == 2
        _write_credential(tmp_path, None, raw=raw)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "duplicate JSON key" in result.reason
        assert duplicate_name not in result.reason

    @pytest.mark.parametrize("field", ["reviewer", "report"])
    def test_whitespace_only_duplicate_fails(self, tmp_path, monkeypatch, field):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        data = _credential(tmp_path)
        if field == "reviewer":
            data["lenses"]["L2"]["reviewer"] = " %s " % data["lenses"]["L1"]["reviewer"]
        else:
            duplicate = " %s " % data["lenses"]["L1"]["report"]
            data["lenses"]["L2"]["report"] = duplicate
            data["lenses"]["L2"]["sha256"] = hashlib.sha256(duplicate.encode("utf-8")).hexdigest()
        _write_credential(tmp_path, data)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert field in result.reason

    def test_hard_link_credential_fails(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        git_dir = Path(_git(tmp_path, "rev-parse", "--absolute-git-dir"))
        real = tmp_path / "real.json"
        real.write_text(json.dumps(_credential(tmp_path)), encoding="utf-8")
        os.link(real, git_dir / CREDENTIAL_NAME)
        result = verify_six_lens(tmp_path)
        assert result.passed is False
        assert "hard link" in result.reason

    def test_fifo_credential_fails_without_blocking(self, tmp_path, monkeypatch):
        from code_forge.six_lens import verify_six_lens

        _init_repo(tmp_path, monkeypatch)
        git_dir = Path(_git(tmp_path, "rev-parse", "--absolute-git-dir"))
        os.mkfifo(git_dir / CREDENTIAL_NAME)
        result = []

        def run():
            result.append(verify_six_lens(tmp_path))

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(5)
        assert not worker.is_alive(), "verify_six_lens blocked on a FIFO credential"
        assert result and result[0].passed is False
        assert "regular file" in result[0].reason

    def test_credential_open_os_error_is_reported(self, tmp_path, monkeypatch):
        from code_forge import six_lens

        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path))
        real_open = os.open

        def fail_open(path, flags, *args, **kwargs):
            if Path(path).name == CREDENTIAL_NAME:
                raise OSError("denied")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(six_lens.os, "open", fail_open)
        result = six_lens.verify_six_lens(tmp_path)
        assert result.passed is False
        assert "unreadable" in result.reason
        assert "denied" in result.reason

    def test_credential_open_race_is_rejected(self, tmp_path, monkeypatch):
        from code_forge import six_lens

        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path))
        other = tmp_path / "other.json"
        other.write_text("{}", encoding="utf-8")
        real_open = os.open

        def swapped_open(path, flags, *args, **kwargs):
            if Path(path).name == CREDENTIAL_NAME:
                return real_open(other, os.O_RDONLY)
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(six_lens.os, "open", swapped_open)
        result = six_lens.verify_six_lens(tmp_path)
        assert result.passed is False
        assert "changed while opening" in result.reason

    def test_credential_fstat_race_is_rejected(self, tmp_path, monkeypatch):
        from code_forge import six_lens

        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path))
        real_fstat = os.fstat

        def swapped_fstat(fd):
            info = real_fstat(fd)
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_nlink=info.st_nlink,
                st_dev=info.st_dev,
                st_ino=info.st_ino + 1,
                st_size=info.st_size,
            )

        monkeypatch.setattr(six_lens.os, "fstat", swapped_fstat)
        result = six_lens.verify_six_lens(tmp_path)
        assert result.passed is False
        assert "changed while opening" in result.reason

    def test_credential_fstat_non_regular_race_is_rejected(self, tmp_path, monkeypatch):
        from code_forge import six_lens

        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path))
        real_fstat = os.fstat

        def swapped_fstat(fd):
            info = real_fstat(fd)
            return SimpleNamespace(
                st_mode=0o010000,
                st_nlink=info.st_nlink,
                st_dev=info.st_dev,
                st_ino=info.st_ino,
                st_size=info.st_size,
            )

        monkeypatch.setattr(six_lens.os, "fstat", swapped_fstat)
        result = six_lens.verify_six_lens(tmp_path)
        assert result.passed is False
        assert "regular file" in result.reason


class TestVerifySixLensCli:
    def test_valid_credential_exits_pass(self, tmp_path, monkeypatch):
        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path))
        code, out, err = _run_verify(monkeypatch, tmp_path, ["--six-lens", "--head", "INDEX"])
        assert code == EXIT_PASS
        assert "verify: PASS" in out
        assert err == ""

    def test_invalid_credential_exits_fail(self, tmp_path, monkeypatch):
        _init_repo(tmp_path, monkeypatch)
        code, out, err = _run_verify(monkeypatch, tmp_path, ["--six-lens", "--head", "INDEX"])
        assert code == EXIT_FAIL
        assert "verify: FAIL" in out
        assert err == ""

    def test_quiet_suppresses_output(self, tmp_path, monkeypatch):
        _init_repo(tmp_path, monkeypatch)
        code, out, err = _run_verify(monkeypatch, tmp_path, ["--six-lens", "--head", "INDEX", "--quiet"])
        assert code == EXIT_FAIL
        assert out == ""
        assert err == ""

    def test_working_is_rejected(self, tmp_path, monkeypatch):
        _init_repo(tmp_path, monkeypatch)
        with patch("code_forge.verify.run_verify") as run_verify:
            code, _, err = _run_verify(monkeypatch, tmp_path, ["--six-lens"])
        assert code == EXIT_CLI_ERROR
        assert run_verify.called is False
        assert "INDEX" in err

    def test_required_cycles_is_rejected_not_ignored(self, tmp_path, monkeypatch):
        _init_repo(tmp_path, monkeypatch)
        _write_credential(tmp_path, _credential(tmp_path))
        with patch("code_forge.verify.run_verify") as run_verify:
            code, _, err = _run_verify(
                monkeypatch,
                tmp_path,
                ["--six-lens", "--head", "INDEX", "--required-cycles", "1"],
            )
        assert code == EXIT_CLI_ERROR
        assert run_verify.called is False
        assert "required-cycles" in err


class TestReviewPolicyConfig:
    @pytest.mark.parametrize("value", ["forge", "six-lens", "either"])
    def test_valid_policies(self, value):
        from code_forge.review_policy import validate_review_policy

        assert validate_review_policy(value) == value

    def test_default_policy_is_forge(self):
        from code_forge.review_policy import review_policy_from_config

        assert review_policy_from_config({}) == "forge"

    @pytest.mark.parametrize("value", [None, "", "FORGE", "six_lens", "both", True, 1, [], {}])
    def test_invalid_policies_rejected(self, value):
        from code_forge.review_policy import validate_review_policy

        with pytest.raises(ValueError):
            validate_review_policy(value)

    def test_gate_config_rejects_explicit_null_policy(self, tmp_path):
        from code_forge.gate_check import load_gate_config

        gate = tmp_path / "gate.yaml"
        gate.write_text("test:\n  command: [pytest, -q]\nreview_policy: null\n", encoding="utf-8")
        with pytest.raises(ValueError, match="review_policy"):
            load_gate_config(gate)

    def test_install_rejects_invalid_policy_without_writing_hook(self, tmp_path, monkeypatch):
        from code_forge.install_hooks import run_install_hooks

        _init_repo(tmp_path, monkeypatch)
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(
            "test:\n  command: [pytest, -q]\nreview_policy: bogus\n", encoding="utf-8"
        )
        stderr = io.StringIO()
        rc = run_install_hooks(args=None, env={}, cwd=tmp_path, stdout=io.StringIO(), stderr=stderr)
        assert rc == EXIT_FAIL
        assert "review_policy" in stderr.getvalue()
        assert "presubmit" not in stderr.getvalue()
        assert not (tmp_path / ".git" / "hooks" / "pre-commit").exists()

    def test_review_policy_from_config_rejects_invalid_value(self):
        from code_forge.review_policy import review_policy_from_config

        with pytest.raises(ValueError, match="review_policy"):
            review_policy_from_config({"review_policy": "bogus"})

    def test_collect_hook_inputs_rejects_non_forge_policy(self, tmp_path, monkeypatch):
        from code_forge import install_hooks as hooks

        _init_repo(tmp_path, monkeypatch)
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(
            "test:\n  command: [pytest, -q]\nreview_policy: six-lens\n", encoding="utf-8"
        )
        with pytest.raises(ValueError, match="run_install_hooks"):
            hooks.collect_hook_inputs(tmp_path)

    @pytest.mark.parametrize("policy", ["forge", "six-lens", "either"])
    def test_collect_hook_config_reports_policy(self, tmp_path, policy):
        from code_forge import install_hooks as hooks

        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(
            "test:\n  command: [pytest, -q]\nreview_policy: %s\n" % policy, encoding="utf-8"
        )
        assert hooks.collect_hook_config(tmp_path).review_policy == policy

    def test_install_presubmit_error_keeps_original_message(self, tmp_path, monkeypatch):
        from code_forge.install_hooks import run_install_hooks

        _init_repo(tmp_path, monkeypatch)
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(
            "test:\n  command: [pytest, -q]\npresubmit:\n  - command: [ruff]\n",
            encoding="utf-8",
        )
        stderr = io.StringIO()
        rc = run_install_hooks(args=None, env={}, cwd=tmp_path, stdout=io.StringIO(), stderr=stderr)
        assert rc == EXIT_FAIL
        assert "gate.yaml presubmit config invalid:" in stderr.getvalue()

    @pytest.mark.parametrize(
        "setting",
        [
            "mutation_command: [echo, ok]",
            "mutation_timeout_seconds: true",
            "mutation_baseline_timeout_seconds: 0",
            "mutation_skip_globs: tests/**",
            "mutation_include_globs: tests/**",
            "mutation_max_children: 0",
            "mutation_memory_limit_mb: 0",
        ],
        ids=[
            "new-command",
            "existing-timeout",
            "baseline-timeout",
            "skip-globs",
            "include-globs",
            "max-children",
            "memory-limit",
        ],
    )
    def test_install_mutation_config_error_is_not_mislabeled(self, tmp_path, monkeypatch, setting):
        from code_forge.install_hooks import run_install_hooks

        _init_repo(tmp_path, monkeypatch)
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(
            "test:\n  command: [pytest, -q]\n  " + setting + "\n",
            encoding="utf-8",
        )
        stderr = io.StringIO()
        rc = run_install_hooks(args=None, env={}, cwd=tmp_path, stdout=io.StringIO(), stderr=stderr)
        assert rc == EXIT_FAIL
        assert "gate.yaml mutation test config invalid:" in stderr.getvalue()
        assert "presubmit config invalid" not in stderr.getvalue()

    @pytest.mark.parametrize(
        "document",
        [
            "test:\n  command: [pytest, -q]\n  timeout_seconds: true\n",
            "test:\n  command: []\n",
            "test:\n  command: [pytest, -q]\n  env: []\n",
            "test:\n  command: [pytest, -q]\n  cwd: []\n",
            "test:\n  command: [pytest, -q]\n  source_patterns: tests/**\n",
            "test:\n  command: [pytest, -q]\n  also_copy: scripts/\n",
        ],
        ids=[
            "bad-timeout",
            "empty-command",
            "bad-env",
            "bad-cwd",
            "bad-source-patterns",
            "bad-also-copy",
        ],
    )
    def test_install_test_timeout_error_is_not_mislabeled(self, tmp_path, monkeypatch, document):
        from code_forge.install_hooks import run_install_hooks

        _init_repo(tmp_path, monkeypatch)
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(document, encoding="utf-8")
        stderr = io.StringIO()
        rc = run_install_hooks(args=None, env={}, cwd=tmp_path, stdout=io.StringIO(), stderr=stderr)
        assert rc == EXIT_FAIL
        assert "gate.yaml test config invalid:" in stderr.getvalue()
        assert "presubmit config invalid" not in stderr.getvalue()

    @pytest.mark.parametrize(
        "document",
        ["test: []\n", "review_policy: forge\n", "test:\n  timeout_seconds: 60\n"],
        ids=["non-mapping-test", "missing-test", "missing-command"],
    )
    def test_install_missing_or_malformed_test_section_is_not_mislabeled(
        self, tmp_path, monkeypatch, document
    ):
        from code_forge.install_hooks import run_install_hooks

        _init_repo(tmp_path, monkeypatch)
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(document, encoding="utf-8")
        stderr = io.StringIO()
        rc = run_install_hooks(args=None, env={}, cwd=tmp_path, stdout=io.StringIO(), stderr=stderr)
        assert rc == EXIT_FAIL
        assert "gate.yaml test config invalid:" in stderr.getvalue()
        assert "presubmit config invalid" not in stderr.getvalue()

    def test_install_top_level_error_is_not_mislabeled(self, tmp_path, monkeypatch):
        from code_forge.install_hooks import run_install_hooks

        _init_repo(tmp_path, monkeypatch)
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(
            "test:\n  command: [pytest, -q]\nnon_ascii: unicode\n",
            encoding="utf-8",
        )
        stderr = io.StringIO()
        rc = run_install_hooks(args=None, env={}, cwd=tmp_path, stdout=io.StringIO(), stderr=stderr)
        assert rc == EXIT_FAIL
        assert "gate.yaml config invalid:" in stderr.getvalue()
        assert "presubmit config invalid" not in stderr.getvalue()

    @pytest.mark.parametrize(
        "document",
        ["- just-a-list\n", "just-a-string\n", ""],
        ids=["list", "scalar", "empty"],
    )
    def test_install_non_mapping_root_is_general_error(self, tmp_path, monkeypatch, document):
        from code_forge.install_hooks import run_install_hooks

        _init_repo(tmp_path, monkeypatch)
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(document, encoding="utf-8")
        stderr = io.StringIO()
        rc = run_install_hooks(args=None, env={}, cwd=tmp_path, stdout=io.StringIO(), stderr=stderr)
        assert rc == EXIT_FAIL
        assert "gate.yaml config invalid:" in stderr.getvalue()
        assert "root must be a mapping" in stderr.getvalue()
        assert "test config invalid" not in stderr.getvalue()

    def test_install_bakes_policy_and_doctor_detects_drift(self, tmp_path, monkeypatch):
        from code_forge import install_hooks as hooks
        from code_forge.doctor import _check_hook_drift

        _init_repo(tmp_path, monkeypatch)
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        gate_path = gate_dir / "gate.yaml"
        gate_path.write_text("test:\n  command: [pytest, -q]\nreview_policy: forge\n", encoding="utf-8")
        monkeypatch.setattr(
            hooks,
            "_resolve_forge_invocation",
            lambda: hooks._ForgeInvocationResolution("/fixture/code-forge gate-check", "primary_ok", ""),
        )
        rc = hooks.run_install_hooks(
            args=None, env={}, cwd=tmp_path, stdout=io.StringIO(), stderr=io.StringIO()
        )
        assert rc == EXIT_PASS
        hook = tmp_path / ".git" / "hooks" / "pre-commit"
        assert "verify --head INDEX" in hook.read_text(encoding="utf-8")
        assert "verify --six-lens" not in hook.read_text(encoding="utf-8")
        assert [ok for ok, _ in _check_hook_drift(tmp_path)] == [True, True]

        gate_path.write_text(
            "test:\n  command: [pytest, -q]\nreview_policy: six-lens\n", encoding="utf-8"
        )
        drift = _check_hook_drift(tmp_path)
        by_hook = {msg.split(":")[0]: ok for ok, msg in drift}
        assert by_hook["pre-commit"] is False
        assert by_hook["commit-msg"] is True

        stderr = io.StringIO()
        stdout = io.StringIO()
        from types import SimpleNamespace

        rc = hooks.run_install_hooks(args=None, env={}, cwd=tmp_path, stdout=stdout, stderr=stderr)
        assert rc == EXIT_PASS
        assert "verify --six-lens --head INDEX" in hook.read_text(encoding="utf-8")
        assert "code-forge review" not in stderr.getvalue()
        assert "review_policy=six-lens" in stderr.getvalue()
        assert [ok for ok, _ in _check_hook_drift(tmp_path)] == [True, True]

        gate_path.write_text("test:\n  command: [pytest, -q]\nreview_policy: either\n", encoding="utf-8")
        drift = _check_hook_drift(tmp_path)
        by_hook = {msg.split(":")[0]: ok for ok, msg in drift}
        assert by_hook["pre-commit"] is False
        assert by_hook["commit-msg"] is True

        stderr = io.StringIO()
        rc = hooks.run_install_hooks(
            args=None, env={}, cwd=tmp_path, stdout=io.StringIO(), stderr=stderr
        )
        assert rc == EXIT_PASS
        hook_text = hook.read_text(encoding="utf-8")
        assert "verify --six-lens --head INDEX" in hook_text
        assert (
            hook_text.index("verify --six-lens --head INDEX")
            < hook_text.index("verify --head INDEX")
            < hook_text.index(" review \\")
        )
        assert "review_policy=either" in stderr.getvalue()
        assert "passing six-lens credential or a full Forge review" in stderr.getvalue()
        assert [ok for ok, _ in _check_hook_drift(tmp_path)] == [True, True]

        quiet_stderr = io.StringIO()
        rc = hooks.run_install_hooks(
            args=SimpleNamespace(quiet=True),
            env={},
            cwd=tmp_path,
            stdout=io.StringIO(),
            stderr=quiet_stderr,
        )
        assert rc == EXIT_PASS
        assert quiet_stderr.getvalue() == ""

        gate_path.write_text(
            "test:\n  command: [pytest, -q]\nreview_policy: invalid\n", encoding="utf-8"
        )
        drift = _check_hook_drift(tmp_path)
        assert any(ok is False and "cannot regenerate" in msg for ok, msg in drift)


class TestHookPolicyGeneration:
    def test_default_hook_bytes_match_forge_policy(self):
        from code_forge.install_hooks import generate_hook_content

        default = generate_hook_content("/usr/bin/code-forge gate-check", None)
        explicit = generate_hook_content("/usr/bin/code-forge gate-check", None, review_policy="forge")
        assert default == explicit
        expected_attestation = (
            "# code-forge receipt attestation check (skipped for declared-class commits)\n"
            'if [ -z "$_FORGE_DECLARED" ]; then\n'
            "    VERIFY_OUT=$(/usr/bin/code-forge verify --head INDEX 2>&1) || {\n"
            '        echo "$VERIFY_OUT" >&2\n'
            "        exit 1\n"
            "    }\n"
            "fi\n\n"
        )
        assert default.count(expected_attestation) == 1
        assert "verify --head INDEX" in default
        assert "verify --six-lens" not in default
        assert "review \\" in default

    def test_six_lens_hook_skips_llm_review(self):
        from code_forge.install_hooks import generate_hook_content

        content = generate_hook_content("/usr/bin/code-forge gate-check", None, review_policy="six-lens")
        assert "verify --six-lens --head INDEX" in content
        assert "verify --head INDEX" not in content
        assert " review \\" not in content
        assert "gate-check" in content
        assert "_forge_check_staged_identity" in content

    def test_either_hook_orders_six_lens_before_fallback(self):
        from code_forge.install_hooks import generate_hook_content

        content = generate_hook_content("/usr/bin/code-forge gate-check", None, review_policy="either")
        six = content.index("verify --six-lens --head INDEX")
        fallback = content.index("verify --head INDEX")
        review = content.index(" review \\")
        assert six < fallback < review
        assert '\n_FORGE_SIX_LENS_FALLBACK=\nif [ -z "$_FORGE_DECLARED" ]; then\n' in content
        assert 'if [ -n "$_FORGE_SIX_LENS_FALLBACK" ]; then\n' in content

    def test_invalid_policy_rejected_by_generator(self):
        from code_forge.install_hooks import generate_hook_content

        with pytest.raises(ValueError):
            generate_hook_content("/usr/bin/code-forge gate-check", None, review_policy="bogus")


def _write_hook_stub(
    bin_dir: Path,
    log_path: Path,
    *,
    six_lens_rc: int,
    verify_rc: int,
    mutation_rc: int = 0,
    review_rc: int = 0,
    gate_rc: int = 0,
) -> None:
    bin_dir.mkdir()
    stub = bin_dir / "code-forge"
    stub.write_text(
        "#!/bin/sh\n"
        'printf "%%s\\n" "$*" >> "%s"\n'
        'case "$1" in\n'
        "  verify)\n"
        '    case "$*" in\n'
        "      *--six-lens*)\n"
        '        [ %d -eq 0 ] || echo "six-lens-verify-failed" >&2\n'
        "        exit %d ;;\n"
        "      *)\n"
        '        [ %d -eq 0 ] || echo "forge-verify-failed" >&2\n'
        "        exit %d ;;\n"
        "    esac\n"
        "    ;;\n"
        "  mutation-check) exit %d ;;\n"
        "  review) exit %d ;;\n"
        "  gate-check) exit %d ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n"
        % (
            log_path,
            six_lens_rc,
            six_lens_rc,
            verify_rc,
            verify_rc,
            mutation_rc,
            review_rc,
            gate_rc,
        ),
        encoding="utf-8",
    )
    stub.chmod(0o755)


def _run_generated_hook(
    tmp_path: Path,
    monkeypatch,
    policy: str,
    six_lens_rc: int,
    verify_rc: int,
    *,
    extra_env=None,
    mutation_rc: int = 0,
    review_rc: int = 0,
    gate_rc: int = 0,
    chain_fails: bool = False,
    presubmit_rc: int | None = None,
    presubmit_mutates: bool = False,
    staged_text: str | None = None,
) -> tuple[int, list[str], str]:
    from code_forge.install_hooks import generate_hook_content

    _init_repo(tmp_path, monkeypatch)
    if staged_text is not None:
        (tmp_path / "base.py").write_text(staged_text, encoding="utf-8")
        _git(tmp_path, "add", "base.py")
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "calls.log"
    _write_hook_stub(
        bin_dir,
        log_path,
        six_lens_rc=six_lens_rc,
        verify_rc=verify_rc,
        mutation_rc=mutation_rc,
        review_rc=review_rc,
        gate_rc=gate_rc,
    )
    presubmit_entries = None
    if presubmit_rc is not None or presubmit_mutates:
        script = bin_dir / "presubmit-probe"
        lines = ["#!/bin/sh", f'printf "presubmit-probe\\n" >> "{log_path}"']
        if presubmit_mutates:
            lines += ["printf 'y = 2\\n' > staged_later.py", "git add staged_later.py"]
        lines.append("exit %d" % (presubmit_rc or 0))
        script.write_text("\n".join(lines) + "\n", encoding="utf-8")
        script.chmod(0o755)
        presubmit_entries = [
            {
                "command": ["presubmit-probe"],
                "applies_to": "*.py",
                "on": "diff",
                "applies_to_grep": "^.*\\.py$",
            }
        ]
    chain_path = None
    if chain_fails:
        chain_path = tmp_path / "chain-hook"
        chain_path.write_text(
            f'#!/bin/sh\nprintf "chain-hook\\n" >> "{log_path}"\nexit 1\n',
            encoding="utf-8",
        )
        chain_path.chmod(0o755)
    content = generate_hook_content(
        str(bin_dir / "code-forge gate-check"),
        chain_path,
        presubmit_entries=presubmit_entries,
        review_policy=policy,
    )
    hook = tmp_path / "pre-commit"
    hook.write_text(content, encoding="utf-8")
    hook.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        [str(hook)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    return result.returncode, calls, result.stderr


class TestHookExecutionTrace:
    def test_six_lens_success_skips_verify_and_review(self, tmp_path, monkeypatch):
        rc, calls, _ = _run_generated_hook(tmp_path, monkeypatch, "six-lens", 0, 1)
        assert rc == 0
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert not any(c.startswith("verify --head INDEX") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        assert any(c.startswith("mutation-check --head INDEX") for c in calls)
        assert any(c.startswith("gate-check") for c in calls)

    def test_six_lens_failure_blocks_without_review(self, tmp_path, monkeypatch):
        rc, calls, _ = _run_generated_hook(tmp_path, monkeypatch, "six-lens", 1, 0)
        assert rc == 1
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert not any(c.startswith("verify --head INDEX") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        assert not any(c.startswith("gate-check") for c in calls)

    def test_either_six_lens_success_skips_fallback(self, tmp_path, monkeypatch):
        rc, calls, _ = _run_generated_hook(tmp_path, monkeypatch, "either", 0, 0)
        assert rc == 0
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert not any(c.startswith("verify --head INDEX") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        assert any(c.startswith("gate-check") for c in calls)

    def test_either_failure_falls_back_to_verify_and_review(self, tmp_path, monkeypatch):
        rc, calls, _ = _run_generated_hook(tmp_path, monkeypatch, "either", 1, 0)
        assert rc == 0
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert any(c.startswith("verify --head INDEX") for c in calls)
        assert any(c.startswith("review") for c in calls)
        assert any(c.startswith("gate-check") for c in calls)

    def test_either_both_fail_blocks(self, tmp_path, monkeypatch):
        rc, calls, stderr = _run_generated_hook(tmp_path, monkeypatch, "either", 1, 1)
        assert rc == 1
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert any(c.startswith("verify --head INDEX") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        assert not any(c.startswith("gate-check") for c in calls)
        assert "six-lens-verify-failed" in stderr
        assert "forge-verify-failed" in stderr

    @pytest.mark.parametrize("policy", ["six-lens", "either"], ids=["six-lens", "either"])
    @pytest.mark.parametrize("stage", ["mutation", "chain", "gate"], ids=["mutation", "chain", "gate"])
    def test_six_lens_pass_blocks_later_stage_failures(self, tmp_path, monkeypatch, policy, stage):
        kwargs = {}
        if stage == "mutation":
            kwargs["mutation_rc"] = 1
        elif stage == "chain":
            kwargs["chain_fails"] = True
        else:
            kwargs["gate_rc"] = 1
        rc, calls, _ = _run_generated_hook(tmp_path, monkeypatch, policy, 0, 1, **kwargs)
        assert rc == 1
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert not any(c.startswith("verify --head INDEX") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        if stage == "mutation":
            assert any(c.startswith("mutation-check --head INDEX") for c in calls)
            assert not any(c.startswith("chain-hook") for c in calls)
            assert not any(c.startswith("gate-check") for c in calls)
        elif stage == "chain":
            assert any(c.startswith("chain-hook") for c in calls)
            assert not any(c.startswith("gate-check") for c in calls)
        else:
            assert any(c.startswith("gate-check") for c in calls)

    def test_either_fallback_review_failure_blocks(self, tmp_path, monkeypatch):
        rc, calls, _ = _run_generated_hook(tmp_path, monkeypatch, "either", 1, 0, review_rc=1)
        assert rc == 1
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert any(c.startswith("verify --head INDEX") for c in calls)
        assert any(c.startswith("review") for c in calls)
        assert not any(c.startswith("gate-check") for c in calls)

    @pytest.mark.parametrize("stage", ["mutation", "chain", "gate"], ids=["mutation", "chain", "gate"])
    def test_either_fallback_blocks_later_stage_failures(self, tmp_path, monkeypatch, stage):
        kwargs = {}
        if stage == "mutation":
            kwargs["mutation_rc"] = 1
        elif stage == "chain":
            kwargs["chain_fails"] = True
        else:
            kwargs["gate_rc"] = 1
        rc, calls, _ = _run_generated_hook(tmp_path, monkeypatch, "either", 1, 0, **kwargs)
        assert rc == 1
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert any(c.startswith("verify --head INDEX") for c in calls)
        if stage == "mutation":
            assert any(c.startswith("mutation-check --head INDEX") for c in calls)
            assert not any(c.startswith("review") for c in calls)
            assert not any(c.startswith("chain-hook") for c in calls)
            assert not any(c.startswith("gate-check") for c in calls)
        elif stage == "chain":
            assert any(c.startswith("review") for c in calls)
            assert any(c.startswith("chain-hook") for c in calls)
            assert not any(c.startswith("gate-check") for c in calls)
        else:
            assert any(c.startswith("review") for c in calls)
            assert any(c.startswith("gate-check") for c in calls)

    def test_six_lens_pass_runs_presubmit_and_blocks_on_failure(self, tmp_path, monkeypatch):
        rc, calls, _ = _run_generated_hook(tmp_path, monkeypatch, "six-lens", 0, 1, presubmit_rc=0)
        assert rc == 0
        assert any(c.startswith("presubmit-probe") for c in calls)
        rc, calls, _ = _run_generated_hook(
            tmp_path / "fail", monkeypatch, "six-lens", 0, 1, presubmit_rc=1
        )
        assert rc == 1
        assert any(c.startswith("presubmit-probe") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        assert not any(c.startswith("gate-check") for c in calls)

    def test_declared_class_skips_six_lens_attestation(self, tmp_path, monkeypatch):
        rc, calls, _ = _run_generated_hook(
            tmp_path,
            monkeypatch,
            "six-lens",
            1,
            1,
            extra_env={"FORGE_COMMIT_CLASS": "docs"},
            presubmit_rc=0,
        )
        assert rc == 0
        assert any(c.startswith("presubmit-probe") for c in calls)
        assert any(c.startswith("mutation-check --head INDEX") for c in calls)
        assert not any(c.startswith("verify") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        assert not any(c.startswith("gate-check") for c in calls)

    @pytest.mark.parametrize(
        ("staged_text", "expected_error"),
        [
            (
                "x = 1  # " + "del" + "ve" + " deeper\n",
                "AI vocabulary detected in staged diff",
            ),
            (
                "x = 1  # plain comment \u2014 with dash\n",
                "non-ASCII characters in staged diff",
            ),
        ],
        ids=["ai-vocab", "non-ascii"],
    )
    def test_six_lens_pass_still_runs_text_checks(
        self, tmp_path, monkeypatch, staged_text, expected_error
    ):
        rc, calls, stderr = _run_generated_hook(
            tmp_path, monkeypatch, "six-lens", 0, 1, staged_text=staged_text
        )
        assert rc == 1
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert expected_error in stderr
        assert not any(c.startswith("mutation-check") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        assert not any(c.startswith("gate-check") for c in calls)

    def test_six_lens_pass_blocks_staged_identity_change(self, tmp_path, monkeypatch):
        rc, calls, stderr = _run_generated_hook(
            tmp_path, monkeypatch, "six-lens", 0, 1, presubmit_mutates=True
        )
        assert rc == 1
        assert any(c.startswith("presubmit-probe") for c in calls)
        assert not any(c.startswith("mutation-check") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        assert not any(c.startswith("gate-check") for c in calls)
        assert "HEAD or index changed during pre-commit" in stderr

    @pytest.mark.parametrize("policy", ["six-lens", "either"], ids=["six-lens", "either"])
    def test_environment_cannot_forge_six_lens_pass(self, tmp_path, monkeypatch, policy):
        rc, calls, _ = _run_generated_hook(
            tmp_path,
            monkeypatch,
            policy,
            0,
            0,
            review_rc=1,
            extra_env={
                "FORGE_SIX_LENS": "1",
                "FORGE_SIX_LENS_PASS": "1",
                "FORGE_ALLOW_NO_BACKEND": "1",
                "_FORGE_SIX_LENS_FALLBACK": "1",
            },
        )
        assert rc == 0
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert not any(c.startswith("verify --head INDEX") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        assert any(c.startswith("gate-check") for c in calls)

    @pytest.mark.parametrize("policy", ["six-lens", "either"], ids=["six-lens", "either"])
    def test_environment_cannot_forge_six_lens_failure(self, tmp_path, monkeypatch, policy):
        rc, calls, _ = _run_generated_hook(
            tmp_path,
            monkeypatch,
            policy,
            1,
            1,
            extra_env={
                "FORGE_SIX_LENS": "1",
                "FORGE_SIX_LENS_PASS": "1",
                "FORGE_ALLOW_NO_BACKEND": "1",
                "_FORGE_SIX_LENS_FALLBACK": "1",
            },
        )
        assert rc == 1
        assert any(c.startswith("verify --six-lens --head INDEX") for c in calls)
        assert not any(c.startswith("review") for c in calls)
        assert not any(c.startswith("gate-check") for c in calls)

    def test_environment_cannot_forge_either_fallback_review(self, tmp_path, monkeypatch):
        rc, calls, _ = _run_generated_hook(
            tmp_path,
            monkeypatch,
            "either",
            1,
            0,
            review_rc=1,
            extra_env={
                "FORGE_SIX_LENS": "1",
                "FORGE_SIX_LENS_PASS": "1",
                "FORGE_ALLOW_NO_BACKEND": "1",
                "_FORGE_SIX_LENS_FALLBACK": "1",
            },
        )
        assert rc == 1
        assert any(c.startswith("verify --head INDEX") for c in calls)
        assert any(c.startswith("review") for c in calls)
        assert not any(c.startswith("gate-check") for c in calls)
