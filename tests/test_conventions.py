# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Tests for conventions.py -- D11 conventions-digest slot (Phase 15a).

Covers:
  - get_same_repo_digest / get_digest
  - _extract_python_public_names: async, top-level only, large file skip,
    venv/_SKIP_DIRS pruning, symlink prefix-collision rejection
"""

import errno
import os
import stat
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest


from code_forge.conventions import (
    _extract_python_public_names,
    get_digest,
    get_same_repo_digest,
)


class TestGetSameRepoDigest:
    def test_empty_on_no_python_files(self, tmp_path):
        assert get_same_repo_digest(tmp_path) == ""

    def test_extracts_public_names(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "example.py").write_text("def hello(): pass\nclass MyClass: pass\ndef _private(): pass\n")
        digest = get_same_repo_digest(tmp_path)
        assert "hello" in digest
        assert "MyClass" in digest
        assert "_private" not in digest

    def test_syntax_error_file_skipped(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "bad.py").write_text("def (\n")
        # must not raise
        result = get_same_repo_digest(tmp_path)
        assert result == ""

    def test_digest_empty_no_sources(self, tmp_path):
        assert get_same_repo_digest(tmp_path) == ""


class TestGetDigest:
    def test_get_digest_uses_parts_list(self, tmp_path):
        """get_digest must build via parts list and match get_same_repo_digest."""
        src = tmp_path / "src"
        src.mkdir()
        (src / "example.py").write_text("def hello(): pass\nclass MyClass: pass\n")
        assert get_digest(tmp_path) == get_same_repo_digest(tmp_path)

    def test_get_digest_returns_empty_for_nonexistent(self):
        result = get_digest(Path("/nonexistent_repo_path_xyz"))
        assert result == ""

    def test_same_repo_names_survive_missing_openat2(self, tmp_path, monkeypatch):
        from code_forge import conventions

        source = tmp_path / "src" / "api.py"
        source.parent.mkdir()
        source.write_text("def portable_name(): pass\n")
        monkeypatch.setattr(conventions, "_OPENAT2_SYSCALL_NUMBER", None)
        monkeypatch.setattr(conventions, "_SYSCALL", None)
        assert "portable_name" in get_same_repo_digest(tmp_path)

    def test_same_repo_names_survive_openat2_enosys(self, tmp_path, monkeypatch):
        from code_forge import conventions

        if conventions._OPENAT2_SYSCALL_NUMBER is None or conventions._SYSCALL is None:
            pytest.skip("requires openat2 dispatch")

        source = tmp_path / "src" / "api.py"
        source.parent.mkdir()
        source.write_text("def portable_name(): pass\n")

        def unavailable(*_args, **_kwargs):
            raise OSError(errno.ENOSYS, "openat2 unavailable")

        monkeypatch.setattr(conventions, "_openat2_beneath", unavailable)
        assert "portable_name" in get_same_repo_digest(tmp_path)

    def test_portable_names_without_search_only_flags(self, tmp_path, monkeypatch):
        from code_forge import conventions

        source = tmp_path / "src" / "api.py"
        source.parent.mkdir()
        source.write_text("def portable_name(): pass\n")
        monkeypatch.setattr(conventions, "_OPENAT2_SYSCALL_NUMBER", None)
        monkeypatch.setattr(conventions, "_SYSCALL", None)
        monkeypatch.delattr(os, "O_PATH", raising=False)
        monkeypatch.delattr(os, "O_SEARCH", raising=False)
        assert "portable_name" in get_same_repo_digest(tmp_path)

    def test_portable_component_walk_rejects_transient_outside_link(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        nested = root / "src" / "sub"
        nested.mkdir(parents=True)
        source = nested / "api.py"
        source.write_text("def inside_name(): pass\n")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "api.py").write_text("def outside_name(): pass\n")
        backup = root / "src" / "sub.saved"
        real_portable = conventions._openat_beneath_portable
        swaps = []

        def swap_before_components(directory_fd, relative, flags):
            if Path(relative).name == "api.py" and not swaps:
                nested.rename(backup)
                nested.symlink_to(outside, target_is_directory=True)
                try:
                    return real_portable(directory_fd, relative, flags)
                finally:
                    nested.unlink()
                    backup.rename(nested)
                    swaps.append(1)
            return real_portable(directory_fd, relative, flags)

        with monkeypatch.context() as patcher:
            patcher.setattr(conventions, "_OPENAT2_SYSCALL_NUMBER", None)
            patcher.setattr(conventions, "_SYSCALL", None)
            patcher.setattr(conventions, "_openat_beneath_portable", swap_before_components)
            assert conventions._read_regular_text(source, scan_root=root) is None
        assert swaps == [1]
        assert "inside_name" in get_same_repo_digest(root)

    @pytest.mark.parametrize("destination_name", ["outside", "repo-neighbor"])
    def test_portable_open_rejects_directory_moved_after_component_walk(
        self, tmp_path, monkeypatch, destination_name
    ):
        from code_forge import conventions

        root = tmp_path / "repo"
        nested = root / "src" / "sub"
        nested.mkdir(parents=True)
        source = nested / "api.py"
        source.write_text("def inside_name(): pass\n")
        moved = tmp_path / destination_name
        original_open = os.open
        swaps = []

        def move_before_leaf(path, flags, *args, **kwargs):
            if path == "api.py" and kwargs.get("dir_fd") is not None and not swaps:
                nested.rename(moved)
                (moved / "api.py").write_text("def outside_name(): pass\n")
                nested.mkdir()
                os.link(moved / "api.py", nested / "api.py")
                swaps.append(1)
            return original_open(path, flags, *args, **kwargs)

        try:
            with monkeypatch.context() as patcher:
                patcher.setattr(conventions, "_OPENAT2_SYSCALL_NUMBER", None)
                patcher.setattr(conventions, "_SYSCALL", None)
                patcher.setattr(os, "open", move_before_leaf)
                assert conventions._read_regular_text(source, scan_root=root) is None
        finally:
            if moved.exists():
                (nested / "api.py").unlink()
                nested.rmdir()
                (moved / "api.py").write_text("def inside_name(): pass\n")
                moved.rename(nested)
        assert swaps == [1]
        assert "inside_name" in get_same_repo_digest(root)

    def test_portable_open_rejects_root_moved_before_leaf_open(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        nested = root / "src" / "sub"
        nested.mkdir(parents=True)
        source = nested / "api.py"
        source.write_text("def inside_name(): pass\n")
        moved = tmp_path / "outside"
        original_open = os.open
        swaps = []

        def move_root_before_leaf(path, flags, *args, **kwargs):
            if path == "api.py" and kwargs.get("dir_fd") is not None and not swaps:
                root.rename(moved)
                (moved / "src" / "sub" / "api.py").write_text("def outside_name(): pass\n")
                swaps.append(1)
            return original_open(path, flags, *args, **kwargs)

        try:
            with monkeypatch.context() as patcher:
                patcher.setattr(conventions, "_OPENAT2_SYSCALL_NUMBER", None)
                patcher.setattr(conventions, "_SYSCALL", None)
                patcher.setattr(os, "open", move_root_before_leaf)
                assert conventions._read_regular_text(source, scan_root=root) is None
        finally:
            if moved.exists():
                (moved / "src" / "sub" / "api.py").write_text("def inside_name(): pass\n")
                moved.rename(root)
        assert swaps == [1]

    def test_portable_open_rejects_deleted_leaf_handle(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        source = root / "src" / "sub" / "api.py"
        source.parent.mkdir(parents=True)
        source.write_text("def deleted_name(): pass\n")
        original_open = os.open
        deletions = []

        def delete_after_open(path, flags, *args, **kwargs):
            fd = original_open(path, flags, *args, **kwargs)
            if path == "api.py" and kwargs.get("dir_fd") is not None and not deletions:
                source.unlink()
                source.parent.rmdir()
                deletions.append(1)
            return fd

        with monkeypatch.context() as patcher:
            patcher.setattr(conventions, "_OPENAT2_SYSCALL_NUMBER", None)
            patcher.setattr(conventions, "_SYSCALL", None)
            patcher.setattr(os, "open", delete_after_open)
            assert conventions._read_regular_text(source, scan_root=root) is None
        assert deletions == [1]

    def test_portable_open_rejects_stale_reported_leaf_path(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        source = root / "src" / "api.py"
        source.parent.mkdir(parents=True)
        source.write_text("def original_name(): pass\n")
        original_open = os.open
        replacements = []

        def replace_after_open(path, flags, *args, **kwargs):
            fd = original_open(path, flags, *args, **kwargs)
            if path == "api.py" and kwargs.get("dir_fd") is not None and not replacements:
                source.unlink()
                source.write_text("def replacement_name(): pass\n")
                replacements.append(1)
            return fd

        def stale_fd_path(fd):
            return root if stat.S_ISDIR(os.fstat(fd).st_mode) else source

        with monkeypatch.context() as patcher:
            patcher.setattr(conventions, "_OPENAT2_SYSCALL_NUMBER", None)
            patcher.setattr(conventions, "_SYSCALL", None)
            patcher.setattr(conventions, "_opened_posix_fd_path", stale_fd_path)
            patcher.setattr(os, "open", replace_after_open)
            assert conventions._read_regular_text(source, scan_root=root) is None
        assert replacements == [1]
        assert "replacement_name" in get_same_repo_digest(root)

    def test_portable_nested_open_fails_closed_without_fd_paths(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        nested = root / "src" / "sub" / "api.py"
        nested.parent.mkdir(parents=True)
        nested.write_text("def nested_name(): pass\n")
        direct = root / "top.py"
        direct.write_text("def direct_name(): pass\n")

        with monkeypatch.context() as patcher:
            patcher.setattr(conventions, "_OPENAT2_SYSCALL_NUMBER", None)
            patcher.setattr(conventions, "_SYSCALL", None)
            patcher.setattr(conventions, "_opened_posix_fd_path", lambda _fd: None)
            assert conventions._read_regular_text(nested, scan_root=root) is None
            assert conventions._read_regular_text(direct, scan_root=root) == (
                "def direct_name(): pass\n"
            )

    @pytest.mark.skipif(
        sys.platform not in ("linux", "darwin"),
        reason="requires final fd paths",
    )
    def test_portable_clean_nested_source_keeps_name(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        source = root / "src" / "sub" / "api.py"
        source.parent.mkdir(parents=True)
        source.write_text("def nested_name(): pass\n")
        monkeypatch.setattr(conventions, "_OPENAT2_SYSCALL_NUMBER", None)
        monkeypatch.setattr(conventions, "_SYSCALL", None)
        assert "nested_name" in get_same_repo_digest(root)

    def test_darwin_fd_path_decoding_is_bounded(self, monkeypatch):
        fcntl = pytest.importorskip("fcntl")
        from code_forge import conventions

        monkeypatch.setattr(fcntl, "F_GETPATH", 50, raising=False)
        monkeypatch.setattr(
            fcntl,
            "fcntl",
            lambda _fd, _command, _buffer: b"/tmp/api.py\0".ljust(1024, b"\0"),
        )
        assert conventions._darwin_opened_fd_path(7) == Path("/tmp/api.py")
        with monkeypatch.context() as patcher:
            patcher.setattr(sys, "platform", "darwin")
            assert conventions._opened_posix_fd_path(7) == Path("/tmp/api.py")
        monkeypatch.setattr(fcntl, "fcntl", lambda _fd, _command, _buffer: b"x" * 1024)
        assert conventions._darwin_opened_fd_path(7) is None
        monkeypatch.setattr(
            fcntl,
            "fcntl",
            lambda _fd, _command, _buffer: b"relative.py\0".ljust(1024, b"\0"),
        )
        assert conventions._darwin_opened_fd_path(7) is None

        def unavailable(*_args):
            raise OSError(errno.ENOTSUP, "F_GETPATH unavailable")

        monkeypatch.setattr(fcntl, "fcntl", unavailable)
        assert conventions._darwin_opened_fd_path(7) is None
        monkeypatch.delattr(fcntl, "F_GETPATH")
        assert conventions._darwin_opened_fd_path(7) is None

    @pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="requires fd-path probe")
    def test_unbound_handle_path_fallback_keeps_names_and_rejects_outside(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        source = root / "src" / "api.py"
        source.parent.mkdir(parents=True)
        source.write_text("def inside_name(): pass\n")
        outside = tmp_path / "outside.py"
        outside.write_text("def outside_name(): pass\n")
        monkeypatch.setattr(conventions, "_open_scan_root", lambda _root: None)
        monkeypatch.setattr(conventions, "_path_fallback_supported", lambda: True)
        monkeypatch.setattr(
            conventions,
            "_opened_file_path",
            lambda fd: Path(os.readlink(f"/proc/self/fd/{fd}")),
        )
        assert "inside_name" in get_same_repo_digest(root)

        original_open = os.open
        backup = source.with_suffix(".saved")
        swaps = []

        def swap_leaf(path, flags, *args, **kwargs):
            if path == source and not swaps:
                source.rename(backup)
                source.symlink_to(outside)
                try:
                    fd = original_open(path, flags, *args, **kwargs)
                finally:
                    source.unlink()
                    backup.rename(source)
                swaps.append(1)
                return fd
            return original_open(path, flags, *args, **kwargs)

        with monkeypatch.context() as patcher:
            patcher.setattr(os, "open", swap_leaf)
            assert conventions._read_regular_text(source, scan_root=root) is None
        assert swaps == [1]
        assert "outside_name" not in get_same_repo_digest(root)

    def test_walk_marks_visited_child_with_changed_inode_incomplete(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "root"
        child = root / "sub"
        other = tmp_path / "other"
        child.mkdir(parents=True)
        other.mkdir()
        (child / "api.py").write_text("def selected_name(): pass\n")
        original_fwalk = os.fwalk

        def wrong_child_fd(*args, **kwargs):
            for dirpath, dirs, files, fd in original_fwalk(*args, **kwargs):
                if Path(dirpath).name != "sub":
                    yield dirpath, dirs, files, fd
                    continue
                other_fd = os.open(other, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    yield dirpath, dirs, files, other_fd
                finally:
                    os.close(other_fd)

        root_fd = conventions._open_scan_root(root)
        assert root_fd is not None
        status = conventions._ScanStatus()
        try:
            with monkeypatch.context() as patcher:
                patcher.setattr(os, "fwalk", wrong_child_fd)
                rows = list(conventions._walk_source(root, root, root_fd, status))
        finally:
            os.close(root_fd)
        assert len(rows) == 1
        assert status.complete is False


def _await_ctime_tick(*paths):
    """#110: without multigrain timestamps the kernel stamps ctime from a coarse
    clock (one tick), so a move+restore inside one tick leaves (dev, ino, ctime)
    unchanged and the walk's directory/file stamps cannot see it. Wait until a
    fresh ctime is past every given path's current one, so the injected move
    below is observable and the test checks the detection deterministically
    instead of racing the clock."""
    import tempfile
    import time

    floor = max(os.stat(p, follow_symlinks=False).st_ctime_ns for p in paths)
    probe_dir = Path(paths[0]).parent
    with tempfile.NamedTemporaryFile(dir=probe_dir) as probe:
        deadline = time.monotonic() + 5
        while os.fstat(probe.fileno()).st_ctime_ns <= floor:
            assert time.monotonic() < deadline, "ctime clock did not advance"
            time.sleep(0.001)
            os.fchmod(probe.fileno(), 0o600)


def _walk_through_move_and_restore(tmp_path, kind, *, wait_for_tick):
    """Move a directory or file away and back while the walk is suspended.

    Returns (status.complete, ctimes before the move, ctimes after it). The
    ctimes cover the moved path and the root directory, which are the two
    stamps the walk compares.
    """
    from code_forge import conventions

    root = tmp_path / "repo"
    root.mkdir()
    (root / "api.py").write_text("def Selected(): pass\n")
    target = root if kind == "dir" else root / "api.py"
    root_fd = conventions._open_scan_root(root)
    assert root_fd is not None
    status = conventions._ScanStatus()
    try:
        walk = conventions._walk_source(root, root, root_fd, status)
        assert "api.py" in next(walk)[2]

        def ctimes():
            return os.stat(target).st_ctime_ns, os.stat(root).st_ctime_ns

        if wait_for_tick:
            _await_ctime_tick(root, root / "api.py")
        before = ctimes()
        if kind == "dir":
            root.rename(tmp_path / "parked")
            (tmp_path / "parked").rename(root)
        else:
            target.rename(root / "api.saved")
            (root / "api.saved").rename(target)
        after = ctimes()
        list(walk)
    finally:
        os.close(root_fd)
    return status.complete, before, after


class TestWalkCtimeTickLimit:
    """#197: the walk cannot see a move-and-restore inside one ctime tick."""

    @pytest.mark.parametrize("kind", ["dir", "file"])
    def test_move_and_restore_after_a_tick_is_detected(self, tmp_path, kind):
        complete, before, after = _walk_through_move_and_restore(tmp_path, kind, wait_for_tick=True)

        assert after != before
        assert complete is False

    @pytest.mark.parametrize("kind", ["dir", "file"])
    def test_move_and_restore_inside_one_tick_is_not_detected(self, tmp_path, kind):
        # Whether a pair of renames lands in one tick is up to the clock, so
        # each attempt checks the outcome that follows from what it measured:
        # unchanged ctimes mean the walk reports complete, changed ctimes mean
        # it reports incomplete. The limit must show up at least once; on a
        # kernel with fine-grained ctimes it never does and the test skips.
        unseen = 0
        for attempt in range(100):
            attempt_dir = tmp_path / str(attempt)
            attempt_dir.mkdir()
            complete, before, after = _walk_through_move_and_restore(
                attempt_dir, kind, wait_for_tick=False
            )
            assert complete is (after == before)
            unseen += after == before
        if not unseen:
            pytest.skip("this kernel stamps ctime finely enough to see every move")


class TestExtractPythonPublicNames:
    def test_walk_rejects_root_move_restore_during_yield(self, tmp_path):
        from code_forge import conventions

        root = tmp_path / "repo"
        root.mkdir()
        (root / "api.py").write_text("def Selected(): pass\n")
        parked = tmp_path / "parked"
        root_fd = conventions._open_scan_root(root)
        assert root_fd is not None
        status = conventions._ScanStatus()
        try:
            walk = conventions._walk_source(root, root, root_fd, status)
            first = next(walk)
            assert "api.py" in first[2]
            _await_ctime_tick(root)
            root.rename(parked)
            parked.rename(root)
            assert list(walk) == []
        finally:
            os.close(root_fd)
        assert status.complete is False

    def test_walk_rejects_root_move_after_last_yield(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        root.mkdir()
        (root / "api.py").write_text("def Selected(): pass\n")
        parked = tmp_path / "parked"
        original_fwalk = os.fwalk
        moves = []

        def move_at_walk_end(*args, **kwargs):
            yield from original_fwalk(*args, **kwargs)
            _await_ctime_tick(root)
            root.rename(parked)
            parked.rename(root)
            moves.append(True)

        root_fd = conventions._open_scan_root(root)
        assert root_fd is not None
        status = conventions._ScanStatus()
        try:
            with monkeypatch.context() as patcher:
                patcher.setattr(os, "fwalk", move_at_walk_end)
                list(conventions._walk_source(root, root, root_fd, status))
        finally:
            os.close(root_fd)
        assert moves == [True]
        assert status.complete is False

    def test_walk_rejects_child_move_restore_after_parent_yield(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        nested = root / "sub" / "nested"
        parked = root / "sub" / "node_modules" / "nested"
        nested.mkdir(parents=True)
        parked.parent.mkdir()
        (nested / "api.py").write_text("def Selected(): pass\n")
        original_fwalk = os.fwalk
        moves = []

        def move_between_parent_and_child(*args, **kwargs):
            for dirpath, dirs, files, fd in original_fwalk(*args, **kwargs):
                yield dirpath, dirs, files, fd
                if Path(dirpath).name == "sub" and not moves:
                    _await_ctime_tick(nested, nested.parent)
                    nested.rename(parked)
                    parked.rename(nested)
                    moves.append(True)

        root_fd = conventions._open_scan_root(root)
        assert root_fd is not None
        status = conventions._ScanStatus()
        try:
            with monkeypatch.context() as patcher:
                patcher.setattr(os, "fwalk", move_between_parent_and_child)
                list(conventions._walk_source(root, root, root_fd, status))
        finally:
            os.close(root_fd)
        assert moves == [True]
        assert status.complete is False

    def test_walk_rejects_nested_move_restore_during_yield(self, tmp_path):
        from code_forge import conventions

        root = tmp_path / "repo"
        nested = root / "sub" / "nested"
        nested.mkdir(parents=True)
        (nested / "api.py").write_text("def Selected(): pass\n")
        parked = tmp_path / "parked"
        root_fd = conventions._open_scan_root(root)
        assert root_fd is not None
        status = conventions._ScanStatus()
        try:
            walk = conventions._walk_source(root, root, root_fd, status)
            for path, _dirs, files in walk:
                if path == str(nested):
                    assert "api.py" in files
                    _await_ctime_tick(nested)
                    nested.rename(parked)
                    parked.rename(nested)
            assert status.complete is False
        finally:
            os.close(root_fd)

    def test_listed_file_disappearing_before_roster_stat_marks_incomplete(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        root.mkdir()
        source = root / "api.py"
        source.write_text("def Selected(): pass\n")
        hidden = tmp_path / "api.saved"
        original_fwalk = os.fwalk
        moves = []

        def hide_after_listing(*args, **kwargs):
            for dirpath, dirs, files, fd in original_fwalk(*args, **kwargs):
                if "api.py" in files and not moves:
                    _await_ctime_tick(root)
                    source.rename(hidden)
                    moves.append(1)
                yield dirpath, dirs, files, fd

        root_fd = conventions._open_scan_root(root)
        assert root_fd is not None
        status = conventions._ScanStatus()
        try:
            with monkeypatch.context() as patcher:
                patcher.setattr(os, "fwalk", hide_after_listing)
                rows = list(conventions._walk_source(root, root, root_fd, status))
        finally:
            os.close(root_fd)
            if hidden.exists():
                hidden.rename(source)
        # The opened directory changed before its row was admitted.
        assert moves == [1] and rows == []
        assert status.complete is False

    def test_file_replaced_during_walk_marks_incomplete(self, tmp_path):
        from code_forge import conventions

        source = tmp_path / "api.py"
        source.write_text("def Selected(): pass\n")
        hidden = tmp_path / "api.saved"
        root_fd = conventions._open_scan_root(tmp_path)
        assert root_fd is not None
        status = conventions._ScanStatus()
        try:
            walk = conventions._walk_source(tmp_path, tmp_path, root_fd, status)
            first = next(walk)
            assert "api.py" in first[2]
            source.rename(hidden)
            source.write_text("def Replacement(): pass\n")
            assert list(walk) == []
        finally:
            os.close(root_fd)
        assert status.complete is False

    def test_file_roster_limit_marks_walk_incomplete(self, tmp_path, monkeypatch):
        from code_forge import conventions

        (tmp_path / "one.py").write_text("def One(): pass\n")
        (tmp_path / "two.py").write_text("def Two(): pass\n")
        root_fd = conventions._open_scan_root(tmp_path)
        assert root_fd is not None
        status = conventions._ScanStatus()
        try:
            with monkeypatch.context() as patcher:
                patcher.setattr(conventions, "_MAX_ROSTER_FILES", 1)
                rows = list(conventions._walk_source(tmp_path, tmp_path, root_fd, status))
        finally:
            os.close(root_fd)
        assert len(rows) == 1
        assert status.complete is False

    def test_shared_walk_and_python_helper_keep_tuple_shapes(self, tmp_path):
        from code_forge import conventions

        nested = tmp_path / "src" / "sub"
        nested.mkdir(parents=True)
        (nested / "api.py").write_text("def NestedName(): pass\n")
        root_fd = conventions._open_scan_root(tmp_path)
        assert root_fd is not None
        try:
            rows = list(conventions._walk_source(tmp_path / "src", tmp_path, root_fd, None))
            names = conventions._extract_python_public_names(
                tmp_path,
                scan_root=tmp_path,
                scan_root_fd=root_fd,
            )
        finally:
            os.close(root_fd)
        assert len(rows) == 2
        assert all(isinstance(row, tuple) and len(row) == 3 for row in rows)
        assert isinstance(names, tuple) and len(names) == 2
        assert names == (["NestedName"], [])

    def test_observed_src_symlink_target_stat_failure_marks_incomplete(self, tmp_path, monkeypatch):
        from code_forge import conventions

        actual = tmp_path / "actual"
        actual.mkdir()
        (actual / "api.py").write_text("def linked_src_name(): pass\n")
        (tmp_path / "src").symlink_to(actual, target_is_directory=True)
        original_stat = os.stat
        failures = []

        def fail_target_stat(path, *args, **kwargs):
            if path == Path("actual") and kwargs.get("dir_fd") is not None and not failures:
                failures.append(1)
                raise FileNotFoundError(errno.ENOENT, "target moved", str(path))
            return original_stat(path, *args, **kwargs)

        root_fd = conventions._open_scan_root(tmp_path)
        assert root_fd is not None
        status = conventions._ScanStatus()
        try:
            with monkeypatch.context() as patcher:
                patcher.setattr(os, "stat", fail_target_stat)
                patcher.setattr(conventions, "_walk_source", lambda *_args: iter(()))
                conventions._extract_python_public_names(
                    tmp_path,
                    scan_status=status,
                    scan_root=tmp_path,
                    scan_root_fd=root_fd,
                )
        finally:
            os.close(root_fd)
        assert failures == [1]
        assert status.complete is False

    @pytest.mark.parametrize("failure", ["stat", "realpath", "walk", "open", "no-follow"])
    def test_access_failure_marks_scan_incomplete(self, tmp_path, monkeypatch, failure):
        from code_forge import conventions

        src = tmp_path / "src"
        src.mkdir()
        source = src / "api.py"
        source.write_text("def ordinary_name(): pass\n")
        status = conventions._ScanStatus()

        with monkeypatch.context() as patcher:
            if failure == "stat":
                real_stat = Path.stat

                def fail_stat(path, *args, **kwargs):
                    if path == source:
                        raise OSError(errno.EAGAIN, "temporary stat failure")
                    return real_stat(path, *args, **kwargs)

                patcher.setattr(Path, "stat", fail_stat)
            elif failure == "realpath":
                real_realpath = os.path.realpath

                def fail_realpath(path, *args, **kwargs):
                    if str(path) == str(source):
                        raise OSError(errno.EAGAIN, "temporary path resolution failure")
                    return real_realpath(path, *args, **kwargs)

                patcher.setattr(os.path, "realpath", fail_realpath)
            elif failure == "walk":
                real_scandir = os.scandir

                def fail_scandir(path):
                    if str(path) == str(src):
                        raise OSError(errno.EAGAIN, "temporary directory failure")
                    return real_scandir(path)

                patcher.setattr(os, "scandir", fail_scandir)
            elif failure == "open":
                real_open = conventions._open_beneath

                def fail_open(directory_fd, relative, flags):
                    if Path(relative).name == source.name:
                        raise OSError(errno.EAGAIN, "temporary leaf failure")
                    return real_open(directory_fd, relative, flags)

                patcher.setattr(conventions, "_open_beneath", fail_open)
            else:
                patcher.delattr(os, "O_NOFOLLOW", raising=False)

            assert conventions._extract_python_public_names(tmp_path, scan_status=status) == ([], [])
        assert status.complete is False
        assert conventions._extract_python_public_names(tmp_path) == (["ordinary_name"], [])

    def test_extracts_async_functions(self, tmp_path):
        """M-04: async def must be collected same as def."""
        src = tmp_path / "src"
        src.mkdir()
        (src / "async_mod.py").write_text("async def fetch_data(): pass\ndef sync_fn(): pass\n")
        funcs, classes = _extract_python_public_names(tmp_path)
        assert "fetch_data" in funcs
        assert "sync_fn" in funcs

    def test_top_level_only_not_nested(self, tmp_path):
        """M-05: tree.body iteration must NOT pick up nested functions."""
        src = tmp_path / "src"
        src.mkdir()
        (src / "nested.py").write_text("def outer():\n    def inner(): pass\n")
        funcs, _ = _extract_python_public_names(tmp_path)
        assert "outer" in funcs
        assert "inner" not in funcs

    def test_skips_large_files(self, tmp_path):
        """M-06: files >100KB must be skipped entirely."""
        src = tmp_path / "src"
        src.mkdir()
        # ~120KB
        (src / "big.py").write_text("x = 1\n" * 20000)
        funcs, classes = _extract_python_public_names(tmp_path)
        assert funcs == []
        assert classes == []

    def test_skips_venv_and_tox_dirs(self, tmp_path):
        """L-R2-04: _SKIP_DIRS must be pruned inside src/ scan root.

        Skip dirs are created INSIDE src/ (M-R3-01) so that they are under
        the actual scan root. Since src/ exists (from real.py), the scanner
        uses src/ as its root. Skip dirs at the tmp_path level would be
        never visited and the test would pass vacuously.
        """
        src = tmp_path / "src"
        src.mkdir()
        # Real module -- must be found
        (src / "real.py").write_text("def real_func(): pass\n")
        # Skip dirs inside src/ (M-R3-01)
        venv_dir = src / "venv"
        venv_dir.mkdir()
        (venv_dir / "bad.py").write_text("def venv_func(): pass\n")
        tox_dir = src / ".tox" / "env"
        tox_dir.mkdir(parents=True)
        (tox_dir / "toxmod.py").write_text("def tox_func(): pass\n")
        build_dir = src / "build"
        build_dir.mkdir()
        (build_dir / "out.py").write_text("def build_func(): pass\n")

        funcs, _ = _extract_python_public_names(tmp_path)
        assert "real_func" in funcs
        assert "venv_func" not in funcs
        assert "tox_func" not in funcs
        assert "build_func" not in funcs

    def test_symlink_prefix_collision_rejected(self, tmp_path):
        """M-R5-01 / H-R5-01: Path.parents must reject prefix-collision paths.

        Regression test for the str.startswith path traversal bug where
        "/tmp/repo_evil/x.py".startswith("/tmp/repo") incorrectly returns True.

        A symlink inside repo/src/ pointing to repo_evil/src/mod.py must be
        rejected by the Path.parents containment check, NOT accepted by a
        str.startswith check.
        """
        repo = tmp_path / "repo"
        repo_evil = tmp_path / "repo_evil"
        (repo / "src").mkdir(parents=True)
        (repo_evil / "src").mkdir(parents=True)

        # evil module in the sibling repo
        evil_mod = repo_evil / "src" / "mod.py"
        evil_mod.write_text("def evil_func(): pass\n")

        # symlink inside the legitimate repo pointing to evil file
        symlink_path = repo / "src" / "linked.py"
        os.symlink(str(evil_mod), str(symlink_path))

        funcs, _ = _extract_python_public_names(repo)
        # The symlink traversal guard must reject this file
        assert "evil_func" not in funcs


class TestRegularFileDiscovery:
    @staticmethod
    def _repos(tmp_path, language):
        import json

        cwd = tmp_path / "repo"
        (cwd / "src").mkdir(parents=True)
        (cwd / "src" / "ordinary.py").write_text("def ordinary_local(): pass\n")
        sibling = tmp_path / "sibling"
        sibling.mkdir()
        extensions = {"python": ".py", "js": ".ts", "go": ".go", "rust": ".rs"}
        contents = {
            "python": "def ordinary_sibling(): pass\n",
            "js": "export function ordinary_sibling() {}\n",
            "go": "func OrdinarySibling() {}\n",
            "rust": "pub fn ordinary_sibling() {}\n",
        }
        (sibling / ("ordinary" + extensions[language])).write_text(contents[language])
        (cwd / ".code-forge").mkdir()
        (cwd / ".code-forge" / "conventions.yaml").write_text(json.dumps({"siblings": ["../sibling"]}))
        return cwd, sibling, extensions[language]

    @pytest.mark.parametrize("language", ["python", "js", "go", "rust"])
    def test_public_digest_ordinary_files(self, tmp_path, language):
        cwd, _, _ = self._repos(tmp_path, language)
        digest = get_digest(cwd)
        assert "ordinary_local" in digest
        assert ("OrdinarySibling" if language == "go" else "ordinary_sibling") in digest

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFO")
    @pytest.mark.parametrize("language", ["python", "js", "go", "rust"])
    def test_public_digest_skips_fifo(self, tmp_path, language):
        import json
        import stat

        cwd, sibling, extension = self._repos(tmp_path, language)
        fifo = sibling / ("blocked" + extension)
        os.mkfifo(fifo)
        before = fifo.stat()
        print(
            json.dumps(
                {"fifo": str(fifo), "inode": before.st_ino, "mode": before.st_mode, "language": language}
            ),
            flush=True,
        )
        digest = get_digest(cwd)
        assert "ordinary_local" in digest
        assert ("OrdinarySibling" if language == "go" else "ordinary_sibling") in digest
        after = fifo.stat()
        assert stat.S_ISFIFO(after.st_mode)
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)

    @pytest.mark.parametrize("language", ["python", "js", "go", "rust"])
    def test_public_digest_checks_opened_file_size(self, tmp_path, monkeypatch, language):
        from code_forge import conventions

        cwd, sibling, extension = self._repos(tmp_path, language)
        changed = sibling / ("growing" + extension)
        declarations = {
            "python": "def oversized_name(): pass\n",
            "js": "export function oversized_name() {}\n",
            "go": "func OversizedName() {}\n",
            "rust": "pub fn oversized_name() {}\n",
        }
        changed.write_text(declarations[language])
        original_open = conventions._open_beneath
        replacements = []

        def grow_before_open(directory_fd, relative, flags):
            if Path(relative).name == changed.name and not replacements:
                changed.write_text(declarations[language] + " " * 100_001)
                replacements.append(changed.stat().st_size)
            return original_open(directory_fd, relative, flags)

        monkeypatch.setattr(conventions, "_open_beneath", grow_before_open)
        digest = get_digest(cwd)
        assert replacements and replacements[0] > 100_000
        assert "ordinary_local" in digest
        assert ("OrdinarySibling" if language == "go" else "ordinary_sibling") in digest
        assert "oversized_name" not in digest and "OversizedName" not in digest


class TestRootBoundScans:
    def test_ancestor_moved_outside_before_leaf_open_omits_outside_inode(self, tmp_path, monkeypatch):
        from code_forge import conventions

        root = tmp_path / "repo"
        nested = root / "src" / "nested"
        nested.mkdir(parents=True)
        victim = nested / "victim.py"
        victim.write_text("def original_inside_name(): pass\n")
        outside = tmp_path / "outside.py"
        outside.write_text("def outside_only_name(): pass\n")
        moved = tmp_path / "moved_outside"
        real_open = conventions._open_beneath
        swaps = []

        def move_before_leaf_open(directory_fd, relative, flags):
            if Path(relative).name == victim.name and not swaps:
                nested.rename(moved)
                outside.replace(moved / victim.name)
                swaps.append(moved)
            return real_open(directory_fd, relative, flags)

        monkeypatch.setattr(conventions, "_open_beneath", move_before_leaf_open)
        digest = get_same_repo_digest(root)
        assert swaps == [moved]
        assert "outside_only_name" not in digest

    @pytest.mark.parametrize("missing", ["no-follow", "dir-fd"])
    def test_missing_secure_rooted_open_capability_fails_closed(self, tmp_path, monkeypatch, missing):
        from code_forge import conventions

        root = tmp_path / "root"
        source = root / "src" / "victim.py"
        source.parent.mkdir(parents=True)
        source.write_text("def inside_name(): pass\n")
        if missing == "no-follow":
            monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
        else:
            monkeypatch.setattr(conventions, "_HAS_DIR_FD_OPEN", False)

        real_open = os.open
        source_opens = []

        def track_source_open(path, flags, *args, **kwargs):
            if Path(path).name == source.name:
                source_opens.append(str(path))
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", track_source_open)
        assert conventions._read_regular_text(source, scan_root=root) is None
        assert conventions.get_same_repo_digest(root) == ""
        assert source_opens == []

    @pytest.mark.parametrize("language", ["python", "js", "go", "rust"])
    def test_missing_no_follow_capability_omits_all_language_names(
        self, tmp_path, monkeypatch, language
    ):
        cwd, _sibling, _extension = TestRegularFileDiscovery._repos(tmp_path, language)
        monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
        digest = get_digest(cwd)
        assert "ordinary_local" not in digest
        assert "ordinary_sibling" not in digest
        assert "OrdinarySibling" not in digest

    @pytest.mark.parametrize("case", ["same-python", "sibling-python", "js", "go", "rust"])
    def test_symlink_swap_does_not_include_outside_names(self, tmp_path, monkeypatch, case):
        from code_forge import conventions

        language = "python" if case.endswith("python") else case
        cwd, sibling, extension = TestRegularFileDiscovery._repos(tmp_path, language)
        scan_dir = cwd / "src" if case == "same-python" else sibling
        victim = scan_dir / ("swap_target" + extension)
        outside = tmp_path / ("outside" + extension)
        declarations = {
            "python": "def {name}(): pass\n",
            "js": "export function {name}() {{}}\n",
            "go": "func {name}() {{}}\n",
            "rust": "pub fn {name}() {{}}\n",
        }
        outside_name = "OutsideName" if language == "go" else "outside_name"
        inside_name = "InsideName" if language == "go" else "inside_name"
        victim.write_text(declarations[language].format(name=inside_name))
        outside.write_text(declarations[language].format(name=outside_name))
        actual_open = conventions._open_beneath
        swaps = []

        def swap_before_open(directory_fd, relative, flags):
            if Path(relative).name == victim.name and not swaps:
                victim.unlink()
                victim.symlink_to(outside)
                swaps.append(victim)
            return actual_open(directory_fd, relative, flags)

        monkeypatch.setattr(conventions, "_open_beneath", swap_before_open)
        digest = get_digest(cwd)
        assert len(swaps) == 1
        assert outside_name not in digest
        assert "ordinary_local" in digest

    @pytest.mark.parametrize("case", ["same-python", "sibling-python", "js", "go", "rust"])
    def test_in_root_symlink_keeps_names(self, tmp_path, monkeypatch, case):
        language = "python" if case.endswith("python") else case
        cwd, sibling, extension = TestRegularFileDiscovery._repos(tmp_path, language)
        scan_dir = cwd / "src" if case == "same-python" else sibling
        hidden = scan_dir / "venv"
        hidden.mkdir()
        actual = hidden / ("actual" + extension)
        safe_name = "SafeName" if language == "go" else "safe_name"
        declarations = {
            "python": "def {name}(): pass\n",
            "js": "export function {name}() {{}}\n",
            "go": "func {name}() {{}}\n",
            "rust": "pub fn {name}() {{}}\n",
        }
        actual.write_text(declarations[language].format(name=safe_name))
        (scan_dir / ("alias" + extension)).symlink_to(actual)

        assert safe_name in get_digest(cwd)

    def test_directory_swap_does_not_include_outside_names(self, tmp_path, monkeypatch):
        from code_forge import conventions

        cwd, sibling, _ = TestRegularFileDiscovery._repos(tmp_path, "js")
        nested = sibling / "nested"
        nested.mkdir()
        victim = nested / "victim.ts"
        victim.write_text("export function inside_name() {}\n")
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / victim.name).write_text("export function outside_name() {}\n")
        actual_open = conventions._open_beneath
        swaps = []

        def swap_directory_before_open(directory_fd, relative, flags):
            if Path(relative).name == victim.name and not swaps:
                nested.rename(sibling / "moved")
                nested.symlink_to(outside_dir, target_is_directory=True)
                swaps.append(nested)
            return actual_open(directory_fd, relative, flags)

        monkeypatch.setattr(conventions, "_open_beneath", swap_directory_before_open)
        digest = get_digest(cwd)
        assert len(swaps) == 1
        assert "outside_name" not in digest
        assert "ordinary_local" in digest


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="requires POSIX permissions")
class TestSearchOnlyAncestors:
    @pytest.mark.parametrize("case", ["same-python", "cross-python", "js", "go", "rust"])
    def test_public_digest_reads_beneath_search_only_ancestor(self, tmp_path, case):
        language = "python" if case.endswith("python") else case
        ancestor = tmp_path / "search_only"
        ancestor.mkdir()
        cwd, sibling, extension = TestRegularFileDiscovery._repos(ancestor, language)
        local_file = cwd / "src" / "ordinary.py"
        sibling_file = sibling / ("ordinary" + extension)
        ancestor.chmod(0o111)
        try:
            assert local_file.read_text() == "def ordinary_local(): pass\n"
            assert sibling_file.read_text()
            if case == "same-python":
                assert "ordinary_local" in get_same_repo_digest(cwd)
            else:
                digest = get_digest(cwd)
                expected = "OrdinarySibling" if case == "go" else "ordinary_sibling"
                assert "ordinary_local" in digest
                assert expected in digest
        finally:
            ancestor.chmod(0o700)

    @pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="requires O_PATH")
    def test_search_only_directory_uses_path_descriptor(self, tmp_path, monkeypatch):
        from code_forge import conventions
        from code_forge.conventions import _read_regular_text

        ancestor = tmp_path / "search_only"
        root = ancestor / "repo"
        root.mkdir(parents=True)
        source = root / "source.py"
        source.write_text("visible_name")
        actual_open = conventions._open_beneath
        ancestor_flags = []

        def track_directory_open(directory_fd, relative, flags):
            if Path(relative).name == root.name:
                ancestor_flags.append((flags, directory_fd))
            return actual_open(directory_fd, relative, flags)

        monkeypatch.setattr(conventions, "_open_beneath", track_directory_open)
        ancestor.chmod(0o111)
        try:
            assert _read_regular_text(source, scan_root=root) == "visible_name"
            assert len(ancestor_flags) == 1
            flags, parent_fd = ancestor_flags[0]
            assert parent_fd is not None
            assert flags & os.O_PATH
            assert flags & os.O_DIRECTORY
            assert flags & os.O_NOFOLLOW
        finally:
            ancestor.chmod(0o700)


class TestRegularTextReader:
    def test_newlines_and_utf8_policy(self, tmp_path):
        from code_forge.conventions import _read_regular_text

        path = tmp_path / "text"
        path.write_bytes(b"a\r\nb\rc\xff\n")
        assert _read_regular_text(path) == "a\nb\nc\ufffd\n"
        assert _read_regular_text(path, max_bytes=8) == "a\nb\nc\ufffd\n"
        with pytest.raises(UnicodeDecodeError):
            _read_regular_text(path, errors="strict")
        with pytest.raises(UnicodeDecodeError):
            _read_regular_text(path, max_bytes=8, errors="strict")

    def test_descriptor_size_boundary(self, tmp_path):
        from code_forge.conventions import _read_regular_text

        path = tmp_path / "text"
        path.write_bytes(b"x" * 100_000)
        assert len(_read_regular_text(path, max_bytes=100_000)) == 100_000
        path.write_bytes(b"x" * 100_001)
        assert _read_regular_text(path, max_bytes=100_000) is None

    def test_growth_after_fstat_respects_byte_limit(self, tmp_path, monkeypatch):
        import errno
        from code_forge.conventions import _read_regular_text

        path = tmp_path / "text"
        path.write_bytes(b"x")
        actual_fstat = os.fstat
        actual_open = os.open
        descriptors = []
        sizes = []

        def tracked_open(*args, **kwargs):
            fd = actual_open(*args, **kwargs)
            descriptors.append(fd)
            return fd

        def grow_after_fstat(fd):
            info = actual_fstat(fd)
            if not sizes:
                path.write_bytes(b"x" * 100_001)
                sizes.append((info.st_size, path.stat().st_size))
            return info

        monkeypatch.setattr(os, "open", tracked_open)
        monkeypatch.setattr(os, "fstat", grow_after_fstat)
        assert _read_regular_text(path, max_bytes=100_000) is None
        assert sizes == [(1, 100_001)]
        assert len(descriptors) == 1
        with pytest.raises(OSError) as error:
            os.close(descriptors[0])
        assert error.value.errno == errno.EBADF

    def test_bounded_read_handles_short_reads_and_utf8_bytes(self, tmp_path, monkeypatch):
        from code_forge.conventions import _read_regular_text

        path = tmp_path / "text"
        content = b"a\r\nb\rc\xc3\xa9\n"
        path.write_bytes(content)
        actual_read = os.read
        requests = []

        def short_read(fd, count):
            requests.append(count)
            return actual_read(fd, min(count, 2))

        monkeypatch.setattr(os, "read", short_read)
        assert _read_regular_text(path, max_bytes=len(content)) == "a\nb\nc\xe9\n"
        assert requests and max(requests) <= len(content) + 1

        path.write_bytes("\xe9".encode("utf-8") * 3)
        assert _read_regular_text(path, max_bytes=5) is None

    def test_bounded_read_error_closes_descriptor(self, tmp_path, monkeypatch):
        import errno
        from code_forge.conventions import _read_regular_text

        path = tmp_path / "text"
        path.write_bytes(b"ordinary")
        actual_open = os.open
        descriptors = []

        def tracked_open(*args, **kwargs):
            fd = actual_open(*args, **kwargs)
            descriptors.append(fd)
            return fd

        def broken_read(fd, count):
            raise OSError(errno.EIO, "read failed")

        monkeypatch.setattr(os, "open", tracked_open)
        monkeypatch.setattr(os, "read", broken_read)
        assert _read_regular_text(path, max_bytes=100_000) is None
        assert len(descriptors) == 1
        with pytest.raises(OSError) as error:
            os.close(descriptors[0])
        assert error.value.errno == errno.EBADF

    @pytest.mark.parametrize(
        "branch",
        [
            "regular",
            "oversize",
            pytest.param(
                "directory",
                marks=pytest.mark.skipif(os.name == "nt", reason="requires directory descriptors"),
            ),
            "decode_error",
            "fstat_error",
            "stream_error",
        ],
    )
    def test_descriptor_closes_on_every_branch(self, tmp_path, monkeypatch, branch):
        import errno
        from code_forge.conventions import _read_regular_text

        path = tmp_path / "input"
        if branch == "directory":
            path.mkdir()
        else:
            path.write_bytes(b"\xff" if branch == "decode_error" else b"ordinary")
        actual_open = os.open
        captured = []

        def tracked_open(*args, **kwargs):
            fd = actual_open(*args, **kwargs)
            captured.append(fd)
            return fd

        # pytest 9.2's fd capture also uses fstat. Limit the fault injection to
        # the reader call so capture/reporting never inherits a broken OS API.
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", tracked_open)
            if branch == "fstat_error":

                def broken_fstat(fd):
                    raise OSError(errno.EIO, "unreadable descriptor")

                patch.setattr(os, "fstat", broken_fstat)
            if branch == "stream_error":

                def broken_stream(*args, **kwargs):
                    raise RuntimeError("unexpected stream bug")

                patch.setattr(os, "fdopen", broken_stream)
            if branch == "decode_error":
                with pytest.raises(UnicodeDecodeError):
                    _read_regular_text(path, errors="strict")
            elif branch == "stream_error":
                with pytest.raises(RuntimeError, match="unexpected stream bug"):
                    _read_regular_text(path)
            elif branch == "regular":
                assert _read_regular_text(path) == "ordinary"
            else:
                assert _read_regular_text(path, max_bytes=1 if branch == "oversize" else None) is None
        assert len(captured) == 1
        with pytest.raises(OSError) as error:
            os.close(captured[0])
        assert error.value.errno == errno.EBADF

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFO")
    def test_fifo_is_rejected_and_descriptor_closed(self, tmp_path, monkeypatch):
        import errno
        from code_forge.conventions import _read_regular_text

        fifo = tmp_path / "input"
        os.mkfifo(fifo)
        actual_open = os.open
        captured = []

        def tracked_open(*args, **kwargs):
            fd = actual_open(*args, **kwargs)
            captured.append(fd)
            return fd

        monkeypatch.setattr(os, "open", tracked_open)
        assert _read_regular_text(fifo) is None
        assert len(captured) == 1
        with pytest.raises(OSError) as error:
            os.close(captured[0])
        assert error.value.errno == errno.EBADF

    def test_missing_optional_open_flags(self, tmp_path, monkeypatch):
        from code_forge.conventions import _read_regular_text

        path = tmp_path / "input"
        path.write_text("ordinary")
        monkeypatch.delattr(os, "O_NONBLOCK", raising=False)
        monkeypatch.delattr(os, "O_BINARY", raising=False)
        assert _read_regular_text(path) == "ordinary"


class TestSameRepoExcludeDirs:
    @staticmethod
    def _write_cfg(repo: Path, content: str | bytes) -> Path:
        cfg = repo / ".code-forge" / "conventions.yaml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            cfg.write_bytes(content)
        else:
            cfg.write_text(content)
        return cfg

    @staticmethod
    def _track_excluded_scandir(monkeypatch, target_dir: Path) -> list[Path]:
        real_scandir = os.scandir
        target_real = target_dir.resolve()
        hits: list[Path] = []

        def tracked_scandir(path=None):
            if isinstance(path, (str, os.PathLike)):
                resolved = Path(os.path.realpath(os.fsdecode(path))).resolve()
                if resolved == target_real or target_real in resolved.parents:
                    hits.append(resolved)
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", tracked_scandir)
        return hits

    def test_default_without_config_unchanged(self, tmp_path):
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "core.py").write_text("def core_api(): pass\n")
        (tmp_path / ".worktrees" / "wt1").mkdir(parents=True)
        (tmp_path / ".worktrees" / "wt1" / "dup.py").write_text("def worktree_api(): pass\n")
        digest = get_same_repo_digest(tmp_path)
        assert "core_api" in digest and "worktree_api" in digest

    @pytest.mark.parametrize("missing", ["no-follow", "dir-fd"])
    @pytest.mark.parametrize(
        "cfg_text",
        [
            "siblings:\n  - ../sibling\n",
            "same_repo:\n  exclude_dirs:\n    - .worktrees\n",
        ],
    )
    def test_missing_no_follow_or_dir_fd_fails_closed_without_raising(
        self, tmp_path, monkeypatch, missing, cfg_text
    ):
        from code_forge import conventions
        from code_forge.cli import _assemble_post_image

        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "local.py").write_text("def local_api(): pass\n")
        (repo / ".worktrees" / "wt1").mkdir(parents=True)
        (repo / ".worktrees" / "wt1" / "wt.py").write_text("def wt_api(): pass\n")
        self._write_cfg(repo, cfg_text)

        if missing == "no-follow":
            monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
        else:
            monkeypatch.setattr(conventions, "_HAS_DIR_FD_OPEN", False)

        assert get_same_repo_digest(repo) == ""
        assert get_digest(repo) == ""
        assert _assemble_post_image(repo, "")[1] == ""

    @pytest.mark.parametrize(
        ("kind", "payload"),
        [
            ("empty", b""),
            ("whitespace", b"   \n\t\n"),
            ("comment-only", b"# legacy comment mentioning same_repo\n"),
            ("malformed-yaml", b"{{{{invalid yaml\n"),
            ("unclosed-siblings", b"siblings: [unclosed\n"),
            ("bad-utf8-siblings", b"siblings: \xff\n"),
            ("bad-utf8-raw", b"\xff\xfe\x00"),
            ("top-level-list", b"- ../sibling\n"),
            ("top-level-scalar", b"legacy_scalar\n"),
            ("unknown-top-level-key", b"siblings: []\nlegacy_extra: 42\n"),
            ("oversize-legacy", b"siblings: []\n# " + b"x" * 70_000 + b"\n"),
            ("symlink-config", b"siblings: []\n"),
            ("fifo-config", b""),
        ],
    )
    def test_legacy_unparsed_or_non_same_repo_configs_degrade_gracefully(self, tmp_path, kind, payload):
        from code_forge.cli import _assemble_post_image

        if kind == "fifo-config" and not hasattr(os, "mkfifo"):
            pytest.skip("requires POSIX FIFO")

        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "local.py").write_text("def local_preserved(): pass\n")
        cfg_dir = repo / ".code-forge"
        cfg_dir.mkdir()
        cfg_path = cfg_dir / "conventions.yaml"
        if kind == "symlink-config":
            real_cfg = repo / "shared_conventions.yaml"
            real_cfg.write_bytes(payload)
            cfg_path.symlink_to(real_cfg)
        elif kind == "fifo-config":
            os.mkfifo(cfg_path)
        else:
            cfg_path.write_bytes(payload)

        assert "local_preserved" in get_same_repo_digest(repo)
        assert "local_preserved" in get_digest(repo)
        assert "local_preserved" in _assemble_post_image(repo, "")[1]

    @pytest.mark.parametrize(
        "cfg_text",
        [
            "same_repo: {}\n",
            "same_repo:\n  exclude_dirs: []\n",
            "siblings: []\nsame_repo:\n  exclude_dirs: []\n",
        ],
    )
    def test_valid_empty_same_repo_configs_keep_default_scan(self, tmp_path, cfg_text):
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "core.py").write_text("def core_api(): pass\n")
        (tmp_path / ".worktrees" / "w1").mkdir(parents=True)
        (tmp_path / ".worktrees" / "w1" / "wt.py").write_text("def wt_api(): pass\n")
        self._write_cfg(tmp_path, cfg_text)
        digest = get_same_repo_digest(tmp_path)
        assert "core_api" in digest and "wt_api" in digest

    @pytest.mark.parametrize(
        ("cfg_text", "message"),
        [
            (
                "same_repo: {exclude_dirs: [.worktrees]}\nsame_repo: {}\n",
                "duplicate top-level 'same_repo' key",
            ),
            (
                "same_repo:\n  exclude_dirs: [.worktrees]\n  exclude_dirs: []\n",
                "duplicate key 'exclude_dirs' in 'same_repo'",
            ),
        ],
        ids=["same-repo", "exclude-dirs"],
    )
    def test_explicit_duplicate_config_keys_stop_before_scan(
        self, tmp_path, monkeypatch, cfg_text, message
    ):
        from code_forge import conventions
        from code_forge.errors import ConventionsConfigError

        self._write_cfg(tmp_path, cfg_text)
        monkeypatch.setattr(
            conventions,
            "_extract_python_public_names",
            lambda *args, **kwargs: pytest.fail("started scan despite duplicate config"),
        )
        with pytest.raises(ConventionsConfigError, match=message):
            get_same_repo_digest(tmp_path)

    def test_unrelated_duplicate_legacy_key_still_allows_exclusion(self, tmp_path):
        (tmp_path / ".worktrees").mkdir()
        (tmp_path / ".worktrees" / "wt.py").write_text("def worktree_hidden(): pass\n")
        (tmp_path / "core.py").write_text("def local_preserved(): pass\n")
        self._write_cfg(
            tmp_path, "siblings: []\nsiblings: []\nsame_repo: {exclude_dirs: [.worktrees]}\n"
        )
        digest = get_same_repo_digest(tmp_path)
        assert "local_preserved" in digest
        assert "worktree_hidden" not in digest

    def test_opt_in_excludes_root_worktrees_without_traversal(self, tmp_path, monkeypatch):
        from code_forge import conventions

        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "core.py").write_text("def core_api(): pass\n")
        excluded = tmp_path / ".worktrees"
        (excluded / "wt1").mkdir(parents=True)
        (excluded / "wt1" / "leak.py").write_text("def leaked_wt_symbol(): pass\n")
        deep_same = tmp_path / "tests" / "fixtures" / ".worktrees"
        deep_same.mkdir(parents=True)
        (deep_same / "keep.py").write_text("def deep_fixture_symbol(): pass\n")
        self._write_cfg(tmp_path, "same_repo:\n  exclude_dirs:\n    - .worktrees\n")

        real_walk = conventions._walk_source
        walk_visited: list[Path] = []
        repo_real = tmp_path.resolve()

        def tracked_walk(*args, **kwargs):
            for dirpath, dirs, files in real_walk(*args, **kwargs):
                walk_visited.append(Path(dirpath).resolve().relative_to(repo_real))
                yield dirpath, dirs, files

        monkeypatch.setattr(conventions, "_walk_source", tracked_walk)
        scandir_hits = self._track_excluded_scandir(monkeypatch, excluded)

        digest = get_same_repo_digest(tmp_path)
        assert "core_api" in digest and "deep_fixture_symbol" in digest
        assert "leaked_wt_symbol" not in digest
        assert scandir_hits == []
        assert not any(p == Path(".worktrees") or Path(".worktrees") in p.parents for p in walk_visited)
        assert Path("tests/fixtures/.worktrees") in walk_visited

    def test_exclusion_component_match_preserves_pathlib_semantics(self):
        from code_forge.conventions import _matches_excluded_rel_dir

        for path_type in (PurePosixPath, PureWindowsPath):
            for raw in (
                ".",
                "src",
                "src/generated",
                "src/generated/child",
                "src/generatedly/child",
                "src/SUB/generated/child",
                "SRC/GENERATED/child",
                "Sib/generated/child",
            ):
                path = path_type(raw)
                for dirs in (
                    [],
                    ["src/generated"],
                    [".", "src/generated"],
                    ["src/generated", "a", "b", "c", "d", "e"],
                ):
                    excluded = frozenset(map(path_type, dirs))
                    expected = any(p.parts and p in excluded for p in (path, *path.parents))
                    assert _matches_excluded_rel_dir(path, excluded) == expected

    def test_src_layout_prunes_repo_relative_subpath_without_traversal(self, tmp_path, monkeypatch):
        (tmp_path / "src" / "core").mkdir(parents=True)
        (tmp_path / "src" / "core" / "mod.py").write_text("def kept_src_fn(): pass\n")
        gen = tmp_path / "src" / "generated"
        gen.mkdir(parents=True)
        (gen / "big.py").write_text("def excluded_gen_fn(): pass\n")
        nested = tmp_path / "src" / "nested" / "src" / "generated"
        nested.mkdir(parents=True)
        (nested / "ok.py").write_text("def kept_nested_gen_fn(): pass\n")
        self._write_cfg(tmp_path, "same_repo:\n  exclude_dirs:\n    - src/generated\n")

        scandir_hits = self._track_excluded_scandir(monkeypatch, gen)
        digest = get_same_repo_digest(tmp_path)
        assert "kept_src_fn" in digest and "kept_nested_gen_fn" in digest
        assert "excluded_gen_fn" not in digest
        assert scandir_hits == []

    def test_src_symlink_to_pkg_prunes_physical_subpath_without_visiting(self, tmp_path, monkeypatch):
        from code_forge import conventions

        (tmp_path / "pkg" / "core").mkdir(parents=True)
        (tmp_path / "pkg" / "core" / "api.py").write_text("def pkg_core_fn(): pass\n")
        gen = tmp_path / "pkg" / "generated"
        (gen / "sub").mkdir(parents=True)
        (gen / "sub" / "gen.py").write_text("def pkg_generated_fn(): pass\n")
        deep = tmp_path / "pkg" / "nested" / "pkg" / "generated"
        deep.mkdir(parents=True)
        (deep / "deep.py").write_text("def pkg_deep_kept_fn(): pass\n")
        (tmp_path / "src").symlink_to("pkg", target_is_directory=True)
        self._write_cfg(tmp_path, "same_repo:\n  exclude_dirs:\n    - pkg/generated\n")

        real_walk = conventions._walk_source
        gen_real = gen.resolve()
        walk_hits: list[Path] = []

        def tracked_walk(*args, **kwargs):
            for dirpath, dirs, files in real_walk(*args, **kwargs):
                resolved = Path(os.path.realpath(dirpath)).resolve()
                if resolved == gen_real or gen_real in resolved.parents:
                    walk_hits.append(resolved)
                yield dirpath, dirs, files

        monkeypatch.setattr(conventions, "_walk_source", tracked_walk)
        scandir_hits = self._track_excluded_scandir(monkeypatch, gen)

        digest = get_same_repo_digest(tmp_path)
        assert "pkg_core_fn" in digest and "pkg_deep_kept_fn" in digest
        assert "pkg_generated_fn" not in digest
        assert walk_hits == [] and scandir_hits == []

    def test_directory_symlink_to_excluded_target_is_pruned_without_visiting(
        self, tmp_path, monkeypatch
    ):
        excluded = tmp_path / ".worktrees"
        excluded.mkdir()
        (excluded / "hidden.py").write_text("def hidden_via_alias(): pass\n")
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "visible.py").write_text("def visible_fn(): pass\n")
        (tmp_path / "pkg" / "alias_wt").symlink_to("../.worktrees", target_is_directory=True)
        self._write_cfg(tmp_path, "same_repo:\n  exclude_dirs:\n    - .worktrees\n")

        hits = self._track_excluded_scandir(monkeypatch, excluded)
        digest = get_same_repo_digest(tmp_path)
        assert "visible_fn" in digest and "hidden_via_alias" not in digest
        assert hits == []

    @pytest.mark.parametrize(
        "layout",
        [
            "flat-direct",
            "src-direct",
            "multi-hop",
            "via-dir-symlink",
            "bounce-through-excluded",
            "dangling-into-excluded",
            "deep-link-dotdot-kept",
        ],
    )
    def test_file_symlink_pointing_into_excluded_dir_is_not_read_or_extracted(
        self, tmp_path, monkeypatch, layout
    ):
        from code_forge import conventions

        excluded_wt = tmp_path / ".worktrees" / "wt1"
        excluded_wt.mkdir(parents=True)
        (excluded_wt / "leaked.py").write_text("def leaked_via_file_symlink(): pass\n")

        deep_ok_dir = tmp_path / "tests" / "fixtures" / ".worktrees"
        deep_ok_dir.mkdir(parents=True)
        (deep_ok_dir / "kept.py").write_text("def kept_deep_target(): pass\n")

        scan_dir = tmp_path / ("pkg" if layout == "flat-direct" else "src")
        scan_dir.mkdir()
        (scan_dir / "visible.py").write_text("def visible_local(): pass\n")
        (scan_dir / "alias_keep.py").symlink_to("../tests/fixtures/.worktrees/kept.py")

        if layout in ("flat-direct", "src-direct"):
            (scan_dir / "alias_leak.py").symlink_to("../.worktrees/wt1/leaked.py")
        elif layout == "multi-hop":
            (tmp_path / "pkg").mkdir()
            (tmp_path / "pkg" / "hop2.py").symlink_to("../.worktrees/wt1/leaked.py")
            (scan_dir / "hop1.py").symlink_to("../pkg/hop2.py")
        elif layout == "via-dir-symlink":
            (tmp_path / "pkg").mkdir()
            (tmp_path / "pkg" / "dir_link").symlink_to("../.worktrees/wt1", target_is_directory=True)
            (scan_dir / "via_dir.py").symlink_to("../pkg/dir_link/leaked.py")
        elif layout == "bounce-through-excluded":
            unwalked = tmp_path / "scratch"
            unwalked.mkdir()
            (unwalked / "bounced.py").write_text("def leaked_via_file_symlink(): pass\n")
            (excluded_wt / "bounce.py").symlink_to("../../scratch/bounced.py")
            (scan_dir / "sneak.py").symlink_to("../.worktrees/wt1/bounce.py")
        elif layout == "dangling-into-excluded":
            (scan_dir / "dangling.py").symlink_to("../.worktrees/wt1/missing.py")
            (scan_dir / "alias_leak.py").symlink_to("../.worktrees/wt1/leaked.py")
        else:
            (tmp_path / "tests" / "fixtures" / "sub").mkdir(parents=True)
            (tmp_path / "deep_link").symlink_to("tests/fixtures/sub", target_is_directory=True)
            (scan_dir / "alias_keep.py").unlink()
            (scan_dir / "alias_dotdot_keep.py").symlink_to("../deep_link/../.worktrees/kept.py")
            (scan_dir / "alias_leak.py").symlink_to("../.worktrees/wt1/leaked.py")

        self._write_cfg(tmp_path, "same_repo:\n  exclude_dirs:\n    - .worktrees\n")

        real_read = conventions._read_regular_text
        real_open_scan = conventions._open_scan_file
        excluded_access: list[Path] = []
        excluded_root = (tmp_path / ".worktrees").resolve()

        def track_read(path, *args, **kwargs):
            resolved = Path(os.path.realpath(str(path))).resolve()
            if resolved == excluded_root or excluded_root in resolved.parents:
                excluded_access.append(resolved)
            return real_read(path, *args, **kwargs)

        def track_open(path, *args, **kwargs):
            resolved = Path(os.path.realpath(str(path))).resolve()
            if resolved == excluded_root or excluded_root in resolved.parents:
                excluded_access.append(resolved)
            return real_open_scan(path, *args, **kwargs)

        monkeypatch.setattr(conventions, "_read_regular_text", track_read)
        monkeypatch.setattr(conventions, "_open_scan_file", track_open)

        digest = get_same_repo_digest(tmp_path)
        assert "visible_local" in digest and "kept_deep_target" in digest
        assert "leaked_via_file_symlink" not in digest
        assert excluded_access == []

    def test_single_descriptor_open_on_conventions_yaml(self, tmp_path, monkeypatch):
        import errno
        from code_forge import conventions

        (tmp_path / "mod.py").write_text("def single_pass_fn(): pass\n")
        self._write_cfg(tmp_path, "same_repo:\n  exclude_dirs:\n    - .worktrees\n")

        real_open_beneath = conventions._open_beneath
        cfg_fds: list[int] = []

        def tracked_open_beneath(directory_fd, relative, flags):
            fd = real_open_beneath(directory_fd, relative, flags)
            if Path(relative) == Path(".code-forge") / "conventions.yaml":
                cfg_fds.append(fd)
            return fd

        monkeypatch.setattr(conventions, "_open_beneath", tracked_open_beneath)
        assert "single_pass_fn" in get_same_repo_digest(tmp_path)
        assert len(cfg_fds) == 1
        with pytest.raises(OSError) as exc_info:
            os.close(cfg_fds[0])
        assert exc_info.value.errno == errno.EBADF

    def test_sibling_isolation_and_local_config_independence(self, tmp_path):
        import subprocess

        repo = tmp_path / "primary"
        sibling = tmp_path / "sibling"
        (repo / "pkg").mkdir(parents=True)
        (repo / "pkg" / "local.py").write_text("def primary_kept(): pass\n")
        (repo / ".worktrees" / "w1").mkdir(parents=True)
        (repo / ".worktrees" / "w1" / "drop.py").write_text("def primary_dropped(): pass\n")
        self._write_cfg(
            repo,
            "siblings:\n  - ../sibling\nsame_repo:\n  exclude_dirs:\n    - .worktrees\n",
        )

        (sibling / "pkg").mkdir(parents=True)
        (sibling / "pkg" / "sib.py").write_text("def sibling_kept(): pass\n")
        (sibling / ".worktrees" / "sw1").mkdir(parents=True)
        (sibling / ".worktrees" / "sw1" / "sib_wt.py").write_text("def sibling_worktree_kept(): pass\n")
        self._write_cfg(
            sibling,
            "same_repo:\n  exclude_dirs:\n    - .worktrees\n    - ../invalid_in_sibling\n",
        )
        for cmd in (
            ["git", "init", "-q", str(sibling)],
            ["git", "-C", str(sibling), "add", "-A"],
            [
                "git",
                "-C",
                str(sibling),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "-qm",
                "sibling fixture",
            ],
        ):
            subprocess.run(cmd, capture_output=True, text=True, check=True)

        digest = get_digest(repo)
        assert "primary_kept" in digest and "primary_dropped" not in digest
        assert "sibling_kept" in digest and "sibling_worktree_kept" in digest

    def test_cli_assemble_post_image_maps_invalid_config_to_cli_error(self, tmp_path):
        from code_forge.cli import _assemble_post_image
        from code_forge.errors import CliError

        self._write_cfg(tmp_path, "same_repo:\n  exclude_dirs:\n    - ../outside\n")
        with pytest.raises(CliError, match=r"^conventions\.yaml:"):
            _assemble_post_image(tmp_path, "")

    @pytest.mark.parametrize(
        ("payload", "pattern"),
        [
            (b"same_repo:\n", "'same_repo' must be a mapping"),
            (b"same_repo:\n  - .worktrees\n", "'same_repo' must be a mapping"),
            (b"same_repo: .worktrees\n", "'same_repo' must be a mapping"),
            (b"same_repo:\n  bad_key: []\n", "unknown key"),
            (b"same_repo:\n  123: []\n", "unknown key"),
            (b"same_repo:\n  exclude_dirs:\n", "'same_repo.exclude_dirs' must be a list"),
            (
                b"same_repo:\n  exclude_dirs: .worktrees\n",
                "'same_repo.exclude_dirs' must be a list",
            ),
            (b"same_repo:\n  exclude_dirs:\n    - 123\n", "must be a string"),
            (b"same_repo:\n  exclude_dirs:\n    - true\n", "must be a string"),
            (b"same_repo:\n  exclude_dirs:\n    - ''\n", "non-empty trimmed path"),
            (
                b"same_repo:\n  exclude_dirs:\n    - ' .worktrees'\n",
                "non-empty trimmed path",
            ),
            (b"same_repo:\n  exclude_dirs:\n    - .\n", "invalid segment"),
            (b"same_repo:\n  exclude_dirs:\n    - ./.worktrees\n", "invalid segment"),
            (b"same_repo:\n  exclude_dirs:\n    - ../sibling\n", "invalid segment"),
            (b"same_repo:\n  exclude_dirs:\n    - a/../b\n", "invalid segment"),
            (b"same_repo:\n  exclude_dirs:\n    - .worktrees/\n", "invalid segment"),
            (b"same_repo:\n  exclude_dirs:\n    - a//b\n", "invalid segment"),
            (b"same_repo:\n  exclude_dirs:\n    - 'a\\b'\n", "invalid character"),
            (b"same_repo:\n  exclude_dirs:\n    - /abs/path\n", "repo-root relative"),
        ],
    )
    def test_invalid_same_repo_config_raises_hard_error(self, tmp_path, payload, pattern):
        from code_forge.errors import ConventionsConfigError

        (tmp_path / "mod.py").write_text("def sample_fn(): pass\n")
        self._write_cfg(tmp_path, payload)
        with pytest.raises(ConventionsConfigError, match=pattern):
            get_same_repo_digest(tmp_path)


def test_same_repo_exclusions_skip_resolving_leaf_directories(tmp_path, monkeypatch):
    from code_forge import conventions

    (tmp_path / "leaf").mkdir()
    (tmp_path / "leaf" / "api.py").write_text("def kept(): pass\n")
    (tmp_path / "pruned").mkdir()
    (tmp_path / "pruned" / "bad.py").write_text("def pruned_name(): pass\n")
    config = tmp_path / ".code-forge" / "conventions.yaml"
    config.parent.mkdir()
    config.write_text("same_repo:\n  exclude_dirs: [pruned]\n")
    root = tmp_path.resolve()
    calls = []
    resolve_parent = conventions._physical_rel_to_root

    def observe(path, scan_root):
        calls.append(path)
        return resolve_parent(path, scan_root)

    monkeypatch.setattr(conventions, "_physical_rel_to_root", observe)
    digest = conventions.get_same_repo_digest(tmp_path)
    assert "kept" in digest
    assert "pruned_name" not in digest
    assert root in calls
    assert root / "leaf" not in calls
