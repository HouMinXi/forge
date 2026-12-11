# SPDX-License-Identifier: Apache-2.0
"""Opt-in launch observation. This is diagnostics, never review authority."""

import json
import os
import re
import stat
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

CAPTURE_ENV = "_FORGE_RUNTIME_IDENTITY_DIRECTORY"
_PREFIX = "forge-runtime-identity-"
_NAME = "identity.json"
_MAX_BYTES = 8192


def publish_launch_identity(directory: str, identity: dict) -> None:
    """Record the actual entry process, without touching report streams."""
    root = Path(directory)
    scratch = None
    try:
        if not root.is_absolute() or not root.name.startswith(_PREFIX):
            return
        info = root.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or not hasattr(os, "getuid")
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            return
        raw = json.dumps({"pid": os.getpid(), "identity": identity}).encode("ascii")
        if len(raw) > _MAX_BYTES:
            return
        with tempfile.NamedTemporaryFile(dir=root, prefix=".identity-", delete=False) as stream:
            scratch = stream.name
            stream.write(raw)
        os.link(scratch, root / _NAME)
    except (OSError, ValueError, NotImplementedError):
        pass  # An absent observation is unknown, not a review failure.
    finally:
        if scratch is not None:
            with suppress(OSError):
                os.unlink(scratch)


_FIELDS = {
    "version",
    "package_path",
    "package_path_escaped",
    "layout",
    "selection",
    "source_binding_sha256",
}


def _valid_identity(value: Any) -> bool:
    if type(value) is not dict or value.keys() != _FIELDS:
        return False
    for key in _FIELDS - {"package_path_escaped"}:
        text = value[key]
        if type(text) is not str or not text or not text.isprintable():
            return False
    return (
        type(value["package_path_escaped"]) is bool
        and Path(value["package_path"]).is_absolute()
        and value["layout"] in ("wheel", "static", "link-tree", "finder")
        and value["selection"] in ("installed", "worktree")
        and not (value["selection"] == "worktree" and value["layout"] == "wheel")
        and re.fullmatch(r"[0-9a-f]{64}", value["source_binding_sha256"]) is not None
    )


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate launch identity key")
    return result


class ReviewIdentityCapture:
    """A separate, initially empty directory for one review process."""

    def __init__(self) -> None:
        self._directory = tempfile.TemporaryDirectory(prefix=_PREFIX, ignore_cleanup_errors=True)
        self.directory = Path(self._directory.name).absolute()
        self.pid: int | None = None

    def close(self) -> None:
        with suppress(OSError):
            self._directory.cleanup()

    def read(self) -> dict | None:
        if self.pid is None:
            return None
        try:
            path = self.directory / _NAME
            if path.is_symlink():
                return None
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
            with open(path, "rb", opener=lambda path, _: os.open(path, flags)) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return None
                raw = stream.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                return None
            envelope = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_object)
            if (
                type(envelope) is not dict
                or envelope.keys() != {"pid", "identity"}
                or type(envelope["pid"]) is not int
                or envelope["pid"] != self.pid
                or not _valid_identity(envelope["identity"])
            ):
                return None
        except (OSError, ValueError, RecursionError):
            return None
        return envelope["identity"]
