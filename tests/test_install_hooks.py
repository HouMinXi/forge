# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Tests for the install-hooks subcommand."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_forge.exit_codes import EXIT_FAIL, EXIT_PASS
from code_forge.install_hooks import (
    _build_planning_leak_guard,
    _build_review_block,
    check_hooks_path_override,
    generate_hook_content,
    resolve_forge_path,
    resolve_hooks_dir,
    run_install_hooks,
)

# ---------------------------------------------------------------------------
# Shared test fixtures (module-level constants used by TestPresubmitRunner
# and TestBuiltinD12Check)
# ---------------------------------------------------------------------------

_ENTRY_DIFF = {
    "command": ["ruff", "check", "--select=E,W"],
    "applies_to": "*.py",
    "on": "diff",
    "applies_to_grep": "^.*\\.py$",
}
_ENTRY_PATCH = {
    "command": ["scripts/lint.sh"],
    "applies_to": "*.c",
    "on": "patch",
    "applies_to_grep": "^.*\\.c$",
}
_ENTRY_WHEN_EXISTS = {
    "command": ["scripts/checkpatch.pl", "--strict"],
    "applies_to": "*.c",
    "on": "diff",
    "applies_to_grep": "^.*\\.c$",
    "when_exists": "scripts/checkpatch.pl",
}


class TestInstallHookFresh:
    """Hook installation in a fresh repo (no existing hook)."""

    def test_creates_pre_commit_hook(self, tmp_path, monkeypatch):
        """Hook file exists after install."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        # Setup a git repo
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        # Run install-hooks
        result = run_install_hooks(
            args=None,
            env={},
            cwd=tmp_path,
            stdout=None,
            stderr=None,
        )

        assert result == EXIT_PASS
        # Resolve hooks dir to check
        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        hook_path = hooks_dir / "pre-commit"
        assert hook_path.exists()

    def test_hook_is_executable(self, tmp_path, monkeypatch):
        """Hook file has executable bit set."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        run_install_hooks(args=None, env={}, cwd=tmp_path)

        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        hook_path = hooks_dir / "pre-commit"

        # Check file mode includes execute bit
        mode = os.stat(hook_path).st_mode
        assert mode & 0o111  # Any execute bit set

    def test_hook_contains_gate_check(self, tmp_path, monkeypatch):
        """Hook content includes 'gate-check'."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        run_install_hooks(args=None, env={}, cwd=tmp_path)

        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        hook_path = hooks_dir / "pre-commit"

        content = hook_path.read_text()
        assert "gate-check" in content

    def test_absolute_forge_path(self, tmp_path, monkeypatch):
        """Hook contains absolute path, not bare 'code-forge'."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        run_install_hooks(args=None, env={}, cwd=tmp_path)

        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        hook_path = hooks_dir / "pre-commit"

        content = hook_path.read_text()
        # Absolute path contains "/" (POSIX) or has sys.executable
        # We check that the line with gate-check has a path separator
        for line in content.split("\n"):
            if "gate-check" in line and not line.strip().startswith("#"):
                assert "/" in line  # Absolute path contains /
                break


class TestInstallHookChain:
    """Backup + chain when existing hook present."""

    def test_existing_hook_backed_up(self, tmp_path, monkeypatch):
        """Existing hook is backed up to pre-commit.code-forge-backup."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        # Create existing hook
        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook_path = hooks_dir / "pre-commit"
        hook_path.write_text("#!/bin/sh\necho existing\n")
        hook_path.chmod(0o755)

        # Install forge hook
        run_install_hooks(args=None, env={}, cwd=tmp_path)

        backup_path = hooks_dir / "pre-commit.code-forge-backup"
        assert backup_path.exists()
        assert "echo existing" in backup_path.read_text()

    def test_chain_calls_backup_first(self, tmp_path, monkeypatch):
        """New hook calls backup before forge gate-check."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        # Create existing hook
        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook_path = hooks_dir / "pre-commit"
        hook_path.write_text("#!/bin/sh\necho existing\n")
        hook_path.chmod(0o755)

        # Install forge hook
        run_install_hooks(args=None, env={}, cwd=tmp_path)

        content = hook_path.read_text()
        backup_path = hooks_dir / "pre-commit.code-forge-backup"
        assert str(backup_path) in content
        # Backup call should appear before gate-check
        backup_line = -1
        gate_line = -1
        for i, line in enumerate(content.split("\n")):
            if str(backup_path) in line and not line.strip().startswith("#"):
                backup_line = i
            if "gate-check" in line and not line.strip().startswith("#"):
                gate_line = i
        assert backup_line < gate_line

    def test_backup_preserved_on_reinstall(self, tmp_path, monkeypatch):
        """Re-install does not overwrite existing backup."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        hooks_dir.mkdir(parents=True, exist_ok=True)

        # First install with existing hook
        hook_path = hooks_dir / "pre-commit"
        hook_path.write_text("#!/bin/sh\necho original\n")
        hook_path.chmod(0o755)
        assert run_install_hooks(args=None, env={}, cwd=tmp_path) == EXIT_PASS

        backup_path = hooks_dir / "pre-commit.code-forge-backup"
        assert "echo original" in backup_path.read_text()

        # Second install (over forge hook)
        assert run_install_hooks(args=None, env={}, cwd=tmp_path) == EXIT_PASS

        # Backup should still contain original content
        assert "echo original" in backup_path.read_text()

    @staticmethod
    def _repo_with_two_hooks(tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent), prepend=os.pathsep)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        hooks = tmp_path / ".git" / "hooks"
        for name in ("pre-commit", "commit-msg"):
            hook = hooks / name
            hook.write_text(f"#!/bin/sh\nprintf '%s\\n' {name} >> hook-calls\n")
            hook.chmod(0o700)
        stub = tmp_path / "forge-stub"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o700)
        monkeypatch.setattr("code_forge.install_hooks.resolve_forge_path", lambda: str(stub))
        return hooks

    def test_reinstall_runs_both_existing_hook_chains(self, tmp_path, monkeypatch):
        hooks = self._repo_with_two_hooks(tmp_path, monkeypatch)
        p = tmp_path / "app.py"
        p.write_text("value = 1\n")
        subprocess.run(["git", "add", "--", "app.py"], cwd=tmp_path, check=True)
        message = tmp_path / "message"
        message.write_text("Update the app\n")
        assert run_install_hooks(cwd=tmp_path) == EXIT_PASS
        backups = {path: path.read_bytes() for path in hooks.glob("*.code-forge-backup")}
        assert len(backups) == 2
        assert run_install_hooks(cwd=tmp_path) == EXIT_PASS
        subprocess.run([hooks / "pre-commit"], cwd=tmp_path, check=True)
        subprocess.run([hooks / "commit-msg", message], cwd=tmp_path, check=True)
        assert (tmp_path / "hook-calls").read_text().splitlines() == ["pre-commit", "commit-msg"]
        assert all(path.read_bytes() == data for path, data in backups.items())

    @pytest.mark.parametrize("name", ["pre-commit", "commit-msg"])
    def test_first_install_refuses_nonexecutable_custom_hook(self, tmp_path, monkeypatch, capsys, name):
        hooks = self._repo_with_two_hooks(tmp_path, monkeypatch)
        (hooks / name).chmod(0o644)
        assert not list(hooks.glob("*.code-forge-backup"))
        before = {p.name: (p.read_bytes(), p.stat().st_mode) for p in hooks.iterdir()}

        assert run_install_hooks(cwd=tmp_path) == EXIT_FAIL

        assert f"{name}: existing custom hook is not executable" in capsys.readouterr().err
        assert {p.name: (p.read_bytes(), p.stat().st_mode) for p in hooks.iterdir()} == before

    @pytest.mark.parametrize("ambiguity", ["orphaned-backup", "missing-backup", "custom-with-backup"])
    def test_reinstall_preflights_both_hooks_before_writing(
        self, tmp_path, monkeypatch, capsys, ambiguity
    ):
        hooks = self._repo_with_two_hooks(tmp_path, monkeypatch)
        assert run_install_hooks(cwd=tmp_path) == EXIT_PASS
        commit_msg = hooks / "commit-msg"
        backup = hooks / "commit-msg.code-forge-backup"
        if ambiguity == "orphaned-backup":
            commit_msg.write_text(commit_msg.read_text().replace(f'"{backup}" "$1" || exit 1\n', ""))
            assert backup.name not in commit_msg.read_text()
        elif ambiguity == "missing-backup":
            backup.unlink()
        else:
            commit_msg.write_text("#!/bin/sh\nexit 0\n")
        before = {p.name: (p.read_bytes(), p.stat().st_mode) for p in hooks.iterdir()}
        assert run_install_hooks(cwd=tmp_path) == EXIT_FAIL
        assert "commit-msg" in capsys.readouterr().err
        assert {p.name: (p.read_bytes(), p.stat().st_mode) for p in hooks.iterdir()} == before


class TestNonForgeHookWithBackup:
    """Block when backup exists and hook_path is non-forge (ambiguous state)."""

    def test_non_forge_hook_with_backup_blocks(self, tmp_path, monkeypatch):
        """Returns FAIL when backup exists and hook is not forge-generated."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        import io

        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        hooks_dir.mkdir(parents=True, exist_ok=True)

        # Manually create both: an existing backup and a non-forge hook
        backup_path = hooks_dir / "pre-commit.code-forge-backup"
        backup_path.write_text("#!/bin/sh\necho old-backup\n")
        hook_path = hooks_dir / "pre-commit"
        hook_path.write_text("#!/bin/sh\necho manual-hook\n")

        stderr = io.StringIO()
        result = run_install_hooks(
            args=None,
            env={},
            cwd=tmp_path,
            stdout=None,
            stderr=stderr,
        )
        assert result == EXIT_FAIL
        assert "error" in stderr.getvalue().lower()
        # Manual hook content is NOT lost (hook_path still has it)
        assert "manual-hook" in hook_path.read_text()
        # Backup is NOT overwritten
        assert "old-backup" in backup_path.read_text()


class TestHooksPathAbort:
    """Abort when core.hooksPath is set."""

    def test_hooks_path_set_aborts(self, tmp_path, monkeypatch):
        """Returns FAIL when core.hooksPath is set."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )
        subprocess.run(
            ["git", "config", "core.hooksPath", "/custom/hooks"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        result = run_install_hooks(args=None, env={}, cwd=tmp_path)

        assert result == EXIT_FAIL

    def test_hooks_path_unset_succeeds(self, tmp_path, monkeypatch):
        """Returns PASS when core.hooksPath is not set."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        result = run_install_hooks(args=None, env={}, cwd=tmp_path)

        assert result == EXIT_PASS


class TestHooksDirResolution:
    """Hooks directory resolution via git rev-parse."""

    def test_resolves_via_git_rev_parse(self, tmp_path, monkeypatch):
        """Uses git rev-parse --git-path hooks."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        # Mock run_cmd to verify it's called correctly
        real_run = subprocess.run
        calls = []

        def mock_run(*args, **kwargs):
            calls.append((args, kwargs))
            return real_run(*args, **kwargs)

        hooks_dir = resolve_hooks_dir(tmp_path, run_cmd=mock_run)

        # Check that git rev-parse --git-path hooks was called
        assert any("git" in str(call[0]) and "--git-path" in str(call[0]) for call in calls)
        assert hooks_dir.exists()

    def test_not_git_repo_fails(self, tmp_path, monkeypatch):
        """Raises RuntimeError outside git repo."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        with pytest.raises(RuntimeError, match="Not in a git repository"):
            resolve_hooks_dir(tmp_path)


class TestInstallHookIntegration:
    """Full install cycle integration test."""

    def test_full_install_cycle(self, tmp_path, monkeypatch):
        """Init repo, install, verify hook works."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        # Install hook
        result = run_install_hooks(args=None, env={}, cwd=tmp_path)
        assert result == EXIT_PASS

        # Verify hook file
        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        hook_path = hooks_dir / "pre-commit"

        assert hook_path.exists()
        content = hook_path.read_text()
        assert "#!/bin/sh" in content
        assert "gate-check" in content
        assert os.access(hook_path, os.X_OK)


class TestHelperFunctions:
    """Unit tests for individual helper functions."""

    def test_check_hooks_path_override_set(self, tmp_path, monkeypatch):
        """Returns value when core.hooksPath is set."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )
        subprocess.run(
            ["git", "config", "core.hooksPath", "/custom/hooks"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        result = check_hooks_path_override(tmp_path)
        assert result == "/custom/hooks"

    def test_check_hooks_path_override_unset(self, tmp_path, monkeypatch):
        """Returns None when core.hooksPath is not set."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        result = check_hooks_path_override(tmp_path)
        assert result is None

    def test_resolve_forge_path_returns_absolute(self):
        """resolve_forge_path returns absolute path."""
        path = resolve_forge_path()
        assert "/" in path  # Contains path separator
        assert "gate-check" in path

    def test_generate_hook_content_no_chain(self):
        """Hook content without chain."""
        content = generate_hook_content("/usr/bin/code-forge gate-check", None)
        assert "#!/bin/sh" in content
        assert "/usr/bin/code-forge gate-check" in content
        assert "Chained" not in content

    def test_generate_hook_content_with_chain(self):
        """Hook content with chain."""
        chain = Path("/hooks/pre-commit.code-forge-backup")
        content = generate_hook_content("/usr/bin/code-forge gate-check", chain)
        assert "#!/bin/sh" in content
        assert "/usr/bin/code-forge gate-check" in content
        assert str(chain) in content
        assert "Chained" in content


class TestIdempotency:
    """Idempotent re-install over code-forge hook."""

    def test_reinstall_over_forge_hook_skips_backup(self, tmp_path, monkeypatch):
        """Re-installing over forge hook does not create backup."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        # First install
        run_install_hooks(args=None, env={}, cwd=tmp_path)

        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        backup_path = hooks_dir / "pre-commit.code-forge-backup"

        # Backup should NOT exist (no existing hook before first install)
        assert not backup_path.exists()

        # Second install (over forge hook)
        run_install_hooks(args=None, env={}, cwd=tmp_path)

        # Backup should STILL not exist (idempotent)
        assert not backup_path.exists()


class TestQuietFlag:
    """quiet flag suppresses informational output."""

    def test_quiet_suppresses_info(self, tmp_path, monkeypatch):
        """args.quiet=True suppresses installed-at message."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        import types

        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        import io

        stderr = io.StringIO()
        args = types.SimpleNamespace(quiet=True)
        result = run_install_hooks(
            args=args,
            env={},
            cwd=tmp_path,
            stdout=None,
            stderr=stderr,
        )
        assert result == EXIT_PASS
        # With quiet=True, no informational output
        assert stderr.getvalue() == ""

    def test_no_quiet_shows_info(self, tmp_path, monkeypatch):
        """Without quiet, installed-at message appears."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

        import io

        stderr = io.StringIO()
        result = run_install_hooks(
            args=None,
            env={},
            cwd=tmp_path,
            stdout=None,
            stderr=stderr,
        )
        assert result == EXIT_PASS
        assert "pre-commit hook installed" in stderr.getvalue()


class TestHookAttestation:
    """Hook content includes attestation check."""

    def test_includes_attestation_check(self):
        """Hook content includes code-forge verify call."""
        content = generate_hook_content("/usr/bin/code-forge gate-check", None)
        assert "code-forge verify" in content

    def test_attestation_before_gate_check(self):
        """Attestation check appears before gate-check."""
        content = generate_hook_content("/usr/bin/code-forge gate-check", None)
        lines = content.split("\n")
        verify_line = -1
        gate_line = -1
        for i, line in enumerate(lines):
            if "code-forge verify" in line and not line.strip().startswith("#"):
                verify_line = i
            if "gate-check" in line and not line.strip().startswith("#"):
                gate_line = i
        assert verify_line != -1, "verify not found"
        assert gate_line != -1, "gate-check not found"
        assert verify_line < gate_line

    def test_attestation_with_chain(self):
        """Attestation check also present when chaining."""
        chain = Path("/hooks/pre-commit.code-forge-backup")
        content = generate_hook_content("/usr/bin/code-forge gate-check", chain)
        assert "code-forge verify" in content


class TestResolveForgeLiveness:
    """Test 11-14: resolve_forge_path liveness check."""

    def test_forge_passes_version_check(self):
        """Test 11: code-forge binary passes --version -> uses the binary path."""
        from unittest.mock import MagicMock, patch

        mock_which = MagicMock(return_value="/usr/bin/code-forge")
        mock_run = MagicMock(
            return_value=subprocess.CompletedProcess(
                args=["/usr/bin/code-forge", "--version"],
                returncode=0,
                stdout="code-forge 2.0.0a1\n",
                stderr="",
            )
        )

        with patch("code_forge.install_hooks.shutil.which", mock_which):
            with patch("code_forge.install_hooks.subprocess.run", mock_run):
                with patch("code_forge.install_hooks.os.access", return_value=True):
                    path = resolve_forge_path()
                assert "/usr/bin/code-forge" in path
                assert "gate-check" in path

    def test_forge_fails_version_check_fallback(self):
        """Test 12: code-forge binary fails --version -> falls back to sys.executable."""
        from unittest.mock import MagicMock, patch

        mock_which = MagicMock(return_value="/usr/bin/code-forge")
        mock_run = MagicMock(
            return_value=subprocess.CompletedProcess(
                args=["/usr/bin/code-forge", "--version"],
                returncode=1,
                stdout="",
                stderr="error",
            )
        )

        with patch("code_forge.install_hooks.shutil.which", mock_which):
            with patch("code_forge.install_hooks.subprocess.run", mock_run):
                path = resolve_forge_path()
                assert sys.executable in path or "-m code_forge" in path

    def test_forge_version_oserror_fallback(self):
        """OSError from --version falls back instead of aborting install."""
        from unittest.mock import MagicMock, patch

        mock_which = MagicMock(return_value="/usr/bin/code-forge")

        def side_effect(*args, **kwargs):
            raise OSError("Exec format error")

        mock_run = MagicMock(side_effect=side_effect)

        with (
            patch("code_forge.install_hooks.shutil.which", mock_which),
            patch("code_forge.install_hooks.subprocess.run", mock_run),
            patch("code_forge.install_hooks.os.access", return_value=True),
        ):
            path = resolve_forge_path()
            assert sys.executable in path or "-m code_forge" in path

    def test_forge_version_times_out_fallback(self):
        """Test 13: code-forge --version times out -> falls back to sys.executable."""
        from unittest.mock import MagicMock, patch

        mock_which = MagicMock(return_value="/usr/bin/code-forge")

        def side_effect(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=1)

        mock_run = MagicMock(side_effect=side_effect)

        with patch("code_forge.install_hooks.shutil.which", mock_which):
            with patch("code_forge.install_hooks.subprocess.run", mock_run):
                path = resolve_forge_path()
                assert sys.executable in path or "-m code_forge" in path

    def test_forge_version_invalid_output_fallback(self):
        """Test 14: code-forge --version stdout does not start with "code-forge " -> fallback."""
        from unittest.mock import MagicMock, patch

        mock_which = MagicMock(return_value="/usr/bin/code-forge")
        mock_run = MagicMock(
            return_value=subprocess.CompletedProcess(
                args=["/usr/bin/code-forge", "--version"],
                returncode=0,
                stdout="invalid output\n",
                stderr="",
            )
        )

        with patch("code_forge.install_hooks.shutil.which", mock_which):
            with patch("code_forge.install_hooks.subprocess.run", mock_run):
                path = resolve_forge_path()
                assert sys.executable in path or "-m code_forge" in path


class TestPresubmitRunner:
    """Task 1: presubmit runner block in generate_hook_content."""

    def test_no_entries_no_presubmit_block(self):
        """generate_hook_content with presubmit_entries=[] produces no presubmit block."""
        content = generate_hook_content("/usr/bin/code-forge gate-check", None, presubmit_entries=[])
        assert "code-forge: presubmit" not in content

    def test_none_entries_no_presubmit_block(self):
        """generate_hook_content with presubmit_entries=None produces no presubmit block."""
        content = generate_hook_content("/usr/bin/code-forge gate-check", None, presubmit_entries=None)
        assert "code-forge: presubmit" not in content

    def test_on_diff_pipes_git_diff_cached(self):
        """on=diff entry pipes git diff --cached to command."""
        content = generate_hook_content(
            "/usr/bin/code-forge gate-check",
            None,
            presubmit_entries=[_ENTRY_DIFF],
        )
        assert "git diff --cached" in content
        assert "ruff" in content

    def test_on_patch_pipes_git_diff_cached(self):
        """on=patch entry also pipes git diff --cached to command."""
        content = generate_hook_content(
            "/usr/bin/code-forge gate-check",
            None,
            presubmit_entries=[_ENTRY_PATCH],
        )
        assert "git diff --cached" in content
        assert "scripts/lint.sh" in content

    def test_unexpected_on_raises_value_error(self):
        """generate_hook_content raises ValueError for unexpected on value."""
        bad_entry = {
            "command": ["foo"],
            "applies_to": "*.py",
            "on": "message",
            "applies_to_grep": "^.*\\.py$",
        }
        with pytest.raises(ValueError, match="on"):
            generate_hook_content(
                "/usr/bin/code-forge gate-check",
                None,
                presubmit_entries=[bad_entry],
            )

    def test_presubmit_block_after_carveout(self):
        """Presubmit block appears after carveout block (non-code commits exit first)."""
        content = generate_hook_content(
            "/usr/bin/code-forge gate-check",
            None,
            presubmit_entries=[_ENTRY_DIFF],
        )
        lines = content.split("\n")
        carveout_line = -1
        presubmit_line = -1
        for i, line in enumerate(lines):
            if "skipping verify (non-code commit)" in line:
                carveout_line = i
            if "code-forge: presubmit" in line and presubmit_line == -1:
                presubmit_line = i
        assert carveout_line != -1, "carveout block not found"
        assert presubmit_line != -1, "presubmit block not found"
        assert carveout_line < presubmit_line

    def test_presubmit_block_before_gate_check(self):
        """Presubmit block appears before gate-check."""
        content = generate_hook_content(
            "/usr/bin/code-forge gate-check",
            None,
            presubmit_entries=[_ENTRY_DIFF],
        )
        lines = content.split("\n")
        presubmit_line = -1
        gate_line = -1
        for i, line in enumerate(lines):
            if "code-forge: presubmit" in line and presubmit_line == -1:
                presubmit_line = i
            if line.startswith("/usr/bin/code-forge gate-check ") and gate_line == -1:
                gate_line = i
        assert presubmit_line != -1, "presubmit block not found"
        assert gate_line != -1, "gate-check not found"
        assert presubmit_line < gate_line

    def test_no_match_files_literal_in_hook(self):
        """Generated hook never contains the literal '$_MATCH_FILES' substring."""
        content = generate_hook_content(
            "/usr/bin/code-forge gate-check",
            None,
            presubmit_entries=[_ENTRY_DIFF],
        )
        assert "$_MATCH_FILES" not in content

    def test_command_existence_check_both_forms(self):
        """Generated hook checks command existence with both command -v AND [ -x ]."""
        content = generate_hook_content(
            "/usr/bin/code-forge gate-check",
            None,
            presubmit_entries=[_ENTRY_DIFF],
        )
        assert "command -v" in content
        assert "[ -x" in content

    def test_when_exists_wraps_in_guard(self):
        """Presubmit entry with when_exists wraps block in if-exists guard."""
        content = generate_hook_content(
            "/usr/bin/code-forge gate-check",
            None,
            presubmit_entries=[_ENTRY_WHEN_EXISTS],
        )
        assert "scripts/checkpatch.pl" in content
        # when_exists guard: [ -e "path" ]
        assert '[ -e "scripts/checkpatch.pl"' in content

    def test_applies_to_filters_staged_files(self):
        """Presubmit entry with applies_to filters staged files via grep."""
        content = generate_hook_content(
            "/usr/bin/code-forge gate-check",
            None,
            presubmit_entries=[_ENTRY_DIFF],
        )
        # applies_to_grep value must appear in generated shell
        assert "^.*\\.py$" in content
        # _MATCH variable used to filter
        assert "_MATCH" in content

    def test_run_install_hooks_reads_presubmit_from_gate_yaml(self, tmp_path, monkeypatch):
        """run_install_hooks reads presubmit from gate.yaml and passes to generate_hook_content."""
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent), prepend=os.pathsep)
        subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True)

        forge_dir = tmp_path / ".code-forge"
        forge_dir.mkdir()
        gate_yaml = forge_dir / "gate.yaml"
        gate_yaml.write_text(
            "test:\n"
            "  command: [pytest, -q]\n"
            "presubmit:\n"
            "  - command: [ruff, check]\n"
            "    applies_to: '*.py'\n"
            "    'on': diff\n"
        )

        result = run_install_hooks(args=None, env={}, cwd=tmp_path)
        assert result == EXIT_PASS

        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        content = (hooks_dir / "pre-commit").read_text()
        assert "ruff" in content

    def test_run_install_hooks_no_gate_yaml_no_presubmit(self, tmp_path, monkeypatch):
        """run_install_hooks with no gate.yaml generates hook with no presubmit block."""
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent), prepend=os.pathsep)
        subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True)

        result = run_install_hooks(args=None, env={}, cwd=tmp_path)
        assert result == EXIT_PASS

        hooks_result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = tmp_path / hooks_result.stdout.strip()
        content = (hooks_dir / "pre-commit").read_text()
        assert "presubmit FAILED" not in content

    def test_run_install_hooks_malformed_presubmit_fails(self, tmp_path, monkeypatch):
        """run_install_hooks with malformed presubmit returns EXIT_FAIL (fail-fast)."""
        import io as _io

        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent), prepend=os.pathsep)
        subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True)

        forge_dir = tmp_path / ".code-forge"
        forge_dir.mkdir()
        gate_yaml = forge_dir / "gate.yaml"
        # Missing 'on' field -- should fail validation
        gate_yaml.write_text(
            "test:\n"
            "  command: [pytest, -q]\n"
            "presubmit:\n"
            "  - command: [ruff, check]\n"
            "    applies_to: '*.py'\n"
        )

        stderr_buf = _io.StringIO()
        result = run_install_hooks(args=None, env={}, cwd=tmp_path, stderr=stderr_buf)
        assert result == EXIT_FAIL


# ---------------------------------------------------------------------------
# TestBuiltinD12Check -- built-in non-ASCII + AI-vocab check
# ---------------------------------------------------------------------------


class TestBuiltinD12Check:
    """built-in staged-diff non-ASCII and AI-vocab checks."""

    def test_d12_block_present_no_presubmit_entries(self):
        """block is always emitted even when presubmit_entries is empty."""
        content = generate_hook_content("code-forge gate-check", None)
        assert "_NON_ASCII=" in content
        assert "_AI_VOCAB=" in content

    def test_d12_block_present_none_entries(self):
        """block is always emitted when presubmit_entries is None."""
        content = generate_hook_content("code-forge gate-check", None, presubmit_entries=None)
        assert "_NON_ASCII=" in content

    def test_d12_block_after_carveout(self):
        """block placed after carveout block (non-code commits skip )."""
        content = generate_hook_content("code-forge gate-check", None)
        lines = content.split("\n")
        carveout_line = next(i for i, line in enumerate(lines) if "skipping verify" in line)
        d12_line = next(i for i, line in enumerate(lines) if "_NON_ASCII=" in line)
        assert carveout_line < d12_line

    def test_d12_block_before_gate_check(self):
        """block placed before gate-check."""
        content = generate_hook_content("code-forge gate-check", None)
        lines = content.split("\n")
        d12_line = next(i for i, line in enumerate(lines) if "_NON_ASCII=" in line)
        gate_line = next(i for i, line in enumerate(lines) if line.startswith("code-forge gate-check "))
        assert d12_line < gate_line

    def _run_perl_pattern(self, mode, data):
        """Extract perl pattern from generated hook and run it on data."""
        import re as _re

        content = generate_hook_content("code-forge gate-check", None, non_ascii_mode=mode)
        m = _re.search(r"perl -ne 'print if /([^/]+)/'", content)
        assert m is not None, "perl pattern not found in hook"
        pattern = m.group(1)
        return subprocess.run(
            ["perl", "-ne", "print if /%s/" % pattern],
            input=data,
            capture_output=True,
        )

    def test_ai_smell_mode_em_dash_blocked(self):
        """ai-smell mode: em dash (U+2014) is matched."""
        em_dash = "text\u2014here\n".encode("utf-8")
        r = self._run_perl_pattern("ai-smell", em_dash)
        assert r.stdout != b"", "em dash should be matched in ai-smell mode"

    def test_ai_smell_mode_cjk_passes(self):
        """ai-smell mode: CJK character (U+4E2D) is NOT matched."""
        cjk = "\u4e2d\u6587\n".encode("utf-8")
        r = self._run_perl_pattern("ai-smell", cjk)
        assert r.stdout == b"", "CJK should pass in ai-smell mode"

    def test_strict_mode_cjk_blocked(self):
        """strict mode: CJK character (U+4E2D) is matched."""
        cjk = "\u4e2d\u6587\n".encode("utf-8")
        r = self._run_perl_pattern("strict", cjk)
        assert r.stdout != b"", "CJK should be matched in strict mode"

    def test_strict_mode_ascii_lf_not_blocked(self):
        """strict mode: plain ASCII with a trailing newline does NOT match.

        perl -ne keeps the line's trailing LF in $_ (unlike grep, which
        strips it); LF must stay in the allowed set or every added diff
        line -- which always ends in a newline -- would match.
        """
        ascii_lf = b"plain ascii line\n"
        r = self._run_perl_pattern("strict", ascii_lf)
        assert r.stdout == b"", "ASCII+LF must not match strict pattern"

    def test_strict_mode_gbk_blocked_empty_stderr(self):
        """strict mode: GBK bytes matched with zero stderr (byte-mode)."""
        gbk = b"gbk \xd6\xd0 line\n"
        r = self._run_perl_pattern("strict", gbk)
        assert r.stdout != b"", "GBK bytes should be matched in strict"
        assert r.stderr == b"", "byte-mode perl must not produce stderr"

    def test_ai_vocab_printf_prints_flagged_line_for_real(self):
        """The AI-vocab diagnostic prints the flagged line, not the text "%s".

        The echo/printf fragment for this branch is joined into the
        hook text with plain string concatenation -- no Python %
        formatting is ever applied to it -- so its printf format
        string must already be the single-percent '%s' shell needs.
        A leftover '%%s' makes shell's own printf treat %% as a
        literal percent, printing "%s" instead of the flagged line.
        """
        content = generate_hook_content("code-forge gate-check", None, non_ascii_mode="ai-smell")
        start = content.index("_AI_VOCAB=$(git diff")
        end = content.index("fi\n", start) + len("fi\n")
        fragment = content[start:end].replace("git diff --cached -U0", "printf '%s\\n' \"$STAGED\"")
        script = 'STAGED="+X = 1  # we delve deeper"\n' + fragment
        r = subprocess.run(["sh", "-c", script], capture_output=True)
        assert r.stderr == (
            b"code-forge: AI vocabulary detected in staged diff:\n+X = 1  # we delve deeper\n"
        ), "expected the flagged line on stderr, got %r" % r.stderr

    def test_run_install_hooks_installs_commit_msg(self, tmp_path, monkeypatch):
        """run_install_hooks installs BOTH pre-commit AND commit-msg hooks."""
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent), prepend=os.pathsep)
        subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True)
        result = run_install_hooks(args=None, env={}, cwd=tmp_path)
        assert result == EXIT_PASS
        hooks_dir = tmp_path / ".git" / "hooks"
        assert (hooks_dir / "pre-commit").exists()
        assert (hooks_dir / "commit-msg").exists()

    def test_commit_msg_hook_readable(self, tmp_path, monkeypatch):
        """commit-msg hook contains non-ASCII and AI-vocab checks."""
        from code_forge.install_hooks import generate_commit_msg_hook_content

        content = generate_commit_msg_hook_content(None, non_ascii_mode="ai-smell")
        assert "_MSG_FILE=" in content
        assert "_NON_ASCII=" in content
        assert "_AI_VOCAB=" in content
        assert "exit 1" in content

    def test_commit_msg_hook_no_carveout(self, tmp_path, monkeypatch):
        """commit-msg hook has no non-code carveout (checks ALL commits)."""
        from code_forge.install_hooks import generate_commit_msg_hook_content

        content = generate_commit_msg_hook_content(None)
        assert "skipping verify" not in content
        assert "NON_CODE" not in content


class TestClaudeWorktreeHook:
    """Tests for ensure_claude_worktree_hook: writes check_worktree.sh
    registration into .claude/settings.local.json."""

    def test_creates_settings_when_absent(self, tmp_path):
        """Creates settings.local.json with check_worktree entry when absent."""
        from code_forge.install_hooks import ensure_claude_worktree_hook

        ensure_claude_worktree_hook(tmp_path)
        settings_path = tmp_path / ".claude" / "settings.local.json"
        assert settings_path.exists()
        import json

        settings = json.loads(settings_path.read_text())
        pre_tool = settings["hooks"]["PreToolUse"]
        ew = next(e for e in pre_tool if e["matcher"] == "Edit|Write")
        commands = [h["command"] for h in ew["hooks"]]
        assert any("check_worktree.sh" in c for c in commands)

    def test_adds_to_existing_settings(self, tmp_path):
        """Adds check_worktree.sh to existing settings without clobbering them."""
        import json

        settings_path = tmp_path / ".claude" / "settings.local.json"
        settings_path.parent.mkdir(parents=True)
        existing = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Edit|Write",
                        "hooks": [{"type": "command", "command": "/other.sh", "timeout": 15}],
                    }
                ]
            }
        }
        settings_path.write_text(json.dumps(existing))
        from code_forge.install_hooks import ensure_claude_worktree_hook

        ensure_claude_worktree_hook(tmp_path)
        settings = json.loads(settings_path.read_text())
        ew = next(e for e in settings["hooks"]["PreToolUse"] if e["matcher"] == "Edit|Write")
        commands = [h["command"] for h in ew["hooks"]]
        assert any("check_worktree.sh" in c for c in commands)
        assert "/other.sh" in commands  # existing hook preserved

    def test_idempotent_on_rerun(self, tmp_path):
        """Running twice does not add duplicate check_worktree entries."""
        from code_forge.install_hooks import ensure_claude_worktree_hook

        ensure_claude_worktree_hook(tmp_path)
        ensure_claude_worktree_hook(tmp_path)
        import json

        settings = json.loads((tmp_path / ".claude" / "settings.local.json").read_text())
        ew = next(e for e in settings["hooks"]["PreToolUse"] if e["matcher"] == "Edit|Write")
        wt_entries = [h for h in ew["hooks"] if "check_worktree.sh" in h.get("command", "")]
        assert len(wt_entries) == 1

    def test_run_install_hooks_registers_worktree_hook(self, tmp_path, monkeypatch):
        """run_install_hooks writes check_worktree entry to settings.local.json."""
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent), prepend=os.pathsep)
        import subprocess as sp

        sp.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True)
        result = run_install_hooks(args=None, env={}, cwd=tmp_path)
        assert result == EXIT_PASS
        settings_path = tmp_path / ".claude" / "settings.local.json"
        assert settings_path.exists()
        import json

        settings = json.loads(settings_path.read_text())
        pre_tool = settings["hooks"]["PreToolUse"]
        ew = next(e for e in pre_tool if e["matcher"] == "Edit|Write")
        assert any("check_worktree.sh" in h.get("command", "") for h in ew["hooks"])


# ---------------------------------------------------------------------------
# Planning-leak guard, review block, and hook ordering tests
# ---------------------------------------------------------------------------


class TestPlanningLeakGuard:
    """Tests for _build_planning_leak_guard() and its integration."""

    def test_planning_leak_guard_block_content(self):
        """Guard block contains git diff, grep pattern, BLOCKED message, and exit 1."""
        block = _build_planning_leak_guard()
        assert "git diff --cached --no-relative --name-only" in block
        assert "grep -E" in block
        assert ".planning/" in block
        assert "CLAUDE" in block
        assert "code-forge: BLOCKED" in block
        assert "exit 1" in block

    def test_non_code_carveout_lists_staged_paths_from_the_root(self):
        """The carve-out asks git for repository-wide paths.

        Git runs a pre-commit hook at the worktree root, so a subdirectory
        commit already sees every path; the flag keeps the command correct when
        the hook body is run by hand from elsewhere, and matches the gate and
        mutation scans that share the same exposure.
        """
        content = generate_hook_content("code-forge gate-check", None)
        assert "diff --cached --no-relative --name-only" in content

    def test_planning_leak_guard_disabled_by_default(self):
        """Default generate_hook_content does NOT include the planning-leak guard."""
        content = generate_hook_content("code-forge gate-check", None)
        assert "planning-leak guard" not in content

    def test_planning_leak_guard_enabled(self):
        """planning_leak_guard=True emits the guard before the carveout."""
        content = generate_hook_content("code-forge gate-check", None, planning_leak_guard=True)
        assert "planning-leak guard" in content
        assert content.index("planning-leak") < content.index("carve-out")


class TestReviewBlock:
    """Tests for _build_review_block() and its integration."""

    def test_review_block_content(self):
        """Review block contains env var, review command, flags, and --quiet."""
        block = _build_review_block("code-forge gate-check")
        assert "FORGE_SKIP_WORKTREE_CHECK=1" in block
        assert '"$_FORGE" review' in block
        assert "command -v code-forge" in block
        assert "--baseline HEAD --head INDEX" in block
        assert "--max-total-rounds 2" in block
        assert "--quiet" in block

    def test_review_block_quoted_path_no_stray_quotes(self):
        """When forge_invocation contains shlex.quoted paths, cmd_name is clean."""
        import shlex

        invocation = shlex.quote("/usr/bin/code-forge") + " gate-check"
        block = _build_review_block(invocation)
        # cmd_name must not include surrounding single quotes
        assert "command -v code-forge" in block
        assert "command -v '" not in block

    def test_review_block_command_not_found_skips(self):
        """When code-forge binary is missing, the review block skips (no exit 1)."""
        block = _build_review_block("code-forge gate-check")
        assert "code-forge not found, skipping" in block
        # The not-found branch must NOT block the commit
        not_found_idx = block.index("code-forge not found")
        fi_idx = block.index("fi", not_found_idx)
        not_found_section = block[not_found_idx:fi_idx]
        assert "exit 1" not in not_found_section

    def test_review_block_fail_closed_tokens(self):
        """Generated hook contains fail-closed tokens (structural check).

        Behavioral coverage is in test_hook_failclosed.py (6 shell-execution
        tests). This test only verifies the generator emits the expected
        keywords -- not that the shell logic is correct.
        """
        block = _build_review_block("code-forge gate-check")
        assert "-eq 2" in block
        assert "-eq 5" in block
        assert "review skipped" in block
        assert "review delegated" in block
        assert "review FAILED" in block
        assert "FORGE_ALLOW_NO_BACKEND" in block
        assert block.count("exit 1") >= 3


class TestHookExecutionOrder:
    """Tests for the overall hook execution order."""

    def test_hook_execution_order(self):
        """Full hook ordering: leak, carve-out, attestation, mutation, review, then gate-check."""
        content = generate_hook_content("code-forge gate-check", None, planning_leak_guard=True)
        # Use specific anchors to avoid false matches
        idx_gitdir = content.index("git rev-parse --git-dir")
        idx_leak = content.index("planning-leak")
        idx_carveout = content.index("carve-out")
        idx_attest = content.index("attestation")
        idx_nonascii = content.index("non-ASCII")
        idx_review = content.index("command -v code-forge")
        assert '"$_FORGE" review' in content[idx_review:]
        # The INDEX review must not claim native measurement: the staged
        # snapshot is measured once by `mutation-check --head INDEX` above, and
        # a native INDEX review is refused outright ("INDEX source is
        # unsupported for native mutation review"). The hook therefore routes
        # the review through the non-native L2 path.
        assert "FORGE_INDEX_NON_NATIVE_L2=1" in content[idx_review:]
        idx_gate = content.index("\ncode-forge gate-check ")

        assert idx_gitdir < idx_leak < idx_carveout < idx_attest
        assert (
            idx_attest
            < idx_nonascii
            < content.index("mutation-check --head INDEX")
            < idx_review
            < idx_gate
        )

    def test_review_block_in_chained_hook(self):
        """In a chained hook, review appears before the chain call and gate-check."""
        content = generate_hook_content(
            "code-forge gate-check",
            Path("/backup/pre-commit"),
            planning_leak_guard=True,
        )
        idx_review = content.index("command -v code-forge")
        # Find the chain CALL line (quoted path with $@), not the comment header
        idx_chain = content.index('"/backup/pre-commit" "$@"')
        idx_gate = content.index("\ncode-forge gate-check ")

        assert idx_review < idx_chain < idx_gate


class TestAttestationOutputCapture:
    """The hook must capture verify output and replay it on failure,
    so the operator sees the reason (including the filename bf44af5 produces)
    without re-running anything. On PASS the hook must stay silent."""

    MARKER = "FORGE_INTEGRATION_MARKER_xyzzy"

    def _write_stub_forge(self, tmp_path, exit_code):
        """Create a stub code-forge: verify prints marker to stderr and
        exits with exit_code; all other subcommands succeed silently."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "code-forge"
        stub.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  verify)\n"
            "    echo '%s' >&2\n"
            "    exit %d\n"
            "    ;;\n"
            "  *) exit 0 ;;\n"
            "esac\n" % (self.MARKER, exit_code)
        )
        stub.chmod(0o755)
        return bin_dir

    def _setup_git_repo(self, tmp_path, monkeypatch):
        """Init a git repo in tmp_path so the hook's git-dir check passes."""
        monkeypatch.setenv(
            "GIT_CEILING_DIRECTORIES",
            str(tmp_path.parent),
            prepend=os.pathsep,
        )
        subprocess.run(
            ["git", "init"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )
        # Stage a dummy file so git diff --cached is non-empty
        (tmp_path / "dummy.py").write_text("x = 1\n")
        subprocess.run(
            ["git", "add", "dummy.py"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

    def test_fail_replays_verify_output(self, tmp_path, monkeypatch):
        """When verify fails, the operator sees the reason in the hook output."""
        self._setup_git_repo(tmp_path, monkeypatch)
        bin_dir = self._write_stub_forge(tmp_path, exit_code=1)
        content = generate_hook_content(str(bin_dir / "code-forge gate-check"), None)
        hook_path = tmp_path / "pre-commit"
        hook_path.write_text(content)
        hook_path.chmod(0o755)

        env = os.environ.copy()
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        result = subprocess.run(
            [str(hook_path)],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env=env,
        )
        assert result.returncode == 1
        assert self.MARKER in result.stderr

    def test_pass_is_silent(self, tmp_path, monkeypatch):
        """When verify passes, the hook produces no output."""
        self._setup_git_repo(tmp_path, monkeypatch)
        bin_dir = self._write_stub_forge(tmp_path, exit_code=0)
        content = generate_hook_content(str(bin_dir / "code-forge gate-check"), None)
        hook_path = tmp_path / "pre-commit"
        hook_path.write_text(content)
        hook_path.chmod(0o755)

        env = os.environ.copy()
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        result = subprocess.run(
            [str(hook_path)],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env=env,
        )
        assert result.returncode == 0
        assert self.MARKER not in result.stderr
        assert self.MARKER not in result.stdout

    def test_injection_restores_quiet(self, tmp_path, monkeypatch):
        """Bug injection: restoring --quiet 2>/dev/null at the definition
        causes the test to FAIL (marker not in output)."""
        self._setup_git_repo(tmp_path, monkeypatch)
        bin_dir = self._write_stub_forge(tmp_path, exit_code=1)
        # Inject the old broken mechanism into the generated content
        content = generate_hook_content(str(bin_dir / "code-forge gate-check"), None)
        current = f"VERIFY_OUT=$({bin_dir / 'code-forge'} verify --head INDEX 2>&1)"
        assert content.count(current) == 1
        content = content.replace(current, "code-forge verify --quiet 2>/dev/null")
        content = content.replace(
            '    echo "$VERIFY_OUT" >&2\n    exit 1\n',
            '    echo "code-forge: receipt verification failed.'
            ' See verify output above for details." >&2\n    exit 1\n',
        )
        hook_path = tmp_path / "pre-commit"
        hook_path.write_text(content)
        hook_path.chmod(0o755)

        env = os.environ.copy()
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        result = subprocess.run(
            [str(hook_path)],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env=env,
        )
        # With --quiet 2>/dev/null, the marker is suppressed
        assert self.MARKER not in result.stderr


class TestInvocationResolutionCompatibility:
    @pytest.mark.parametrize("fallback_ok", [False, True])
    @pytest.mark.parametrize("kind", ["timeout", "oserror", "subprocess", "exit", "invalid"])
    def test_failed_probe_preserves_exact_wrapper_contract(self, monkeypatch, kind, fallback_ok):
        from unittest.mock import Mock
        from code_forge import install_hooks as hooks

        primary, interpreter = "/fixture/forge", "/fixture/python"
        errors = {
            "timeout": subprocess.TimeoutExpired([primary, "--version"], 1),
            "oserror": OSError("exec format\nerror"),
            "subprocess": subprocess.SubprocessError("probe failure"),
        }
        logger = hooks.logging.getLogger("code_forge")
        monkeypatch.setattr(logger, "warning", Mock())
        monkeypatch.setattr(hooks.shutil, "which", lambda name: primary)
        monkeypatch.setattr(hooks.sys, "executable", interpreter)
        access = Mock(side_effect=lambda path, mode: path == primary or fallback_ok)
        monkeypatch.setattr(hooks.os, "access", access)
        run = Mock()
        if kind in errors:
            run.side_effect = errors[kind]
        else:
            run.return_value = subprocess.CompletedProcess(
                [primary, "--version"], 3 if kind == "exit" else 0, "invalid", "unused"
            )
        monkeypatch.setattr(hooks.subprocess, "run", run)
        if fallback_ok:
            assert resolve_forge_path() == interpreter + " -m code_forge gate-check"
        else:
            with pytest.raises(RuntimeError) as exc:
                resolve_forge_path()
            assert str(exc.value) == hooks._NO_FORGE_INVOCATION
        run.assert_called_once_with(
            [primary, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1,
            check=False,
        )
        assert [call.args for call in access.call_args_list] == [
            (primary, os.X_OK),
            (interpreter, os.X_OK),
        ]
        if kind == "timeout":
            logger.warning.assert_called_once_with(
                "code-forge at %s --version timed out; falling back to sys.executable", primary
            )
        elif kind in errors:
            logger.warning.assert_called_once_with(
                "code-forge at %s --version raised %s; falling back to sys.executable",
                primary,
                errors[kind],
            )
        else:
            logger.warning.assert_called_once_with(
                "code-forge at %s failed --version check; falling back to sys.executable", primary
            )
        run.reset_mock()
        resolution = hooks._resolve_forge_invocation()
        assert (
            resolution.status
            == {
                "timeout": "primary_timeout",
                "oserror": "primary_os_error",
                "subprocess": "primary_subprocess_error",
                "exit": "primary_exit_failure",
                "invalid": "primary_invalid_output",
            }[kind]
        )
        assert (resolution.invocation is not None) is fallback_ok
        assert "\n" not in resolution.detail

    def test_success_does_not_inspect_fallback(self, monkeypatch):
        from unittest.mock import Mock
        from code_forge import install_hooks as hooks

        primary = "/fixture directory/code-forge"
        monkeypatch.setattr(hooks.shutil, "which", lambda name: primary)
        access = Mock(
            side_effect=lambda path, mode: (
                True if path == primary else pytest.fail("successful primary accessed fallback")
            )
        )
        monkeypatch.setattr(hooks.os, "access", access)
        monkeypatch.setattr(
            hooks.subprocess,
            "run",
            Mock(
                return_value=subprocess.CompletedProcess(
                    [primary, "--version"], 0, "code-forge 2.0\n", ""
                )
            ),
        )
        assert resolve_forge_path() == "'/fixture directory/code-forge' gate-check"
        access.assert_called_once_with(primary, os.X_OK)

    @pytest.mark.parametrize("primary", [None, "/not-executable"])
    @pytest.mark.parametrize("interpreter", ["", "/fixture/python"])
    @pytest.mark.parametrize("fallback_ok", [False, True])
    def test_no_primary_is_not_a_failed_probe(self, monkeypatch, primary, interpreter, fallback_ok):
        from unittest.mock import Mock
        from code_forge import install_hooks as hooks

        monkeypatch.setattr(hooks.shutil, "which", lambda name: primary)
        monkeypatch.setattr(hooks.sys, "executable", interpreter)
        monkeypatch.setattr(hooks.os, "access", lambda path, mode: path == interpreter and fallback_ok)
        run = Mock(side_effect=AssertionError("no primary must not be probed"))
        monkeypatch.setattr(hooks.subprocess, "run", run)
        resolution = hooks._resolve_forge_invocation()
        usable = bool(interpreter) and fallback_ok
        assert resolution.status == ("fallback_no_primary" if usable else "no_usable_invocation")
        assert (resolution.invocation is not None) is usable
        run.assert_not_called()

    def test_unexpected_error_does_not_gain_fallback(self, monkeypatch):
        from unittest.mock import Mock
        from code_forge import install_hooks as hooks

        monkeypatch.setattr(hooks.shutil, "which", lambda name: "/fixture/forge")
        access = Mock(return_value=True)
        monkeypatch.setattr(hooks.os, "access", access)
        monkeypatch.setattr(hooks.subprocess, "run", Mock(side_effect=ValueError("unexpected")))
        with pytest.raises(ValueError, match="^unexpected$"):
            resolve_forge_path()
        assert access.call_count == 1

    def test_configuration_precedes_planning_and_resolution(self, monkeypatch, tmp_path):
        from code_forge import install_hooks as hooks

        events = []

        def config(path):
            events.append("config")
            return {}

        def planning(path):
            events.append("planning")
            return False

        def resolution():
            events.append("resolution")
            return "/fixture/forge gate-check"

        monkeypatch.setattr(hooks, "load_gate_config", config)
        monkeypatch.setattr(Path, "is_file", planning)
        monkeypatch.setattr(hooks, "resolve_forge_path", resolution)
        inputs = hooks.collect_hook_inputs(tmp_path)
        assert inputs.forge_invocation == "/fixture/forge gate-check"
        assert events == ["config", "planning", "resolution"]

    def test_doctor_detail_is_finite_without_changing_warning(self, monkeypatch):
        from unittest.mock import Mock
        from code_forge import install_hooks as hooks

        error = OSError("line\n" + "x" * 1000)
        logger = hooks.logging.getLogger("code_forge")
        monkeypatch.setattr(logger, "warning", Mock())
        monkeypatch.setattr(hooks.shutil, "which", lambda name: "/fixture/forge")
        monkeypatch.setattr(hooks.os, "access", lambda *args: True)
        monkeypatch.setattr(hooks.subprocess, "run", Mock(side_effect=error))
        resolution = hooks._resolve_forge_invocation()
        assert resolution.detail.startswith("PATH executable --version raised OSError: line ")
        assert len(resolution.detail) == 240
        assert resolution.detail.endswith("...")
        assert "\n" not in resolution.detail
        assert logger.warning.call_args.args[-1] is error


class TestHookInputCompatibility:
    def test_public_shape_and_field_order(self, monkeypatch, tmp_path):
        from code_forge import install_hooks as hooks

        invocation = "'/fixture bin/python' -m code_forge gate-check"
        monkeypatch.setattr(hooks, "load_gate_config", lambda path: {"non_ascii": "strict"})
        monkeypatch.setattr(hooks, "resolve_forge_path", lambda: invocation)
        inputs = hooks.collect_hook_inputs(tmp_path)
        assert hooks.HookInputs._fields == (
            "forge_invocation",
            "presubmit_entries",
            "non_ascii_mode",
            "planning_leak_guard",
            "review_policy",
        )
        assert tuple(inputs) == (invocation, None, "strict", False, "forge")

    def test_interpreter_path_quoting(self, monkeypatch):
        import shlex
        from code_forge import install_hooks as hooks

        interpreter = "/fixture bin/it's/python"
        monkeypatch.setattr(hooks.shutil, "which", lambda name: None)
        monkeypatch.setattr(hooks.sys, "executable", interpreter)
        access = []

        def is_executable(path, mode):
            access.append((path, mode))
            return path == interpreter and mode == os.X_OK

        monkeypatch.setattr(hooks.os, "access", is_executable)
        assert hooks.resolve_forge_path() == shlex.quote(interpreter) + " -m code_forge gate-check"
        assert access == [(interpreter, os.X_OK)]
