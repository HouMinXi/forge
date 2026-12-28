# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Mutation testing integration via mutmut subprocess.

Python-only MVP. Runs mutmut on diff-scoped files and parses survivors.
Swappable design: keep subprocess calls in one place so future language
runners (cargo-mutants, go-mutesting) can replace implementation without
changing the l2_runner interface.

mutmut integration notes (>=3.4, where source_paths replaced the old key):
- No --paths-to-mutate CLI flag; use setup.cfg [mutmut] source_paths.
- Run cwd MUST be project root (where src/ and tests/ live).
- source_paths must be relative to project root.
- PYTHONPATH must point into src/ so imports resolve without src. prefix.
- results format: "    module.fn__mutmut_N: status" (one per line).
- Any non-zero exit code from mutmut run is a hard error.
- mutmut 3.x has no --config flag: it reads pyproject.toml [tool.mutmut]
  first, else setup.cfg [mutmut]. A project that already has either
  (gxcicd's language_inventory job) used to skip the whole gate.
- A leased workspace preserves original configuration nodes and cache,
  publishes scoped setup.cfg and hides [tool.mutmut]. Complete owned
  teardown permits restoration; incomplete or foreign states retain
  recovery artifacts and produce infrastructure evidence.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from code_forge import host_idle
from code_forge.baseline_guard import _run_baseline_guard, _strip_venv_from_env, env_retry_record

from ._mutation_process import (
    MutationProcessError,
    _bind_cancellation_evidence,
    limit_address_space,
    run_owned_command,
)
from ._mutation_workspace import MutationWorkspace, MutationWorkspaceError, OrphanMutationContainerError
from .disposition import Disposition
from .errors import BaselineResolutionError
from .git import git_subprocess_env
from .mutation_config import DEFAULT_MUTATION_TIMEOUT, DEFAULT_TEST_TIMEOUT, validate_mutation_timeout
from .state import StateFinding

# Marker in the scoped setup.cfg. User files without it are snapshotted
# and restored after the run; a leftover marked file is deleted.
_CODE_FORGE_CFG_MARKER = "# managed-by-code-forge-mutation"
MUTATION_IMPORT_PROBE_TIMEOUT_S = 30
MUTATION_RESULTS_TIMEOUT_S = 10


@dataclass
class Survivor:
    """A mutant that survived (no test killed it)."""

    mutant_name: str  # mutmut 3.x identifier e.g. "code_forge.mutation.x_run__mutmut_1"
    file: str  # source file (empty; mutmut 3.x results omit file paths)


class MutationOutcome(TypedDict):
    """Terminal evidence for the supported Python measurement and sibling notes."""

    status: Literal["done", "error"]
    baseline_passed: bool
    survivors: list[str]
    skipped: list[str]
    infra_errors: list[str]
    inventory: dict[str, str]
    message: str
    survivor_details_version: NotRequired[int]
    survivor_details: list[dict]
    completed_measurement: bool
    review_context: dict | None
    baseline_env_retry: NotRequired[dict]


def _mutation_outcome(
    findings: list[StateFinding],
    infra: list[str],
    evidence: dict,
    *,
    review_context: dict | None = None,
) -> MutationOutcome:
    from .mutation_findings import (
        is_mutation_diagnostic,
        is_mutation_survivor,
        mutation_survivor_details,
    )

    errors = [f.description for f in findings if f.id == "MUTATION_ERROR" or is_mutation_diagnostic(f)]
    skipped = [f.description for f in findings if f.id == "MUTATION_SKIPPED"]
    errors.extend(infra)
    completed = evidence.get("completed_measurement", evidence.get("baseline_passed")) is True
    if not completed:
        errors.extend(skipped)
        if not errors:
            errors.append("mutation did not prove its baseline and completed measurement")
    outcome: MutationOutcome = {
        "status": "error" if errors else "done",
        "baseline_passed": completed and not errors,
        "survivors": [f.id for f in findings if is_mutation_survivor(f)],
        "skipped": skipped,
        "infra_errors": list(infra),
        "inventory": evidence.get("inventory", {}),
        "message": "\n".join(errors),
        "survivor_details": mutation_survivor_details(findings) if not errors else [],
        "completed_measurement": evidence.get("completed_measurement") is True and not errors,
        "review_context": review_context if not errors else None,
    }
    # Preserve failure/cleanup metadata for the bound consumer. Dropping a
    # failed cleanup marker would manufacture a successful canonical carrier.
    for key in (
        "publication_error",
        "cancellation_type",
        "cleanup_error",
        "process_failure",
        "cancelled",
        "cleanup_complete",
        "baseline_env_retry",
    ):
        if key in evidence:
            outcome[key] = evidence[key]
    if review_context is not None:
        outcome["survivor_details_version"] = 1
    return outcome


# #135: test code is identified by a tests/ directory, not by file name. A
# module like pkg/test_helpers.py or pkg/api_test.py is production code and
# must be mutated (and must not make a diff "tests-only"). A singular test/
# directory stays production (see test_mutation_venv case2/case5). Repos that keep tests elsewhere say so in
# the trusted gate.yaml mutation_skip_globs.
_DEFAULT_MUTATION_SKIP_GLOBS = [
    "tests/**",
    "**/tests/**",
    "**/conftest.py",
]


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a glob so * and ? stay inside one path segment.

    ** matches across directories. fnmatch lets * cross /, which made
    **/test_*.py skip a production file under a test_* directory.
    """
    i = 0
    n = len(pattern)
    parts: list[str] = ["^"]
    while i < n:
        char = pattern[i]
        if char == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                i += 2
                if i < n and pattern[i] == "/":
                    i += 1
                    parts.append("(?:.*/)?")
                else:
                    parts.append(".*")
            else:
                parts.append("[^/]*")
                i += 1
        elif char == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(char))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _glob_match(posix: str, pattern: str) -> bool:
    return _glob_to_regex(pattern).fullmatch(posix) is not None


def _matches_glob(path: str, pattern: str, cwd: Path | str | None = None) -> bool:
    """Match a path against a glob pattern.

    Handles POSIX normalization, directory patterns, and basename patterns.
    A single * does not cross /.
    """
    posix = path.replace("\\", "/")
    if cwd is not None and Path(path).is_absolute():
        try:
            posix = str(Path(path).relative_to(cwd)).replace("\\", "/")
        except ValueError:
            pass

    # A pattern with no slash matches the filename at any depth.
    if "/" not in pattern:
        filename = posix.rsplit("/", 1)[-1]
        if _glob_match(filename, pattern):
            return True

    effective = pattern
    if effective.endswith("/") and not effective.endswith("**/"):
        effective = effective + "**"

    if _glob_match(posix, effective):
        return True

    # Absolute path, relative pattern: match against each suffix.
    if posix.startswith("/") and not effective.startswith("/"):
        parts = posix.lstrip("/").split("/")
        for i in range(len(parts)):
            if _glob_match("/".join(parts[i:]), effective):
                return True

    return False


def _is_test_path(
    path: str,
    skip_globs: list[str] | None = None,
    include_globs: list[str] | None = None,
    cwd: Path | str | None = None,
) -> bool:
    """True for a path that should be excluded from mutation.

    Include globs take precedence over skip globs.
    When skip_globs is None, defaults to files under a tests/
    directory and conftest.py files (#135: never by file name alone).
    """
    effective_skips = _DEFAULT_MUTATION_SKIP_GLOBS if skip_globs is None else skip_globs
    effective_includes = [] if include_globs is None else include_globs

    for pat in effective_includes:
        if _matches_glob(path, pat, cwd=cwd):
            return False

    for pat in effective_skips:
        if _matches_glob(path, pat, cwd=cwd):
            return True

    return False


# Resource guards for the mutmut subprocess tree. mutmut >=3.4 defaults
# --max-children to os.cpu_count(); every child is a forked interpreter
# running the gate's pytest selection, so on a 16-core host the default
# fans out to cpu_count() full-suite processes and the OOM killer takes
# the whole review service (measured: 6.3G memory peak, forge reviewing
# its own cli.py+mutation.py diff, 2026-09-15). The cap bounds fan-out;
# the address-space limit is a backstop so an accidental blow-up kills
# one child with MemoryError instead of the service.
_DEFAULT_MAX_CHILDREN_CAP = 4
_DEFAULT_MEMORY_LIMIT_BYTES = 8 * 1024**3
_ENV_MAX_CHILDREN = "FORGE_MUTATION_MAX_CHILDREN"
_ENV_MEMORY_LIMIT_MB = "FORGE_MUTATION_MEMORY_LIMIT_MB"


def _effective_max_children(max_children: int | None) -> int:
    """Resolve the mutmut --max-children value.

    An explicit argument wins. The default is min(cpu_count, cap) because
    mutmut's own default is raw cpu_count -- the fan-out that OOM'd the
    review service. FORGE_MUTATION_MAX_CHILDREN overrides the default for
    ops emergencies without a code change.
    """
    if max_children is not None:
        return max(1, max_children)
    env = os.environ.get(_ENV_MAX_CHILDREN)
    if env:
        try:
            return max(1, int(env))
        except ValueError:
            pass
    return min(os.cpu_count() or 4, _DEFAULT_MAX_CHILDREN_CAP)


def _memory_limit_bytes(memory_limit_bytes: int | None) -> int:
    """Resolve the RLIMIT_AS ceiling for the mutmut process tree."""
    if memory_limit_bytes is not None:
        return memory_limit_bytes
    env = os.environ.get(_ENV_MEMORY_LIMIT_MB)
    if env:
        try:
            return int(env) * 1024**2
        except ValueError:
            pass
    return _DEFAULT_MEMORY_LIMIT_BYTES


def _limit_address_space(memory_limit_bytes: int) -> None:
    """preexec_fn: cap address space so runaway children fail bounded.

    mutmut forks one child per mutant and the limit is inherited, so a
    single runaway mutant kills itself with MemoryError instead of the
    OOM killer taking the whole review service. POSIX only.

    The hard ceiling cannot be raised. An outer prlimit already below the
    requested cap must be kept, not treated as a launch failure.
    """
    limit_address_space(memory_limit_bytes)


_MUTATION_STAGE_EXCLUSION = "not integration and not source_scan"


def _exclude_unmirrorable_tests(selection: list[str]) -> list[str]:
    """Add the mutation-stage marker exclusions to mutmut's selection.

    The per-mutant loop re-runs the gate's pytest selection once per
    mutant. Two kinds of test do not survive that loop:

    'integration' spawns real mutation runs, nesting a full mutmut tree
    inside every mutant child.

    'source_scan' greps the source tree as data. Inside the mirror that
    tree is mutmut's rewritten copy, so a mutated string literal reads as
    the very violation the scan forbids, at a line number past the end of
    the real file.

    The R1 gate baseline still runs both unchanged; this narrows only the
    mutation stage's repeated runs.
    """
    result = list(selection)
    for i, tok in enumerate(result):
        if tok == "-m" and i + 1 < len(result):
            result[i + 1] = f"({result[i + 1]}) and ({_MUTATION_STAGE_EXCLUSION})"
            return result
    return result + ["-m", _MUTATION_STAGE_EXCLUSION]


def _source_roots(
    py_files: list[str],
    skip_globs: list[str] | None = None,
    include_globs: list[str] | None = None,
    cwd: Path | str | None = None,
) -> list[str]:
    """Derive mirror roots from diff-scoped python files.

    mutmut copies only source_paths into the mutants/ mirror, and the
    tests then run from inside that mirror. Scoping source_paths to the
    diff FILES alone mirrors single files without their package, so
    imports die under mutants/. The mirror must carry the whole top-level
    source tree; diff scoping belongs to only_mutate instead.
    """
    roots: set[str] = set()
    for f in py_files:
        if _is_test_path(f, skip_globs=skip_globs, include_globs=include_globs, cwd=cwd):
            continue
        # Mutmut config is POSIX; Windows diffs still arrive with "\\".
        posix = f.replace("\\", "/")
        if cwd is not None and Path(f).is_absolute():
            try:
                posix = str(Path(f).relative_to(cwd)).replace("\\", "/")
            except ValueError:
                pass
        head, sep, _ = posix.partition("/")
        roots.add(head if sep else posix)
    return sorted(roots)


def _baseline_test_selection(baseline_cmd: list[str]) -> list[str]:
    """Extract the pytest argument tail from a baseline command.

    The command may invoke pytest directly ([.../bin/pytest, tests/, -q])
    or through an interpreter ([python3, -m, pytest, tests/]). Only the
    tokens after the pytest executable are pytest arguments; the
    interpreter prefix (-m pytest included) must not leak into
    pytest_add_cli_args_test_selection, where '-m' would be parsed as a
    marker expression. A command with no pytest token returns empty:
    the previous fallback leaked the command tail (e.g. -m unittest)
    into mutmut's pytest selection.
    """
    for i, tok in enumerate(baseline_cmd):
        if _is_pytest_token(tok):
            return list(baseline_cmd[i + 1 :])
    return []


def _is_pytest_token(tok: str) -> bool:
    """True for pytest, .../pytest, pytest.exe, ...\\pytest.exe."""
    name = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.removesuffix(".exe") == "pytest"


def _build_mutmut_config(
    py_files: list[str],
    baseline_cmd: list[str],
    also_copy: list[str] | None = None,
    skip_globs: list[str] | None = None,
    include_globs: list[str] | None = None,
    cwd: Path | str | None = None,
) -> str:
    """Render the temporary [mutmut] setup.cfg content.

    source_paths mirrors whole source roots (importability), only_mutate
    keeps mutation diff-scoped (production files only; mutating the
    test suite poisons stats collection), and the test selection reuses
    the gate's baseline arguments so stats collection runs exactly the
    tests the gate trusts.

    also_copy: extra relative paths copied into the mutants/ mirror
    (mutmut also_copy). Empty or whitespace entries are dropped.
    """
    roots = _source_roots(py_files, skip_globs=skip_globs, include_globs=include_globs, cwd=cwd)
    mutate = [
        f
        for f in py_files
        if not _is_test_path(f, skip_globs=skip_globs, include_globs=include_globs, cwd=cwd)
    ]
    if not mutate:
        raise ValueError(
            "no production files to mutate; tests-only diffs must skip before writing setup.cfg"
        )
    lines = [
        _CODE_FORGE_CFG_MARKER,
        "[mutmut]",
        "source_paths=" + "\n    ".join(roots),
        "only_mutate=" + "\n    ".join(mutate),
    ]
    # mutmut splits this value on newlines, so a space-joined string arrives
    # as one argv token ("-q --ignore=x") that pytest rejects with exit 4.
    # One argument per line, first on the key line (a bare key plus indented
    # continuations leaves a leading newline mutmut keeps as an empty token).
    # The selection is narrowed to unit scope: integration tests spawn real
    # mutation runs and would nest a mutmut tree inside every mutant child.
    selection = _exclude_unmirrorable_tests(_baseline_test_selection(baseline_cmd))
    also_copy = [p for p in (also_copy or []) if p.strip()]
    for value in (*roots, *mutate, *selection, *also_copy):
        if "\n" in value or "\r" in value:
            raise ValueError("mutmut config values must not contain newline characters")
    if selection:
        lines.append("pytest_add_cli_args_test_selection=" + selection[0])
        lines.extend("    " + a for a in selection[1:])
    if also_copy:
        # First path on the key line. An empty also_copy= plus
        # indented continuations parses, but leaves a leading
        # newline that mutmut then keeps as an empty Path.
        lines.append("also_copy=" + also_copy[0])
        lines.extend("    " + p for p in also_copy[1:])

    return "\n".join(lines) + "\n"


_CHILD_ENV_PLUGIN = "mutation_child_env.py"

_UNSET = object()
_PYTEST_CONFIG_NAMES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)
_PYTEST_ARGS_OPTIONS = frozenset(
    {"norecursedirs", "testpaths", "python_files", "python_classes", "python_functions", "pythonpath"}
)
_PYTEST_MIRROR_ORDER = (
    "norecursedirs",
    "testpaths",
    "python_files",
    "python_classes",
    "python_functions",
    "pythonpath",
    "markers",
    "parametrize_long_str_id_strategy",
    "asyncio_mode",
    "asyncio_default_fixture_loop_scope",
    "asyncio_default_test_loop_scope",
)
_ADDOPTS_SAFE = frozenset(
    {
        "-q",
        "-v",
        "-x",
        "--strict-markers",
        "--strict-config",
        "--disable-warnings",
        "--no-header",
        "--no-summary",
        "-ra",
        "-rf",
        "-rfE",
    }
)
_ADDOPTS_SAFE_PREFIXES = ("--tb=", "--color=")
_ALLOWED_VALUES = {
    "parametrize_long_str_id_strategy": ("short", "sha256", "legacy", "disallow"),
    "asyncio_mode": ("strict", "auto"),
    "asyncio_default_fixture_loop_scope": (
        "function",
        "class",
        "module",
        "package",
        "session",
        "fixture-scope",
    ),
    "asyncio_default_test_loop_scope": ("function", "class", "module", "package", "session"),
}


def _parse_ini(data: bytes, label: str) -> dict[str, dict[str, str]]:
    try:
        import iniconfig
    except ImportError as exc:
        raise MutationWorkspaceError(
            "pytest INI discovery requires iniconfig in the Forge runtime"
        ) from exc

    try:
        sections = iniconfig.IniConfig(label, data=data.decode("utf-8")).sections
        return {name: dict(section.items()) for name, section in sections.items()}
    except (UnicodeDecodeError, iniconfig.ParseError) as exc:
        raise MutationWorkspaceError(f"cannot parse pytest config {label}") from exc


def _parse_toml(data: bytes, label: str) -> dict:
    import tomllib

    try:
        return tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError, RecursionError) as exc:
        raise MutationWorkspaceError(f"cannot parse pytest config {label}") from exc


def _toml_table(
    document: dict, label: str, *, tool: bool = False, legacy: bool = False
) -> tuple[str, dict] | None:
    if tool:
        tool_table = document.get("tool", {})
        table = tool_table.get("pytest", {}) if isinstance(tool_table, dict) else None
        if not isinstance(table, dict):
            raise MutationWorkspaceError(f"[tool.pytest] in {label} must be a table")
        native = {} if legacy else {key: value for key, value in table.items() if key != "ini_options"}
        ini = table.get("ini_options")
        if native and ini:
            raise MutationWorkspaceError(f"mixed [tool.pytest] tables in {label}")
        if native:
            return ("toml", native)
        if ini is None:
            return None
        if not isinstance(ini, dict):
            raise MutationWorkspaceError(f"[tool.pytest.ini_options] in {label} must be a table")
        return (
            "ini",
            {key: value if isinstance(value, list) else str(value) for key, value in ini.items()},
        )
    if "pytest" in document:
        table = document["pytest"]
        if not isinstance(table, dict):
            raise MutationWorkspaceError(f"[pytest] in {label} must be a table")
        return ("toml", table)
    if any(not isinstance(value, dict) for value in document.values()):
        raise MutationWorkspaceError(f"pytest configuration in {label} must be under [pytest]")
    return None


def _load_pytest_config(
    name: str,
    suffix: str,
    data: bytes,
    label: str,
    *,
    legacy: bool = False,
    custom_toml_native: bool = True,
) -> tuple[str, dict] | None:
    if legacy and suffix == ".toml":
        return _toml_table(_parse_toml(data, label), label, tool=True, legacy=True)
    if name in ("pytest.toml", ".pytest.toml"):
        return _toml_table(_parse_toml(data, label), label) or ("toml", {})
    if name in ("pytest.ini", ".pytest.ini"):
        sections = _parse_ini(data, label)
        if legacy and name == ".pytest.ini" and "pytest" not in sections:
            return None
        return ("ini", sections.get("pytest", {}))
    if name == "pyproject.toml":
        return _toml_table(_parse_toml(data, label), label, tool=True)
    if name == "tox.ini" or suffix == ".ini":
        sections = _parse_ini(data, label)
        return ("ini", sections["pytest"]) if "pytest" in sections else None
    if name == "setup.cfg" or suffix == ".cfg":
        sections = _parse_ini(data, label)
        if "pytest" in sections:
            raise MutationWorkspaceError(
                f"[pytest] section in {label} is not supported; use [tool:pytest]"
            )
        return ("ini", sections["tool:pytest"]) if "tool:pytest" in sections else None
    if suffix == ".toml":
        document = _parse_toml(data, label)
        tool = _toml_table(document, label, tool=True)
        # pytest 9.0/9.1 used only the pyproject-style tables for arbitrary
        # TOML filenames. pytest 9.2 adds the standalone [pytest] form.
        if not custom_toml_native:
            return tool
        if tool is not None:
            if "pytest" in document:
                raise MutationWorkspaceError(f"cannot use both [pytest] and [tool.pytest] in {label}")
            return tool
        return _toml_table(document, label) or ("toml", {})
    raise MutationWorkspaceError(f"unsupported pytest config format: {label}")


def _resolve_explicit_config(root: Path, raw: str) -> Path:
    if not raw or any(char in raw for char in ("\0", "\n", "\r")) or ".." in Path(raw).parts:
        raise MutationWorkspaceError("invalid pytest -c path")
    root_abs = Path(os.path.abspath(root))
    candidate = Path(raw) if Path(raw).is_absolute() else root_abs / raw
    candidate = Path(os.path.normpath(str(candidate)))
    if candidate.parent != root_abs:
        raise MutationWorkspaceError("pytest -c config must be in the project root")
    return candidate


def _pytest_config_arg(command: list[str]) -> tuple[str | None, list[str]]:
    start = next((i + 1 for i, token in enumerate(command) if _is_pytest_token(token)), None)
    if start is None:
        return None, list(command)
    value, kept, index = None, list(command[:start]), start
    while index < len(command):
        arg = command[index]
        if arg == "--":
            kept.extend(command[index:])
            break
        if arg in ("-c", "--config-file"):
            if index + 1 >= len(command):
                raise MutationWorkspaceError(f"pytest {arg} requires a config path")
            value, index = command[index + 1], index + 2
        elif arg.startswith("--config-file="):
            value, index = arg.split("=", 1)[1], index + 1
        elif arg.startswith("-c="):
            value, index = arg[3:], index + 1
        elif arg.startswith("-c") and len(arg) > 2:
            value, index = arg[2:], index + 1
        else:
            kept.append(arg)
            index += 1
    return value, kept


_UNSAFE_NESTED_CONFIG = "<unsafe path>"


def _open_no_follow(parent_fd: int, name: str):
    try:
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except OSError:
        return _UNSAFE_NESTED_CONFIG


def _path_directory(root_fd: int, relative: Path):
    """Return an existing path's directory via layer-by-layer fd checks."""
    parts = relative.parts
    if not parts:
        return Path(".")
    fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            next_fd = _open_no_follow(fd, part)
            if next_fd is None:
                return None
            if next_fd == _UNSAFE_NESTED_CONFIG:
                return _UNSAFE_NESTED_CONFIG
            try:
                info = os.fstat(next_fd)
            except OSError:
                os.close(next_fd)
                return _UNSAFE_NESTED_CONFIG
            if not stat.S_ISDIR(info.st_mode):
                os.close(next_fd)
                return None
            os.close(fd)
            fd = next_fd
        next_fd = _open_no_follow(fd, parts[-1])
        if next_fd is None:
            return None
        if next_fd == _UNSAFE_NESTED_CONFIG:
            return _UNSAFE_NESTED_CONFIG
        try:
            info = os.fstat(next_fd)
        except OSError:
            return _UNSAFE_NESTED_CONFIG
        finally:
            os.close(next_fd)
        if stat.S_ISDIR(info.st_mode):
            return relative
        if stat.S_ISREG(info.st_mode):
            return relative.parent
        return _UNSAFE_NESTED_CONFIG
    finally:
        os.close(fd)


def _open_relative_directory(root_fd: int, relative: Path):
    """Open a relative directory without following any component symlink."""
    fd = os.dup(root_fd)
    try:
        for part in relative.parts:
            next_fd = _open_no_follow(fd, part)
            if next_fd is None:
                os.close(fd)
                return None
            if next_fd == _UNSAFE_NESTED_CONFIG:
                os.close(fd)
                return _UNSAFE_NESTED_CONFIG
            try:
                info = os.fstat(next_fd)
            except OSError:
                os.close(next_fd)
                os.close(fd)
                return _UNSAFE_NESTED_CONFIG
            if not stat.S_ISDIR(info.st_mode):
                os.close(next_fd)
                os.close(fd)
                return None
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _nested_pytest_config(root, command) -> str | None:
    """Return a nested config the mirror would select for positional paths."""
    _, kept = _pytest_config_arg(command)
    root_abs = Path(os.path.abspath(root))
    root_fd = os.open(root_abs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directories = []
        seen = set()
        for raw in _baseline_test_selection(kept):
            if not raw or raw.startswith("-"):
                continue
            token = raw.split("::", 1)[0]
            if not token:
                continue
            candidate = Path(token) if Path(token).is_absolute() else root_abs / token
            candidate = Path(os.path.normpath(str(candidate)))
            try:
                relative = candidate.relative_to(root_abs)
            except ValueError:
                continue
            directory = _path_directory(root_fd, relative)
            if directory == _UNSAFE_NESTED_CONFIG:
                return _UNSAFE_NESTED_CONFIG
            if directory is None or directory == Path(".") or directory in seen:
                continue
            seen.add(directory)
            directories.append(directory)
        checked = set()
        for directory in directories:
            for ancestor in (directory, *directory.parents):
                if ancestor == Path(".") or ancestor in checked:
                    continue
                checked.add(ancestor)
                fd = _open_relative_directory(root_fd, ancestor)
                if fd == _UNSAFE_NESTED_CONFIG:
                    return _UNSAFE_NESTED_CONFIG
                if fd is None:
                    continue
                try:
                    for name in _PYTEST_CONFIG_NAMES:
                        try:
                            os.stat(name, dir_fd=fd, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        try:
                            _, data = MutationWorkspace._read_config(fd, name)
                            result = _load_pytest_config(
                                name, Path(name).suffix, data, str(ancestor / name)
                            )
                        except MutationWorkspaceError:
                            return str(ancestor / name)
                        if result is not None:
                            return str(ancestor / name)
                finally:
                    os.close(fd)
        return None
    finally:
        os.close(root_fd)


def _discover_pytest_config(
    root, pyproject, setup_cfg, command, *, frozen, legacy=False, custom_toml_native=True
):
    explicit, _ = _pytest_config_arg(command)
    names = (
        (_resolve_explicit_config(root, explicit).name,)
        if explicit is not None
        else (_PYTEST_CONFIG_NAMES[2:] if legacy else _PYTEST_CONFIG_NAMES)
    )
    saved = {"pyproject.toml": pyproject, "setup.cfg": setup_cfg}
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in names:
            data = saved.get(name)
            if frozen and name in saved and data is None:
                # A missing snapshot is not an empty file or a later replacement.
                if explicit is not None:
                    raise MutationWorkspaceError("missing explicit pytest configuration")
                continue
            if data is None:
                try:
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    if explicit is not None:
                        raise MutationWorkspaceError("missing explicit pytest configuration") from None
                    continue
                _, data = MutationWorkspace._read_config(fd, name)
            result = _load_pytest_config(
                name, Path(name).suffix, data, name, legacy=legacy, custom_toml_native=custom_toml_native
            )
            if result is not None or explicit is not None:
                return name, data, result if result is not None else ("ini", {})
        return None
    finally:
        os.close(fd)


def _verify_pytest_config_snapshot(
    root, command, snapshot, *, legacy=False, custom_toml_native=True
) -> None:
    if snapshot is _UNSET:
        return
    nested = _nested_pytest_config(root, command)
    if nested is not None:
        raise MutationWorkspaceError(f"nested pytest configuration would be selected: {nested}")
    current = _discover_pytest_config(
        root, None, None, command, frozen=False, legacy=legacy, custom_toml_native=custom_toml_native
    )
    if (current is None) != (snapshot is None) or (current is not None and current[:2] != snapshot[:2]):
        raise MutationWorkspaceError("pytest configuration changed during baseline")


def _pytest_config_variants(root, pyproject, setup_cfg, command):
    """Freeze supported discovery contracts before any baseline attempt."""
    explicit, _ = _pytest_config_arg(command)
    if explicit is not None:
        name = _resolve_explicit_config(root, explicit).name
        if Path(name).suffix == ".toml" and name not in _PYTEST_CONFIG_NAMES:
            # Read the explicitly chosen custom file once, then parse the same
            # bytes under all three contracts. No newer config can enter a
            # variant between snapshots.
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                try:
                    _, data = MutationWorkspace._read_config(fd, name)
                except FileNotFoundError:
                    raise MutationWorkspaceError("missing explicit pytest configuration") from None
            finally:
                os.close(fd)

            def custom(*, legacy=False, custom_toml_native=True):
                try:
                    config = _load_pytest_config(
                        name, ".toml", data, name, legacy=legacy, custom_toml_native=custom_toml_native
                    )
                    return name, data, config if config is not None else ("ini", {})
                except MutationWorkspaceError as exc:
                    return exc

            variants = (custom(), custom(custom_toml_native=False), custom(legacy=True))
            if all(isinstance(candidate, MutationWorkspaceError) for candidate in variants):
                raise variants[0]
            return variants

    def discover(*, legacy):
        try:
            return _discover_pytest_config(
                root, pyproject, setup_cfg, command, frozen=True, legacy=legacy
            )
        except MutationWorkspaceError as exc:
            return exc

    modern = discover(legacy=False)
    if modern is None:
        return modern, modern, modern
    if not isinstance(modern, MutationWorkspaceError):
        name, _, (mode, _) = modern
        # Ordinary INI and legacy pyproject tables have the same precedence
        # and interpretation in both runtimes. Avoid a second traversal.
        if name not in ("pytest.toml", ".pytest.toml", ".pytest.ini") and mode != "toml":
            return modern, modern, modern
    legacy = discover(legacy=True)
    if isinstance(modern, MutationWorkspaceError) and isinstance(legacy, MutationWorkspaceError):
        raise modern
    return modern, modern, legacy


def _reject_environment_config_selector(env: dict[str, str]) -> None:
    # The generated mirror must select its own pytest.ini to load the child
    # plugin. An inherited -c would override that file again.
    try:
        args = shlex.split(env.get("PYTEST_ADDOPTS", ""))
    except ValueError as exc:
        raise MutationWorkspaceError("invalid PYTEST_ADDOPTS") from exc
    explicit, _ = _pytest_config_arg(["pytest", *args])
    if explicit is not None:
        raise MutationWorkspaceError(
            "pytest configuration from PYTEST_ADDOPTS is unsupported for mutation; use argv -c"
        )


def _probe_pytest_version(command, root, env) -> str | None:
    """Query the same pytest launcher and environment, without collecting tests."""
    start = next(i + 1 for i, token in enumerate(command) if _is_pytest_token(token))
    try:
        result = run_owned_command(
            [*command[:start], "--version"],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=MUTATION_IMPORT_PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    match = re.fullmatch(r"pytest ([89]\.[0-9]+[^\s]*)", (result.stdout or "").strip())
    return match.group(1) if match else None


def _pytest_config_needs_version(variants) -> bool:
    modern, early9, legacy = variants
    # Older pytest releases also differ on whether .pytest.ini is
    # discovered at all. Restrict this path to the tested major families.
    return modern != early9 or modern != legacy or (modern is not None and modern[0] == ".pytest.ini")


def _select_pytest_snapshot(variants, before, after):
    modern, early9, legacy = variants
    if not _pytest_config_needs_version(variants):
        return modern, False, True
    if before is None or before != after:
        raise MutationWorkspaceError(
            "pytest runner version unavailable or changed during baseline; "
            "cannot bind version-dependent configuration"
        )
    use_legacy = int(before.split(".", 1)[0]) < 9
    custom_toml_native = True
    if not use_legacy and modern != early9:
        # Never round a prerelease or a vendor-specific version into a
        # proven minor-version contract. The 9.2 change is #14705.
        version = re.fullmatch(r"9\.([012])\.[0-9]+", before)
        if version is None:
            raise MutationWorkspaceError(
                "cannot bind explicit custom TOML to an unsupported pytest minor version"
            )
        custom_toml_native = int(version.group(1)) >= 2
    snapshot = legacy if use_legacy else (modern if custom_toml_native else early9)
    if isinstance(snapshot, MutationWorkspaceError):
        raise snapshot
    return snapshot, use_legacy, custom_toml_native


def _string_list(name: str, value: object, mode: str, label: str) -> list[str]:
    if mode == "toml":
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise MutationWorkspaceError(f"invalid pytest {name} in {label}")
        return list(value)
    if isinstance(value, str):
        try:
            return shlex.split(value)
        except ValueError as exc:
            raise MutationWorkspaceError(f"invalid pytest {name} in {label}") from exc
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    raise MutationWorkspaceError(f"invalid pytest {name} in {label}")


def _markers_value(value: object, mode: str, label: str) -> list[str]:
    if mode == "toml" or not isinstance(value, str):
        raw = _string_list("markers", value, mode, label)
    else:
        raw = [line.strip() for line in value.splitlines() if line.strip()]
    lines = []
    for line in raw:
        line = line.strip()
        if not line:
            continue
        if "\0" in line or line.splitlines() != [line] or line.startswith(("#", ";")):
            raise MutationWorkspaceError(f"invalid pytest markers line in {label}")
        lines.append(line)
    return lines


def _validate_addopts(value: object, mode: str, label: str) -> None:
    for token in _string_list("addopts", value, mode, label):
        if token not in _ADDOPTS_SAFE and not token.startswith(_ADDOPTS_SAFE_PREFIXES):
            raise MutationWorkspaceError(f"unsupported pytest addopts in {label}")


def _render_mirror_collection(options: dict, mode: str, label: str) -> str:
    if "addopts" in options:
        _validate_addopts(options["addopts"], mode, label)
    lines = []
    for name in _PYTEST_MIRROR_ORDER:
        if name not in options:
            continue
        value = options[name]
        if name in _PYTEST_ARGS_OPTIONS:
            items = _string_list(name, value, mode, label)
            if any("\0" in item or item.splitlines() != [item] for item in items):
                raise MutationWorkspaceError(f"invalid pytest {name} in {label}")
            if name in ("norecursedirs", "testpaths", "pythonpath") and any(
                not item or Path(item).anchor or ".." in Path(item).parts for item in items
            ):
                raise MutationWorkspaceError(f"pytest {name} must stay inside the mutation mirror")
            if name == "pythonpath":
                items = ["."] + [item for item in items if item != "."]
            lines.append(f"{name} = {shlex.join(items)}\n")
        elif name == "markers":
            items = _markers_value(value, mode, label)
            lines.append(f"markers = {items[0]}\n" if items else "markers = \n")
            lines.extend(f"    {item}\n" for item in items[1:])
        else:
            if not isinstance(value, str) or any(char in value for char in ("\0", "\n", "\r")):
                raise MutationWorkspaceError(f"invalid pytest {name} in {label}")
            if value not in _ALLOWED_VALUES[name]:
                raise MutationWorkspaceError(f"invalid pytest {name} in {label}")
            lines.append(f"{name} = {value}\n")
    return "".join(lines)


def _mirror_collection_options(
    root: Path,
    pyproject: bytes | None,
    command: list[str],
    setup_cfg: bytes | None = None,
    *,
    frozen: bool = False,
    snapshot=_UNSET,
) -> str:
    """Carry discovery settings and stable node IDs, never arbitrary addopts."""
    if not any(_is_pytest_token(arg) for arg in command):
        return ""
    found = (
        _discover_pytest_config(root, pyproject, setup_cfg, command, frozen=frozen)
        if snapshot is _UNSET
        else snapshot
    )
    if found is None:
        return ""
    name, _, (mode, options) = found
    return _render_mirror_collection(options, mode, name)


def _plant_child_env_plugin(repo_root: Path | str, collection: str = "") -> None:
    """Install the child-env plugin and preserve the project's collection settings."""
    mirror = Path(repo_root) / "mutants"
    mirror.mkdir(exist_ok=True)
    source = Path(__file__).with_name(_CHILD_ENV_PLUGIN)
    (mirror / _CHILD_ENV_PLUGIN).write_bytes(source.read_bytes())
    ini = mirror / "pytest.ini"
    if ini.exists():
        raise FileExistsError("mutants/pytest.ini already exists; refusing to overwrite it")
    pythonpath = "" if re.search(r"(?m)^pythonpath = ", collection) else "pythonpath = .\n"
    ini.write_text(
        "[pytest]\n" + pythonpath + "addopts = -p mutation_child_env\n" + collection,
        encoding="utf-8",
    )


def _pyproject_has_tool_mutmut(text: str) -> bool:
    """True when mutmut 3.x would take [tool.mutmut] over setup.cfg."""
    try:
        import tomllib
    except ImportError:  # pragma: no cover
        return "[tool.mutmut]" in text
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return "[tool.mutmut]" in text
    tool = data.get("tool")
    return isinstance(tool, dict) and "mutmut" in tool


def _hide_tool_mutmut(text: str) -> str:
    """Drop [tool.mutmut] tables and a mutmut key under [tool].

    mutmut reads pyproject.toml first. The original bytes are restored
    after the run; this string only has to hide the table for cwd.
    """
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skipping_table = False
    in_tool_table = False
    skipping_inline = False
    braces = 0
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            skipping_table = False
            skipping_inline = False
            name = stripped[1:-1].strip()
            in_tool_table = name == "tool"
            if name == "tool.mutmut" or name.startswith("tool.mutmut."):
                skipping_table = True
                continue
        if skipping_table:
            continue
        if in_tool_table and not skipping_inline and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key == "mutmut":
                skipping_inline = True
                braces = stripped.count("{") - stripped.count("}")
                if braces <= 0:
                    skipping_inline = False
                continue
        if skipping_inline:
            braces += stripped.count("{") - stripped.count("}")
            if braces <= 0:
                skipping_inline = False
            continue
        out.append(line)
    return "".join(out)


def _scoped_pyproject(data: bytes) -> bytes | None:
    """Return only the measured mutmut-table transformation, if needed."""
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not _pyproject_has_tool_mutmut(content):
        return None
    return _hide_tool_mutmut(content).encode("utf-8")


def _resolve_mutmut_invocation(
    baseline_cmd: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> list[str] | None:
    """Resolve the mutmut invocation from the baseline test command.

    mutmut 3.x runs pytest in its OWN interpreter (pytest.main in-process),
    so mutmut must live in the same environment as the project test deps.
    A bare PATH mutmut from another interpreter fails collection with
    exit 4 -> exit 1 and, worse, can shadow the mutants mirror. When the
    baseline runner is a path into a venv, use its sibling python; only a
    bare command falls back to PATH resolution.

    Returns the command prefix (without 'run'/'results'), or None when
    mutmut is unavailable in the resolved environment.
    """
    runner = baseline_cmd[0] if baseline_cmd else ""
    if "/" in runner or "\\" in runner:
        # python3.exe -m pytest: the runner IS the interpreter.
        # pytest.exe: sibling python.exe (keep the suffix).
        # Split on both separators so a Windows path still
        # resolves when this code runs under POSIX tests.
        posix = runner.replace("\\", "/")
        name = posix.rsplit("/", 1)[-1]
        # Trailing separator: the path is already a directory.
        dirpart = runner[: -len(name)] if name else runner
        stem, ext = os.path.splitext(name)
        if stem.lower().startswith("python"):
            python = runner
        else:
            python = dirpart + "python" + ext
        try:
            probe = run_owned_command(
                [python, "-c", "import mutmut"],
                capture_output=True,
                timeout=MUTATION_IMPORT_PROBE_TIMEOUT_S,
                check=False,
                cwd=cwd,
                env=env,
            )
        except subprocess.TimeoutExpired:
            raise
        except OSError:
            return None
        if probe.returncode != 0:
            return None
        return [python, "-m", "mutmut"]
    if shutil.which("mutmut") is None:
        return None
    return ["mutmut"]


_NATIVE_STATUS = {
    0: "survived",
    1: "killed",
    3: "killed",
    5: "no tests",
    2: "check was interrupted by user",
    33: "no tests",
    34: "skipped",
    35: "suspicious",
    36: "timeout",
    37: "caught by type check",
    -24: "timeout",
    24: "timeout",
    152: "timeout",
    255: "timeout",
    -11: "segfault",
    -9: "segfault",
}
_MUTANT_NAME = re.compile(r"[^:\r\n]+__mutmut_[0-9]+$")


def _result_records(stdout: str) -> tuple[dict[str, str], list[str]]:
    records: dict[str, str] = {}
    warnings = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        name, separator, status = line.strip().partition(": ")
        if not separator or not _MUTANT_NAME.fullmatch(name):
            warnings.append(f"unparseable mutmut result: {line.strip()}")
        elif status not in set(_NATIVE_STATUS.values()) | {"not checked"}:
            warnings.append(f"unknown mutmut status: {name}: {status}")
        elif name in records:
            warnings.append(f"duplicate mutmut result: {name}")
        else:
            records[name] = status
    return records, warnings


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate mutation metadata key: {key}")
        result[key] = value
    return result


def _read_inventory_file(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("mutation inventory must use regular files")
        chunks = []
        while block := os.read(descriptor, 1024 * 1024):
            chunks.append(block)
        final = os.fstat(descriptor)
        named = path.lstat()

        def identity(info):
            return (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )

        if identity(opened) != identity(final) or identity(final) != identity(named):
            raise ValueError("mutation inventory changed while reading")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class MutationSourceGuard:
    """WORKING endpoint observations; no immutable execution/copy authority."""

    source_root: str
    base_sha: str
    head_sha: str
    git_diff: str
    paths: tuple[str, ...]
    diff_paths: tuple[str, ...]
    selection: str
    entries: tuple[tuple[str, int | None, bytes | None], ...]


def _guard_head(root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^{commit}"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        check=False,
        timeout=15,
        env=git_subprocess_env(),
    )
    if result.returncode != 0:
        raise ValueError("mutation source guard cannot resolve HEAD")
    return result.stdout.strip()


def _guard_diff(root: Path, base_sha: str, paths: tuple[str, ...], selection: str) -> str:
    from .git import _MACHINE_DIFF_OPTIONS, working_tree_diff

    if selection == "WORKING":
        return working_tree_diff(base_sha, [Path(path) for path in paths], root)
    if selection != "TRACKED_WORKING" or paths:
        raise ValueError("unsupported mutation review diff selection")
    result = subprocess.run(
        ["git", "diff", *_MACHINE_DIFF_OPTIONS, base_sha],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        check=False,
        timeout=15,
        env=git_subprocess_env(keep_index=True),
    )
    if result.returncode != 0:
        raise ValueError("mutation source guard cannot repeat reviewed diff")
    return result.stdout


def _guard_entries(
    root: Path, paths: tuple[str, ...]
) -> tuple[tuple[str, int | None, bytes | None], ...]:
    entries = []
    for name in paths:
        path = root / _lexical_source(name, root)
        relative = path.relative_to(root).as_posix()
        parents = []
        for parent in path.parents:
            if not parent.is_relative_to(root):
                break
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("mutation source parents must be physical directories")
            parents.append((parent, info.st_dev, info.st_ino, info.st_mode))
        try:
            before = path.lstat()
        except FileNotFoundError as exc:
            if any(
                (node.lstat().st_dev, node.lstat().st_ino, node.lstat().st_mode) != (dev, ino, mode)
                for node, dev, ino, mode in parents
            ):
                raise ValueError("mutation source parents changed during absence capture") from exc
            entries.append((relative, None, None))
            continue
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("mutation source guard requires unaliased regular files")
        raw = _read_inventory_file(path)
        after = path.lstat()
        fields = ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_ctime_ns", "st_nlink")
        # Coarse kernel timestamps (~4 ms) can hide a same-size rewrite from
        # every stat field, so confirm the bytes too.
        if (
            any(getattr(before, field) != getattr(after, field) for field in fields)
            or _read_inventory_file(path) != raw
        ):
            raise ValueError("mutation source changed during endpoint capture")
        if any(
            (node.lstat().st_dev, node.lstat().st_ino, node.lstat().st_mode) != (dev, ino, mode)
            for node, dev, ino, mode in parents
        ):
            raise ValueError("mutation source parents changed during endpoint capture")
        entries.append((relative, before.st_mode, raw))
    if len({row[0] for row in entries}) != len(entries):
        raise ValueError("mutation source scope contains aliases")
    return tuple(entries)


def capture_mutation_source_guard(
    *,
    source_root: Path,
    target_kind: str | None,
    base_sha: str | None,
    head_sha: str | None,
    git_diff: str | None,
    paths: tuple[str, ...],
    diff_paths: tuple[str, ...] | None,
    selection: str = "WORKING",
) -> MutationSourceGuard | None:
    """Refuse an unsupported/incoherent WORKING review before native execution."""
    if (
        target_kind != "WORKING"
        or type(git_diff) is not str
        or not git_diff
        or type(paths) is not tuple
        or not paths
        or type(diff_paths) is not tuple
        or any(type(path) is not str or not path for path in paths + diff_paths)
        or any(
            type(value) is not str or re.fullmatch(r"[0-9a-f]{40}", value) is None
            for value in (base_sha, head_sha)
        )
    ):
        return None
    try:
        root = Path(os.path.abspath(source_root))
        for node in (*reversed(root.parents), root):
            if not stat.S_ISDIR(node.lstat().st_mode):
                return None
        if "\nrename from " in git_diff or "\ncopy from " in git_diff:
            return None
        if _guard_head(root) != head_sha:
            return None
        before = _guard_entries(root, paths)
        diff_before = _guard_diff(root, base_sha, diff_paths, selection)
        after = _guard_entries(root, paths)
        diff_after = _guard_diff(root, base_sha, diff_paths, selection)
        if before != after or _guard_head(root) != head_sha:
            return None
        if diff_before != git_diff or diff_after != git_diff:
            return None
        from .diff import get_removed_files

        removed = set(get_removed_files(git_diff))
        if any(raw is None and name not in removed for name, _mode, raw in after):
            return None
        return MutationSourceGuard(
            str(root), base_sha, head_sha, git_diff, paths, diff_paths, selection, after
        )
    except (OSError, ValueError, TypeError, BaselineResolutionError, subprocess.SubprocessError):
        return None


def mutation_source_guard_matches(guard: MutationSourceGuard | None, *, source_root: Path) -> bool:
    """Compare current endpoint only; equal endpoints do not prove lifetime binding."""
    if type(guard) is not MutationSourceGuard:
        return False
    try:
        root = Path(os.path.abspath(source_root))
        if str(root) != guard.source_root:
            return False
        for node in (*reversed(root.parents), root):
            if not stat.S_ISDIR(node.lstat().st_mode):
                return False
        return (
            _guard_head(root) == guard.head_sha
            and _guard_entries(root, guard.paths) == guard.entries
            and _guard_entries(root, guard.paths) == guard.entries
            and _guard_head(root) == guard.head_sha
        )
    except (OSError, ValueError, TypeError, BaselineResolutionError, subprocess.SubprocessError):
        return False


def is_native_mutation_runner(runner, *, source_root: Path) -> bool:
    """Recognize only the canonical runner and its exact source-bound factory."""
    from functools import partial

    if runner is run_mutation:
        return True
    if type(runner) is partial and runner.func is run_mutation:
        if not runner.args and set(runner.keywords) == {"cwd"}:
            try:
                return Path(runner.keywords["cwd"]).resolve() == source_root.resolve()
            except (OSError, ValueError, TypeError):
                return False
    return False


def executable_review_sources(
    source_files: list[Path], git_diff: str | None, source_root: Path
) -> list[Path]:
    """Project semantic scope onto entries with a reviewed post-image."""
    if git_diff is None:
        return source_files
    from .diff import get_removed_files

    removed = {os.path.abspath(source_root / path) for path in get_removed_files(git_diff)}
    return [path for path in source_files if os.path.abspath(source_root / path) not in removed]


def _valid_globs(value) -> list[str] | None:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return None


def trusted_mutation_globs(
    *,
    config_root,
    source_root,
    base_sha: str | None,
    config_test: dict | None = None,
    notes: list[str] | None = None,
    allow_untracked: bool = True,
) -> tuple[list[str] | None, list[str] | None]:
    """Mutation skip/include globs from a source the reviewed change cannot edit
    (#134), by the same rule as every other ``test.*`` key (#140): see
    ``gate_check.load_trusted_gate_config``.

    - An explicit config root outside the reviewed tree: its already-loaded
      ``test`` block (``config_test``) when given.
    - Otherwise the trusted gate.yaml: the review baseline's copy, or an
      untracked/gitignored checked-out file that no reviewed change can edit.
    - No trusted gate.yaml (none at all, or one the change itself adds): the
      built-in defaults (None, None).
    - A trusted gate.yaml that cannot be read or is invalid: the defaults,
      and a note is appended to ``notes`` so the fallback is visible.
    """
    from .gate_check import config_root_is_outside_review, load_trusted_gate_config

    if config_test is not None and config_root_is_outside_review(config_root, source_root):
        test = config_test
    else:
        try:
            test = (
                load_trusted_gate_config(
                    config_root=config_root,
                    source_root=source_root,
                    base_sha=base_sha,
                    allow_untracked=allow_untracked,
                ).get("test")
                or {}
            )
        except FileNotFoundError:
            return (None, None)
        except (OSError, ValueError, TypeError) as exc:
            if notes is not None:
                notes.append(
                    "mutation globs: trusted .code-forge/gate.yaml is unreadable or invalid "
                    f"({exc}); using the default test-path globs"
                )
            return (None, None)
    return _valid_globs(test.get("mutation_skip_globs")), _valid_globs(
        test.get("mutation_include_globs")
    )


def skip_index_review_mutation(*_args, **_kwargs) -> tuple[list[StateFinding], list[str]]:
    """Marker runner for INDEX reviews that leave measurement to mutation-check."""
    return [], []


def mutation_review_admission_error(
    *,
    target_kind: str | None,
    git_diff: str | None,
    source_files: list[Path],
    source_root: Path,
    config_root: Path,
    runner,
    ci_detached: bool = False,
    base_sha: str | None = None,
    allow_untracked: bool = True,
) -> str | None:
    """Reject unsupported staged/committed native work before it starts."""
    if target_kind not in {"INDEX", "COMMIT"} or not git_diff:
        return None
    if target_kind == "INDEX" and runner is skip_index_review_mutation:
        return None
    native = is_native_mutation_runner(runner, source_root=source_root)
    detached = ci_detached and shutil.which("mutmut") is not None
    if not native and not detached:
        return None
    from .gate_check import load_trusted_gate_config
    from .mutation_dispatch import group_by_adapter

    files = executable_review_sources(source_files, git_diff, source_root)
    py_files = group_by_adapter([str(path) for path in files]).get("python-mutmut", [])
    if not py_files:
        return None
    try:
        test = load_trusted_gate_config(
            config_root=config_root,
            source_root=source_root,
            base_sha=base_sha,
            allow_untracked=allow_untracked,
        )["test"]
    except (OSError, ValueError, TypeError):
        return None
    try:
        root = Path(os.path.abspath(source_root))
        py_files = [_lexical_source(path, root).as_posix() for path in py_files]
    except ValueError:
        return None
    skip, include = trusted_mutation_globs(
        config_root=config_root,
        source_root=source_root,
        base_sha=base_sha,
        config_test=test,
        allow_untracked=allow_untracked,
    )
    selected = native and any(not _is_test_path(path, skip, include, source_root) for path in py_files)
    if detached:
        selected = selected or any(
            not _is_test_path(path, skip, include, source_root) for path in py_files
        )
    if not selected:
        return None
    if target_kind == "COMMIT":
        return (
            "COMMIT source is unsupported for native mutation review; "
            "choose an explicit baseline with --head WORKING to review physical current files "
            "(for the last commit: --baseline HEAD~1 --head WORKING), "
            "or use a static/non-native review path"
        )
    return (
        "INDEX source is unsupported for native mutation review; "
        "rerun with --head WORKING to review physical current files, "
        "or use a static/non-native review path"
    )


def _mutation_inventory(
    repo_root: str, py_files: list[str], native_root=None, native_run=None, target=None
) -> tuple[dict[str, str], dict[str, str]]:
    inventory: dict[str, str] = {}
    digests = {}
    root = Path(repo_root)
    for name in py_files:
        relative = Path(name)
        if relative.is_absolute():
            relative = relative.relative_to(root)
        if ".." in relative.parts:
            raise ValueError("mutation source is outside the project root")
        mirror = root / "mutants" / relative
        meta_path = mirror.with_name(mirror.name + ".meta")
        mirror_components = [root / "mutants" / component for component in (relative, *relative.parents)]
        if meta_path.is_symlink() or any(path.is_symlink() for path in mirror_components):
            raise ValueError("mutation inventory must use regular files")
        generated = ast.parse(_read_inventory_file(mirror).decode("utf-8"))
        module = relative.with_suffix("").as_posix().replace("/", ".").removeprefix("src.")
        keys = {
            f"{module}.{node.name}".replace(".__init__.", ".")
            for node in ast.walk(generated)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and re.search(r"__mutmut_[0-9]+$", node.name)
        }
        raw = _read_inventory_file(meta_path)
        meta = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(meta, dict) or not isinstance(meta.get("exit_code_by_key"), dict):
            raise TypeError(f"invalid mutation metadata: {relative}")
        exits = meta["exit_code_by_key"]
        if set(exits) != keys:
            raise ValueError(f"generated and recorded mutant identities disagree: {relative}")
        for key, code in exits.items():
            if key in inventory or type(code) is not int or code not in _NATIVE_STATUS:
                raise ValueError(f"incomplete or unknown mutation result: {key}: {code}")
            status = _NATIVE_STATUS[code]
            if status == "killed" and code == 1 and native_root is not None:
                from code_forge._mutation_native_compat import (
                    verified_kill,
                    verified_legacy_controlled_kill,
                )

                if not (
                    verified_kill(native_root, run_id=native_run, key=key, exit_code=code, target=target)
                    or verified_legacy_controlled_kill(
                        native_root, run_id=native_run, key=key, exit_code=code, target=target
                    )
                ):
                    raise ValueError(f"mutation kill is not verified: {key}")
            if status not in {"survived", "killed", "caught by type check", "timeout"}:
                raise ValueError(f"mutation measurement is incomplete: {key}: {status}")
            inventory[key] = status
        digests[str(relative)] = hashlib.sha256(raw).hexdigest()
    return inventory, digests


def parse_mutmut_results(stdout: str) -> tuple[list[Survivor], list[str]]:
    """Parse mutmut 3.x results output to extract surviving mutants.

    Expected format from mutmut 3.x results command:
        {indent}{module}.{mangled_fn}__mutmut_{N}: {status}

    Where status is one of: survived, killed, no tests, not checked,
    timeout, suspicious, check was interrupted by user.

    Only lines with status "survived" are returned as Survivor objects.

    The mutant_name is the full identifier (e.g. "add.x_add__mutmut_1").
    The file field is empty string since mutmut 3.x results do not include
    file paths; callers that need file attribution must use py_files list.

    Args:
        stdout: raw stdout from mutmut results subprocess

    Returns:
        tuple[list[Survivor], list[str]] where second element is warnings
        about unparseable lines. Never raises.
    """
    records, warnings = _result_records(stdout)
    return [
        Survivor(mutant_name=name, file="") for name, status in records.items() if status == "survived"
    ], warnings


def _process_error(message: str) -> StateFinding:
    return StateFinding(
        id="MUTATION_ERROR",
        fingerprint="mutation-evidence-error",
        source="INFRA",
        disposition=Disposition.CONFIRMED,
        file="",
        line_range=[],
        description=message,
    )


def _lexical_source(name: str, root: Path) -> Path:
    path = Path(name.replace("\\", "/"))
    if ".." in path.parts:
        raise ValueError(f"mutation source is outside the project root: {name}")
    if path.is_absolute():
        try:
            path = path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"mutation source is outside the project root: {name}") from exc
    return path


def _relative_sources(py_files: list[str], cwd: Path) -> list[str]:
    root = Path(os.path.abspath(cwd))
    relative = []
    seen = set()
    for name in py_files:
        path = _lexical_source(name, root)
        if any((root / component).is_symlink() for component in [path, *path.parents]):
            raise ValueError(f"mutation source links are not supported: {name}")
        mirror = root / "mutants" / path
        mirror_components = [root / "mutants" / component for component in (path, *path.parents)]
        if mirror.with_name(mirror.name + ".meta").is_symlink() or any(
            component.is_symlink() for component in mirror_components
        ):
            raise ValueError(f"mutation mirror links are not supported: {name}")
        canonical = path.as_posix()
        if canonical not in seen:
            seen.add(canonical)
            relative.append(canonical)
    return relative


def _source_is_absent(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _without_deleted_sources(py_files: list[str], cwd: Path) -> list[str]:
    missing = {name for name in py_files if _source_is_absent(cwd / name)}
    if not missing or not (cwd / ".git").exists():
        return py_files
    try:
        result = run_owned_command(
            [
                "git",
                "--no-optional-locks",
                "diff",
                "--no-relative",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "--name-only",
                "-z",
                "--diff-filter=D",
                "HEAD",
                "--",
            ],
            cwd=str(cwd),
            env=git_subprocess_env(keep_index=True),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return py_files
    if result.returncode != 0 or (result.stdout and not result.stdout.endswith("\0")):
        return py_files
    deleted = set(result.stdout.split("\0"))
    return [
        name
        for name in py_files
        if name not in missing or name not in deleted or not _source_is_absent(cwd / name)
    ]


def _mutation_command_error(phase: str, result: subprocess.CompletedProcess) -> StateFinding:
    """Keep both diagnostic tails: pytest commonly reports failures on stdout."""
    streams = []
    for name, text in (("stdout", result.stdout), ("stderr", result.stderr)):
        if text and text.strip():
            streams.append(f"{name}: {text.strip()[-1000:]}")
    detail = "\n".join(streams) or "no output captured"
    return StateFinding(
        id="MUTATION_ERROR",
        fingerprint=f"mutation-{phase}-error",
        source="INFRA",
        disposition=Disposition.CONFIRMED,
        file="",
        line_range=[],
        description=f"mutmut {phase} failed (exit {result.returncode}): {detail}",
    )


OTHER_ADAPTER_INFRA = "diff has no Python files; other adapters are registered but not invoked here"


def run_mutation(
    diff_files: list[str],
    baseline_cmd: list[str],
    timeout: int = DEFAULT_MUTATION_TIMEOUT,
    cwd: Path | None = None,
    baseline_timeout: int = DEFAULT_TEST_TIMEOUT,
    also_copy: list[str] | None = None,
    max_children: int | None = None,
    memory_limit_bytes: int | None = None,
    mutation_skip_globs: list[str] | None = None,
    mutation_include_globs: list[str] | None = None,
    *,
    _evidence: dict | None = None,
    _native_exec_declaration: str | None = _UNSET,
    _native_exec_launcher: str = "legacy-direct",
    _subprocess_env: dict[str, str] | None = None,
) -> tuple[list[StateFinding], list[str]]:
    """Measure the selected source with owned processes and an exclusive fresh mirror.

    Return the existing (findings, infra_errors) pair. The optional private
    evidence dictionary retains measured proof for the detached producer.
    """
    validate_mutation_timeout(timeout)
    from code_forge._mutation_native_compat import (
        canonicalize_native_exec_declaration,
        capture_native_exec_declaration,
        validate_native_exec_declaration,
    )

    if _native_exec_declaration is _UNSET:
        source_env = os.environ if _subprocess_env is None else _subprocess_env
        captured = capture_native_exec_declaration(environ=source_env)
    else:
        captured = _native_exec_declaration
    validated = validate_native_exec_declaration(captured)
    if validated is None:
        native_exec = (None, None, None)
    else:
        canonical = canonicalize_native_exec_declaration(validated)
        native_exec = (
            captured,
            hashlib.sha256(captured.encode("utf-8")).hexdigest(),
            hashlib.sha256(canonical).hexdigest(),
        )
    evidence = {} if _evidence is None else _evidence
    root = Path.cwd() if cwd is None else cwd
    workspace = MutationWorkspace(os.path.abspath(root))
    outcome: tuple[list[StateFinding], list[str]] = ([], [])
    cancellation = None
    workspace_error = None

    def failed(exc):
        nonlocal outcome
        message = str(exc)
        if isinstance(exc, OrphanMutationContainerError):
            # #136: structured marker; the machine never matches free text.
            evidence["workspace_orphan"] = {"path": str(exc.path), "message": message}
        findings = outcome[0] + [_process_error(message)]
        infra = outcome[1] + [message]
        evidence["baseline_passed"] = False
        evidence["completed_measurement"] = False
        evidence["infra_errors"] = infra
        outcome = findings, infra

    def record_cancellation(exc, cleanup_allowed):
        try:
            cleanup_complete = getattr(exc, "cleanup_complete", False) is True
            ownership = getattr(exc, "ownership", {})
            workspace.cleanup_complete = cleanup_allowed and cleanup_complete
            evidence.update(
                process_failure=ownership,
                cancelled=True,
                baseline_passed=False,
                completed_measurement=False,
            )
        except BaseException as evidence_exc:  # noqa: BLE001 - an interrupted proof cannot authorize restoration
            workspace.cleanup_complete = False
            _bind_cancellation_evidence(exc, cleanup_complete=False, cleanup_evidence_error=evidence_exc)
            evidence.update(
                process_failure={}, cancelled=True, baseline_passed=False, completed_measurement=False
            )

    try:
        try:
            outcome = _run_mutation(
                diff_files,
                baseline_cmd,
                timeout,
                root,
                baseline_timeout,
                also_copy,
                max_children,
                memory_limit_bytes,
                mutation_skip_globs,
                mutation_include_globs,
                _evidence=evidence,
                _workspace=workspace,
                _native_exec_declaration=native_exec[0],
                _native_exec_launcher=_native_exec_launcher,
                _subprocess_env=_subprocess_env,
            )
        except MutationProcessError as exc:
            workspace.cleanup_complete &= exc.cleanup_complete
            evidence["process_failure"] = exc.report
            failed(exc)
        except (MutationWorkspaceError, OSError) as exc:
            failed(exc)
    except BaseException as exc:  # noqa: BLE001 - bind cleanup evidence without consuming cancellation
        if isinstance(exc, Exception):
            raise
        cancellation = exc
        try:
            cleanup_allowed = workspace.cleanup_complete
            workspace.cleanup_complete = False
            record_cancellation(exc, cleanup_allowed)
        except BaseException as evidence_exc:  # noqa: BLE001 - retain the selected object if metadata dispatch is interrupted
            workspace.cleanup_complete = False
            _bind_cancellation_evidence(exc, cleanup_complete=False, cleanup_evidence_error=evidence_exc)
            evidence.update(
                process_failure={}, cancelled=True, baseline_passed=False, completed_measurement=False
            )
    finally:
        try:
            try:
                workspace.release()
            except BaseException as exc:  # noqa: BLE001 - teardown failure remains secondary to cancellation
                if cancellation is not None:
                    workspace_error = exc
                    workspace.cleanup_complete = False
                    _bind_cancellation_evidence(
                        cancellation,
                        cleanup_complete=False,
                        workspace_cleanup_error=exc,
                        note=f"mutation workspace cleanup failed: {exc}",
                    )
                    evidence["cleanup_error"] = str(exc)
                elif isinstance(exc, (MutationWorkspaceError, OSError)):
                    failed(exc)
                else:
                    raise
        except BaseException as evidence_exc:  # noqa: BLE001 - diagnostic failure cannot replace cancellation
            if cancellation is None:
                if isinstance(evidence_exc, Exception):
                    raise
                cancellation = evidence_exc
                try:
                    cleanup_allowed = workspace.cleanup_complete
                    workspace.cleanup_complete = False
                    record_cancellation(evidence_exc, cleanup_allowed)
                except BaseException as secondary:  # noqa: BLE001 - a later interruption cannot replace the selected object
                    workspace.cleanup_complete = False
                    _bind_cancellation_evidence(
                        evidence_exc, cleanup_complete=False, cleanup_evidence_error=secondary
                    )
                    evidence.update(
                        process_failure={},
                        cancelled=True,
                        baseline_passed=False,
                        completed_measurement=False,
                    )
            else:
                _bind_cancellation_evidence(
                    cancellation,
                    cleanup_complete=False,
                    workspace_cleanup_error=workspace_error
                    if workspace_error is not None
                    else evidence_exc,
                    cleanup_evidence_error=evidence_exc,
                )
        finally:
            if cancellation is not None:
                raise cancellation
    return outcome


def _native_binding_context(phase, interpreter_digest=None):
    digest = "a" * 64
    return {
        "run_id": "4" * 32,
        "reviewed_source_id": None,
        "input_manifest_digest": None,
        "selection_digest": None,
        "existing_config_digest": None,
        "execution_policy_digest": None,
        "target_id": None,
        "native_pin": "14a7230049a5c8abd90c2bb0f7438e30da6471f5",
        "native_source_digests": {
            name: digest
            for name in (
                "configuration.py",
                "stats.py",
                "mutation/trampoline.py",
                "mutation/trampoline_templates.py",
                "runners/harness.py",
                "workers/isolation.py",
                "__main__.py",
            )
        },
        "implementation_digest": digest,
        "interpreter_digest": digest if interpreter_digest is None else interpreter_digest,
        "selected_config_ref": None,
        "effective_config_ref": None,
        "generation_ref": None,
        "producer_registry_ref": {"name": "producer-registry.json", "bytes": 0, "sha256": digest},
        "baseline_pytest_producer_lease_ref": (
            {"name": "leases/pytest-00.json", "bytes": 0, "sha256": digest}
            if phase == "baseline"
            else None
        ),
    }


def _native_binding_roots(project=None, host_evidence=None):
    roots = {
        name: {"namespace": "host", "absolute_path": "/" + name, "custody_id": str(i) * 32}
        for i, name in enumerate(("project", "evidence", "outside"), start=1)
    }
    roots["project"]["absolute_path"] = str(project if project is not None else Path.cwd().resolve())
    if host_evidence is not None:
        roots["evidence"]["absolute_path"] = str(host_evidence)
    return roots


def _native_binding_limits():
    from code_forge._mutation_native_compat import _LIMITS

    digest = "a" * 64
    limits = dict(_LIMITS)
    limits["owner_limits_ref"] = {"name": "owner-limits.json", "bytes": 0, "sha256": digest}
    return limits


def _declared_interpreter_identity(command, *, cwd, env, tool="mutmut"):
    """Resolve argv[0] with the child cwd/PATH and hash that same entry."""
    if (
        not command
        or not isinstance(command[0], str)
        or not command[0]
        or len(command) < 3
        or command[1] != "-m"
        or command[2] != tool
    ):
        raise ValueError("unsupported-interpreter: declared native argv has no unambiguous interpreter")
    executable = command[0]
    child_cwd = os.path.abspath(os.getcwd() if cwd is None else cwd)
    child_env = os.environ if env is None else env
    if "/" in executable or "\\" in executable:
        candidates = [os.path.normpath(os.path.join(child_cwd, executable))]
    elif os.path.isabs(executable):
        candidates = [os.path.normpath(executable)]
    else:
        candidates = []
        for directory in child_env.get("PATH", os.defpath).split(os.pathsep):
            base = directory or child_cwd
            if not os.path.isabs(base):
                base = os.path.join(child_cwd, base)
            candidates.append(os.path.normpath(os.path.join(base, executable)))
    for resolved in candidates:
        if os.path.isfile(resolved) and os.access(resolved, os.X_OK):
            try:
                with open(resolved, "rb") as stream:
                    return resolved, hashlib.file_digest(stream, "sha256").hexdigest()
            except OSError as exc:
                raise ValueError(
                    "interpreter-unmeasurable: declared native interpreter bytes are unreadable"
                ) from exc
    raise ValueError("interpreter-unmeasurable: declared native interpreter cannot be resolved")


def _declared_command(
    command,
    declaration,
    phase,
    launcher,
    *,
    cwd=None,
    env=None,
    controlled=None,
    owner_budget=None,
    evidence_dir=None,
    baseline_slot=0,
):
    """Keep the old command unless a validated declaration selects bootstrap."""
    if declaration is None:
        return command
    if cwd is None or evidence_dir is None:
        raise ValueError("legacy native invocation requires a project and evidence directory")
    project = Path(cwd).resolve()
    evidence_dir = Path(evidence_dir)
    child_evidence = str(evidence_dir)
    if controlled is not None:
        from ._mutation_legacy_controlled import EVIDENCE_MOUNT

        child_evidence = EVIDENCE_MOUNT
    tool = "pytest" if phase == "baseline" else "mutmut"
    if tool not in command or command[0] == tool:
        raise ValueError("unsupported-command")
    payload = command[command.index(tool) + 1 :]
    if controlled is not None and phase == "baseline":
        payload = list(controlled["binding"]["pytest_argv"])
    mode = "baseline" if phase == "baseline" else "native"
    entrypoint = command[0]
    if phase == "baseline":
        from code_forge._mutation_native_compat import issue_baseline, measure_native_installation

        measured = None
        if controlled is not None:
            entrypoint, digest = _declared_interpreter_identity(command, cwd=cwd, env=env, tool="pytest")
            measured = measure_native_installation(Path(entrypoint))
            if measured["interpreter_digest"] != digest:
                raise ValueError("artifact-mismatch: baseline interpreter changed during measurement")
        issued = issue_baseline(
            evidence_dir,
            slot=baseline_slot,
            run_dir=child_evidence,
            declaration=declaration if controlled is not None else None,
            launcher=launcher,
            project=project,
            measured=measured,
            owner_budget=owner_budget,
        )["descriptor"]
    elif phase == "native":
        from code_forge._mutation_native_compat import (
            _sandbox_launch_roots,
            issue_native,
            legacy_owner_limits,
            measure_native_installation,
            prepare_native_binding,
            publish_native_owner_limits,
        )

        if owner_budget is None:
            raise ValueError("artifact-mismatch: legacy native owner budget is unavailable")
        entrypoint, interpreter_digest = _declared_interpreter_identity(command, cwd=cwd, env=env)
        measured = measure_native_installation(Path(entrypoint))
        if measured["interpreter_digest"] != interpreter_digest:
            raise ValueError("artifact-mismatch: legacy interpreter changed during measurement")
        issued = json.loads(issue_native(evidence_dir, launcher, run_dir=child_evidence)["descriptor"])
        limits = _native_binding_limits()
        owner_bytes = legacy_owner_limits(issued["run_id"], **owner_budget)
        limits["owner_limits_ref"] = publish_native_owner_limits(evidence_dir, owner_bytes)
        roots = _native_binding_roots(project, evidence_dir)
        if controlled is not None:
            roots = _sandbox_launch_roots(
                project,
                evidence_dir,
                run_dir=child_evidence,
                run_id=issued["run_id"],
                producer="native",
            )
        binding_context = _native_binding_context(phase)
        binding_context.update(
            measured,
            run_id=issued["run_id"],
            producer_registry_ref=issued["producer_registry_ref"],
        )
        bound = prepare_native_binding(
            raw=declaration,
            launcher=launcher,
            phase_kind=phase,
            context=binding_context,
            roots=roots,
            limits=limits,
        )
        if controlled is not None:
            bound["controlled_input"] = controlled["binding"]
        issued["binding"] = bound
        issued = json.dumps(issued, sort_keys=True)
        descriptor_bytes = json.dumps(bound["run_descriptor"], sort_keys=True).encode() + b"\n"
        issue_native(evidence_dir, launcher, descriptor_bytes=descriptor_bytes)
    else:
        from code_forge._mutation_native_compat import prepare_native_binding

        bound = prepare_native_binding(
            raw=declaration,
            launcher=launcher,
            phase_kind=phase,
            context=_native_binding_context(phase),
            roots=_native_binding_roots(project, evidence_dir),
            limits=_native_binding_limits(),
        )
        issued = json.dumps(bound["run_descriptor"], sort_keys=True)
    argv = [
        entrypoint,
        "-m",
        "code_forge._mutation_native_bootstrap",
        mode,
        "--descriptor",
        issued,
        "--",
        *payload,
    ]
    if controlled is not None:
        from code_forge._mutation_legacy_controlled import controlled_argv

        return controlled_argv(argv, controlled, phase)
    return argv


def _run_mutation(
    diff_files: list[str],
    baseline_cmd: list[str],
    timeout: int,
    cwd: Path,
    baseline_timeout: int,
    also_copy: list[str] | None,
    max_children: int | None,
    memory_limit_bytes: int | None,
    mutation_skip_globs: list[str] | None,
    mutation_include_globs: list[str] | None,
    *,
    _evidence: dict,
    _workspace: MutationWorkspace,
    _native_exec_declaration: str | None = None,
    _native_exec_launcher: str = "legacy-direct",
    _subprocess_env: dict[str, str] | None = None,
) -> tuple[list[StateFinding], list[str]]:
    """Run mutation testing on diff-scoped files.

    Returns tuple[list[StateFinding], list[str]] matching l0_runner
    signature for consistency.

    Args:
        diff_files: changed files from git diff --name-only (relative to cwd)
        baseline_cmd: test command to run for flaky guard and mutmut
        timeout: mutmut run timeout in seconds (default 600)
        cwd: project root for mutmut (default: Path.cwd()). Must be the
            directory containing src/ and tests/.
        also_copy: extra relative paths copied into the mutants/ mirror.
        max_children: mutmut --max-children cap. None applies the default
            min(cpu_count, 4); mutmut's own default of raw cpu_count fans
            out one full-suite pytest process per core and OOM'd the review
            service on a 16-core host.
        memory_limit_bytes: RLIMIT_AS ceiling inherited by the whole
            mutmut tree (parent + forked mutant children). A runaway
            child dies with MemoryError instead of the OOM killer taking
            the review service. Default 8 GiB.
        mutation_skip_globs: glob patterns for files to exclude from mutation.
        mutation_include_globs: glob patterns for files to include in mutation,
            taking precedence over skip globs.
        _evidence: optional per-call internal proof used by the detached producer.

    Implementation note:
        mutmut 3.x requires cwd to be the project root. User setup.cfg
        and pyproject.toml [tool.mutmut] are snapshotted, a scoped
        setup.cfg is installed for the run, and the originals are
        restored afterwards. mutants/ is removed too.

    Returns:
        (findings, infra_errors) where findings contains:
        - CONFIRMED MUTANT findings for survivors
        - DISMISSED MUTATION_SKIPPED findings for skip conditions
    """
    validate_mutation_timeout(timeout)
    evidence = {} if _evidence is None else _evidence
    evidence.clear()
    evidence.update(
        baseline_passed=False, completed_measurement=False, skipped=[], infra_errors=[], inventory={}
    )
    baseline_proven = False
    findings: list[StateFinding] = []
    infra_errors: list[str] = []

    repo_root = os.path.abspath(cwd)

    # #134: globs come only from the caller's trusted configuration. The
    # reviewed tree's own .code-forge/gate.yaml is never consulted here: a
    # change could otherwise exclude its own production files from mutation.

    # Empty files: no work
    if not diff_files:
        return ([], [])

    from .mutation_dispatch import group_by_adapter, other_adapter_note

    grouped = group_by_adapter(diff_files)
    py_files = grouped.get("python-mutmut", [])
    other = [key for key in grouped if key and key != "python-mutmut"]
    if not py_files:
        if other:
            description = other_adapter_note(diff_files, root=cwd)
            fingerprint = "mutation-other-adapter"
            infra = OTHER_ADAPTER_INFRA
        else:
            description = "no registered mutation adapter for this diff"
            fingerprint = "mutation-no-adapter"
            infra = ""
        findings.append(
            StateFinding(
                id="MUTATION_SKIPPED",
                fingerprint=fingerprint,
                source="MUTANT",
                disposition=Disposition.DISMISSED,
                file="",
                line_range=[],
                description=description,
            )
        )
        if infra:
            infra_errors.append(infra)
        evidence["skipped"] = [description]
        evidence["infra_errors"] = list(infra_errors)
        return (findings, infra_errors)

    try:
        py_files = [_lexical_source(name, Path(repo_root)).as_posix() for name in py_files]
        py_files = [
            name
            for name in py_files
            if not _is_test_path(name, mutation_skip_globs, mutation_include_globs, cwd)
        ]
        py_files = _relative_sources(py_files, cwd)
        py_files = _without_deleted_sources(py_files, cwd)
    except ValueError as exc:
        error = _process_error(str(exc))
        evidence["infra_errors"] = [error.description]
        return [error], [error.description]

    def _with_other(out_findings: list[StateFinding], out_infra: list[str]):
        # Applicability notes for a sibling must not erase a completed
        # supported measurement. Keep the aggregate baseline flag below
        # separate from this proof established before sibling decoration.
        from .mutation_findings import is_mutation_diagnostic

        evidence["completed_measurement"] = (
            baseline_proven
            and not out_infra
            and not any(
                f.id in ("MUTATION_SKIPPED", "MUTATION_ERROR") or is_mutation_diagnostic(f)
                for f in out_findings
            )
        )
        if other:
            out_findings.append(
                StateFinding(
                    id="MUTATION_SKIPPED",
                    fingerprint="mutation-other-adapter",
                    source="MUTANT",
                    disposition=Disposition.DISMISSED,
                    file="",
                    line_range=[],
                    description=other_adapter_note(diff_files),
                )
            )
        evidence["skipped"] = [f.description for f in out_findings if f.id == "MUTATION_SKIPPED"]
        evidence["infra_errors"] = list(out_infra)
        evidence["baseline_passed"] = (
            baseline_proven
            and not out_infra
            and not evidence["skipped"]
            and not any(f.id == "MUTATION_ERROR" for f in out_findings)
        )
        return (out_findings, out_infra)

    roots = _source_roots(
        py_files,
        skip_globs=mutation_skip_globs,
        include_globs=mutation_include_globs,
        cwd=cwd,
    )
    if not roots:
        findings.append(
            StateFinding(
                id="MUTATION_SKIPPED",
                fingerprint="mutation-tests-only",
                source="MUTANT",
                disposition=Disposition.DISMISSED,
                file="",
                line_range=[],
                description="diff is tests-only; nothing to mutate",
            )
        )
        return _with_other(findings, [])

    # #282: the serial baseline flakes on a loaded host. Run it only once the
    # host is idle; a host that never settles is an explicit skip, never a pass.
    try:
        idle_cfg = host_idle.load_config()
    except host_idle.IdleConfigError as exc:
        error = _process_error(f"mutation idle gate: {exc}")
        return _with_other([error], [error.description])
    announced: list[str] = []

    def _announce(reasons: list[str]) -> None:
        if not announced:
            announced.append("yes")
            print(
                "code-forge: mutation: waiting for an idle host before the baseline: "
                + "; ".join(reasons),
                file=sys.stderr,
                flush=True,
            )

    idle = host_idle.wait_for_idle(idle_cfg, on_wait=_announce)
    evidence["host_idle"] = idle.record()
    if not idle.idle:
        desc = "host not idle after %ds: %s" % (int(idle.waited_s), "; ".join(idle.reasons))
        busy = StateFinding(
            id="MUTATION_SKIPPED",
            fingerprint="mutation-host-busy",
            source="MUTANT",
            disposition=Disposition.DISMISSED,
            file="",
            line_range=[],
            description=desc,
        )
        return _with_other([busy], [desc])

    _workspace.acquire()
    pytest_config_snapshot = _UNSET
    pytest_config_variants = None
    legacy_pytest_config = False
    custom_toml_native = True
    if _native_exec_declaration is None and any(_is_pytest_token(arg) for arg in baseline_cmd):
        nested = _nested_pytest_config(Path(repo_root), baseline_cmd)
        if nested is not None:
            raise MutationWorkspaceError(f"nested pytest configuration would be selected: {nested}")
        pytest_config_variants = _pytest_config_variants(
            Path(repo_root),
            _workspace.config_data.get("pyproject.toml"),
            _workspace.config_data.get("setup.cfg"),
            baseline_cmd,
        )

    # Flaky guard: run the baseline 3x at the repo root.
    #
    # Start with the inherited environment (including VIRTUAL_ENV if
    # set). If the first attempt fails because the test runner itself
    # is missing -- not because tests failed -- strip VIRTUAL_ENV and
    # retry once. This handles ephemeral runners (e.g. uv injects
    # pytest into the run but not into the venv) without regressing
    # the normal case where the venv has the runner and project deps.
    run_env = os.environ.copy() if _subprocess_env is None else _subprocess_env.copy()
    pythonpath = os.path.join(repo_root, "src")
    run_env["PYTHONPATH"] = pythonpath
    retry_cause: list[str] = []
    # mutmut runs pytest in its own process and inherits this env. The
    # review service's PATH leads with the forge venv, so project tools
    # (kextractlinux and the like) are invisible. When the baseline runner
    # is a path into a virtualenv, lead PATH with that env's bin.
    runner = baseline_cmd[0] if baseline_cmd else ""
    if "/" in runner or "\\" in runner:
        project_bin = os.path.dirname(os.path.abspath(runner))
        if os.path.isdir(project_bin):
            run_env["PATH"] = project_bin + os.pathsep + run_env.get("PATH", "")

    if pytest_config_variants is not None:
        _reject_environment_config_selector(run_env)
    version_sensitive = pytest_config_variants is not None and _pytest_config_needs_version(
        pytest_config_variants
    )
    runner_version = None

    evidence_dir = None
    controlled_baseline = None
    if _native_exec_declaration is not None:
        from ._mutation_legacy_controlled import ControlledInputError, prepare_controlled_input
        from .git import repository_root

        project = Path(repo_root).resolve()
        try:
            temp_root = Path(tempfile.gettempdir()).resolve()
            if temp_root.is_relative_to(project) or temp_root.is_relative_to(
                repository_root(project).resolve()
            ):
                raise ControlledInputError(
                    "legacy-evidence-root: temporary directory is inside the worktree"
                )
            # Retain receipts outside the worktree, separate from input and cache.
            run_dir = Path(tempfile.mkdtemp(prefix="forge-native-evidence-", dir=temp_root))
            evidence_dir = run_dir / "receipts"
            evidence_dir.mkdir(mode=0o700)
            controlled_baseline = prepare_controlled_input(
                repo_root,
                run_env,
                _native_exec_declaration,
                "baseline",
                evidence_dir=evidence_dir,
            )
        except ControlledInputError as exc:
            error = _process_error(str(exc))
            return _with_other([error], [error.description])

    native_failure_cleanup = None

    def record_refusal(reason):
        if controlled_baseline is not None:
            from ._mutation_native_compat import _record_early_course_refusal

            _record_early_course_refusal(
                evidence_dir,
                launcher=_native_exec_launcher,
                reason=reason,
                native_failure_cleanup=native_failure_cleanup,
            )

    execute_baseline = run_owned_command
    if controlled_baseline is not None:
        next_baseline_slot = 0
        baseline_owned_slots = []
        baseline_cleanup = []

        def execute_baseline(command, **kwargs):
            nonlocal next_baseline_slot
            slot = next_baseline_slot
            next_baseline_slot += 1
            admitted = _declared_command(
                command,
                _native_exec_declaration,
                "baseline",
                _native_exec_launcher,
                cwd=repo_root,
                evidence_dir=evidence_dir,
                controlled=controlled_baseline,
                baseline_slot=slot,
                env=kwargs.get("env", run_env),
                owner_budget={"timeout_seconds": kwargs.get("timeout", baseline_timeout)},
            )
            completed = run_owned_command(admitted, **kwargs)
            if completed.returncode == 0 and completed.ownership.get("cleanup_complete") is True:
                from ._mutation_native_compat import _legacy_cleanup

                baseline_owned_slots.append(slot)
                baseline_cleanup.append(_legacy_cleanup(completed, "baseline", slot=slot))
            return completed

    try:
        if version_sensitive:
            runner_version = _probe_pytest_version(baseline_cmd, repo_root, run_env)
        status, guard_findings, guard_infra = _run_baseline_guard(
            baseline_cmd,
            run_env,
            repo_root,
            allow_strip_retry=True,
            retry_cause=retry_cause,
            timeout=baseline_timeout,
            run_command=execute_baseline,
        )
        if status == "needs_strip_retry":
            # #246: record the strip before retrying so a passing retry (and
            # the measurement under the stripped env) is still attributable.
            evidence["baseline_env_retry"] = env_retry_record(
                retry_cause[0] if retry_cause else None, run_env
            )
            run_env = _strip_venv_from_env(run_env)
            run_env["PYTHONPATH"] = pythonpath
            if controlled_baseline is not None:
                from code_forge._mutation_legacy_controlled import controlled_environment

                controlled_baseline["env"] = controlled_environment(run_env)
            if version_sensitive:
                runner_version = _probe_pytest_version(baseline_cmd, repo_root, run_env)
            status, guard_findings, guard_infra = _run_baseline_guard(
                baseline_cmd,
                run_env,
                repo_root,
                allow_strip_retry=False,
                first_attempt=retry_cause[0] if retry_cause else None,
                timeout=baseline_timeout,
                run_command=execute_baseline,
            )
    except MutationProcessError as exc:
        _workspace.cleanup_complete = exc.cleanup_complete
        record_refusal("native-incomplete" if exc.cleanup_complete else "cleanup-incomplete")
        evidence["process_failure"] = exc.report
        error = _process_error(str(exc))
        return _with_other([error], [error.description])
    except BaseException as exc:
        record_refusal(
            "cleanup-incomplete"
            if getattr(exc, "cleanup_complete", None) is False
            else "native-incomplete"
        )
        raise
    if status == "skip":
        record_refusal("child-infra")
        return _with_other(guard_findings, guard_infra)
    if status != "passed":
        record_refusal("native-incomplete")
        error = _process_error(f"baseline guard returned an unknown status: {status}")
        return _with_other([error], [error.description])
    baseline_proven = status == "passed"
    if pytest_config_variants is not None:
        current_version = (
            _probe_pytest_version(baseline_cmd, repo_root, run_env) if version_sensitive else None
        )
        pytest_config_snapshot, legacy_pytest_config, custom_toml_native = _select_pytest_snapshot(
            pytest_config_variants, runner_version, current_version
        )

    # Resolve the mutmut invocation from the baseline environment. mutmut
    # must share the interpreter with the project test deps (it drives
    # pytest.main in-process); a foreign PATH mutmut only produces
    # collection errors, so its absence is a clean skip, not an error.
    try:
        invocation = _resolve_mutmut_invocation(baseline_cmd, cwd=repo_root, env=run_env)
    except MutationProcessError as exc:
        _workspace.cleanup_complete = exc.cleanup_complete
        record_refusal("native-incomplete" if exc.cleanup_complete else "cleanup-incomplete")
        evidence["process_failure"] = exc.report
        error = _process_error(str(exc))
        return _with_other([error], [error.description])
    except subprocess.TimeoutExpired:
        record_refusal("native-incomplete")
        findings.append(
            StateFinding(
                id="MUTATION_SKIPPED",
                fingerprint="mutation-probe-timeout",
                source="MUTANT",
                disposition=Disposition.DISMISSED,
                file="",
                line_range=[],
                description=(
                    "mutmut import probe timed out in baseline test env; not the same as mutmut missing"
                ),
            )
        )
        return _with_other(findings, [])
    except BaseException as exc:
        record_refusal(
            "cleanup-incomplete"
            if getattr(exc, "cleanup_complete", None) is False
            else "native-incomplete"
        )
        raise
    if invocation is None:
        record_refusal("unsupported")
        runner = baseline_cmd[0] if baseline_cmd else ""
        if os.sep in runner:
            desc = f"mutmut not installed in the baseline test env ({runner})"
        else:
            desc = "mutmut not installed (soft dependency)"
        findings.append(
            StateFinding(
                id="MUTATION_SKIPPED",
                fingerprint="mutation-unavailable",
                source="MUTANT",
                disposition=Disposition.DISMISSED,
                file="",
                line_range=[],
                description=desc,
            )
        )
        return _with_other(findings, [])

    # The leased workspace owns configuration recovery as well as the
    # fresh native mirror; originals are never overwritten by name alone.
    controlled_native = None
    if _native_exec_declaration is not None:
        from ._mutation_legacy_controlled import ControlledInputError, prepare_controlled_input

        try:
            controlled_native = prepare_controlled_input(
                repo_root,
                run_env,
                _native_exec_declaration,
                "native",
                evidence_dir=evidence_dir,
            )
        except ControlledInputError as exc:
            record_refusal("unsupported")
            error = _process_error(str(exc))
            return _with_other([error], [error.description])
    cleanup_complete = True
    try:
        if _native_exec_declaration is None:
            _verify_pytest_config_snapshot(
                Path(repo_root),
                baseline_cmd,
                pytest_config_snapshot,
                legacy=legacy_pytest_config,
                custom_toml_native=custom_toml_native,
            )
        _workspace.prepare()
        # mutmut renamed the key in 3.4: source_paths replaced paths_to_mutate.
        # 3.3 does not recognise the new name and falls back to guessing the
        # source tree, which silently widens the run past the diff scope, so
        # pyproject pins >=3.4. Paths stay relative to the project root.
        config_selection = baseline_cmd
        collection = ""
        if controlled_native is not None:
            config_selection = ["pytest", *controlled_native["binding"]["pytest_argv"]]
        elif _native_exec_declaration is None:
            _, config_selection = _pytest_config_arg(baseline_cmd)
            collection = _mirror_collection_options(
                Path(repo_root),
                None,
                baseline_cmd,
                snapshot=pytest_config_snapshot,
            )
        config_content = _build_mutmut_config(
            py_files,
            config_selection,
            also_copy,
            skip_globs=mutation_skip_globs,
            include_globs=mutation_include_globs,
            cwd=cwd,
        )
        _workspace.install_configs(config_content.encode("utf-8"), _scoped_pyproject)

        # mutmut sets MUTANT_UNDER_TEST for its trampoline and the value is
        # inherited by every subprocess a test starts. The trampoline then
        # looks for mutmut's configuration in that child's working directory.
        # A test that runs the mutated code from outside the mirror has none,
        # so stats collection dies before the code under test runs. The plugin
        # removes the variable once pytest has started; the trampoline keeps a
        # process-local copy, so measurement inside pytest is unaffected.
        # mutmut creates mutants/ itself and only writes the files it copies,
        # so a plugin and a pytest.ini planted here survive.
        if _native_exec_declaration is None:
            _plant_child_env_plugin(repo_root, collection)

        # mutmut 3.x rewrites sys.path itself (inserts mutants/src, then
        # chdir into mutants/ before pytest.main). Pointing PYTHONPATH at
        # mutants/src here races the directory that does not exist yet and
        # breaks collection. Inherit the baseline env; mutmut drops the
        # original src entry after it has built the mirror.
        children = _effective_max_children(max_children)
        address_space = _memory_limit_bytes(memory_limit_bytes)
        # #165: progress line before the separately bounded mutant run.
        from . import progress

        progress.emit("mutation: running mutants")
        try:
            result = run_owned_command(
                _declared_command(
                    invocation + ["run", "--max-children", str(children)],
                    _native_exec_declaration,
                    "native",
                    _native_exec_launcher,
                    cwd=repo_root,
                    env=run_env,
                    controlled=controlled_native,
                    evidence_dir=evidence_dir,
                    owner_budget={
                        "address_space_bytes": address_space,
                        "max_children": children,
                        "timeout": timeout,
                    },
                ),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                env=run_env,
                cwd=repo_root,
                memory_limit_bytes=address_space,
            )

            if controlled_baseline is not None:
                cleanup_complete = result.ownership.get("cleanup_complete") is True
                if cleanup_complete:
                    from ._mutation_native_compat import _legacy_cleanup

                    native_failure_cleanup = (
                        baseline_owned_slots,
                        [*baseline_cleanup, _legacy_cleanup(result, "native")],
                    )
            # Any non-zero exit is an error (attempt 2 bug: only caught ==2)
            if result.returncode != 0:
                error = _mutation_command_error("run", result)
                return _with_other([error], [error.description])

        except subprocess.TimeoutExpired:
            findings.append(
                StateFinding(
                    id="MUTATION_SKIPPED",
                    fingerprint="mutation-timeout",
                    source="MUTANT",
                    disposition=Disposition.DISMISSED,
                    file="",
                    line_range=[],
                    description="mutmut timed out after %ds" % timeout,
                )
            )
            return _with_other(findings, [])

        # Parse results from repo_root
        try:
            native_root = None
            native_run = None
            if _native_exec_declaration is not None:
                native_root = evidence_dir
                descriptor_path = Path(native_root) / f"descriptor-native-{_native_exec_launcher}.json"
                descriptor = json.loads(descriptor_path.read_bytes())
                ref = descriptor.get("producer_registry_ref") if isinstance(descriptor, dict) else None
                if not isinstance(ref, dict):
                    raise ValueError("native descriptor has no registry reference")
                registry_path = Path(native_root) / ref["name"]
                registry_raw = registry_path.read_bytes()
                if (
                    len(registry_raw) != ref["bytes"]
                    or hashlib.sha256(registry_raw).hexdigest() != ref["sha256"]
                ):
                    raise ValueError("native registry does not match the issued reference")
                registry = json.loads(registry_raw)
                native_run = registry["run_id"] if isinstance(registry, dict) else None
                if not isinstance(native_run, str) or native_run != descriptor.get("run_id"):
                    raise ValueError("native evidence run identity disagrees with the issued descriptor")
                from code_forge._mutation_native_compat import declared_assertion_target

                assertion_target = declared_assertion_target(_native_exec_declaration)
            else:
                assertion_target = None
            inventory, metadata_digests = _mutation_inventory(
                repo_root,
                [
                    f
                    for f in py_files
                    if not _is_test_path(f, mutation_skip_globs, mutation_include_globs, cwd)
                ],
                native_root=native_root,
                native_run=native_run,
                target=assertion_target,
            )
            evidence["inventory"] = inventory
            evidence["metadata_sha256"] = metadata_digests
            # The two-phase refusal receipt cannot describe a results attempt.
            native_failure_cleanup = None
            results_proc = run_owned_command(
                invocation + ["results", "--all", "true"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=MUTATION_RESULTS_TIMEOUT_S,
                check=False,
                cwd=repo_root,
                env=run_env,
            )
            if controlled_baseline is not None:
                cleanup_complete = (
                    cleanup_complete and results_proc.ownership.get("cleanup_complete") is True
                )
            if results_proc.returncode != 0:
                error = _mutation_command_error("results", results_proc)
                return _with_other([error], [error.description])
            records, parse_warnings = _result_records(results_proc.stdout)
            if parse_warnings or records != inventory:
                raise ValueError(
                    "mutmut result transport disagrees with generated inventory: "
                    + "; ".join(parse_warnings)
                )
            if native_root is not None:
                from ._mutation_native_compat import (
                    _legacy_cleanup,
                    _publish_outer_cleanup,
                    _record_departed_course,
                )

                if (
                    result.ownership.get("cleanup_complete") is not True
                    or results_proc.ownership.get("cleanup_complete") is not True
                ):
                    raise ValueError("native process owner did not confirm cleanup")
                try:
                    _publish_outer_cleanup(
                        Path(native_root),
                        launcher=_native_exec_launcher,
                        baseline_slots=baseline_owned_slots,
                        commands=[
                            *baseline_cleanup,
                            _legacy_cleanup(result, "native"),
                            _legacy_cleanup(results_proc, "results"),
                        ],
                        mutants_root=Path(repo_root) / "mutants",
                    )
                    _record_departed_course(
                        Path(native_root),
                        launcher=_native_exec_launcher,
                        baseline_slots=baseline_owned_slots,
                    )
                except KeyError as exc:
                    raise ValueError("incomplete child departure evidence") from exc
            evidence["results_sha256"] = hashlib.sha256(results_proc.stdout.encode("utf-8")).hexdigest()
            if not inventory:
                findings.append(
                    StateFinding(
                        id="MUTATION_SKIPPED",
                        fingerprint="mutation-no-mutants",
                        source="MUTANT",
                        disposition=Disposition.DISMISSED,
                        file="",
                        line_range=[],
                        description="mutmut generated no mutants; no mutation measurement was made",
                    )
                )
                return _with_other(findings, [])
            survivors, parse_warnings = parse_mutmut_results(results_proc.stdout)
            infra_errors.extend(parse_warnings)
        except subprocess.TimeoutExpired:
            findings.append(
                StateFinding(
                    id="MUTATION_SKIPPED",
                    fingerprint="mutation-results-timeout",
                    source="MUTANT",
                    disposition=Disposition.DISMISSED,
                    file="",
                    line_range=[],
                    description="mutmut results timed out",
                )
            )
            return _with_other(findings, [])
        except (TypeError, ValueError, OSError, SyntaxError) as exc:
            error = _process_error(f"mutmut result evidence failed: {exc}")
            return _with_other([error], [error.description])

        findings.extend(
            StateFinding(
                id=f"mutant-{survivor.mutant_name}",
                fingerprint=f"mutant:{survivor.mutant_name}",
                source="MUTANT",
                disposition=Disposition.CONFIRMED,
                file=survivor.file,
                line_range=[0, 0],  # mutmut 3.x results omit line numbers
                description=(f"mutant survived: {survivor.mutant_name}"),
            )
            for survivor in survivors
        )
        findings.extend(
            StateFinding(
                id=f"mutation-timeout-{name}",
                fingerprint=f"mutation-timeout:{name}",
                source="MUTANT",
                disposition=Disposition.DISMISSED,
                file="",
                line_range=[],
                description=f"mutant timed out: {name}",
            )
            for name, status in inventory.items()
            if status == "timeout"
        )

    except MutationProcessError as exc:
        cleanup_complete = exc.cleanup_complete
        evidence["process_failure"] = exc.report
        error = _process_error(str(exc))
        return _with_other([error], [error.description])
    except BaseException as exc:
        cleanup_complete = getattr(exc, "cleanup_complete", cleanup_complete)
        raise
    finally:
        _workspace.cleanup_complete = _workspace.cleanup_complete and cleanup_complete
        record_refusal("native-incomplete" if _workspace.cleanup_complete else "cleanup-incomplete")

    return _with_other(findings, infra_errors)


def _publish_mutation_error(
    result_path: Path,
    data: dict,
    error: BaseException,
    evidence: dict,
    publication_error: BaseException | None = None,
) -> None:
    """Publish terminal non-measurement evidence without changing cleanup proof."""
    cancelled = not isinstance(error, Exception)
    data.update(
        status="error",
        cancelled=cancelled,
        cancellation_type=type(error).__name__ if cancelled else None,
        cleanup_complete=getattr(error, "cleanup_complete", None),
        process_failure=evidence.get("process_failure", {}),
        cleanup_error=evidence.get("cleanup_error"),
        baseline_passed=False,
        completed_measurement=False,
        survivors=[],
        survivor_details=[],
        review_context=None,
        message=str(error),
        skipped=[],
        infra_errors=[str(error)],
        inventory=evidence.get("inventory", {}),
    )
    if publication_error is not None:
        data["publication_error"] = f"{type(publication_error).__name__}: {publication_error}"
    with open(result_path, "w", encoding="utf-8") as stream:
        json.dump(data, stream)


def _record_mutation_publication_failure(
    error: BaseException,
    failure: BaseException,
    *,
    attribute: str,
    note_prefix: str,
) -> BaseException:
    """Retain a pending cancellation while best-effort publication diagnostics run."""
    try:
        _bind_cancellation_evidence(error, **{attribute: failure}, note=f"{note_prefix}: {failure}")
    except BaseException as diagnostic_error:  # noqa: BLE001 - diagnostics must retain the selected cancellation
        if isinstance(error, Exception) and not isinstance(diagnostic_error, Exception):
            error = diagnostic_error
        try:
            _bind_cancellation_evidence(
                error, **{attribute: failure}, detached_publication_diagnostic_error=diagnostic_error
            )
        except BaseException as fallback_error:  # noqa: BLE001 - select the first control interruption
            if isinstance(error, Exception) and not isinstance(fallback_error, Exception):
                error = fallback_error
    return error


def launch_detached_mutation(
    diff_files: list[str],
    baseline_cmd: list[str],
    cwd: Path,
    result_path: Path,
    baseline_timeout: int = DEFAULT_TEST_TIMEOUT,
    also_copy: list[str] | None = None,
    max_children: int | None = None,
    memory_limit_bytes: int | None = None,
    mutation_skip_globs: list[str] | None = None,
    mutation_include_globs: list[str] | None = None,
    timeout: int = DEFAULT_MUTATION_TIMEOUT,
    *,
    review_context: dict | None = None,
) -> bool:
    """Launch the mutation run detached, reporting whether it started.

    Where os.fork exists the run is reparented to init, and True means
    the middle process exited cleanly. Elsewhere the run is a direct
    child and True only means Popen succeeded -- the caller still reads
    the outcome from result_path either way.

    The run writes its own pid into result_path; callers track it from
    there rather than from a handle held here.

    max_children and memory_limit_bytes are forwarded to run_mutation; see
    its docstring for the resource-guard semantics (mutmut defaults to
    cpu_count() children, which OOM'd the review service on a 16-core host).
    timeout limits mutmut run independently of the baseline test deadline.
    """
    validate_mutation_timeout(timeout)
    import json
    import os
    import subprocess
    import sys
    import time

    from code_forge._mutation_native_compat import (
        canonicalize_native_exec_declaration,
        capture_native_exec_declaration,
        validate_native_exec_declaration,
    )

    captured = capture_native_exec_declaration(environ=os.environ)
    validated = validate_native_exec_declaration(captured)
    if validated is None:
        native_exec_raw = None
        native_exec_expected_raw_sha256 = None
        native_exec_expected_canonical_sha256 = None
    else:
        canonical = canonicalize_native_exec_declaration(validated)
        native_exec_raw = captured
        native_exec_expected_raw_sha256 = hashlib.sha256(captured.encode("utf-8")).hexdigest()
        native_exec_expected_canonical_sha256 = hashlib.sha256(canonical).hexdigest()

    # Write initial data BEFORE launching the child so we never overwrite
    # the child's "done" status. pid=None means "not yet started"; the
    # reader guards against non-positive pids so None is safe.
    result_path.parent.mkdir(parents=True, exist_ok=True)
    initial_data = {
        "pid": None,
        "started_at": time.time(),
        "status": "running",
        "survivors": [],
        "baseline_passed": False,
        "skipped": [],
        "infra_errors": [],
        "inventory": {},
        "survivor_details": [],
        "completed_measurement": False,
        "review_context": review_context,
    }
    if review_context is not None:
        initial_data["survivor_details_version"] = 1
    with open(result_path, "w", encoding="utf-8") as f:
        json.dump(initial_data, f)

    forge_src = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    script = f"""
import os
import sys
import json
import time
from pathlib import Path

# Add src to path so code_forge is importable if run from source
sys.path.insert(0, {forge_src!r})
try:
    from code_forge.mutation import run_mutation, _mutation_outcome, _publish_mutation_error, _record_mutation_publication_failure
except ImportError:
    # Installed package layout: the cwd itself may be the package root
    import os as _os
    _os.chdir(str(Path({str(cwd)!r})))
    sys.path.insert(0, str(Path({str(cwd)!r})))
    from code_forge.mutation import run_mutation, _mutation_outcome, _publish_mutation_error, _record_mutation_publication_failure

result_path = Path({str(result_path)!r})
cwd_ref = Path({str(cwd)!r})
diff_files = {diff_files!r}
baseline_cmd = {baseline_cmd!r}
also_copy = {also_copy!r}
mutation_skip_globs = {mutation_skip_globs!r}
mutation_include_globs = {mutation_include_globs!r}
review_context = {review_context!r}
native_exec_raw = {native_exec_raw!r}
native_exec_expected_raw_sha256 = {native_exec_expected_raw_sha256!r}
native_exec_expected_canonical_sha256 = {native_exec_expected_canonical_sha256!r}

try:
    with open(result_path, "r", encoding="utf-8") as f:
        data = json.load(f)
except Exception:
    data = {{"started_at": time.time(), "status": "running", "survivors": []}}

data["pid"] = os.getpid()
try:
    with open(result_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
except Exception:
    pass

evidence = {{}}
try:
    from code_forge._mutation_native_compat import validate_native_exec_declaration
    validate_native_exec_declaration(
        native_exec_raw,
        expected_raw_sha256=native_exec_expected_raw_sha256,
        expected_canonical_sha256=native_exec_expected_canonical_sha256,
    )
    mm_findings, _infra = run_mutation(
        diff_files=diff_files,
        baseline_cmd=baseline_cmd,
        cwd=cwd_ref,
        timeout={timeout!r},
        baseline_timeout=int({baseline_timeout}),
        also_copy=also_copy,
        max_children={max_children!r},
        memory_limit_bytes={memory_limit_bytes!r},
        mutation_skip_globs=mutation_skip_globs,
        mutation_include_globs=mutation_include_globs,
        _evidence=evidence,
        _native_exec_declaration=native_exec_raw,
        _native_exec_launcher="legacy-detached",
    )
    data.update(_mutation_outcome(mm_findings, _infra, evidence, review_context=review_context))
    with open(result_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
except BaseException as e:
    original_error = e
    try:
        _publish_mutation_error(result_path, data, e, evidence)
    except BaseException as publication_error:
        if isinstance(e, Exception) and not isinstance(publication_error, Exception):
            e = publication_error
        e = _record_mutation_publication_failure(e, publication_error,
            attribute="detached_publication_error", note_prefix="mutation result publication failed")
        try:
            _publish_mutation_error(result_path, data, e, evidence, publication_error)
        except BaseException as retry_error:
            if isinstance(e, Exception) and not isinstance(retry_error, Exception):
                e = retry_error
            e = _record_mutation_publication_failure(e, retry_error,
                attribute="detached_publication_retry_error", note_prefix="mutation result publication retry failed")
    finally:
        if not isinstance(e, Exception):
            if e is not original_error:
                raise e from original_error
            raise e
"""
    # The run reports its own pid into result_path, and every later
    # check reads it from there. Keeping it as a direct child only
    # buys a handle nobody waits on, so the finished run lingers as a
    # zombie. Fork once more and let init do the reaping; the short
    # lived middle process is the one waited for here.
    detaches_itself = hasattr(os, "fork")
    launch_script = (
        ("import os\nif os.fork():\n    os._exit(0)\n" + script) if detaches_itself else script
    )
    try:
        p = subprocess.Popen(
            [sys.executable, "-c", launch_script],
            start_new_session=True,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=cwd,
        )
        # Without fork the run itself is the child, so waiting on it
        # would block until the whole mutation pass finishes.
        if not detaches_itself:
            return p.pid > 0
        # The middle process only forks and exits; measured at ~30ms.
        # A generous ceiling still keeps the caller's budget intact.
        try:
            return p.wait(timeout=5) == 0
        except subprocess.TimeoutExpired:
            # It never exited, so it is ours to clean up; the run it
            # forked is already detached and keeps going.
            p.kill()
            p.wait()
            return False
    except Exception:  # noqa: BLE001
        return False
