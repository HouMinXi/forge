# SPDX-License-Identifier: Apache-2.0
"""Opt-in declaration and Config primitives; no launcher or runtime admission.

Binding validation here covers schema and in-memory identities only. Published
reference custody and child runtime admission are intentionally not implemented.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import inspect
import importlib
import json
import keyword
import math
import os
import platform
import re
import stat
import sys
import tomllib
from collections.abc import Mapping
from configparser import ConfigParser, Error as ConfigError
from contextlib import contextmanager
from dataclasses import fields, replace
from functools import wraps
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn, cast

UNSET = object()
_NATIVE_PIN = "14a7230049a5c8abd90c2bb0f7438e30da6471f5"
_CONFIG_SHA256 = "c9933b8da52e69604daf509ffb6f08904bdca408aefce3cfc3568c01ff6f1af7"
_NATIVE_PIN_310 = "b533ee208f1c6e84e39f240e41c4d0d6b02ba002"
_SOURCES_310 = {
    "__main__.py": "fa4d8a2771274bd203c39a66453040e158b5c64e4fb1fcc6180073a6c973ad72",
    "configuration.py": "fbeb6cde2c6894078a233f04b1228aa3e80e1925d9131b547010dbc6ac786221",
    "mutation/trampoline.py": "4cde874fdaff0f765213f3546537e614eda58677b76397963bc1e68de59694e4",
    "mutation/trampoline_templates.py": "f04173ac5b556efa288a5ae2e9ce3156c7ffcf5a3e7c8c46a16d4eb9dd00f010",
    "runners/harness.py": "208c9bed6373c69daf51c4817c6e1902cf23edb92881186278ae55385a8af948",
    "stats.py": "df6a273de2f4463c908af9f1d93af39096ef835341d00b8a489ec2d8398a725d",
    "workers/isolation.py": "eade94aa5f4a2a70f2e2d89d9138a52f5dbda253decb499c846dd99035712393",
}
_SOURCE_NAMES = frozenset(
    (
        "configuration.py",
        "stats.py",
        "mutation/trampoline.py",
        "mutation/trampoline_templates.py",
        "runners/harness.py",
        "workers/isolation.py",
        "__main__.py",
    )
)
_IMPLEMENTATION_NAMES = (
    "_mutation_native_compat.py",
    "_mutation_native_bootstrap.py",
    "_mutation_native_pytest.py",
)
_OWNER_LIMITS_NAME = "owner-limits-child-000000.json"


def _artifact_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def measure_native_artifacts(python: Path, native_root: Path) -> dict:
    """Measure the exact native files and this implementation's ordered named sources."""
    implementation_root = Path(__file__).resolve().parent
    implementation = [
        [name, _artifact_digest(implementation_root / name)] for name in _IMPLEMENTATION_NAMES
    ]
    return {
        "interpreter_digest": _artifact_digest(python),
        "native_source_digests": {
            name: _artifact_digest(native_root / name) for name in sorted(_SOURCE_NAMES)
        },
        "implementation_digest": hashlib.sha256(_json_bytes(implementation)).hexdigest(),
    }


def _native_installation_root(python: Path) -> Path:
    """Find the supported venv layout without executing an interpreter outside its sandbox."""
    if not python.is_absolute() or python.parent.name != "bin":
        _refuse("artifact-mismatch", "interpreter is not an absolute venv entry")
    prefix = python.parent.parent
    candidates = {
        path.resolve()
        for path in prefix.glob("lib*/python*/site-packages/mutmut")
        if (path / "__init__.py").is_file()
    }
    if len(candidates) != 1:
        _refuse("artifact-mismatch", "mutmut installation is missing or ambiguous")
    (native_root,) = candidates
    return native_root


def measure_native_installation(python: Path) -> dict:
    native_root = _native_installation_root(python)
    measured = measure_native_artifacts(python, native_root)
    sources = measured["native_source_digests"]
    if sources["configuration.py"] == _CONFIG_SHA256:
        pin = _NATIVE_PIN
    elif sources == _SOURCES_310 and _installed_mutmut_version(native_root) == "3.10.0":
        pin = _NATIVE_PIN_310
    else:
        _refuse("artifact-mismatch", "unadmitted native mutmut installation")
    return {**measured, "native_pin": pin}


def _installed_mutmut_version(native_root: Path) -> str | None:
    from importlib.metadata import distributions

    versions = [dist.version for dist in distributions(path=[str(native_root.parent)], name="mutmut")]
    return versions[0] if len(versions) == 1 else None


def registered_owner_limits(
    run_id: str, *, memory_mb: int, pids: int, workspace_mb: int, process_headroom_mb: int, timeout: int
) -> bytes:
    """Encode the owner values used for the registered supervisor."""
    return (
        _json_bytes(
            {
                "run_id": run_id,
                "memory_mb": memory_mb,
                "pids": pids,
                "workspace_mb": workspace_mb,
                "process_headroom_mb": process_headroom_mb,
                "timeout_seconds": timeout,
            }
        )
        + b"\n"
    )


def legacy_owner_limits(
    run_id: str, *, address_space_bytes: int, max_children: int, timeout: int
) -> bytes:
    """Record the actual legacy owner budget without inventing cgroup limits."""
    return (
        _json_bytes(
            {
                "run_id": run_id,
                "address_space_bytes": address_space_bytes,
                "max_children": max_children,
                "timeout_seconds": timeout,
            }
        )
        + b"\n"
    )


def publish_native_owner_limits(evidence: Path, payload: bytes) -> dict:
    _publish_record(evidence, payload, {"owner_id": "owner-limits", "sequence": 0})
    return _file_ref(_OWNER_LIMITS_NAME, payload)


def verify_native_launch_artifacts(descriptor: Mapping, evidence: Path) -> None:
    """Re-read installed artifacts inside the real native process before CLI or target work."""
    import importlib.util

    spec = importlib.util.find_spec("mutmut")
    if spec is None or spec.origin is None:
        _refuse("artifact-mismatch", "native mutmut installation is not importable")
    actual = measure_native_artifacts(Path(sys.executable), Path(spec.origin).parent)
    for name, value in actual.items():
        if descriptor[name] != value:
            _refuse("artifact-mismatch", name)
    if (
        descriptor["native_pin"] == _NATIVE_PIN_310
        and _installed_mutmut_version(Path(spec.origin).parent) != "3.10.0"
    ):
        _refuse("artifact-mismatch", "unexpected native distribution version")
    ref = descriptor["limits"]["owner_limits_ref"]
    path = evidence / _OWNER_LIMITS_NAME
    if ref["name"] != _OWNER_LIMITS_NAME or path.is_symlink() or not path.is_file():
        _refuse("artifact-mismatch", "owner limits record is missing or invalid")
    with path.open("rb") as stream:
        payload = stream.read(1025)
    if len(payload) > 1024 or ref != _file_ref(_OWNER_LIMITS_NAME, payload):
        _refuse("artifact-mismatch", "owner limits digest")
    record = json.loads(payload)
    registered = descriptor["launcher"] == "registered"
    expected = {"run_id", "timeout_seconds"}
    if registered:
        expected.update(("memory_mb", "pids", "workspace_mb", "process_headroom_mb"))
    else:
        expected.update(("address_space_bytes", "max_children"))
    if (
        not isinstance(record, dict)
        or set(record) != expected
        or record["run_id"] != descriptor["run_id"]
    ):
        _refuse("artifact-mismatch", "owner limits run identity or fields")
    for key in expected - {"run_id"}:
        minimum = 0 if key == "process_headroom_mb" else 1
        if type(record[key]) is not int or record[key] < minimum:
            _refuse("artifact-mismatch", "invalid owner limits value")
    if registered and record["memory_mb"] < record["workspace_mb"] + record["process_headroom_mb"]:
        _refuse("artifact-mismatch", "invalid owner memory headroom")


_SETTINGS = {
    "track_dependencies": False,
    "max_stack_depth": -1,
    "dependency_tracking_depth": -1,
    "mutate_only_covered_lines": False,
    "process_isolation": "fork",
}
_COMMON_TEST_KEYS = frozenset(("nodeid", "role", "test_source", "test_sha256"))
_TARGET_KEYS = frozenset(
    (
        "request_id",
        "target_source",
        "target_sha256",
        "import_alias",
        "value_oracle_line",
        "expected_fail_line",
    )
)
_IDENTITIES = (
    "reviewed_source_id",
    "input_manifest_digest",
    "selection_digest",
    "existing_config_digest",
    "execution_policy_digest",
    "target_id",
)
_CONTEXT_KEYS = frozenset(
    (
        *_IDENTITIES,
        "run_id",
        "native_pin",
        "native_source_digests",
        "implementation_digest",
        "interpreter_digest",
        "selected_config_ref",
        "effective_config_ref",
        "generation_ref",
        "producer_registry_ref",
        "baseline_pytest_producer_lease_ref",
    )
)
_DERIVED_KEYS = frozenset(
    (
        "version",
        "launcher",
        "phase_kind",
        "original_input_sha256",
        "declaration_sha256",
        "requested_settings_digest",
        "declaration",
        "roots",
        "requested_settings",
        "limits",
    )
)
_LIMITS = {
    "declaration_bytes": 65536,
    "test_nodes": 32,
    "selected_sources": 1,
    "generated_mutants": 1,
    "original_bytes": 65536,
    "test_source_bytes": 262144,
    "original_and_test_bytes": 2097152,
    "generated_file_bytes": 1048576,
    "config_file_bytes": 262144,
    "config_snapshot_bytes": 262144,
    "descriptor_bytes": 524288,
    "pytest_invocations": 32,
    "native_operation_records": 32,
    "scheduled_submissions": 1,
    "child_requests": 32,
    "active_waited_children_per_invocation": 1,
    "event_records": 4096,
    "event_bytes": 16384,
    "evidence_bytes": 8388608,
    "staging_files_per_producer": 1,
    "producers": 128,
    "string_bytes": 4096,
    "argv_tokens": 256,
    "child_code_bytes": 65536,
    "child_timeout_seconds": 15,
}
_PATH_FIELDS = frozenset(("also_copy", "source_paths", "resolved_mutated_source_paths"))
_ARRAY_FIELDS = frozenset(
    (
        "only_mutate",
        "do_not_mutate",
        "do_not_mutate_patterns",
        "pytest_add_cli_args",
        "pytest_add_cli_args_test_selection",
        "type_check_command",
        "cache_invalidation_files",
        "cache_invalidation_exclude",
    )
)
_INT_FIELDS = frozenset(("max_stack_depth", "dependency_tracking_depth", "max_forkserver_restarts"))
_BOOL_FIELDS = frozenset(
    (
        "debug",
        "mutate_only_covered_lines",
        "use_setproctitle",
        "track_dependencies",
        "use_git_change_detection",
        "log_to_file",
    )
)
_NUMBER_FIELDS = frozenset(("timeout_multiplier", "timeout_constant"))
_STRING_FIELDS = frozenset(("on_dependency_change", "log_file_path"))
_ENUM_FIELDS = {"process_isolation": "ProcessIsolation", "forkserver_warmup": "ForkServerWarmup"}
_CONFIG_FIELDS = (
    _PATH_FIELDS
    | _ARRAY_FIELDS
    | _INT_FIELDS
    | _BOOL_FIELDS
    | _NUMBER_FIELDS
    | _STRING_FIELDS
    | _ENUM_FIELDS.keys()
    | {"preload_modules_file"}
)
_NATIVE_310_EMPTY_ARRAYS = frozenset(
    (
        "disable_mutation_types",
        "preload_modules",
        "pytest_add_cli_args_clean_run",
        "pytest_add_cli_args_stats_run",
    )
)
_CONFIG_FIELDS_310 = _CONFIG_FIELDS | _NATIVE_310_EMPTY_ARRAYS | {"mutants_dir"}


def _native_config_fields(vendor):
    return _CONFIG_FIELDS_310 if "mutants_dir" in vendor.Config.__dataclass_fields__ else _CONFIG_FIELDS


_SNAPSHOT_KEYS = frozenset(
    ("version", "native_pin", "phase", "project_root_id", "candidate_files", "selector", "fields")
)


def compatibility_diagnostic(reason_code: str, *, context: Mapping) -> str:
    """Render bounded local refusal text without echoing raw declarations."""
    detail = context.get("detail", "compatibility input refused")
    if not isinstance(detail, str):
        detail = "compatibility input refused"
    safe = " ".join(detail.split())
    safe = "".join(c if 32 <= ord(c) < 127 else "?" for c in safe)
    return f"{reason_code}: {safe[:768]}"


def _refuse(reason: str, detail: str) -> NoReturn:
    raise ValueError(compatibility_diagnostic(reason, context={"detail": detail}))


def _closed(value: object, keys, reason: str) -> Mapping:
    if not isinstance(value, Mapping) or any(type(k) is not str for k in value):
        _refuse(reason, "expected a closed string-keyed mapping")
    if set(value) != set(keys):
        _refuse(reason, "missing or unexpected mapping member")
    return value


_FORBIDDEN_RANGES = (
    (0x00, 0x1F),
    (0x7F, 0x9F),
    (0x061C, 0x061C),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2066, 0x2069),
    (0x206A, 0x206F),
    (0xFEFF, 0xFEFF),
)


def _forbidden_character(char: str) -> bool:
    """Reject C0/C1 controls plus bidi and zero-width formatting characters."""
    code = ord(char)
    return any(low <= code <= high for low, high in _FORBIDDEN_RANGES)


def _text(value: object, reason: str, *, empty: bool = False) -> str:
    if type(value) is not str or (not empty and not value):
        _refuse(reason, "expected a string")
    try:
        size = len(value.encode("utf-8", errors="strict"))
    except UnicodeError as exc:
        raise ValueError(
            compatibility_diagnostic(reason, context={"detail": "invalid UTF-8 string"})
        ) from exc
    if size > 4096 or any(_forbidden_character(char) for char in value):
        _refuse(reason, "string exceeds bounds or contains control characters")
    return value


def _digest(value: object, reason: str) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        _refuse(reason, "expected a lowercase SHA-256 identity")
    return value


def _relative(value: object, reason: str, *, dot: bool = False) -> str:
    value = _text(value, reason)
    if dot and value == ".":
        return value
    if (
        value.startswith("/")
        or "\\" in value
        or re.match(r"^[A-Za-z]:", value)
        or any(p in ("", ".", "..") for p in value.split("/"))
    ):
        _refuse(reason, "expected a contained POSIX relative path")
    return value


def _json_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8", errors="strict")


def _typed_equal(left: object, right: object) -> bool:
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return set(left) == set(right) and all(_typed_equal(left[k], right[k]) for k in left)
    if type(left) is not type(right):
        return False
    if type(left) is list:
        return len(left) == len(right) and all(
            _typed_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _settings(value: object) -> dict:
    value = _closed(value, _SETTINGS, "invalid-declaration")
    for name, expected in _SETTINGS.items():
        if type(value[name]) is not type(expected):
            _refuse("invalid-declaration", "native setting has the wrong scalar type")
        if value[name] != expected:
            _refuse("unsupported-setting", "native setting is outside the admitted subset")
    return copy.deepcopy(dict(value))


def _declaration(value: object) -> dict:
    reason = "invalid-declaration"
    keys = {"schema_version", "mode", "native_settings", "tests"}
    if isinstance(value, Mapping):
        pair_fields = {"sequential_children", "concurrent_children"} & value.keys()
        if len(pair_fields) > 1:
            _refuse(reason, "child-pair modes are mutually exclusive")
        for field in pair_fields:
            if type(value[field]) is not int or value[field] != 2:
                _refuse(reason, f"{field} must be exactly two")
        keys.update(pair_fields)
    value = _closed(value, keys, reason)
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        _refuse(reason, "unknown declaration version")
    if type(value["mode"]) is not str or value["mode"] != "cooperative-prefix":
        _refuse(reason, "unknown declaration mode")
    _settings(value["native_settings"])
    tests = value["tests"]
    if type(tests) is not list or not 1 <= len(tests) <= 32:
        _refuse(reason, "declaration requires one through 32 test nodes")
    nodes, requests, targets = set(), set(), 0
    for entry in tests:
        if not isinstance(entry, Mapping):
            _refuse(reason, "test entry is not a mapping")
        role = entry.get("role")
        if type(role) is not str or role not in ("target", "no-target"):
            _refuse(reason, "unknown test role")
        _closed(entry, _COMMON_TEST_KEYS | (_TARGET_KEYS if role == "target" else set()), reason)
        node = _text(entry["nodeid"], reason)
        if "*" in node or "?" in node or node in nodes:
            _refuse(reason, "test node must be unique and exact, not a glob")
        nodes.add(node)
        _relative(entry["test_source"], reason)
        _digest(entry["test_sha256"], reason)
        if role == "target":
            targets += 1
            request = entry["request_id"]
            if type(request) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request) is None:
                _refuse(reason, "invalid request label")
            if request in requests:
                _refuse(reason, "duplicate request label")
            requests.add(request)
            if not _relative(entry["target_source"], reason).endswith(".py"):
                _refuse(reason, "target source must be a Python file")
            _digest(entry["target_sha256"], reason)
            alias = entry["import_alias"]
            if (
                type(alias) is not str
                or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", alias) is None
                or (alias.startswith("__") and alias != "__main__")
                or keyword.iskeyword(alias)
            ):
                _refuse(reason, "unsupported import alias")
            for name in ("value_oracle_line", "expected_fail_line"):
                if type(entry[name]) is not int or entry[name] <= 0:
                    _refuse(reason, "evidence line must be a positive integer")
            if entry["value_oracle_line"] == entry["expected_fail_line"]:
                _refuse(reason, "oracle and failure sites must be distinct")
    if targets != 1:
        _refuse(reason, "exactly one target role is admitted")
    return copy.deepcopy(dict(value))


def declared_assertion_target(text):
    """The one target the declaration names, or None when nothing was declared."""
    if text is None:
        return None
    body = _declaration(json.loads(text))
    target = next(entry for entry in body["tests"] if entry["role"] == "target")
    return {
        "nodeid": target["nodeid"],
        "test_source": target["test_source"],
        "test_sha256": target["test_sha256"],
        "expected_fail_line": target["expected_fail_line"],
    }


def capture_native_exec_declaration(*, environ: Mapping[str, str]) -> str | None:
    """Capture precisely one host lookup; absence is distinct from bad text."""
    return environ.get("FORGE_MUTMUT_NATIVE_EXEC")


def validate_native_exec_declaration(
    raw: str | None, *, expected_raw_sha256=UNSET, expected_canonical_sha256=UNSET
) -> Mapping | None:
    """Validate local capture or the explicit three-value detached transport."""
    detached = expected_raw_sha256 is not UNSET or expected_canonical_sha256 is not UNSET
    if detached and (expected_raw_sha256 is UNSET or expected_canonical_sha256 is UNSET):
        _refuse("protocol-invalid", "both expected identities must be supplied together")
    if raw is None:
        if detached and (expected_raw_sha256 is not None or expected_canonical_sha256 is not None):
            _refuse("protocol-invalid", "absent declaration requires two null identities")
        return None
    if type(raw) is not str:
        _refuse("invalid-declaration", "declaration must be original text")
    try:
        original = raw.encode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise ValueError("invalid-declaration: declaration is not strict UTF-8") from exc
    if len(original) > 65536:
        _refuse("limit-exceeded", "declaration exceeds 65536 UTF-8 bytes")
    if detached:
        _digest(expected_raw_sha256, "protocol-invalid")
        _digest(expected_canonical_sha256, "protocol-invalid")
        if hashlib.sha256(original).hexdigest() != expected_raw_sha256:
            _refuse("source-drift", "original declaration identity mismatch")
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique_members, parse_constant=_nonfinite_json)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid-declaration: malformed JSON declaration") from exc
    validated = _declaration(parsed)
    canonical = _json_bytes(validated)
    if detached and hashlib.sha256(canonical).hexdigest() != expected_canonical_sha256:
        _refuse("source-drift", "canonical declaration identity mismatch")
    return validated


def _unique_members(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            _refuse("invalid-declaration", "duplicate JSON member")
        result[key] = value
    return result


def _nonfinite_json(_token: str) -> None:
    _refuse("invalid-declaration", "nonfinite JSON number")


def canonicalize_native_exec_declaration(declaration: Mapping) -> bytes:
    """Encode validated declaration bytes without an added LF."""
    result = _json_bytes(_declaration(declaration))
    if len(result) > 65536:
        _refuse("limit-exceeded", "canonical declaration exceeds its byte cap")
    return result


def _reference(value: object, *, cap: int = 524288) -> Mapping:
    reason = "protocol-invalid"
    value = _closed(value, ("name", "bytes", "sha256"), reason)
    _relative(value["name"], reason)
    if type(value["bytes"]) is not int or not 0 <= value["bytes"] <= cap:
        _refuse(reason, "invalid referenced artifact byte count")
    _digest(value["sha256"], reason)
    return value


def _root_shapes(roots: object, launcher: str) -> Mapping:
    reason = "protocol-invalid"
    roots = _closed(roots, ("project", "evidence", "outside"), reason)
    for root in roots.values():
        root = _closed(root, ("namespace", "absolute_path", "custody_id"), reason)
        if type(root["namespace"]) is not str or root["namespace"] not in ("host", "sandbox"):
            _refuse(reason, "unknown root namespace")
        path = _text(root["absolute_path"], reason)
        if not path.startswith("/") or "\\" in path or ".." in PurePosixPath(path).parts:
            _refuse(reason, "root must be an absolute contained POSIX path")
        _text(root["custody_id"], reason)
    if launcher == "registered" and roots["project"]["absolute_path"] != "/workspace":
        _refuse(reason, "registered project root must be /workspace")
    return roots


def _binding_inputs(
    context: object, roots: object, limits: object, launcher: str, phase: str, *, concurrent=False
) -> None:
    reason = "protocol-invalid"
    if type(launcher) is not str or launcher not in ("legacy-direct", "legacy-detached", "registered"):
        _refuse(reason, "unknown launcher")
    if type(phase) is not str or phase not in ("baseline", "native"):
        _refuse(reason, "unknown descriptor phase")
    context = _closed(context, _CONTEXT_KEYS, reason)
    _root_shapes(roots, launcher)
    if type(context["run_id"]) is not str or re.fullmatch(r"[0-9a-f]{32}", context["run_id"]) is None:
        _refuse(reason, "invalid owner-generated run identity")
    for name in _IDENTITIES:
        if context[name] is not None or launcher == "registered":
            _text(context[name], reason)
    pin = context["native_pin"]
    if type(pin) is not str or pin not in (_NATIVE_PIN, _NATIVE_PIN_310):
        _refuse(reason, "unadmitted native revision")
    sources = _closed(context["native_source_digests"], _SOURCE_NAMES, reason)
    for digest in sources.values():
        _digest(digest, reason)
    if pin == _NATIVE_PIN_310 and sources != _SOURCES_310:
        _refuse(reason, "3.10.0 source identities do not match the pinned release")
    if pin == _NATIVE_PIN and sources["configuration.py"] == _SOURCES_310["configuration.py"]:
        _refuse(reason, "3.10.0 cannot use the 3.8.0 revision")
    for name in ("implementation_digest", "interpreter_digest"):
        _digest(context[name], reason)
    for name in ("selected_config_ref", "effective_config_ref", "generation_ref"):
        if context[name] is not None:
            _refuse(reason, "initial descriptor references must remain null")
    _reference(context["producer_registry_ref"])
    lease = context["baseline_pytest_producer_lease_ref"]
    if phase == "baseline":
        _reference(lease)
    elif lease is not None:
        _refuse(reason, "native descriptor cannot carry a baseline lease")
    limits = _closed(limits, {*_LIMITS, "owner_limits_ref"}, reason)
    for name, expected in _LIMITS.items():
        if name == "active_waited_children_per_invocation" and concurrent:
            expected = 2
        if type(limits[name]) is not int or limits[name] != expected:
            _refuse(reason, "course containment cap is not the fixed exact integer")
    _reference(limits["owner_limits_ref"])


def prepare_native_binding(
    *, raw: str, launcher: str, phase_kind: str, context: Mapping, roots: Mapping, limits: Mapping
) -> Mapping:
    """Project supplied owner identities; never allocate identities or publish."""
    if type(raw) is not str:
        _refuse("invalid-declaration", "binding producer requires original declaration text")
    declaration = validate_native_exec_declaration(raw)
    _binding_inputs(context, roots, limits, launcher, phase_kind)
    limits = dict(limits)
    if _concurrent_children(declaration):
        limits["active_waited_children_per_invocation"] = 2
    descriptor = copy.deepcopy(dict(context))
    descriptor.update(
        version=1,
        launcher=launcher,
        phase_kind=phase_kind,
        original_input_sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        declaration_sha256=hashlib.sha256(_json_bytes(declaration)).hexdigest(),
        requested_settings_digest=hashlib.sha256(
            _json_bytes(declaration["native_settings"])
        ).hexdigest(),
        declaration=declaration,
        roots=copy.deepcopy(dict(roots)),
        requested_settings=copy.deepcopy(declaration["native_settings"]),
        limits=copy.deepcopy(dict(limits)),
    )
    if len(_json_bytes(descriptor) + b"\n") > 524288:
        _refuse("limit-exceeded", "run descriptor exceeds its byte cap")
    # The consumer independently rechecks digests; do not mask producer faults.
    return {"native_exec_raw": raw, "run_descriptor": descriptor}


def _descriptor_shape(descriptor: object) -> Mapping:
    reason = "protocol-invalid"
    descriptor = _closed(descriptor, _CONTEXT_KEYS | _DERIVED_KEYS, reason)
    if type(descriptor["version"]) is not int or descriptor["version"] != 1:
        _refuse(reason, "unknown run descriptor version")
    try:
        declaration = _declaration(descriptor["declaration"])
    except ValueError as exc:
        raise ValueError("protocol-invalid: malformed bound declaration") from exc
    _binding_inputs(
        {key: descriptor[key] for key in _CONTEXT_KEYS},
        descriptor["roots"],
        descriptor["limits"],
        descriptor["launcher"],
        descriptor["phase_kind"],
        concurrent=_concurrent_children(declaration),
    )
    _digest(descriptor["original_input_sha256"], reason)
    for key in ("declaration_sha256", "requested_settings_digest"):
        _digest(descriptor[key], reason)
    if not _typed_equal(descriptor["requested_settings"], declaration["native_settings"]):
        _refuse(reason, "bound requested settings differ from the declaration")
    if hashlib.sha256(_json_bytes(declaration)).hexdigest() != descriptor["declaration_sha256"]:
        _refuse(reason, "bound canonical declaration identity mismatch")
    if (
        hashlib.sha256(_json_bytes(declaration["native_settings"])).hexdigest()
        != descriptor["requested_settings_digest"]
    ):
        _refuse(reason, "bound requested settings identity mismatch")
    if len(_json_bytes(descriptor) + b"\n") > 524288:
        _refuse("limit-exceeded", "run descriptor exceeds its byte cap")
    return descriptor


def validate_native_binding(binding: Mapping, *, roots: Mapping, phase_kind: str) -> Mapping:
    """Recheck schema/digest projection, not physical custody or runtime leases."""
    reason = "protocol-invalid"
    binding = _closed(binding, ("native_exec_raw", "run_descriptor"), reason)
    descriptor = _descriptor_shape(binding["run_descriptor"])
    _root_shapes(roots, descriptor["launcher"])
    if not _typed_equal(roots, descriptor["roots"]) or not _typed_equal(
        phase_kind, descriptor["phase_kind"]
    ):
        _refuse(reason, "separately expected roots or phase do not match")
    raw = binding["native_exec_raw"]
    if type(raw) is not str:
        _refuse(reason, "bound original declaration text is missing")
    try:
        actual = validate_native_exec_declaration(
            raw,
            expected_raw_sha256=descriptor["original_input_sha256"],
            expected_canonical_sha256=descriptor["declaration_sha256"],
        )
    except ValueError as exc:
        raise ValueError("protocol-invalid: original declaration binding mismatch") from exc
    if not _typed_equal(actual, descriptor["declaration"]):
        _refuse(reason, "stored declaration differs from original input")
    return copy.deepcopy(dict(binding))


def _native_configuration(*, expected_pin=None) -> Any:
    """Check the exact private implementation before relying on its schema."""
    vendor = importlib.import_module("mutmut.configuration")
    source = vendor.__file__
    if source is None:
        _refuse("unsupported", "native configuration has no source identity")
    try:
        raw = Path(source).read_bytes()
    except OSError as exc:
        raise ValueError("unsupported: native configuration source is unreadable") from exc
    digest = hashlib.sha256(raw).hexdigest()
    if digest == _CONFIG_SHA256:
        pin = _NATIVE_PIN
    elif digest == _SOURCES_310["configuration.py"]:
        pin = _NATIVE_PIN_310
        root = Path(source).parent
        if (
            not sys.platform.startswith("linux")
            or _installed_mutmut_version(root) != "3.10.0"
            or any(_artifact_digest(root / name) != expected for name, expected in _SOURCES_310.items())
        ):
            _refuse("unsupported", "unadmitted 3.10.0 runtime")
    else:
        _refuse("unsupported", "unadmitted native configuration source")
    if expected_pin is not None and pin != expected_pin:
        _refuse("config-mismatch", "runtime revision differs from descriptor")
    annotations = {
        **{name: "list[Path]" for name in _PATH_FIELDS},
        **{name: "list[str]" for name in _ARRAY_FIELDS},
        **{name: "int" for name in _INT_FIELDS},
        **{name: "bool" for name in _BOOL_FIELDS},
        **{name: "float" for name in _NUMBER_FIELDS},
        **{name: "str" for name in _STRING_FIELDS},
        **_ENUM_FIELDS,
        "preload_modules_file": "str | None",
    }
    expected_isolation = {"fork", "forkserver"}
    if pin == _NATIVE_PIN_310:
        annotations.update(dict.fromkeys(_NATIVE_310_EMPTY_ARRAYS, "list[str]"))
        annotations["mutants_dir"] = "Path"
        expected_isolation.add("spawn")
    try:
        actual = {field.name: field.type for field in fields(vendor.Config)}
    except TypeError as exc:
        raise ValueError("unsupported: unknown native Config dataclass") from exc
    if actual != annotations:
        _refuse("unsupported", "unknown native Config field schema")
    if {item.value for item in vendor.ProcessIsolation} != expected_isolation or {
        item.value for item in vendor.ForkServerWarmup
    } != {"collect", "import", "none"}:
        _refuse("unsupported", "unknown native Config enum schema")
    return vendor


def _read_candidate(path: Path) -> bytes | None:
    """Capture an entire regular candidate without following a link."""
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError("config-mismatch: cannot inspect native config candidate") from exc
    if not stat.S_ISREG(before.st_mode):
        _refuse("config-mismatch", "native config candidate is not a regular nonsymlink file")
    if before.st_size > 262144:
        _refuse("limit-exceeded", "native config candidate exceeds its byte cap")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino) or not stat.S_ISREG(
                opened.st_mode
            ):
                _refuse("source-drift", "native config candidate changed during open")
            raw = stream.read(262145)
            after = os.fstat(stream.fileno())
        final = path.lstat()
    except OSError as exc:
        raise ValueError("config-mismatch: native config candidate read failed") from exc
    if len(raw) > 262144:
        _refuse("limit-exceeded", "native config candidate exceeds its byte cap")

    def identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    if (
        identity(before) != identity(after)
        or identity(after) != identity(final)
        or len(raw) != after.st_size
    ):
        _refuse("source-drift", "native config candidate changed during capture")
    try:
        raw.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise ValueError("config-mismatch: native config candidate is not UTF-8") from exc
    return raw


def _candidate_ref(role: str, raw: bytes | None) -> dict | None:
    if raw is None:
        return None
    digest = hashlib.sha256(raw).hexdigest()
    extension = "toml" if role == "pyproject" else "cfg"
    return {
        "name": f"config-candidates/{role}-{digest}.{extension}",
        "bytes": len(raw),
        "sha256": digest,
    }


def _parsed_options(candidates: tuple) -> tuple[str, Mapping]:
    """Inspect captured membership without replacing the genuine native loader."""
    pyproject, setup = candidates
    try:
        if pyproject is not None:
            data = tomllib.loads(pyproject.decode("utf-8"))
            tool = data.get("tool", {})
            if not isinstance(tool, dict):
                _refuse("config-mismatch", "native tool configuration is not a table")
            if "mutmut" in tool:
                options = tool["mutmut"]
                if not isinstance(options, dict):
                    _refuse("config-mismatch", "native configuration is not a table")
                return "pyproject", options
        parser = ConfigParser()
        if setup is not None:
            parser.read_string(setup.decode("utf-8"))
        options = dict(parser.items("mutmut")) if parser.has_section("mutmut") else {}
        return "setup-default", options
    except (tomllib.TOMLDecodeError, ConfigError, UnicodeError, RecursionError) as exc:
        raise ValueError("config-mismatch: malformed native config selection") from exc


_ALSO_COPY_DEFAULTS = (
    Path("tests/"),
    Path("test/"),
    Path("setup.cfg"),
    Path("pyproject.toml"),
    Path("uv.lock"),
    Path("poetry.lock"),
    Path("Pipfile.lock"),
    Path("pdm.lock"),
)
_OPTION_DEFAULTS = {
    "only_mutate": (),
    "do_not_mutate": (),
    "do_not_mutate_patterns": (),
    "also_copy": (),
    "source_paths": (),
    "paths_to_mutate": (),
    "pytest_add_cli_args": (),
    "pytest_add_cli_args_test_selection": (),
    "tests_dir": (),
    "type_check_command": (),
    "cache_invalidation_files": (),
    "cache_invalidation_exclude": (),
    "max_stack_depth": -1,
    "debug": False,
    "mutate_only_covered_lines": False,
    "use_setproctitle": not platform.system() == "Darwin",
    "track_dependencies": True,
    "dependency_tracking_depth": -1,
    "timeout_multiplier": 15.0,
    "timeout_constant": 1.0,
    "on_dependency_change": "warn",
    "use_git_change_detection": True,
    "process_isolation": "fork",
    "forkserver_warmup": "collect",
    "max_forkserver_restarts": 3,
    "preload_modules_file": None,
    "log_to_file": False,
    "log_file_path": "mutants/mutmut-debug.log",
}


def _finite_number(value: Any) -> bool:
    """Large exact ints are finite; only a float can overflow a float conversion."""
    return type(value) is int or math.isfinite(value)


def _setup_option(text: str, default: object) -> object:
    """Mirror the pinned reader's setup.cfg conversion for one explicit option."""
    if isinstance(default, tuple):
        return [part for part in text.split("\n") if part] if "\n" in text else [text]
    if isinstance(default, bool):
        return text.lower() in ("1", "t", "true")
    if isinstance(default, float):
        return float(text)
    if isinstance(default, int):
        return int(text)
    return text


def _captured_options(selector: str, options: Mapping) -> dict:
    values = {}
    for name, default in _OPTION_DEFAULTS.items():
        if name in options:
            values[name] = (
                copy.deepcopy(options[name])
                if selector == "pyproject"
                else _setup_option(options[name], default)
            )
    return values


def _guess_source_paths() -> list[str] | None:
    """Mirror the pinned reader's fallback so the join also covers implicit sources."""
    this_dir = Path.cwd().name
    candidates = (
        "lib",
        "src",
        this_dir,
        this_dir.replace("-", "_"),
        this_dir.replace(" ", "_"),
        this_dir.replace("-", ""),
        this_dir.replace(" ", ""),
    )
    for name in candidates:
        if Path(name).is_dir():
            return [name]
    if Path(this_dir + ".py").is_file():
        return [this_dir + ".py"]
    return None


def _expected_native_fields(selector: str, options: Mapping, vendor, *, replay=False) -> dict:
    """Recompute every Config field a captured option set pins, defaults included."""

    def value(name: str) -> Any:
        if name in values:
            return copy.deepcopy(values[name])
        return copy.deepcopy(_OPTION_DEFAULTS[name])

    try:
        values = _captured_options(selector, options)
        expected = {name: list(value(name)) for name in _ARRAY_FIELDS}
        expected.update(
            {
                name: value(name)
                for name in _INT_FIELDS
                | _BOOL_FIELDS
                | _NUMBER_FIELDS
                | _STRING_FIELDS
                | {"preload_modules_file"}
            }
        )
        expected["process_isolation"] = vendor.ProcessIsolation(value("process_isolation"))
        expected["forkserver_warmup"] = vendor.ForkServerWarmup(value("forkserver_warmup"))
    except ValueError as exc:
        raise ValueError("config-mismatch: captured native options do not convert") from exc
    expected["pytest_add_cli_args_test_selection"] = list(
        value("pytest_add_cli_args_test_selection")
    ) + list(value("tests_dir"))
    if _native_config_fields(vendor) == _CONFIG_FIELDS_310:
        if options.get("mutants_dir", "mutants") != "mutants" or any(
            name in options
            and not (selector == "pyproject" and type(options[name]) is list and not options[name])
            for name in _NATIVE_310_EMPTY_ARRAYS
        ):
            _refuse(
                "unsupported-setting",
                "3.10.0 requires the default mutants directory and empty phase options",
            )
        if expected["process_isolation"] is vendor.ProcessIsolation.SPAWN:
            _refuse("unsupported-setting", "spawn is outside the qualified Linux fork course")
        expected.update({name: [] for name in _NATIVE_310_EMPTY_ARRAYS})
        expected["mutants_dir"] = Path("mutants")
    if replay:
        return expected
    expected["also_copy"] = (
        [Path(item) for item in value("also_copy")]
        + list(_ALSO_COPY_DEFAULTS)
        + list(Path(".").glob("test*.py"))
    )
    source_paths = [Path(item) for item in value("source_paths")]
    if not source_paths:
        source_paths = [Path(item) for item in value("paths_to_mutate")]
    if not source_paths:
        guessed = _guess_source_paths()
        source_paths = [Path(item) for item in guessed] if guessed else []
    if len(source_paths) != 1:
        _refuse("config-mismatch", "captured native options do not select exactly one source")
    expected["source_paths"] = source_paths
    expected["resolved_mutated_source_paths"] = [
        Path.cwd().resolve(strict=True) / "mutants" / item for item in source_paths
    ]
    return expected


def _join_captured_fields(config: object, selector: str, options: Mapping, vendor) -> None:
    """Refuse a returned Config that the captured options and pinned defaults do not pin."""
    expected = _expected_native_fields(selector, options, vendor)
    config = cast(Any, config)
    for name in _native_config_fields(vendor):
        if not _typed_equal(getattr(config, name), expected[name]):
            _refuse("config-mismatch", f"native Config field {name} does not match captured options")


def _check_disk_options(selector: str, options: Mapping) -> None:
    """Reject type loss before native Path/enum conversion can conceal it."""
    if selector != "pyproject":
        for name in _NUMBER_FIELDS & options.keys():
            try:
                number = float(options[name])
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "config-mismatch: native numeric option is not a finite number"
                ) from exc
            if not math.isfinite(number):
                _refuse(
                    "config-mismatch",
                    "native numeric option is not finite and correctly typed",
                )
        return
    arrays = _ARRAY_FIELDS | {"also_copy", "source_paths", "paths_to_mutate", "tests_dir"}
    for name in arrays & options.keys():
        value = options[name]
        if type(value) is not list or any(type(item) is not str for item in value):
            _refuse("config-mismatch", "native array option has an invalid element type")
    for name in _INT_FIELDS & options.keys():
        if type(options[name]) is not int:
            _refuse("config-mismatch", "native integer option has an invalid type")
    for name in _BOOL_FIELDS & options.keys():
        if type(options[name]) is not bool:
            _refuse("config-mismatch", "native boolean option has an invalid type")
    for name in _NUMBER_FIELDS & options.keys():
        value = options[name]
        if type(value) not in (int, float) or not _finite_number(value):
            _refuse("config-mismatch", "native numeric option is not finite and correctly typed")
    for name in (_STRING_FIELDS | _ENUM_FIELDS.keys()) & options.keys():
        if type(options[name]) is not str:
            _refuse("config-mismatch", "native string option has an invalid type")
    if "preload_modules_file" in options and options["preload_modules_file"] is not None:
        if type(options["preload_modules_file"]) is not str:
            _refuse("config-mismatch", "native nullable option has an invalid type")


def _path_tag(path: Path, root: Path, reason: str) -> dict:
    if not isinstance(path, Path):
        _refuse(reason, "native path array contains a non-Path value")
    if path.is_absolute():
        try:
            suffix = Path(os.path.realpath(path)).relative_to(Path(os.path.realpath(root))).as_posix()
        except (ValueError, OSError, RuntimeError) as exc:
            raise ValueError(
                compatibility_diagnostic(reason, context={"detail": "native path is outside project"})
            ) from exc
        form = "absolute"
    else:
        suffix, form = path.as_posix(), "relative"
        try:
            (root / path).resolve().relative_to(root.resolve())
        except (ValueError, OSError, RuntimeError) as exc:
            raise ValueError(
                compatibility_diagnostic(
                    reason, context={"detail": "relative native path escapes project"}
                )
            ) from exc
    _relative(suffix, reason, dot=True)
    return {"form": form, "root": "project", "value": suffix}


def _project_config(config: object, vendor, root: Path, reason: str) -> dict:
    field_names = _native_config_fields(vendor)
    if type(config) is not vendor.Config or set(vars(config)) != field_names:
        _refuse(reason, "actual native Config type or field inventory mismatch")
    result = {}
    config = cast(Any, config)
    for name in sorted(field_names):
        value = getattr(config, name)
        if name == "mutants_dir":
            if not isinstance(value, Path) or value != Path("mutants"):
                _refuse(reason, "native mutants_dir differs from the qualified relative directory")
            result[name] = _path_tag(value, root, reason)
        elif name in _NATIVE_310_EMPTY_ARRAYS:
            if type(value) is not list or value:
                _refuse(reason, "unadmitted 3.10.0 option is not an empty list")
            result[name] = []
        elif name in _PATH_FIELDS:
            if type(value) is not list:
                _refuse(reason, "native Path array has an invalid type")
            result[name] = [_path_tag(item, root, reason) for item in value]
        elif name in _ARRAY_FIELDS:
            if type(value) is not list:
                _refuse(reason, "native string array has an invalid type")
            for item in value:
                _text(item, reason, empty=True)
            result[name] = copy.deepcopy(value)
        elif name in _INT_FIELDS:
            if type(value) is not int:
                _refuse(reason, "native integer field has an invalid type")
            result[name] = value
        elif name in _BOOL_FIELDS:
            if type(value) is not bool:
                _refuse(reason, "native boolean field has an invalid type")
            result[name] = value
        elif name in _NUMBER_FIELDS:
            if type(value) not in (int, float) or not _finite_number(value):
                _refuse(reason, "native numeric field is not finite and correctly typed")
            result[name] = value
        elif name in _ENUM_FIELDS:
            if type(value) is not getattr(vendor, _ENUM_FIELDS[name]):
                _refuse(reason, "native enum field is not the genuine enum type")
            if (
                field_names == _CONFIG_FIELDS_310
                and name == "process_isolation"
                and value.value == "spawn"
            ):
                _refuse(reason, "spawn is outside the qualified Linux fork course")
            result[name] = value.value
        elif name in _STRING_FIELDS:
            result[name] = _text(value, reason, empty=True)
        else:
            if value is not None:
                _text(value, reason, empty=True)
            result[name] = value
    if len(config.source_paths) != 1:
        _refuse(reason, "exactly one selected source is admitted")
    canonical_root = Path(os.path.realpath(root))
    if any(source.is_absolute() for source in config.source_paths):
        _refuse(reason, "native source paths must stay relative to the project")
    expected = [
        Path(os.path.realpath(canonical_root / "mutants" / source)) for source in config.source_paths
    ]
    if (
        any(not path.is_absolute() for path in config.resolved_mutated_source_paths)
        or [Path(os.path.realpath(path)) for path in config.resolved_mutated_source_paths] != expected
    ):
        _refuse(reason, "resolved native source paths do not match the project mutant roots")
    mutants_root = canonical_root / "mutants"
    for path in config.resolved_mutated_source_paths:
        try:
            Path(os.path.realpath(path)).relative_to(mutants_root)
        except ValueError as exc:
            raise ValueError(
                compatibility_diagnostic(
                    reason, context={"detail": "resolved native path is outside mutants"}
                )
            ) from exc
    if config.preload_modules_file is not None or config.log_to_file or config.type_check_command:
        _refuse(reason, "native Config enables an unadmitted filesystem or command setting")
    log_path = Path(config.log_file_path)
    if log_path.is_absolute():
        _path_tag(log_path, root, reason)
    return result


def _snapshot(
    config: object, vendor, descriptor: Mapping, candidates: Mapping, selector: str, phase: str
) -> dict:
    root = Path(descriptor["roots"]["project"]["absolute_path"])
    value = {
        "version": 1,
        "native_pin": descriptor["native_pin"],
        "phase": phase,
        "project_root_id": descriptor["roots"]["project"]["custody_id"],
        "candidate_files": copy.deepcopy(dict(candidates)),
        "selector": selector,
        "fields": _project_config(config, vendor, root, "config-mismatch"),
    }
    if len(_json_bytes(value) + b"\n") > 262144:
        _refuse("limit-exceeded", "complete native Config snapshot exceeds its byte cap")
    return value


def select_requested_native_config(
    *, project_root: Path, binding: Mapping
) -> tuple[object, Mapping, tuple]:
    """Capture real selector output and candidate bytes without cache writes."""
    carrier = _closed(binding, ("native_exec_raw", "run_descriptor"), "protocol-invalid")
    descriptor = carrier["run_descriptor"]
    if not isinstance(descriptor, Mapping) or "roots" not in descriptor:
        _refuse("protocol-invalid", "missing native descriptor roots")
    checked = validate_native_binding(carrier, roots=descriptor["roots"], phase_kind="native")
    descriptor = checked["run_descriptor"]
    root = Path(descriptor["roots"]["project"]["absolute_path"])
    if not isinstance(project_root, Path):
        _refuse("config-mismatch", "selector requires an actual project Path")
    try:
        correct_root = project_root.samefile(root) and Path.cwd().samefile(root)
    except OSError as exc:
        raise ValueError("config-mismatch: selector project root is unavailable") from exc
    if not correct_root:
        _refuse("config-mismatch", "selector argument, bound root and CWD differ")
    vendor = _native_configuration(expected_pin=descriptor["native_pin"])
    candidates = tuple(_read_candidate(root / name) for name in ("pyproject.toml", "setup.cfg"))
    selector, options = _parsed_options(candidates)
    _check_disk_options(selector, options)
    if descriptor["native_pin"] == _NATIVE_PIN_310:
        _expected_native_fields(selector, options, vendor, replay=True)
    try:
        selected = vendor._load_config()
    except (ValueError, ConfigError, FileNotFoundError, OSError, UnicodeError, RecursionError) as exc:
        raise ValueError("config-mismatch: native Config selection failed") from exc
    after = tuple(_read_candidate(root / name) for name in ("pyproject.toml", "setup.cfg"))
    if after != candidates:
        _refuse("source-drift", "native config candidates changed during selection")
    _join_captured_fields(selected, selector, options, vendor)
    references = {
        role: _candidate_ref(role, raw)
        for role, raw in zip(("pyproject", "setup"), candidates, strict=True)
    }
    snapshot = _snapshot(selected, vendor, descriptor, references, selector, "selected")
    return selected, snapshot, candidates


def apply_requested_native_config(selected: object, *, requested_settings: Mapping) -> object:
    """Install only the five explicitly requested typed replacement fields."""
    settings = _settings(requested_settings)
    vendor = _native_configuration()
    _project_config(selected, vendor, Path.cwd(), "config-mismatch")
    effective = replace(
        cast(Any, selected),
        track_dependencies=settings["track_dependencies"],
        max_stack_depth=settings["max_stack_depth"],
        dependency_tracking_depth=settings["dependency_tracking_depth"],
        mutate_only_covered_lines=settings["mutate_only_covered_lines"],
        process_isolation=vendor.ProcessIsolation(settings["process_isolation"]),
    )
    vendor._config = effective
    return effective


def _decode_snapshot_fields(snapshot: Mapping, vendor, descriptor: Mapping) -> dict:
    """Validate wire types before reconstructing a temporary, uninstalled Config."""
    reason = "protocol-invalid"
    values = _closed(snapshot["fields"], _native_config_fields(vendor), reason)
    root = Path(descriptor["roots"]["project"]["absolute_path"])
    decoded = {}
    for name, value in values.items():
        if name == "mutants_dir":
            if not _typed_equal(value, {"form": "relative", "root": "project", "value": "mutants"}):
                _refuse(reason, "unadmitted mutants_dir wire value")
            decoded[name] = Path("mutants")
        elif name in _PATH_FIELDS:
            if type(value) is not list:
                _refuse(reason, "snapshot Path field is not an array")
            decoded[name] = []
            for tag in value:
                tag = _closed(tag, ("form", "root", "value"), reason)
                if (
                    type(tag["form"]) is not str
                    or tag["form"] not in ("relative", "absolute")
                    or type(tag["root"]) is not str
                    or tag["root"] != "project"
                ):
                    _refuse(reason, "snapshot Path tag has an invalid form or root")
                suffix = _relative(tag["value"], reason, dot=True)
                decoded[name].append(root / suffix if tag["form"] == "absolute" else Path(suffix))
        elif name in _ENUM_FIELDS:
            if type(value) is not str:
                _refuse(reason, "snapshot enum is not a string")
            try:
                decoded[name] = getattr(vendor, _ENUM_FIELDS[name])(value)
            except ValueError as exc:
                raise ValueError("protocol-invalid: unknown snapshot enum value") from exc
        else:
            decoded[name] = copy.deepcopy(value)
    projected = _project_config(vendor.Config(**decoded), vendor, root, reason)
    if not _typed_equal(values, projected):
        _refuse(reason, "snapshot fields do not have their exact typed projection")
    return decoded


def _selected_snapshot(value: object, vendor, descriptor: Mapping) -> Mapping:
    reason = "protocol-invalid"
    value = _closed(value, _SNAPSHOT_KEYS, reason)
    expected_header = {
        "version": 1,
        "native_pin": descriptor["native_pin"],
        "phase": "selected",
        "project_root_id": descriptor["roots"]["project"]["custody_id"],
    }
    for name, expected in expected_header.items():
        if not _typed_equal(value[name], expected):
            _refuse(reason, "selected snapshot header mismatch")
    if type(value["selector"]) is not str or value["selector"] not in ("pyproject", "setup-default"):
        _refuse(reason, "unknown snapshot selector")
    candidates = _closed(value["candidate_files"], ("pyproject", "setup"), reason)
    for role, ref in candidates.items():
        if ref is None:
            if role == "pyproject" and value["selector"] == "pyproject":
                _refuse(reason, "selected pyproject candidate reference is absent")
            continue
        _reference(ref, cap=262144)
        extension = "toml" if role == "pyproject" else "cfg"
        if ref["name"] != f"config-candidates/{role}-{ref['sha256']}.{extension}":
            _refuse(reason, "candidate source role or content-addressed name mismatch")
    _decode_snapshot_fields(value, vendor, descriptor)
    if len(_json_bytes(value) + b"\n") > 262144:
        _refuse("limit-exceeded", "selected Config snapshot exceeds its byte cap")
    return value


def verify_effective_native_config(effective: object, *, selected: object, binding: Mapping) -> Mapping:
    """Read the retained genuine cache; never reload or repair a mismatched one."""
    reason = "protocol-invalid"
    if not isinstance(binding, Mapping):
        _refuse(reason, "invalid Config verification view")
    keys = set(binding)
    if keys == {"run_descriptor", "run_descriptor_ref", "config_admission_ref"}:
        descriptor = _descriptor_shape(binding["run_descriptor"])
        if descriptor["phase_kind"] != "native":
            _refuse(reason, "admitted Config readback requires native phase")
        _reference(binding["run_descriptor_ref"])
        _reference(binding["config_admission_ref"], cap=16384)
        _refuse("unsupported", "unimplemented admitted Config chain verification")
    _closed(binding, ("native_binding", "selected_snapshot"), reason)
    carrier = _closed(binding["native_binding"], ("native_exec_raw", "run_descriptor"), reason)
    descriptor = carrier["run_descriptor"]
    if not isinstance(descriptor, Mapping) or "roots" not in descriptor:
        _refuse(reason, "missing Config verification roots")
    checked = validate_native_binding(carrier, roots=descriptor["roots"], phase_kind="native")
    descriptor = checked["run_descriptor"]
    vendor = _native_configuration(expected_pin=descriptor["native_pin"])
    snapshot = _selected_snapshot(binding["selected_snapshot"], vendor, descriptor)
    if vendor._config is not effective or effective is None:
        _refuse("config-mismatch", "retained effective Config is not the actual native cache")
    if vendor.config() is not effective:
        _refuse("config-mismatch", "genuine native Config getter changed identity")
    root = Path(descriptor["roots"]["project"]["absolute_path"])
    selected_fields = _project_config(selected, vendor, root, "config-mismatch")
    if not _typed_equal(selected_fields, snapshot["fields"]):
        _refuse("config-mismatch", "actual selected fields differ from their captured snapshot")
    actual = _snapshot(
        effective, vendor, descriptor, snapshot["candidate_files"], snapshot["selector"], "effective"
    )
    expected = copy.deepcopy(dict(snapshot))
    expected["phase"] = "effective"
    expected["fields"].update(copy.deepcopy(descriptor["requested_settings"]))
    if not _typed_equal(actual, expected):
        _refuse("config-mismatch", "effective Config has an unapproved typed field difference")
    return actual


def record_child_hit(function_name: str, *, runtime: Mapping) -> None:
    """Record one function the child actually reached. Nothing is inferred."""
    if type(function_name) is not str or not function_name:
        raise ValueError(
            compatibility_diagnostic(
                "invalid-hit", context={"detail": "hit name must be a non-empty string"}
            )
        )
    hits = runtime.setdefault("hits", [])
    if function_name not in hits:
        hits.append(function_name)


_RECORD_LIMIT = 16384


def _serializable(value):
    """Turn native values into fields that encode to UTF-8 bytes."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _serializable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serializable(item) for item in value]
    return value


def _readback_config() -> Mapping:
    """Read every field the real native config() returns right now."""
    vendor = _native_configuration()
    config = vendor.config()
    return {name: _serializable(getattr(config, name)) for name in vars(config)}


def _config_identity() -> int:
    """The identity of the object config() returns, not a copy of its fields."""
    return id(_native_configuration().config())


def _field_readback_differs(live_value, frozen_value):
    """Compare one live field with the frozen snapshot. Digest is separate."""
    return live_value != frozen_value


def verify_config_chain(*, stage: str, snapshot: Mapping) -> Mapping:
    """Reread config() and check identity, digest and all pinned fields."""
    if stage not in ("preimport", "dispatch", "final"):
        raise ValueError(
            compatibility_diagnostic("protocol-invalid", context={"detail": "unknown stage"})
        )
    live = _readback_config()
    if _config_identity() != snapshot.get("identity"):
        raise ValueError(
            compatibility_diagnostic("config-mismatch", context={"stage": stage, "check": "identity"})
        )
    if hashlib.sha256(_json_bytes(live)).hexdigest() != snapshot.get("digest"):
        raise ValueError(
            compatibility_diagnostic("config-mismatch", context={"stage": stage, "check": "digest"})
        )
    fields = snapshot.get("fields", {})
    if set(live) != set(fields) or set(live) != _native_config_fields(_native_configuration()):
        raise ValueError(
            compatibility_diagnostic("config-mismatch", context={"stage": stage, "check": "fields"})
        )
    for name in live:
        if _field_readback_differs(live[name], fields[name]):
            raise ValueError(
                compatibility_diagnostic("config-mismatch", context={"stage": stage, "field": name})
            )
    return {"stage": stage, "fields": len(live)}


def _native_dependency_depth(*, recheck=False) -> str | None:
    """Bind the environment sent to children and the actual 3.10.0 process-local state."""
    depth = os.environ.get("MUTMUT_DEPENDENCY_DEPTH", "-1")
    if _native_config_fields(_native_configuration()) == _CONFIG_FIELDS_310:
        from mutmut.mutation.trampoline import get_dependency_tracking_depth

        observed = get_dependency_tracking_depth()
        if type(observed) is not int or str(observed) != depth:
            return None
    elif recheck:
        return "-1"  # The legacy course only checked startup.
    return depth


def _child_native_hits(namespace):
    """Read this child's native stats, never a target-provided hit list."""
    from mutmut.mutation.trampoline import get_mutant_under_test
    from mutmut.state import state

    if get_mutant_under_test() == "stats":
        return sorted(state()._stats)
    return namespace.get("hits", [])


def finalize_child_record(*, runtime: Mapping, outcome: Mapping) -> Mapping:
    """Reread the real getter and config, then publish within the byte limit."""
    from mutmut.mutation.trampoline import get_mutant_under_test

    request = runtime.get("request")
    if request is None:
        record = _serializable(
            {
                "observed_selector": get_mutant_under_test(),
                "config_readback": _readback_config(),
                "hits": list(runtime.get("hits", [])),
                "returncode": outcome.get("returncode"),
            }
        )
        payload = json.dumps(record, sort_keys=True, ensure_ascii=False).encode()
    else:
        observed_mode = get_mutant_under_test()
        if type(observed_mode) is not str or observed_mode != request["native_mode"]:
            raise ValueError("native-mode-mismatch")
        vendor = _native_configuration()
        retained = runtime["config"]
        if retained is None or vendor._config is not retained or vendor.config() is not retained:
            _refuse("config-mismatch", "final Config identity changed")
        if _native_dependency_depth(recheck=True) != "-1":
            _refuse("native-mode-mismatch", "final dependency depth")
        effective_digest = _observe_course_config(request)
        record = _serializable(
            {
                "version": 1,
                "effective_config_digest": effective_digest,
                "config_admission_ref": request["config_admission_ref"],
                "kind": "child-complete",
                "run_id": request["run_id"],
                "invocation_slot": request["invocation_slot"],
                "request_id": request["request_id"],
                "nodeid": request["nodeid"],
                "producer_id": request["child_producer_id"],
                "producer_pid": runtime["producer_pid"],
                "producer_ppid": runtime["producer_ppid"],
                "request_descriptor_ref": runtime["request_descriptor_ref"],
                "requested_settings_digest": request["requested_settings_digest"],
                "observed_selector": observed_mode,
                "observed_native_mode_pre_import": runtime["observed_native_mode_pre_import"],
                "observed_native_mode_at_completion": observed_mode,
                "bootstrap_complete": True,
                "native_mode_checks": runtime["native_mode_checks"],
                "body_entries": runtime["body_entries"],
                "observed_cwd": runtime["observed_cwd"],
                "observed_alias": runtime["observed_alias"],
                "pythonpath_present": runtime["pythonpath_present"],
                "dependency_depth": runtime["dependency_depth"],
                "observed_parent_pid": runtime["producer_ppid"],
                "config_readback": _readback_config(),
                "hits": sorted(set(runtime.get("hits", []))),
                "value": runtime.get("value"),
                "outcome": runtime.get("outcome"),
                "exception_type": runtime.get("exception_type"),
                "returncode": outcome.get("returncode"),
            }
        )
        payload = _json_bytes(record) + b"\n"
    if len(payload) > _RECORD_LIMIT:
        raise ValueError(
            compatibility_diagnostic(
                "record-too-large", context={"limit": _RECORD_LIMIT, "size": len(payload)}
            )
        )
    from code_forge._mutation_native_bootstrap import _check_preimport

    if not _check_preimport(outcome.get("effective_ref")):
        raise ValueError(compatibility_diagnostic("config-mismatch", context={"stage": "final"}))
    runtime["record"] = record
    evidence = outcome.get("evidence_dir")
    if evidence is not None:
        _publish_record(Path(evidence), payload, outcome)
        if request is not None:
            _publish_child_event(Path(evidence), request, record)
    return record


_CALL_READ_LIMIT = 16384


def _read_bounded(path, limit):
    fd = os.open(path, os.O_RDONLY)
    try:
        data = os.read(fd, limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        return None
    return data


def _classify_call(evidence, sequence):
    """Match one dispatch against its published call report.

    The report must name the same run, lease digest and slot as the submit.
    Declared nodes and reported nodes must be the same set, with no extras
    and no duplicates. Only an assertion failure counts as failed. Any other
    call-phase exception, a teardown failure, or a missing or malformed
    report is unfinished. The native exit code is not changed here.
    """
    submit_path = evidence / f"native-submit-child-{sequence:06d}.json"
    if not submit_path.exists():
        return "unfinished"
    raw_submit = _read_bounded(submit_path, _CALL_READ_LIMIT)
    if raw_submit is None:
        return "unfinished"
    try:
        submit = json.loads(raw_submit)
    except ValueError:
        return "unfinished"
    declared = submit.get("tests")
    lease = submit.get("pytest_producer_lease_ref")
    if not isinstance(declared, list) or not declared or not isinstance(lease, dict):
        return "unfinished"
    if len(set(declared)) != len(declared):
        return "unfinished"
    lease_name = lease.get("name")
    lease_sha = lease.get("sha256")
    if not isinstance(lease_name, str) or not isinstance(lease_sha, str):
        return "unfinished"
    lease_path = evidence / lease_name
    if not lease_path.exists():
        return "unfinished"
    lease_bytes = _read_bounded(lease_path, _CALL_READ_LIMIT)
    if lease_bytes is None or hashlib.sha256(lease_bytes).hexdigest() != lease_sha:
        return "unfinished"
    try:
        lease_body = json.loads(lease_bytes)
    except ValueError:
        return "unfinished"
    slot = lease_body.get("slot")
    run_id = lease_body.get("run_id")
    if type(slot) is not int or not isinstance(run_id, str):
        return "unfinished"
    report_path = evidence / f"native-call-child-{slot:06d}.json"
    if not report_path.exists():
        return "unfinished"
    raw_report = _read_bounded(report_path, _CALL_READ_LIMIT)
    if raw_report is None:
        return "unfinished"
    try:
        body = json.loads(raw_report)
    except ValueError:
        return "unfinished"
    if body.get("run_id") != run_id or body.get("lease_sha256") != lease_sha or body.get("slot") != slot:
        return "unfinished"
    if body.get("teardown_failed") is True:
        return "unfinished"
    rows = body.get("reports")
    if not isinstance(rows, list) or not rows:
        return "unfinished"
    seen = {}
    for row in rows:
        if not isinstance(row, dict):
            return "unfinished"
        node = row.get("nodeid")
        kind = row.get("kind")
        if not isinstance(node, str) or node in seen:
            return "unfinished"
        seen[node] = kind
    if set(seen) != set(declared):
        return "unfinished"
    kinds = [seen[node] for node in declared]
    if all(item == "passed" for item in kinds):
        return "passed"
    if any(item == "assertion" for item in kinds) and all(
        item in ("passed", "assertion") for item in kinds
    ):
        return "failed"
    return "unfinished"


def _native_call_facts(evidence, *, run_id, key, exit_code, target=None):
    """Shared native submit/result/call checks; no controlled-input credential."""
    root = Path(evidence)
    if not isinstance(run_id, str) or not isinstance(key, str) or type(exit_code) is not int:
        return None
    matches = []
    try:
        names = [name for name in os.listdir(root) if name.startswith("native-result-child-")]
    except OSError:
        return None
    for name in names:
        raw = _read_bounded(root / name, _CALL_READ_LIMIT)
        if raw is None:
            return None
        try:
            body = json.loads(raw)
        except ValueError:
            return None
        if isinstance(body, dict) and body.get("mutant_name") == key:
            matches.append(body)
    if len(matches) != 1:
        return None
    body = matches[0]
    if body.get("exit_code") != exit_code or body.get("verdict") != "failed":
        return None
    submit_ref = body.get("submit_ref")
    if not isinstance(submit_ref, str) or not submit_ref.startswith("native-submit-child-"):
        return None
    sequence_text = submit_ref[len("native-submit-child-") : -len(".json")]
    if not sequence_text.isdigit():
        return None
    sequence = int(sequence_text)
    submit_raw = _read_bounded(root / submit_ref, _CALL_READ_LIMIT)
    if submit_raw is None:
        return None
    try:
        submit = json.loads(submit_raw)
    except ValueError:
        return None
    if not isinstance(submit, dict) or submit.get("mutant_name") != key:
        return None
    lease_ref = submit.get("pytest_producer_lease_ref")
    if not isinstance(lease_ref, dict) or not isinstance(lease_ref.get("name"), str):
        return None
    lease_raw = _read_bounded(root / lease_ref["name"], _CALL_READ_LIMIT)
    if lease_raw is None:
        return None
    try:
        lease = json.loads(lease_raw)
    except ValueError:
        return None
    if not isinstance(lease, dict) or lease.get("run_id") != run_id:
        return None
    declared = submit.get("tests")
    if not isinstance(declared, list) or len(declared) != 1 or not isinstance(declared[0], str):
        return None
    if _classify_call(root, sequence) != "failed":
        return None
    if target is None:
        return {"untyped": True}
    if not isinstance(target, dict):
        return None
    expected_node = target.get("nodeid")
    expected_file = target.get("test_source")
    expected_line = target.get("expected_fail_line")
    if (
        expected_node != declared[0]
        or not isinstance(expected_file, str)
        or type(expected_line) is not int
    ):
        return None
    slot = lease.get("slot")
    if type(slot) is not int:
        return None
    report_raw = _read_bounded(root / f"native-call-child-{slot:06d}.json", _CALL_READ_LIMIT)
    if report_raw is None:
        return None
    try:
        report = json.loads(report_raw)
    except ValueError:
        return None
    rows = report.get("reports") if isinstance(report, dict) else None
    if not isinstance(rows, list):
        return None
    raised = [row for row in rows if isinstance(row, dict) and row.get("nodeid") == expected_node]
    if len(raised) != 1:
        return None
    if raised[0].get("raise_file") != expected_file or raised[0].get("raise_line") != expected_line:
        return None
    return {
        "root": root,
        "sequence": sequence,
        "slot": slot,
        "lease_ref": lease_ref,
        "submit_ref": submit_ref,
        "declared": declared,
        "raised": raised[0],
        "exit_code": exit_code,
    }


def _controlled_proof(facts, *, run_id, target, prefix, version):
    """Verify one controlled-input contract without treating it as loaded bytes."""
    root = facts["root"]
    sequence = facts["sequence"]
    slot = facts["slot"]
    expected_file = target.get("test_source")
    start_name = f"{prefix}-start-child-{sequence:06d}.json"
    if not (root / start_name).exists():
        return False
    start_raw = _read_bounded(root / start_name, _CALL_READ_LIMIT)
    if start_raw is None:
        return False
    try:
        start = json.loads(start_raw, object_pairs_hook=_unique_members, parse_constant=_nonfinite_json)
    except ValueError:
        return False
    start_keys = {
        "contract_version",
        "kind",
        "run_id",
        "lease_ref",
        "source_copy",
        "input_mount",
        "cache",
        "selected_node",
        "pytest_argv",
        "native_submit_ref",
    }
    if not isinstance(start, dict) or set(start) != start_keys:
        return False
    if start.get("contract_version") != version or start.get("kind") != prefix + "-start":
        return False
    if (
        start.get("run_id") != run_id
        or start.get("lease_ref") != facts["lease_ref"]
        or start.get("native_submit_ref") != facts["submit_ref"]
    ):
        return False
    source_copy = start.get("source_copy")
    input_mount = start.get("input_mount")
    cache = start.get("cache")
    if not isinstance(source_copy, dict) or set(source_copy) != {"file", "bytes", "sha256"}:
        return False
    if (
        source_copy.get("file") != expected_file
        or source_copy.get("sha256") != target.get("test_sha256")
        or type(source_copy.get("bytes")) is not int
        or source_copy["bytes"] < 0
    ):
        return False
    if not isinstance(input_mount, dict) or set(input_mount) != {
        "source",
        "destination",
        "readonly_required",
    }:
        return False
    if (
        input_mount.get("readonly_required") is not True
        or not isinstance(input_mount.get("source"), str)
        or not input_mount["source"].startswith("/")
    ):
        return False
    input_destination = input_mount.get("destination")
    if not isinstance(input_destination, str) or not input_destination.startswith("/"):
        return False
    if not isinstance(cache, dict) or set(cache) != {"path", "destination", "empty_before_start"}:
        return False
    if (
        cache.get("empty_before_start") is not True
        or not isinstance(cache.get("path"), str)
        or not cache["path"].startswith("/")
    ):
        return False
    cache_destination = cache.get("destination")
    if (
        not isinstance(cache_destination, str)
        or not cache_destination.startswith("/")
        or cache_destination == input_destination
    ):
        return False
    if (
        start.get("selected_node") != facts["declared"][0]
        or not isinstance(start.get("pytest_argv"), list)
        or not all(isinstance(item, str) for item in start["pytest_argv"])
    ):
        return False

    finish_path = root / f"{prefix}-finish-child-{slot:06d}.json"
    if not finish_path.exists():
        return False
    finish_raw = _read_bounded(finish_path, _CALL_READ_LIMIT)
    if finish_raw is None:
        return False
    try:
        finish = json.loads(
            finish_raw, object_pairs_hook=_unique_members, parse_constant=_nonfinite_json
        )
    except ValueError:
        return False
    finish_keys = {
        "contract_version",
        "kind",
        "run_id",
        "start_ref",
        "lease",
        "lease_sha256",
        "slot",
        "module_file",
        "nodeid",
        "input_mount",
        "cache_mount",
        "session_exitstatus",
    }
    if version == "1.1":
        finish_keys.add("observed_pycache_prefix")
    if not isinstance(finish, dict) or set(finish) != finish_keys:
        return False
    if finish.get("contract_version") != version or finish.get("kind") != prefix + "-finish":
        return False
    if finish.get("run_id") != run_id or finish.get("start_ref") != _file_ref(start_name, start_raw):
        return False
    lease_ref = facts["lease_ref"]
    if (
        finish.get("lease") != lease_ref["name"]
        or finish.get("lease_sha256") != lease_ref["sha256"]
        or finish.get("slot") != slot
    ):
        return False
    expected_module = input_destination.rstrip("/") + "/" + expected_file
    if finish.get("module_file") != expected_module or finish.get("nodeid") != facts["declared"][0]:
        return False
    finish_input = finish.get("input_mount")
    finish_cache = finish.get("cache_mount")
    if not isinstance(finish_input, dict) or set(finish_input) != {"destination", "readonly"}:
        return False
    if finish_input != {"destination": input_destination, "readonly": True}:
        return False
    if not isinstance(finish_cache, dict) or set(finish_cache) != {"destination", "writable"}:
        return False
    if finish_cache != {"destination": cache_destination, "writable": True}:
        return False
    if version == "1.1" and finish.get("observed_pycache_prefix") != cache["path"]:
        return False
    return finish.get("session_exitstatus") == facts["exit_code"]


def verified_kill(evidence, *, run_id, key, exit_code, target=None):
    """Accept direct loaded bytes or the registered controlled-input contract."""
    facts = _native_call_facts(evidence, run_id=run_id, key=key, exit_code=exit_code, target=target)
    if facts is None:
        return False
    if facts.get("untyped"):
        return True
    raised = facts["raised"]
    if "loaded_source" in raised:
        loaded = raised.get("loaded_source")
        if not isinstance(loaded, dict) or set(loaded) != {"file", "sha256"}:
            return False
        return loaded == {"file": target.get("test_source"), "sha256": target.get("test_sha256")}
    return _controlled_proof(
        facts, run_id=run_id, target=target, prefix="controlled-input", version="1.1"
    )


def verified_legacy_controlled_kill(evidence, *, run_id, key, exit_code, target):
    """Accept only the independent legacy controlled-input proof class."""
    facts = _native_call_facts(evidence, run_id=run_id, key=key, exit_code=exit_code, target=target)
    if facts is None or facts.get("untyped"):
        return False
    return _controlled_proof(
        facts,
        run_id=run_id,
        target=target,
        prefix="legacy-controlled-input",
        version="legacy-controlled-1.0",
    )


def _publish_record(evidence: Path, payload: bytes, outcome: Mapping) -> None:
    """Stage, fsync, then link. An existing final file is left untouched."""
    owner = str(outcome.get("owner_id", "owner"))
    sequence = int(outcome.get("sequence", 0))
    final = evidence / f"{owner}-child-{sequence:06d}.json"
    _publish_file(final, payload, sequence=sequence)


def _publish_file(final, payload, *, sequence=0):
    evidence = final.parent
    staging = evidence / f".staging-{os.getpid()}-{sequence:06d}"
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        written = os.write(fd, payload)
        if written != len(payload):
            raise OSError("short write")
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(staging, final)
    except FileExistsError as exc:
        os.unlink(staging)
        raise ValueError(
            compatibility_diagnostic("record-exists", context={"final": final.name})
        ) from exc
    os.unlink(staging)


def _file_ref(name, payload):
    """A run-directory relative reference over the exact published bytes."""
    return {"name": name, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}


def _lease_bytes(run_id, *, role, slot, producer_id, owner_id, kinds, events, size):
    lease = {
        "version": 1,
        "run_id": run_id,
        "producer_id": producer_id,
        "role": role,
        "slot": slot,
        "owner_producer_id": owner_id,
        "allowed_kinds": kinds,
        "max_events": events,
        "max_bytes": size,
        "max_staging_bytes": 16384,
    }
    return json.dumps(lease, sort_keys=True).encode() + b"\n"


def _baseline_contract(descriptor):
    [target] = [entry for entry in descriptor["declaration"]["tests"] if entry["role"] == "target"]
    return {
        **{
            name: target[name]
            for name in ("nodeid", "request_id", "target_source", "target_sha256", "import_alias")
        },
        **{
            name: descriptor[name]
            for name in ("requested_settings_digest", "original_input_sha256", "declaration_sha256")
        },
    }


def _baseline_root_id(path):
    info = Path(path).stat()
    return f"{info.st_dev}:{info.st_ino}"


_SANDBOX_OUTSIDE = "/tmp"  # noqa: S108 - the existing private sandbox tmpfs


def _sandbox_launch_roots(project, evidence, *, run_dir, run_id, producer):
    return {
        "project": {
            "namespace": "sandbox",
            "absolute_path": "/workspace",
            "custody_id": _baseline_root_id(project),
        },
        "evidence": {
            "namespace": "sandbox",
            "absolute_path": run_dir,
            "custody_id": _baseline_root_id(evidence),
        },
        "outside": {
            "namespace": "sandbox",
            "absolute_path": _SANDBOX_OUTSIDE,
            "custody_id": f"{run_id}:{producer}",
        },
    }


def _require_empty_sandbox_outside(outside):
    if outside != _SANDBOX_OUTSIDE or not Path(outside).is_mount() or any(Path(outside).iterdir()):
        _refuse("unsupported", "launch requires its existing private empty /tmp")


def _verify_sandbox_launch_roots(descriptor, evidence, producer, *, child=False):
    roots = descriptor["roots"]
    project = Path("/workspace") if child else Path.cwd()
    if roots != _sandbox_launch_roots(
        project,
        evidence,
        run_dir=str(evidence),
        run_id=descriptor["run_id"],
        producer=producer,
    ) or project != Path("/workspace"):
        _refuse("artifact-mismatch", "sandbox launch root identity")
    outside = roots["outside"]["absolute_path"]
    _require_empty_sandbox_outside(outside)
    if child and Path.cwd() != Path(outside):
        _refuse("artifact-mismatch", "outside child cwd differs from reservation")


def _request_roots_match(request, run):
    roots = run["roots"]
    return (
        request.get("outside_cwd") == roots["outside"]["absolute_path"]
        and request.get("project_root") == roots["project"]["absolute_path"]
        and request.get("run_dir") == roots["evidence"]["absolute_path"]
    )


def _read_baseline_descriptor(root, descriptor, *, slot=None):
    """Validate the same exact descriptor in bootstrap and outer reconciliation."""
    descriptor = _descriptor_shape(descriptor)
    if descriptor["phase_kind"] != "baseline":
        _refuse("protocol-invalid", "expected ordinary baseline descriptor")
    lease_ref = descriptor["baseline_pytest_producer_lease_ref"]
    lease = _read_course_ref(root, lease_ref, canonical=False)
    actual = lease.get("slot")
    if type(actual) is not int or not 0 <= actual < 32 or (slot is not None and slot != actual):
        _refuse("protocol-invalid", "unexpected baseline slot")
    slot = actual
    _pytest_course_lease(
        root,
        registry_ref=descriptor["producer_registry_ref"],
        identity={"run_id": descriptor["run_id"], "producer_id": f"pytest-{slot:02d}"},
        ref=lease_ref,
        slot=slot,
    )
    name = f"descriptor-baseline-{slot:02d}-child-000000.json"
    expected = _json_bytes(descriptor) + b"\n"
    if expected != _read_course_artifact(root, name, cap=524288):
        _refuse("protocol-invalid", "baseline descriptor bytes differ")
    issued_name = f"issued-pytest-{slot:02d}-child-000000.json"
    issued = _read_course_artifact(root, issued_name)
    pin = _read_course_artifact(root, f"issued-pytest-{slot:02d}-digest-child-000000.json", cap=65)
    if hashlib.sha256(issued).hexdigest().encode() + b"\n" != pin or not _typed_equal(
        json.loads(issued),
        {
            "run_id": descriptor["run_id"],
            "phase_kind": "baseline",
            "slot": slot,
            "baseline_contract": _baseline_contract(descriptor),
            "run_descriptor_ref": _file_ref(name, expected),
        },
    ):
        _refuse("protocol-invalid", "baseline issuance differs")
    return slot, _file_ref(name, expected)


def _concurrent_children(declaration):
    return "concurrent_children" in declaration


def _child_count(run):
    declaration = run["declaration"]
    return declaration.get("concurrent_children", declaration.get("sequential_children", 1))


def _child_producer(slot, ordinal):
    return f"child-{slot + ordinal * 32:02d}"


def _child_ordinal(run, slot, name):
    for ordinal in range(_child_count(run)):
        if name == f"lease-{_child_producer(slot, ordinal)}.json":
            return ordinal
    _refuse("protocol-invalid", "child lease not declared for invocation")


def _request_artifact_name(label, slot, ordinal=0):
    suffix = "-second" if ordinal else ""
    return f"request-{label}-slot-{slot:02d}{suffix}-child-000000.json"


def _baseline_request_wire(run, run_ref, slot, child_lease_ref, argv):
    """Serialize only the work-order request fields, not local runtime state."""
    contract = _baseline_contract(run)
    ordinal = _child_ordinal(run, slot, child_lease_ref["name"])
    return {
        "version": 1,
        "run_id": run["run_id"],
        "phase_id": "baseline",
        "invocation_id": f"pytest-{slot:02d}",
        "request_instance_id": f"{_child_producer(slot, ordinal)}:{contract['request_id']}",
        "request_label": contract["request_id"],
        "nodeid": contract["nodeid"],
        "run_descriptor_ref": run_ref,
        "config_admission_ref": None,
        "generation_ref": None,
        **{key: contract[key] for key in _PYTEST_IDENTITY_FIELDS},
        "target_relative_path": contract["target_source"],
        "target_original_sha256": contract["target_sha256"],
        "generated_ref": None,
        "import_alias": contract["import_alias"],
        "native_mode": "",
        "child_argv": argv,
        "outside_cwd": run["roots"]["outside"]["absolute_path"],
        "expected_parent_producer_id": f"pytest-{slot:02d}",
        "child_producer_lease_ref": child_lease_ref,
    }


def _script_tail_contract(run, tail):
    """Bind the script form to the exact test file already named by this node."""
    target = next(row for row in run["declaration"]["tests"] if row["role"] == "target")
    main_target = target["import_alias"] == "__main__"
    relative = target["target_source"] if main_target else target["test_source"]
    expected = str(PurePosixPath(run["roots"]["project"]["absolute_path"]) / relative)
    if not relative.endswith(".py") or tail[0] != expected:
        _refuse("protocol-invalid", "child script must match its declared source")
    if main_target:
        return {"script_sha256": target["target_sha256"], "main_target": True}
    return {"script_sha256": target["test_sha256"]}


def _child_tail_contract(run, tail, *, baseline):
    if (
        type(tail) is not list
        or not 1 <= len(tail) <= _LIMITS["argv_tokens"]
        or any(type(token) is not str or "\x00" in token for token in tail)
    ):
        _refuse("protocol-invalid", "invalid child command")
    if tail[0] == "-c":
        if _baseline_contract(run)["import_alias"] == "__main__":
            _refuse("protocol-invalid", "__main__ requires the declared target script")
        if (
            len(tail) < 2
            or (baseline and len(tail) != 2)
            or not 0 < len(tail[1].encode("utf-8")) <= _LIMITS["child_code_bytes"]
        ):
            _refuse("protocol-invalid", "invalid inline child command")
        return {}
    return _script_tail_contract(run, tail)


def _baseline_function(tree, *, main_target):
    """Select the ordinary target function without executing its script guard."""
    body = tree.body
    if main_target:
        guard = body[-1] if len(body) == 2 else None
        expected = ast.parse("__name__ == '__main__'", mode="eval").body
        if not isinstance(guard, ast.If) or ast.dump(guard.test) != ast.dump(expected) or guard.orelse:
            _refuse("baseline-source-mismatch", "expected one final main guard")
    elif len(body) != 1:
        _refuse("baseline-source-mismatch", "expected one target definition")
    if not isinstance(body[0], ast.FunctionDef) or body[0].decorator_list:
        _refuse("baseline-source-mismatch", "expected one undecorated function")
    return body[0]


def _decode_baseline_request(root, wire, *, name, argv=None):
    """Join the closed wire form to owner-issued artifacts; return local runtime data."""
    supplied_ref = wire["run_descriptor_ref"]
    run = _read_course_ref(root, supplied_ref, cap=524288)
    slot, run_ref = _read_baseline_descriptor(root, run)
    if not _typed_equal(supplied_ref, run_ref):
        _refuse("protocol-invalid", "ordinary baseline request names the wrong run descriptor")
    child_ref = wire["child_producer_lease_ref"]
    ordinal = _child_ordinal(run, slot, child_ref["name"])
    child_id = _child_producer(slot, ordinal)
    child = _read_course_ref(root, child_ref, name=f"lease-{child_id}.json", canonical=False)
    expected_child = json.loads(
        _lease_bytes(
            run["run_id"],
            role="child",
            slot=slot,
            producer_id=child_id,
            owner_id=f"pytest-{slot:02d}",
            kinds=["child-complete"],
            events=1,
            size=_RECORD_LIMIT,
        )
    )
    registry = _read_course_ref(
        root, run["producer_registry_ref"], name="registry.json", canonical=False
    )
    tail = wire["child_argv"]
    if (
        not _typed_equal(child, expected_child)
        or not any(_typed_equal(child_ref, ref) for ref in registry["leases"])
        or (argv is not None and not _typed_equal(argv, tail))
    ):
        _refuse("protocol-invalid", "ordinary baseline request lease or command differs")
    expected = _baseline_request_wire(run, run_ref, slot, child_ref, tail)
    if not _typed_equal(wire, expected) or name != _request_artifact_name(
        expected["request_label"], slot, ordinal
    ):
        _refuse("protocol-invalid", "ordinary baseline request differs from issued context")
    return {
        **_baseline_contract(run),
        **_child_tail_contract(run, tail, baseline=True),
        "phase_kind": "baseline-child",
        "run_id": run["run_id"],
        "invocation_slot": slot,
        "expected_parent_producer_id": expected["expected_parent_producer_id"],
        "child_producer_id": child_id,
        "producer_registry_ref": run["producer_registry_ref"],
        "pytest_producer_lease_ref": run["baseline_pytest_producer_lease_ref"],
        "child_producer_lease_ref": child_ref,
        "run_dir": run["roots"]["evidence"]["absolute_path"],
        "outside_cwd": expected["outside_cwd"],
        "project_root": run["roots"]["project"]["absolute_path"],
        "effective_ref": None,
        "generation": None,
        "native_mode": "",
    }


def verify_baseline_launch_artifacts(descriptor, evidence, slot):
    """Read back bound identities before pytest; ordinary baseline does not apply an overlay."""
    import importlib.util

    _verify_sandbox_launch_roots(descriptor, evidence, f"pytest-{slot:02d}")
    spec = importlib.util.find_spec("mutmut")
    if spec is None or spec.origin is None:
        _refuse("artifact-mismatch", "baseline mutmut installation is not importable")
    measured = measure_native_artifacts(Path(sys.executable), Path(spec.origin).parent)
    if any(descriptor[key] != value for key, value in measured.items()):
        _refuse("artifact-mismatch", "baseline interpreter or source identity")
    if (
        descriptor["native_pin"] == _NATIVE_PIN_310
        and _installed_mutmut_version(Path(spec.origin).parent) != "3.10.0"
    ):
        _refuse("artifact-mismatch", "unexpected baseline distribution version")
    budget = _read_course_ref(
        evidence,
        descriptor["limits"]["owner_limits_ref"],
        name=f"owner-limits-baseline-{slot:02d}-child-000000.json",
        cap=1024,
    )
    expected = {"run_id", "timeout_seconds"}
    if descriptor["launcher"] == "registered":
        expected.update(("memory_mb", "pids", "workspace_mb", "process_headroom_mb"))
    if (
        set(budget) != expected
        or budget["run_id"] != descriptor["run_id"]
        or any(
            type(budget[key]) is not int or budget[key] < (key != "process_headroom_mb")
            for key in expected - {"run_id"}
        )
    ):
        _refuse("artifact-mismatch", "baseline owner limits")


def issue_baseline(
    evidence,
    *,
    slot,
    run_dir=None,
    declaration=None,
    launcher="legacy-direct",
    project=None,
    measured=None,
    owner_budget=None,
    identities=None,
):
    """Reserve 66 leases once, then bind one baseline slot. Never overwrite."""
    if type(slot) is not int or not 0 <= slot <= 31:
        raise ValueError(compatibility_diagnostic("protocol-invalid", context={"detail": "slot"}))
    evidence = Path(evidence)
    evidence.mkdir(parents=True, exist_ok=True)
    registry_name = "registry.json"
    registry_path = evidence / registry_name
    if not registry_path.exists():
        run_id = hashlib.sha256(os.urandom(32)).hexdigest()[:32]
        refs = []
        rows = [("outer", None, "outer", None, ["course-verdict"], 256, 262144)]
        rows.append(("native", None, "native", "outer", list(_NATIVE_EVENT_KINDS), 256, 262144))
        rows.extend(
            ("pytest", index, f"pytest-{index:02d}", "outer", list(_PYTEST_EVENT_KINDS), 96, 131072)
            for index in range(32)
        )
        count = (
            _child_count({"declaration": validate_native_exec_declaration(declaration)})
            if declaration is not None
            else 1
        )
        rows.extend(
            (
                "child",
                index,
                _child_producer(index, ordinal),
                f"pytest-{index:02d}",
                ["child-complete"],
                1,
                16384,
            )
            for ordinal in range(count)
            for index in range(32)
        )
        for role, index, producer, owner, kinds, events, size in rows:
            name = f"lease-{producer}.json"
            payload = _lease_bytes(
                run_id,
                role=role,
                slot=index,
                producer_id=producer,
                owner_id=owner,
                kinds=kinds,
                events=events,
                size=size,
            )
            _publish_record(evidence, payload, {"owner_id": f"lease-{producer}", "sequence": 0})
            published = evidence / f"lease-{producer}-child-000000.json"
            published.rename(evidence / name)
            refs.append(_file_ref(name, payload))
        registry = {"version": 1, "run_id": run_id, "leases": refs}
        registry_bytes = json.dumps(registry, sort_keys=True).encode() + b"\n"
        _publish_record(evidence, registry_bytes, {"owner_id": "registry", "sequence": 0})
        (evidence / "registry-child-000000.json").rename(registry_path)
    registry_bytes = registry_path.read_bytes()
    registry = json.loads(registry_bytes)
    lease_name = f"lease-pytest-{slot:02d}.json"
    lease_bytes = (evidence / lease_name).read_bytes()
    descriptor = {
        "version": 1,
        "run_id": registry["run_id"],
        "launcher": "legacy-direct",
        "phase_kind": "baseline",
        "run_dir": run_dir if run_dir is not None else str(evidence),
        "producer_registry_ref": _file_ref(registry_name, registry_bytes),
        "baseline_pytest_producer_lease_ref": _file_ref(lease_name, lease_bytes),
        "attempt": slot,
    }
    run_id = registry["run_id"]
    issued = {"run_id": run_id, "phase_kind": "baseline", "slot": slot}
    if declaration is not None:
        if project is None or measured is None or owner_budget is None or run_dir is None:
            _refuse("unsupported", "baseline owner artifacts are unavailable")
        budget = _json_bytes({"run_id": run_id, **owner_budget}) + b"\n"
        budget_owner = f"owner-limits-baseline-{slot:02d}"
        _publish_record(evidence, budget, {"owner_id": budget_owner, "sequence": 0})
        context = {
            **dict.fromkeys(_IDENTITIES),
            **(identities or {}),
            **measured,
            "run_id": run_id,
            "native_pin": measured.get("native_pin", _NATIVE_PIN),
            "selected_config_ref": None,
            "effective_config_ref": None,
            "generation_ref": None,
            "producer_registry_ref": descriptor["producer_registry_ref"],
            "baseline_pytest_producer_lease_ref": descriptor["baseline_pytest_producer_lease_ref"],
        }
        roots = _sandbox_launch_roots(
            project,
            evidence,
            run_dir=run_dir,
            run_id=run_id,
            producer=f"pytest-{slot:02d}",
        )
        descriptor = prepare_native_binding(
            raw=declaration,
            launcher=launcher,
            phase_kind="baseline",
            context=context,
            roots=roots,
            limits={
                **_LIMITS,
                "owner_limits_ref": _file_ref(budget_owner + "-child-000000.json", budget),
            },
        )["run_descriptor"]
        issued["baseline_contract"] = _baseline_contract(descriptor)
        issued["run_descriptor_ref"] = _file_ref(
            f"descriptor-baseline-{slot:02d}-child-000000.json", _json_bytes(descriptor) + b"\n"
        )
    issued_bytes = json.dumps(issued, sort_keys=True).encode() + b"\n"
    _publish_record(evidence, issued_bytes, {"owner_id": f"issued-pytest-{slot:02d}", "sequence": 0})
    digest = hashlib.sha256(issued_bytes).hexdigest()
    _publish_record(
        evidence,
        (digest + "\n").encode(),
        {"owner_id": f"issued-pytest-{slot:02d}-digest", "sequence": 0},
    )
    if declaration is not None:
        _publish_record(
            evidence,
            _json_bytes(descriptor) + b"\n",
            {"owner_id": f"descriptor-baseline-{slot:02d}", "sequence": 0},
        )
    return {
        "lease": json.loads(lease_bytes),
        "registry_name": registry_name,
        "registry_bytes": registry_bytes,
        "descriptor": _json_bytes(descriptor).decode(),
    }


def issue_native(evidence, launcher="legacy-direct", descriptor_bytes=None, run_dir=None):
    """Bind the reserved native lease from the one registry. Never overwrite."""
    evidence = Path(evidence)
    registry_bytes = (evidence / "registry.json").read_bytes()
    registry = json.loads(registry_bytes)
    lease_name = "lease-native.json"
    lease_bytes = (evidence / lease_name).read_bytes()
    issued_name = f"issued-native-{launcher}.json"
    if not (evidence / issued_name).exists():
        issued = {
            "run_id": registry["run_id"],
            "phase_kind": "native",
            "lease": lease_name,
            "launcher": launcher,
        }
        issued_bytes = json.dumps(issued, sort_keys=True).encode() + b"\n"
        _publish_record(evidence, issued_bytes, {"owner_id": f"issued-native-{launcher}", "sequence": 0})
        (evidence / f"issued-native-{launcher}-child-000000.json").rename(evidence / issued_name)
        digest = hashlib.sha256(issued_bytes).hexdigest()
        _publish_record(
            evidence,
            (digest + "\n").encode(),
            {"owner_id": f"issued-native-{launcher}-digest", "sequence": 0},
        )
    if descriptor_bytes is not None:
        descriptor_name = f"descriptor-native-{launcher}.json"
        if not (evidence / descriptor_name).exists():
            _publish_record(
                evidence, descriptor_bytes, {"owner_id": f"descriptor-native-{launcher}", "sequence": 0}
            )
            (evidence / f"descriptor-native-{launcher}-child-000000.json").rename(
                evidence / descriptor_name
            )
            descriptor_digest = hashlib.sha256(descriptor_bytes).hexdigest()
            _publish_record(
                evidence,
                (descriptor_digest + "\n").encode(),
                {"owner_id": f"descriptor-native-{launcher}-digest", "sequence": 0},
            )
    descriptor = {
        "version": 1,
        "run_id": registry["run_id"],
        "launcher": launcher,
        "phase_kind": "native",
        "run_dir": run_dir if run_dir is not None else str(evidence),
        "producer_registry_ref": _file_ref("registry.json", registry_bytes),
        "native_producer_lease_ref": _file_ref(lease_name, lease_bytes),
    }
    return {"descriptor": json.dumps(descriptor, sort_keys=True)}


def bind_generated_inventory(binding: Mapping, *, native_root: Path) -> Mapping:
    """Seal one generated source against native metadata and its real span map."""
    relative = _relative(binding["target_source"], "invalid-inventory")
    root = Path(native_root).resolve(strict=True)
    original = root / relative
    generated = root / "mutants" / relative
    meta = generated.with_suffix(generated.suffix + ".meta")
    spans = generated.with_suffix(generated.suffix + ".spans")
    for path in (original, generated, meta, spans):
        if path.resolve(strict=True) != path or not path.is_file():
            _refuse("invalid-inventory", "source or sidecar is not a contained regular file")
    original_raw = _read_course_artifact(original.parent, original.name, cap=_LIMITS["original_bytes"])
    if hashlib.sha256(original_raw).hexdigest() != binding["target_sha256"]:
        _refuse("invalid-inventory", "original source digest differs")
    raw = _read_course_artifact(generated.parent, generated.name, cap=_LIMITS["generated_file_bytes"])
    meta_raw = _read_course_artifact(meta.parent, meta.name)
    spans_raw = _read_course_artifact(spans.parent, spans.name)
    metadata = json.loads(meta_raw)
    span_file = json.loads(spans_raw)
    [key] = metadata["exit_code_by_key"]
    [mangled] = metadata["hash_by_function_name"]
    module = ".".join(PurePosixPath(relative).with_suffix("").parts)
    prefix = module + "." + mangled + "__mutmut_"
    if not key.startswith(prefix) or not key[len(prefix) :].isdecimal():
        _refuse("invalid-inventory", "native key has no matching function")
    names = {mangled + "__mutmut_orig": "original", key.rpartition(".")[2]: "mutant"}
    definitions = {}
    for node in ast.parse(raw).body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            if node.name in definitions or node.decorator_list:
                _refuse("invalid-inventory", "ambiguous or decorated body")
            definitions[node.name] = [node.lineno, node.end_lineno]
    if (
        definitions.keys() != names.keys()
        or type(span_file.get("version")) is not int
        or span_file["version"] != 1
        or not _typed_equal(span_file.get("spans"), definitions)
    ):
        _refuse("invalid-inventory", "generated body positions disagree with native spans")
    return {
        **binding,
        "inventory": {
            "source": generated,
            "relative": relative,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "initial_meta_sha256": hashlib.sha256(meta_raw).hexdigest(),
            "native_function_hashes": metadata["hash_by_function_name"],
            "spans_sha256": hashlib.sha256(spans_raw).hexdigest(),
            "canonical": module + "." + mangled,
            "key": key,
            "bodies": {name: (definitions[name][0], role) for name, role in names.items()},
        },
    }


def _dispatch_inventory_projection(inventory):
    """Only invariant native metadata crosses the child execution boundary."""
    return {
        key: _serializable(inventory[key])
        for key in (
            "relative",
            "sha256",
            "spans_sha256",
            "canonical",
            "key",
            "bodies",
            "native_function_hashes",
        )
    }


def _seal_native_generation(*, root, run, binding):
    """Capture source inventory after native generation and before any runner call."""
    evidence = binding["native_course_events"].root
    [target] = [row for row in run["declaration"]["tests"] if row["role"] == "target"]
    inventory = bind_generated_inventory(target, native_root=root)["inventory"]
    source = inventory["source"]
    meta = _read_bounded(source.with_suffix(source.suffix + ".meta"), _CALL_READ_LIMIT)
    spans = _read_bounded(source.with_suffix(source.suffix + ".spans"), _CALL_READ_LIMIT)
    if (
        meta is None
        or spans is None
        or hashlib.sha256(meta).hexdigest() != inventory["initial_meta_sha256"]
        or hashlib.sha256(spans).hexdigest() != inventory["spans_sha256"]
    ):
        _refuse("invalid-inventory", "metadata changed during generation seal")
    projection = _dispatch_inventory_projection(inventory)
    generated = _read_course_artifact(
        source.parent, source.name, cap=run["limits"]["generated_file_bytes"]
    )
    if hashlib.sha256(generated).hexdigest() != projection["sha256"]:
        _refuse("invalid-inventory", "generated source changed during sealing")
    generated_ref = _file_ref(_GENERATED_SOURCE_ARTIFACT, generated)
    _publish_file(evidence / _GENERATED_SOURCE_ARTIFACT, generated)
    refs = {}
    for owner, data in (
        ("initial_meta_ref", meta),
        ("spans_ref", spans),
        ("inventory_ref", _json_bytes(projection) + b"\n"),
    ):
        name = f"generation-{owner}-child-000000.json"
        _publish_record(evidence, data, {"owner_id": f"generation-{owner}", "sequence": 0})
        refs[owner] = _file_ref(name, data)
    admission_ref = binding["config_admission_ref"]
    seal = {
        "version": 1,
        "kind": "generation-sealed",
        "run_id": run["run_id"],
        "requested_settings_digest": run["requested_settings_digest"],
        "inventory": projection,
        "config_admission_ref": admission_ref,
        "generated_ref": generated_ref,
        "initial_meta_ref": refs["initial_meta_ref"],
        "spans_ref": refs["spans_ref"],
    }
    raw = _json_bytes(seal) + b"\n"
    _publish_record(evidence, raw, {"owner_id": "generation-sealed", "sequence": 0})
    seal_ref = _file_ref("generation-sealed-child-000000.json", raw)
    _check_generation_seal(evidence, {**seal, "generation": projection}, seal_ref)
    event_ref = binding["native_course_events"].publish(
        "generation-sealed", "native", None, {"config_admission_ref": admission_ref, **refs}
    )
    return seal_ref, event_ref


def _read_course_artifact(root, name, *, cap=_CALL_READ_LIMIT, allow_empty=False):
    """Read a bounded, fixed single-component final artifact without following links."""
    if PurePosixPath(name).name != name or name in (".", ".."):
        _refuse("protocol-invalid", "artifact is not a final name")
    fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        minimum_size = 0 if allow_empty else 1
        if not stat.S_ISREG(info.st_mode) or not minimum_size <= info.st_size <= cap:
            _refuse("protocol-invalid", "artifact has wrong type or size")
        raw = stream.read(cap + 1)
    if len(raw) != info.st_size:
        _refuse("protocol-invalid", "artifact size changed during read")
    return raw


def _read_course_ref(root, ref, *, name=None, canonical=True, cap=_CALL_READ_LIMIT):
    ref = _reference(ref, cap=cap)
    if name is not None and name != ref["name"]:
        _refuse("protocol-invalid", "unexpected artifact name")
    raw = _read_course_artifact(root, ref["name"], cap=cap)
    if _file_ref(ref["name"], raw) != ref:
        _refuse("protocol-invalid", "artifact digest or size differs")
    value = json.loads(raw)
    if not isinstance(value, dict) or (canonical and _json_bytes(value) + b"\n" != raw):
        _refuse("protocol-invalid", "artifact encoding differs")
    return value


def _course_event_name(producer, sequence):
    if (
        re.fullmatch(
            r"(?:outer|native|pytest-(?:[0-2][0-9]|3[01])|child-(?:[0-5][0-9]|6[0-3]))", producer
        )
        is None
    ):
        _refuse("protocol-invalid", "invalid event producer")
    if type(sequence) is not int or not 0 <= sequence < 256:
        _refuse("protocol-invalid", "invalid event sequence")
    return f"event-{producer}-{sequence:06d}.json"


def _publish_course_event(root, *, lease_ref, event):
    """Publish exact canonical event bytes within the reserved producer lease."""
    producer = event["producer_id"]
    sequence = event["sequence"]
    name = _course_event_name(producer, sequence)
    lease = _read_course_ref(root, lease_ref, name=f"lease-{producer}.json", canonical=False)
    if (
        lease["producer_id"] != producer
        or lease["run_id"] != event["run_id"]
        or event["kind"] not in lease["allowed_kinds"]
        or sequence >= lease["max_events"]
        or event["producer_pid"] != os.getpid()
        or event["producer_ppid"] != os.getppid()
    ):
        _refuse("protocol-invalid", "event exceeds its producer lease")
    raw = _json_bytes(event) + b"\n"
    if not 0 < len(raw) <= min(_RECORD_LIMIT, lease["max_staging_bytes"], lease["max_bytes"]):
        _refuse("limit-exceeded", "event exceeds publication byte limit")
    _publish_file(root / name, raw, sequence=sequence)
    return _file_ref(name, raw)


_CHILD_EVENT_PAYLOAD = (
    "request_descriptor_ref",
    "body_entries",
    "hits",
    "value",
    "outcome",
    "exception_type",
    "bootstrap_complete",
    "observed_cwd",
    "pythonpath_present",
    "dependency_depth",
    "observed_alias",
    "observed_parent_pid",
    "observed_native_mode_pre_import",
    "native_mode_checks",
    "observed_native_mode_at_completion",
)


def _child_event_body(root, request, receipt):
    baseline = request["phase_kind"] == "baseline-child"
    phase = "baseline"
    if not baseline:
        phase = {"stats": "stats", "": "clean", "fail": "forced-fail"}.get(
            request["native_mode"], "scheduled"
        )
    if baseline:
        identities = request
        selected = effective = None
    else:
        admission = _read_course_ref(root, request["config_admission_ref"])
        identities = _read_course_ref(root, admission["run_descriptor_ref"], canonical=False, cap=524288)
        selected = admission["selected_ref"]["sha256"]
        effective = admission["effective_ref"]["sha256"]
        if receipt["effective_config_digest"] != effective:
            _refuse("config-mismatch", "event effective Config differs from admission")
        [target] = [entry for entry in identities["declaration"]["tests"] if entry["role"] == "target"]
        if receipt.get("observed_alias") != target["import_alias"]:
            _refuse("protocol-invalid", "native child alias differs from declaration")
    if any(field not in receipt for field in _CHILD_EVENT_PAYLOAD):
        _refuse("protocol-invalid", "child payload is missing an observed field")
    payload = {field: receipt[field] for field in _CHILD_EVENT_PAYLOAD}
    if payload["outcome"] == "forced-fail":
        payload["outcome"] = "expected-native-fail"
    return {
        "version": 1,
        "kind": "child-complete",
        "run_id": request["run_id"],
        "phase_id": phase,
        "invocation_id": request["expected_parent_producer_id"],
        "request_instance_id": f"{request['child_producer_id']}:{request['request_id']}",
        "nodeid": request["nodeid"],
        "producer_id": request["child_producer_id"],
        "producer_pid": receipt["producer_pid"],
        "producer_ppid": receipt["producer_ppid"],
        "sequence": 0,
        "original_input_sha256": identities["original_input_sha256"],
        "declaration_sha256": identities["declaration_sha256"],
        "requested_settings_digest": request["requested_settings_digest"],
        "selected_config_digest": selected,
        "effective_config_digest": effective,
        "payload": payload,
    }


def _publish_child_event(root, request, receipt):
    event = _child_event_body(root, request, receipt)
    _require_open_child_registration(
        root,
        {**event, "request_label": request["request_id"]},
        receipt["request_descriptor_ref"],
        concurrent=request.get("_concurrent_children") is True,
    )
    return _publish_course_event(root, lease_ref=request["child_producer_lease_ref"], event=event)


def _require_open_child_registration(root, child, request_ref, *, concurrent=False):
    """Check this child's exact pending registration in its owner's stream."""
    producer = child["invocation_id"]
    active = []
    seen = set()
    for sequence in range(96):
        name = _course_event_name(producer, sequence)
        try:
            raw = _read_course_artifact(root, name, cap=_RECORD_LIMIT)
        except FileNotFoundError:
            break
        event = json.loads(raw)
        if (
            event.get("producer_id") != producer
            or not _typed_equal(event.get("sequence"), sequence)
            or event.get("run_id") != child["run_id"]
            or not _typed_equal(event.get("producer_pid"), child["producer_ppid"])
            or event.get("phase_id") != child["phase_id"]
        ):
            _refuse("protocol-invalid", "child registration stream identity differs")
        instance = event.get("request_instance_id")
        if event.get("kind") == "request-registered":
            if concurrent:
                slot = int(producer.removeprefix("pytest-"))
                expected = _child_producer(slot, len(seen)) + ":" + child["request_label"]
                ready = len(seen) < 2 and instance == expected
            else:
                ready = not active
            if not ready or instance in seen or event.get("nodeid") != child["nodeid"]:
                _refuse("protocol-invalid", "child registration does not bind this request")
            active.append(event)
            seen.add(instance)
        elif event.get("kind") == "request-consumed":
            if (
                not active
                or (concurrent and len(seen) != 2)
                or instance != active[0]["request_instance_id"]
                or event.get("nodeid") != child["nodeid"]
                or event["payload"].get("state") == "rejected"
            ):
                _refuse("protocol-invalid", "child wait order differs")
            active.pop(0)
        elif event.get("kind") == "call-closed" and event.get("nodeid") == child["nodeid"]:
            _refuse("protocol-invalid", "child registration was already closed")
    if not any(
        row["request_instance_id"] == child["request_instance_id"]
        and _typed_equal(row["payload"], {"request_descriptor_ref": request_ref})
        for row in active
    ):
        _refuse("protocol-invalid", "child registration event is missing or mismatched")


def _verify_child_event(root, request, receipt, *, run=None):
    """Read the producer's file, not a fabricated projection of wait evidence."""
    expected = _child_event_body(root, request, receipt)
    name = _course_event_name(expected["producer_id"], 0)
    ref = _ref_for_course_artifact(root, name)
    event = _read_course_ref(root, ref, name=name)
    lease_ref = request["child_producer_lease_ref"]
    lease = _read_course_ref(
        root, lease_ref, name=f"lease-{expected['producer_id']}.json", canonical=False
    )
    registry = _read_course_ref(root, request["producer_registry_ref"], canonical=False)
    if (
        registry.get("run_id") != expected["run_id"]
        or lease_ref not in registry.get("leases", [])
        or lease.get("run_id") != expected["run_id"]
        or lease.get("role") != "child"
        or lease.get("producer_id") != expected["producer_id"]
        or lease.get("owner_producer_id") != expected["invocation_id"]
        or not _typed_equal(lease.get("slot"), request["invocation_slot"])
        or lease.get("allowed_kinds") != ["child-complete"]
        or not _typed_equal(lease.get("max_events"), 1)
        or not _typed_equal(lease.get("max_bytes"), _RECORD_LIMIT)
        or not _typed_equal(lease.get("max_staging_bytes"), _RECORD_LIMIT)
        or not _typed_equal(event, expected)
        or (
            run is not None
            and (
                not _request_roots_match(request, run)
                or request["outside_cwd"] != receipt.get("observed_cwd")
                or any(
                    event[field] != run[field]
                    for field in (
                        "run_id",
                        "original_input_sha256",
                        "declaration_sha256",
                        "requested_settings_digest",
                    )
                )
            )
        )
    ):
        _refuse("protocol-invalid", "child event differs from waited, admitted receipt")
    return ref


def _publish_config_candidates(evidence, selected, candidates):
    expected = selected["candidate_files"]
    directory = evidence / "config-candidates"
    directory.mkdir(mode=0o700)
    for role, raw in zip(("pyproject", "setup"), candidates, strict=True):
        ref = _candidate_ref(role, raw)
        if not _typed_equal(ref, expected[role]):
            _refuse("config-mismatch", "captured raw config differs from its selected reference")
        if ref is not None:
            _publish_file(directory / PurePosixPath(ref["name"]).name, raw)


def _read_config_candidates(evidence, selected):
    """Read only the two declared regular files, without following directory links."""
    refs = selected["candidate_files"]
    names = {PurePosixPath(ref["name"]).name for ref in refs.values() if ref is not None}
    directory = evidence / "config-candidates"
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with os.scandir(fd) as entries:
            observed = set()
            for entry in entries:
                if entry.name not in names or not entry.is_file(follow_symlinks=False):
                    _refuse("config-mismatch", "unexpected raw config artifact")
                observed.add(entry.name)
        if observed != names:
            _refuse("config-mismatch", "raw config artifact is missing")
        captured = []
        for role in ("pyproject", "setup"):
            ref = refs[role]
            if ref is None:
                captured.append(None)
                continue
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            file_fd = os.open(PurePosixPath(ref["name"]).name, flags, dir_fd=fd)
            with os.fdopen(file_fd, "rb") as stream:
                observed_file = os.fstat(stream.fileno())
                if not stat.S_ISREG(observed_file.st_mode) or observed_file.st_size != ref["bytes"]:
                    _refuse("config-mismatch", "raw config artifact digest or size differs")
                raw = stream.read(ref["bytes"] + 1)
            if not _typed_equal(_candidate_ref(role, raw), ref):
                _refuse("config-mismatch", "raw config artifact digest or size differs")
            captured.append(raw)
    finally:
        os.close(fd)
    return tuple(captured)


def _publish_course_config(evidence, run, descriptor_ref, selected, effective, candidates):
    _publish_config_candidates(evidence, selected, candidates)
    refs = {}
    for phase, snapshot in (("selected", selected), ("effective", effective)):
        payload = _json_bytes(snapshot) + b"\n"
        owner = f"config-{phase}"
        _publish_record(evidence, payload, {"owner_id": owner, "sequence": 0})
        refs[f"{phase}_ref"] = _file_ref(f"{owner}-child-000000.json", payload)
    admission = {
        "version": 1,
        "kind": "config-admitted",
        "run_id": run["run_id"],
        "requested_settings_digest": run["requested_settings_digest"],
        "run_descriptor_ref": descriptor_ref,
        "selector": selected["selector"],
        **refs,
    }
    raw = _json_bytes(admission) + b"\n"
    _publish_record(evidence, raw, {"owner_id": "config-admitted", "sequence": 0})
    _publish_course_event(
        evidence,
        lease_ref=_config_event_lease(evidence, run),
        event=_config_event_body(run, admission, os.getpid(), os.getppid()),
    )
    return _file_ref("config-admitted-child-000000.json", raw)


_PYTEST_EVENT_KINDS = (
    "pytest-start",
    "plugin-admitted",
    "collection-complete",
    "test-phase-report",
    "request-registered",
    "request-consumed",
    "call-closed",
    "invocation-closed",
    "pytest-finish",
    "pytest-return",
)
_PYTEST_IDENTITY_FIELDS = (
    "original_input_sha256",
    "declaration_sha256",
    "requested_settings_digest",
)


def _pytest_event_identity(run, *, phase, slot, config, pid, ppid):
    producer = f"pytest-{slot:02d}"
    return {
        "version": 1,
        "run_id": run["run_id"],
        "phase_id": "forced-fail" if phase == "fail" else phase,
        "invocation_id": producer,
        "request_instance_id": None,
        "nodeid": None,
        "producer_id": producer,
        "producer_pid": pid,
        "producer_ppid": ppid,
        **{key: run[key] for key in _PYTEST_IDENTITY_FIELDS},
        "selected_config_digest": config["selected_ref"]["sha256"] if config else None,
        "effective_config_digest": config["effective_ref"]["sha256"] if config else None,
    }


def _pytest_course_lease(root, *, registry_ref, identity, ref, slot):
    registry = _read_course_ref(root, registry_ref, name="registry.json", canonical=False)
    producer = identity["producer_id"]
    lease = _read_course_ref(root, ref, name=f"lease-{producer}.json", canonical=False)
    if (
        registry.get("run_id") != identity["run_id"]
        or ref not in registry.get("leases", [])
        or not _typed_equal(
            lease,
            {
                "version": 1,
                "run_id": identity["run_id"],
                "producer_id": producer,
                "role": "pytest",
                "slot": slot,
                "owner_producer_id": "outer",
                "allowed_kinds": list(_PYTEST_EVENT_KINDS),
                "max_events": 96,
                "max_bytes": 131072,
                "max_staging_bytes": _RECORD_LIMIT,
            },
        )
    ):
        _refuse("protocol-invalid", "pytest event lease differs from reservation")
    return lease


def _call_boundaries(producer, sequence, *, target, completed, child_count=1):
    rows = [{"producer_id": producer, "last_sequence": sequence - 1, "terminal": False}]
    if target:
        slot = int(producer.removeprefix("pytest-"))
        rows.extend(
            {
                "producer_id": _child_producer(slot, ordinal),
                "last_sequence": 0 if completed else None,
                "terminal": True,
            }
            for ordinal in range(child_count)
        )
    return rows


_PYTEST_WAIT_FIELDS = (
    "wait_returncode",
    "waited_child_pid",
    "wait_owner_pid",
    "state",
    "merged_hits",
)


class _PytestCourseEvents:
    """Write each hook's observation in the invocation process that saw it."""

    def __init__(self, root, *, run, slot, phase, lease_ref, run_ref, config_ref):
        self.root = root
        self.lease_ref = lease_ref
        self.run_ref = run_ref
        self.config_ref = config_ref
        self.refs = []
        config = _read_course_ref(root, config_ref) if config_ref is not None else None
        self.identity = _pytest_event_identity(
            run, phase=phase, slot=slot, config=config, pid=os.getpid(), ppid=os.getppid()
        )
        lease = _pytest_course_lease(
            root,
            registry_ref=run["producer_registry_ref"],
            identity=self.identity,
            ref=lease_ref,
            slot=slot,
        )
        self.remaining_bytes = lease["max_bytes"]
        self.start_observation = None
        self.target = (
            run["baseline_contract"]
            if phase == "baseline"
            else next(row for row in run["declaration"]["tests"] if row["role"] == "target")
        )
        self.target_node = self.target["nodeid"]
        self.child_count = _child_count(run)
        self.concurrent = _concurrent_children(run["declaration"])
        self.open_node = None
        self.closed_nodes = set()
        self.call_refs = []
        self.report_refs = []
        self.call_acceptance = []
        self.closed_ref = None
        self.finish_ref = None
        self.matched_child = False
        self.unexpected_report = False
        self.registered = []
        self.consumed = []
        self.rejected_wait = False

    def _publish(self, kind, payload, *, nodeid=None, request_instance=None):
        event = {
            **self.identity,
            "kind": kind,
            "sequence": len(self.refs),
            "nodeid": nodeid,
            "request_instance_id": request_instance,
            "payload": payload,
        }
        size = len(_json_bytes(event)) + 1
        if size > self.remaining_bytes:
            _refuse("limit-exceeded", "pytest event stream exceeds its lease")
        ref = _publish_course_event(self.root, lease_ref=self.lease_ref, event=event)
        self.refs.append(ref)
        self.remaining_bytes -= size
        return ref

    def start(self, argv, *, before, after, native_start_ref=None):
        phase = self.identity["phase_id"]
        if not isinstance(argv, (tuple, list)) or not all(type(arg) is str for arg in argv):
            _refuse("unsupported", "pytest argv is not an observed argument list")
        self.start_observation = {
            "operation_start_ref": native_start_ref if phase != "scheduled" else None,
            "submit_ref": native_start_ref if phase == "scheduled" else None,
            "argv": list(argv),
            "plugins_count_before": before,
            "plugins_count_after": after,
        }
        self._publish("pytest-start", self.start_observation)

    def admitted(self, registered):
        if not registered:
            _refuse("incomplete", "pytest plugin did not observe its own registration")
        self._publish(
            "plugin-admitted",
            {
                "pytest_start_ref": self.refs[0],
                "run_descriptor_ref": self.run_ref,
                "config_admission_ref": self.config_ref,
            },
        )

    def collect(self, selected, deselected, collect_only):
        self._publish(
            "collection-complete",
            {
                "pytest_start_ref": self.refs[0],
                "selected_nodes": selected,
                "deselected_nodes": deselected,
                "collect_only": collect_only,
            },
        )

    def open_call(self, nodeid):
        if self.open_node is not None or nodeid in self.closed_nodes or len(self.refs) < 3:
            _refuse("protocol-invalid", "pytest call is not a fresh collected node")
        self.open_node = nodeid

    def require_open_request(self, nodeid, *, pending):
        registered, consumed = len(self.registered), len(self.consumed)
        if self.concurrent:
            # The parallel pair is issued in full before consuming either wait.
            ready = (
                consumed < registered == self.child_count
                if pending
                else (consumed == 0 and registered < self.child_count)
            )
        else:
            ready = consumed < self.child_count and registered == consumed + int(pending)
        if nodeid != self.open_node or nodeid != self.target_node or self.rejected_wait or not ready:
            _refuse("protocol-invalid", "pytest request is not open for this call")

    def _instance(self, label, ordinal):
        slot = int(self.identity["producer_id"].removeprefix("pytest-"))
        return _child_producer(slot, ordinal) + ":" + label

    def request(self, *, label, nodeid, ref):
        self.require_open_request(nodeid, pending=False)
        self.registered.append(
            self._publish(
                "request-registered",
                {"request_descriptor_ref": ref},
                nodeid=nodeid,
                request_instance=self._instance(label, len(self.registered)),
            )
        )

    def consume(self, observation, child_ref):
        nodeid = observation["nodeid"]
        self.require_open_request(nodeid, pending=True)
        rejected = observation["state"] == "rejected"
        if (child_ref is None) != rejected or (rejected and observation["merged_hits"]):
            _refuse("protocol-invalid", "rejected wait cannot attest a completion or hits")
        self.rejected_wait = rejected
        self.consumed.append(
            self._publish(
                "request-consumed",
                {"completion_ref": child_ref, **{key: observation[key] for key in _PYTEST_WAIT_FIELDS}},
                nodeid=nodeid,
                request_instance=self._instance(observation["request_id"], len(self.consumed)),
            )
        )

    def close_call(self, call):
        nodeid = call["nodeid"]
        if self.open_node != nodeid:
            _refuse("protocol-invalid", "pytest cannot close a different call")
        target = nodeid == self.target_node
        completed = len(self.consumed) == self.child_count and not self.rejected_wait
        accepted = (
            len(self.registered) == self.child_count and completed and call["receipt_ref"] is not None
            if target
            else not self.registered and not completed and call["receipt_ref"] is None
        )
        ref = self._publish(
            "call-closed",
            {
                "collection_ref": self.refs[2],
                "registered_request_refs": self.registered.copy(),
                "consumed_refs": self.consumed.copy(),
                "producer_boundaries": _call_boundaries(
                    self.identity["producer_id"],
                    len(self.refs),
                    target=target,
                    completed=completed,
                    child_count=self.child_count,
                ),
                "accepted": accepted,
            },
            nodeid=nodeid,
        )
        self.call_refs.append(ref)
        self.call_acceptance.append(accepted)
        self.matched_child |= target and completed
        self.closed_nodes.add(nodeid)
        self.open_node = None
        self.registered.clear()
        self.consumed.clear()
        self.rejected_wait = False

    def report(self, report, call, *, source_root):
        outcome = report.outcome
        source_file = digest = line = None
        failure_kind = "none" if outcome != "failed" else "other"
        if outcome == "failed" and report.nodeid == self.target_node:
            info = call.excinfo
            traceback = getattr(info, "traceback", None)
            raw = getattr(traceback[-1], "_rawentry", None) if traceback else None
            type_name = getattr(getattr(info, "type", None), "__name__", None)
            expected_file = self.target.get("test_source")
            if raw is not None and expected_file:
                actual = Path(raw.tb_frame.f_code.co_filename).resolve()
                target = source_root / expected_file
                if actual == target.resolve():
                    source = _read_bounded(actual, 262144)
                    actual_digest = hashlib.sha256(source).hexdigest() if source is not None else None
                    if actual_digest == self.target.get("test_sha256"):
                        source_file, digest, line = expected_file, actual_digest, raw.tb_lineno
            if report.when == "call" and self.matched_child:
                if (
                    self.identity["phase_id"] == "forced-fail"
                    and type_name == "MutmutProgrammaticFailException"
                ):
                    failure_kind = "expected-native-fail"
                if (
                    self.identity["phase_id"] == "scheduled"
                    and type_name == "AssertionError"
                    and source_file is not None
                    and line == self.target.get("expected_fail_line")
                ):
                    failure_kind = "value-oracle"
        self.unexpected_report |= failure_kind == "other"
        self.report_refs.append(
            self._publish(
                "test-phase-report",
                {
                    "when": report.when,
                    "outcome": outcome,
                    "failure_kind": failure_kind,
                    "source_relative_path": source_file,
                    "source_sha256": digest,
                    "line": line,
                },
                nodeid=report.nodeid,
            )
        )

    def close(self, status):
        if len(self.refs) < 3:
            return  # Preserve collection failures; no fabricated closure.
        collect_only = self.identity["phase_id"] == "list-all"
        accepted = (
            self.open_node is None
            and not self.unexpected_report
            and status == (1 if self.identity["phase_id"] in ("forced-fail", "scheduled") else 0)
            and all(self.call_acceptance)
            and ((not self.call_refs and not self.report_refs) if collect_only else self.matched_child)
        )
        self.closed_ref = self._publish(
            "invocation-closed",
            {
                "collection_ref": self.refs[2],
                "call_closed_refs": self.call_refs.copy(),
                "report_refs": self.report_refs.copy(),
                "producer_boundaries": _call_boundaries(
                    self.identity["producer_id"],
                    len(self.refs),
                    target=self.matched_child,
                    completed=self.matched_child,
                    child_count=self.child_count,
                ),
                "accepted": accepted,
            },
        )
        self.finish_ref = self._publish(
            "pytest-finish",
            {
                "pytest_start_ref": self.refs[0],
                "session_exitstatus": status,
                "closed_invocation_ref": self.closed_ref,
            },
        )

    def returned(self, result, *, error_type=None):
        self._publish(
            "pytest-return",
            {
                "pytest_start_ref": self.refs[0],
                "finish_ref": self.finish_ref,
                "return_code": result,
                "error_type": error_type,
            },
        )

    def raised(self, exc):
        name = type(exc).__name__
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9]{0,127}", name):
            try:
                self.returned(None, error_type=name)
            except (OSError, ValueError):
                exc.add_note("Forge could not publish the pytest failure event.")

    def observation(self):
        return {
            "pytest_event_refs": self.refs.copy(),
            "pytest_start_observation": self.start_observation,
        }


def _verify_pytest_stream(root, *, run, run_ref, config_ref, row, child_ref=None):
    slot = row["invocation_slot"]
    phase = row["phase"]
    config = _read_course_ref(root, config_ref) if config_ref is not None else None
    refs = row.get("pytest_event_refs")
    start_payload = row.get("pytest_start_observation")
    added = 1 if phase in ("baseline", "list-all") else 2
    if type(refs) is not list or not 3 <= len(refs) <= 96 or type(start_payload) is not dict:
        _refuse("incomplete", "pytest opening references are missing")
    argv = start_payload.get("argv")
    before = start_payload.get("plugins_count_before")
    after = start_payload.get("plugins_count_after")
    native_ref = row.get("native_start_ref")
    if (
        type(argv) is not list
        or not all(type(arg) is str for arg in argv)
        or type(before) is not int
        or before < 0
        or not _typed_equal(after, before + added)
        or (phase == "baseline" and (native_ref is not None or before != 0))
        or (phase != "baseline" and not isinstance(native_ref, dict))
        or not _typed_equal(
            start_payload,
            {
                "operation_start_ref": native_ref if phase != "scheduled" else None,
                "submit_ref": native_ref if phase == "scheduled" else None,
                "argv": argv,
                "plugins_count_before": before,
                "plugins_count_after": after,
            },
        )
    ):
        _refuse("incomplete", "pytest start differs from the actual invocation")
    producer = f"pytest-{slot:02d}"
    first = _read_course_ref(root, refs[0], name=_course_event_name(producer, 0), cap=_RECORD_LIMIT)
    ppid = first.get("producer_ppid")
    pid = row["pytest_pid"]
    if type(ppid) is not int or ppid <= 0 or ppid == pid:
        _refuse("incomplete", "pytest event parent process is invalid")
    identity = _pytest_event_identity(run, phase=phase, slot=slot, config=config, pid=pid, ppid=ppid)
    lease = _pytest_course_lease(
        root,
        registry_ref=run["producer_registry_ref"],
        identity=identity,
        ref=row["pytest_lease_ref"],
        slot=slot,
    )
    remaining = lease["max_bytes"]
    expected = (
        ("pytest-start", start_payload),
        (
            "plugin-admitted",
            {
                "pytest_start_ref": refs[0],
                "run_descriptor_ref": run_ref,
                "config_admission_ref": config_ref,
            },
        ),
        (
            "collection-complete",
            {
                "pytest_start_ref": refs[0],
                "selected_nodes": row["collected"],
                "deselected_nodes": row["deselected"],
                "collect_only": row["collect_only"],
            },
        ),
    )
    failure = None
    if phase in ("fail", "scheduled"):
        report = _read_course_ref(
            root, _ref_for_course_artifact(root, f"native-call-child-{slot:06d}.json"), canonical=False
        )
        [target] = [entry for entry in run["declaration"]["tests"] if entry["role"] == "target"]
        failures = [
            item
            for item in report["reports"]
            if item["nodeid"] == target["nodeid"] and item["outcome"] == "failed"
        ]
        if len(failures) != 1:
            _refuse("incomplete", "native failed report lacks actual exception evidence")
        [raised] = failures
        expected_type = "AssertionError" if phase == "scheduled" else "MutmutProgrammaticFailException"
        actual_site = raised.get("raise_file") == target["test_source"]
        if raised.get("exc_type") != expected_type or (
            phase == "scheduled"
            and (not actual_site or raised.get("raise_line") != target["expected_fail_line"])
        ):
            _refuse("incomplete", "native failed report differs from actual exception")
        failure = (
            target["nodeid"],
            {
                "failure_kind": "value-oracle" if phase == "scheduled" else "expected-native-fail",
                "source_relative_path": raised["raise_file"] if actual_site else None,
                "source_sha256": target["test_sha256"] if actual_site else None,
                "line": raised["raise_line"] if actual_site else None,
            },
        )
    call_events = _expected_pytest_session_events(
        row, refs, producer=producer, child_ref=child_ref, failure=failure
    )
    if len(refs) != 3 + len(call_events):
        _refuse("incomplete", "pytest call event count differs from observed session")
    expectations = [
        *((kind, payload, None, None) for kind, payload in expected),
        *call_events,
    ]
    for sequence, (ref, (kind, payload, nodeid, instance)) in enumerate(
        zip(refs, expectations, strict=True)
    ):
        event = _read_course_ref(
            root, ref, name=_course_event_name(producer, sequence), cap=_RECORD_LIMIT
        )
        remaining -= ref["bytes"]
        if remaining < 0 or not _typed_equal(
            event,
            {
                **identity,
                "kind": kind,
                "sequence": sequence,
                "nodeid": nodeid,
                "request_instance_id": instance,
                "payload": payload,
            },
        ):
            detail = "pytest opening event differs" if sequence < 3 else "pytest call event differs"
            _refuse("incomplete", f"{detail} from observed session")
    return refs


def _expected_pytest_session_events(row, refs, *, producer, child_ref, failure):
    """Project from the independently validated request, wait and hook journal."""
    events = []
    registered = []
    consumed = []
    call_refs = []
    report_refs = []
    closed_ref = finish_ref = None

    def ref_at(index):
        if index >= len(refs):
            _refuse("incomplete", "pytest event reference is missing")
        return refs[index]

    for entry in row["events"]:
        kind = entry["kind"]
        body = entry["payload"]
        index = 3 + len(events)
        if kind in ("request-registered", "request-consumed"):
            slot = int(producer.removeprefix("pytest-"))
            ordinal = len(registered) if kind == "request-registered" else len(consumed)
            instance = _child_producer(slot, ordinal) + ":" + body["request_id"]
            if index >= len(refs):
                _refuse("incomplete", "pytest request or consumption file reference is missing")
            if kind == "request-registered":
                registered.append(refs[index])
                payload = {"request_descriptor_ref": body["request_descriptor_ref"]}
            else:
                child_refs = child_ref if isinstance(child_ref, list) else [child_ref]
                if ordinal >= len(child_refs) or child_refs[ordinal] is None:
                    _refuse("incomplete", "pytest consumption has no waited child event")
                consumed.append(refs[index])
                payload = {
                    "completion_ref": child_refs[ordinal],
                    **{key: body[key] for key in _PYTEST_WAIT_FIELDS},
                }
            events.append((kind, payload, body["nodeid"], instance))
        elif kind == "call-closed":
            target = body["call"]["receipt_ref"] is not None
            count = (len(child_ref) if isinstance(child_ref, list) else 1) if target else 0
            if (len(registered), len(consumed)) != (count, count):
                _refuse("incomplete", "pytest call has mismatched request or consumption")
            events.append(
                (
                    kind,
                    {
                        "collection_ref": refs[2],
                        "registered_request_refs": registered,
                        "consumed_refs": consumed,
                        "producer_boundaries": _call_boundaries(
                            producer, index, target=target, completed=target, child_count=count
                        ),
                        "accepted": True,
                    },
                    body["call"]["nodeid"],
                    None,
                )
            )
            call_refs.append(ref_at(index))
            registered, consumed = [], []
        elif kind == "test-phase-report":
            nodeid = body["nodeid"]
            details = {
                "failure_kind": "none",
                "source_relative_path": None,
                "source_sha256": None,
                "line": None,
            }
            if body["outcome"] == "failed":
                if failure is None or failure[0] != nodeid or body["when"] != "call":
                    _refuse("incomplete", "pytest reported an unexpected failure")
                details = failure[1]
            events.append(
                (
                    kind,
                    {
                        "when": body["when"],
                        "outcome": body["outcome"],
                        **details,
                    },
                    nodeid,
                    None,
                )
            )
            report_refs.append(ref_at(index))
        elif kind == "invocation-closed":
            observed = child_ref is not None
            events.append(
                (
                    kind,
                    {
                        "collection_ref": refs[2],
                        "call_closed_refs": call_refs,
                        "report_refs": report_refs,
                        "producer_boundaries": _call_boundaries(
                            producer,
                            index,
                            target=observed,
                            completed=observed,
                            child_count=len(child_ref) if isinstance(child_ref, list) else 1,
                        ),
                        "accepted": True,
                    },
                    None,
                    None,
                )
            )
            closed_ref = ref_at(index)
        elif kind == "pytest-finish":
            events.append(
                (
                    kind,
                    {
                        "pytest_start_ref": refs[0],
                        "session_exitstatus": row["session_exitstatus"],
                        "closed_invocation_ref": closed_ref,
                    },
                    None,
                    None,
                )
            )
            finish_ref = ref_at(index)
        elif kind == "pytest-return":
            events.append(
                (
                    kind,
                    {
                        "pytest_start_ref": refs[0],
                        "finish_ref": finish_ref,
                        "return_code": row["pytest_return"],
                        "error_type": None,
                    },
                    None,
                    None,
                )
            )
    if closed_ref is None or finish_ref is None or events[-1][0] != "pytest-return":
        _refuse("incomplete", "pytest session does not have terminal events")
    return events


_NATIVE_EVENT_KINDS = (
    "config-admitted",
    "generation-sealed",
    "native-operation-start",
    "native-operation-end",
    "native-submit",
    "native-result",
)


def _native_submit_arguments_valid(record):
    estimate = record["estimated_time"]
    return (
        type(record["mutant_name"]) is str
        and type(record["cpu_time_limit"]) is int
        and (type(estimate) is int or (type(estimate) is float and math.isfinite(estimate)))
        and all(type(node) is str for node in record["tests"])
    )


def _native_event_body(config, *, kind, phase, producer, sequence, payload):
    return {
        **config,
        "kind": kind,
        "phase_id": phase,
        "invocation_id": producer,
        "sequence": sequence,
        "payload": payload,
    }


class _NativeCourseEvents:
    """Owned by the native coordinator, shared across its runner wrappers."""

    def __init__(self, root, run, admission_ref):
        self.root = root
        self.lease = _config_event_lease(root, run)
        admission = _read_course_ref(root, admission_ref)
        ref = _verify_config_event(root, run, admission)
        self.config = _read_course_ref(root, ref)
        lease = _read_course_ref(root, self.lease, canonical=False)
        self.remaining_bytes = lease["max_bytes"] - ref["bytes"]
        self.sequence = 1

    def publish(self, kind, phase, producer, payload):
        event = _native_event_body(
            self.config,
            kind=kind,
            phase=phase,
            producer=producer,
            sequence=self.sequence,
            payload=payload,
        )
        size = len(_json_bytes(event)) + 1
        if size > self.remaining_bytes:
            _refuse("limit-exceeded", "native event stream exceeds its lease")
        ref = _publish_course_event(self.root, lease_ref=self.lease, event=event)
        self.remaining_bytes -= size
        self.sequence += 1
        return ref


def _operation_tests(tests):
    # The pinned coordinator supplies re-iterable containers. Do not consume a
    # one-shot iterator that the native delegate still needs.
    if tests is None:
        return None
    if type(tests) not in (list, tuple, set, frozenset):
        _refuse("unsupported", "unsupported native operation test container")
    copied = list(tests)
    if len(copied) > 32 or not all(type(node) is str for node in copied):
        _refuse("limit-exceeded", "invalid native operation tests")
    return copied


def _config_event_lease(root, run):
    registry = _read_course_ref(
        root, run["producer_registry_ref"], name="registry.json", canonical=False
    )
    [ref] = [ref for ref in registry["leases"] if ref["name"] == "lease-native.json"]
    lease = _read_course_ref(root, ref, name="lease-native.json", canonical=False)
    if (
        registry.get("run_id") != run["run_id"]
        or lease.get("run_id") != run["run_id"]
        or lease.get("role") != "native"
        or lease.get("owner_producer_id") != "outer"
        or lease.get("allowed_kinds") != list(_NATIVE_EVENT_KINDS)
        or not _typed_equal(lease.get("max_events"), 256)
        or not _typed_equal(lease.get("max_bytes"), 262144)
        or not _typed_equal(lease.get("max_staging_bytes"), _RECORD_LIMIT)
    ):
        _refuse("config-mismatch", "configuration event lease differs from reservation")
    return ref


def _config_event_body(run, admission, pid, ppid):
    return {
        "version": 1,
        "kind": "config-admitted",
        "run_id": run["run_id"],
        "phase_id": "native",
        "invocation_id": None,
        "request_instance_id": None,
        "nodeid": None,
        "producer_id": "native",
        "producer_pid": pid,
        "producer_ppid": ppid,
        "sequence": 0,
        "original_input_sha256": run["original_input_sha256"],
        "declaration_sha256": run["declaration_sha256"],
        "requested_settings_digest": run["requested_settings_digest"],
        "selected_config_digest": admission["selected_ref"]["sha256"],
        "effective_config_digest": admission["effective_ref"]["sha256"],
        "payload": {
            key: admission[key]
            for key in ("run_descriptor_ref", "selected_ref", "effective_ref", "selector")
        },
    }


def _verify_config_event(root, run, admission):
    _config_event_lease(root, run)
    ref = _ref_for_course_artifact(root, _course_event_name("native", 0))
    event = _read_course_ref(root, ref)
    pid = event.get("producer_pid")
    ppid = event.get("producer_ppid")
    if (
        type(pid) is not int
        or pid <= 0
        or type(ppid) is not int
        or ppid <= 0
        or pid == ppid
        or not _typed_equal(event, _config_event_body(run, admission, pid, ppid))
    ):
        _refuse("config-mismatch", "configuration event differs from admitted snapshots")
    return ref


def _load_course_config(evidence, request):
    """Independently join the launch descriptor, admission and typed snapshots."""
    launcher = request["launcher"]
    if launcher not in ("legacy-direct", "legacy-detached", "registered"):
        _refuse("config-mismatch", "invalid launcher")
    name = f"descriptor-native-{launcher}.json"
    raw = _read_course_artifact(evidence, name, cap=524288)
    pin = _read_course_artifact(
        evidence, f"descriptor-native-{launcher}-digest-child-000000.json", cap=65
    )
    descriptor_ref = _file_ref(name, raw)
    if pin != (descriptor_ref["sha256"] + "\n").encode():
        _refuse("config-mismatch", "launch descriptor pin differs")
    run = _descriptor_shape(json.loads(raw))
    admission = _read_course_ref(
        evidence, request["config_admission_ref"], name="config-admitted-child-000000.json"
    )
    _closed(
        admission,
        {
            "version",
            "kind",
            "run_id",
            "requested_settings_digest",
            "run_descriptor_ref",
            "selector",
            "selected_ref",
            "effective_ref",
        },
        "config-mismatch",
    )
    if (
        not _typed_equal(admission["version"], 1)
        or admission["kind"] != "config-admitted"
        or run["launcher"] != launcher
        or run["phase_kind"] != "native"
        or admission["run_descriptor_ref"] != descriptor_ref
        or any(
            run[key] != admission[key] or run[key] != request[key]
            for key in ("run_id", "requested_settings_digest")
        )
    ):
        _refuse("config-mismatch", "configuration admission differs from launch")
    selected = _read_course_ref(
        evidence, admission["selected_ref"], name="config-selected-child-000000.json", cap=262144
    )
    effective = _read_course_ref(
        evidence, admission["effective_ref"], name="config-effective-child-000000.json", cap=262144
    )
    vendor = _native_configuration(expected_pin=run["native_pin"])
    _selected_snapshot(selected, vendor, run)
    selector, options = _parsed_options(_read_config_candidates(evidence, selected))
    _check_disk_options(selector, options)
    if selector != selected["selector"]:
        _refuse("config-mismatch", "raw config precedence differs from selected snapshot")
    pinned_fields = _expected_native_fields(selector, options, vendor, replay=True)
    for field, value in pinned_fields.items():
        if field == "mutants_dir":
            wire_value = _path_tag(
                value, Path(run["roots"]["project"]["absolute_path"]), "config-mismatch"
            )
        else:
            wire_value = value.value if field in _ENUM_FIELDS else value
        if not _typed_equal(wire_value, selected["fields"][field]):
            _refuse("config-mismatch", "raw config values differ from selected snapshot")
    expected = copy.deepcopy(selected)
    expected["phase"] = "effective"
    expected["fields"].update(run["requested_settings"])
    if not _typed_equal(expected, effective) or admission["selector"] != selected["selector"]:
        _refuse("config-mismatch", "effective snapshot differs outside the requested overlay")
    return run, effective, admission["effective_ref"]["sha256"]


def _observe_course_config(request, *, install=False):
    root = Path(request["run_dir"])
    run, snapshot, digest = _load_course_config(root, request)
    vendor = _native_configuration()
    if install:
        vendor._config = vendor.Config(**_decode_snapshot_fields(snapshot, vendor, run))
    actual = _snapshot(
        vendor.config(), vendor, run, snapshot["candidate_files"], snapshot["selector"], "effective"
    )
    if (
        not _typed_equal(actual, snapshot)
        or hashlib.sha256(_json_bytes(actual) + b"\n").hexdigest() != digest
    ):
        _refuse("config-mismatch", "genuine native readback differs from effective artifact")
    return digest


_GENERATED_SOURCE_ARTIFACT = "generation-source.py"


def _read_generated_source(root, ref):
    cap = _LIMITS["generated_file_bytes"]
    _reference(ref, cap=cap)
    raw = _read_course_artifact(root, _GENERATED_SOURCE_ARTIFACT, cap=cap)
    if not _typed_equal(ref, _file_ref(_GENERATED_SOURCE_ARTIFACT, raw)):
        _refuse("invalid-inventory", "sealed generated artifact digest or size differs")
    return raw


def _native_request_wire(run, run_ref, slot, child_ref, tail, *, config_ref, generation_ref, seal, mode):
    wire = _baseline_request_wire(run, run_ref, slot, child_ref, tail)
    wire.update(
        phase_id={"stats": "stats", "": "clean", "fail": "forced-fail"}.get(mode, "scheduled"),
        native_mode=mode,
        config_admission_ref=config_ref,
        generation_ref=generation_ref,
        generated_ref=seal["generated_ref"],
    )
    return wire


def _decode_native_request(root, wire, *, name, argv=None):
    """Reconstruct runtime state only from pinned native artifacts and owner leases."""
    run_ref = wire["run_descriptor_ref"]
    run = _descriptor_shape(_read_course_ref(root, run_ref, canonical=False, cap=524288))
    launcher = run["launcher"]
    run_name = f"descriptor-native-{launcher}.json"
    actual_ref = _file_ref(run_name, _read_course_artifact(root, run_name, cap=524288))
    if not _typed_equal(run_ref, actual_ref):
        _refuse("protocol-invalid", "native request names the wrong run descriptor")
    config_ref, generation_ref = wire["config_admission_ref"], wire["generation_ref"]
    config_request = {
        "launcher": launcher,
        "run_id": run["run_id"],
        "requested_settings_digest": run["requested_settings_digest"],
        "config_admission_ref": config_ref,
    }
    bound, effective, _ = _load_course_config(root, config_request)
    if not _typed_equal(bound, run):
        _refuse("protocol-invalid", "native request config is for another launch")
    seal = _read_course_ref(root, generation_ref, name="generation-sealed-child-000000.json")
    inventory = seal["inventory"]
    _check_generation_seal(root, {**config_request, "generation": inventory}, generation_ref)
    if not _typed_equal(wire["generated_ref"], seal["generated_ref"]):
        _refuse("invalid-inventory", "native request names the wrong generated artifact")
    mode, tail = wire["native_mode"], wire["child_argv"]
    if (
        type(mode) is not str
        or mode not in ("stats", "", "fail", inventory["key"])
        or (argv is not None and not _typed_equal(argv, tail))
    ):
        _refuse("protocol-invalid", "native request mode or command differs")
    child_ref = wire["child_producer_lease_ref"]
    child = _read_course_ref(root, child_ref, canonical=False)
    slot = child["slot"]
    if type(slot) is not int or not 0 <= slot < 32:
        _refuse("protocol-invalid", "native request has an invalid child slot")
    ordinal = _child_ordinal(run, slot, child_ref["name"])
    child_id, parent_id = _child_producer(slot, ordinal), f"pytest-{slot:02d}"
    registry_ref = run["producer_registry_ref"]
    registry = _read_course_ref(root, registry_ref, name="registry.json", canonical=False)
    [pytest_ref] = [ref for ref in registry["leases"] if ref["name"] == f"lease-{parent_id}.json"]
    _pytest_course_lease(
        root,
        registry_ref=registry_ref,
        identity={"run_id": run["run_id"], "producer_id": parent_id},
        ref=pytest_ref,
        slot=slot,
    )
    expected_child = json.loads(
        _lease_bytes(
            run["run_id"],
            role="child",
            slot=slot,
            producer_id=child_id,
            owner_id=parent_id,
            kinds=["child-complete"],
            events=1,
            size=_RECORD_LIMIT,
        )
    )
    if (
        child_ref["name"] != f"lease-{child_id}.json"
        or not any(_typed_equal(child_ref, ref) for ref in registry["leases"])
        or not _typed_equal(child, expected_child)
    ):
        _refuse("protocol-invalid", "native request child lease differs from reservation")
    expected = _native_request_wire(
        run,
        run_ref,
        slot,
        child_ref,
        tail,
        config_ref=config_ref,
        generation_ref=generation_ref,
        seal=seal,
        mode=mode,
    )
    if not _typed_equal(wire, expected) or name != _request_artifact_name(
        expected["request_label"], slot, ordinal
    ):
        _refuse("protocol-invalid", "native request differs from issued context")
    vendor = _native_configuration()
    fields = _decode_snapshot_fields(effective, vendor, run)
    snapshot = {
        "fields": {
            field: value.value if field in _ENUM_FIELDS else _serializable(value)
            for field, value in fields.items()
        }
    }
    return {
        **_baseline_contract(run),
        **_child_tail_contract(run, tail, baseline=False),
        **config_request,
        "version": 1,
        "phase_kind": "child",
        "invocation_slot": slot,
        "expected_parent_producer_id": parent_id,
        "child_producer_id": child_id,
        "producer_registry_ref": registry_ref,
        "pytest_producer_lease_ref": pytest_ref,
        "child_producer_lease_ref": child_ref,
        "run_dir": run["roots"]["evidence"]["absolute_path"],
        "outside_cwd": expected["outside_cwd"],
        "project_root": run["roots"]["project"]["absolute_path"],
        "effective_ref": {
            "snapshot": snapshot,
            "digest": hashlib.sha256(_json_bytes(snapshot) + b"\n").hexdigest(),
        },
        "native_mode": mode,
        "generation_seal_ref": generation_ref,
        "generation": inventory,
    }


def _check_generation_seal(evidence, request, ref):
    """Read the sealed inventory and both original native sidecars by exact reference."""
    seal = _read_course_ref(evidence, ref, name="generation-sealed-child-000000.json")
    if (
        not isinstance(seal, dict)
        or seal.get("version") != 1
        or seal.get("kind") != "generation-sealed"
        or seal.get("run_id") != request["run_id"]
        or seal.get("config_admission_ref") != request["config_admission_ref"]
        or seal.get("requested_settings_digest") != request["requested_settings_digest"]
        or not _typed_equal(seal.get("inventory"), request["generation"])
    ):
        _refuse("invalid-inventory", "generation seal differs from request")
    meta = _read_course_ref(
        evidence,
        seal["initial_meta_ref"],
        name="generation-initial_meta_ref-child-000000.json",
        canonical=False,
    )
    _read_course_ref(
        evidence,
        seal["spans_ref"],
        name="generation-spans_ref-child-000000.json",
        canonical=False,
    )
    inv = seal["inventory"]
    _read_generated_source(evidence, seal["generated_ref"])
    if (
        seal["generated_ref"]["sha256"] != inv["sha256"]
        or not isinstance(meta, dict)
        or not _typed_equal(meta.get("hash_by_function_name"), inv["native_function_hashes"])
        or not isinstance(meta.get("exit_code_by_key"), dict)
        or set(meta["exit_code_by_key"]) != {inv["key"]}
        or seal["spans_ref"]["sha256"] != inv["spans_sha256"]
    ):
        _refuse("invalid-inventory", "generation sidecars differ from seal")
    return seal


def _validate_dispatch_observations(receipt, request):
    """Require the body record to agree with the parent's sealed inventory."""
    mode = request["native_mode"]
    inventory = request["generation"]
    role = "original" if mode in ("", "stats") else "mutant"
    if mode not in ("", "stats", "fail", inventory["key"]):
        _refuse("receipt-mismatch", "unexpected dispatch mode")
    [(line, _)] = [entry for entry in inventory["bodies"].values() if entry[1] == role]
    canonical = inventory["canonical"]
    checks = [{"function_name": canonical, "observed_mode": mode, "body_index": 0}]
    bodies = [
        {
            "function_name": canonical,
            "source_relative_path": inventory["relative"],
            "source_sha256": inventory["sha256"],
            "first_line": line,
            "role": role,
        }
    ]
    if mode == "fail":
        checks[0]["body_index"] = None
        bodies = []
    expected_hits = [canonical] if mode == "stats" else []
    if (
        not _typed_equal(receipt.get("native_mode_checks"), checks)
        or not _typed_equal(receipt.get("body_entries"), bodies)
        or not _typed_equal(receipt.get("hits"), expected_hits)
    ):
        _refuse("receipt-mismatch", "dispatch evidence does not match sealed generation")


def validate_child_record(
    record_ref: Mapping,
    *,
    request: Mapping,
    binding: Mapping,
    wait_returncode: int,
    waited_child_pid: int,
    wait_owner_pid: int,
) -> Mapping:
    """Check the record against the request before anything is merged."""
    reason = "protocol-invalid"
    if record_ref.get("observed_selector") != request.get("selector"):
        raise ValueError(compatibility_diagnostic(reason, context={"detail": "selector mismatch"}))
    if record_ref.get("returncode") != wait_returncode:
        raise ValueError(compatibility_diagnostic(reason, context={"detail": "returncode mismatch"}))
    if type(waited_child_pid) is not int or waited_child_pid <= 0:
        raise ValueError(
            compatibility_diagnostic(reason, context={"detail": "child pid is not a positive int"})
        )
    if type(wait_owner_pid) is not int or wait_owner_pid <= 0:
        raise ValueError(
            compatibility_diagnostic(reason, context={"detail": "owner pid is not a positive int"})
        )
    if waited_child_pid == wait_owner_pid:
        raise ValueError(
            compatibility_diagnostic(reason, context={"detail": "child and owner pid are the same"})
        )
    return {
        "selector": record_ref["observed_selector"],
        "returncode": wait_returncode,
        "child_pid": waited_child_pid,
        "owner_pid": wait_owner_pid,
    }


def resolve_function_identity(function, *, inventory: Mapping) -> str:
    """Resolve an exact generated body using location, not the import alias."""
    if not inspect.isfunction(function):
        _refuse("unknown-function", "expected a Python function")
    code = function.__code__
    entry = inventory["bodies"].get(code.co_name)
    source = inventory["source"]
    if (
        entry is None
        or code.co_firstlineno != entry[0]
        or Path(code.co_filename) != source
        or source.resolve(strict=True) != source
        or hashlib.sha256(source.read_bytes()).hexdigest() != inventory["sha256"]
    ):
        _refuse("unknown-function", "function does not match the sealed generated body")
    return inventory["canonical"]


@contextmanager
def install_child_runtime(*, binding: Mapping, request: Mapping):
    """Expose the compatibility decorator only within the admitted child scope."""
    from mutmut.mutation import trampoline

    runtime = {
        "binding": binding,
        "request": request,
        "config": _native_configuration().config(),
        "native_mode_checks": [],
        "body_entries": [],
        "hits": [],
    }
    saved = trampoline.wrap_in_trampoline

    def decorator_factory(mutants_dict, is_classmethod=False):
        decorator = compat_wrap_in_trampoline(mutants_dict, is_classmethod=is_classmethod)
        return lambda function: decorator(function, runtime=runtime)

    trampoline.wrap_in_trampoline = decorator_factory
    try:
        yield runtime
    finally:
        trampoline.wrap_in_trampoline = saved


def compat_wrap_in_trampoline(mutants_dict, is_classmethod=False):
    """Route one admitted ordinary function with the one checked native mode."""
    if is_classmethod:
        _refuse("unsupported", "classmethod is not admitted")

    def decorator(function, *, runtime):
        if not inspect.isfunction(function) or any(
            check(function)
            for check in (
                inspect.iscoroutinefunction,
                inspect.isgeneratorfunction,
                inspect.isasyncgenfunction,
            )
        ):
            _refuse("unsupported", "not an ordinary function")

        @wraps(function)
        def wrapper(*args, **kwargs):
            from mutmut.core import MutmutProgrammaticFailException
            from mutmut.mutation.trampoline import get_mutant_under_test

            from code_forge._mutation_native_bootstrap import _check_preimport

            binding = runtime["binding"]
            inventory = binding["inventory"]
            request = runtime["request"]
            vendor = _native_configuration()
            retained = runtime["config"]
            # The native getter reloads from disk when its cache is cleared.
            if (
                retained is None
                or vendor._config is not retained
                or vendor.config() is not retained
                or not _check_preimport(request["effective_ref"])
            ):
                _refuse("config-mismatch", "dispatch")
            _observe_course_config(request)
            checks = runtime["native_mode_checks"]
            if len(checks) >= 32:
                _refuse("protocol-invalid", "dispatch limit exceeded")
            original_name = inventory["canonical"].rpartition(".")[2] + "__mutmut_orig"
            original = mutants_dict.get("_mutmut_orig")
            canonical = resolve_function_identity(original, inventory=inventory)
            runtime["observed_alias"] = original.__module__
            if original.__code__.co_name != original_name:
                _refuse("unknown-function", "original body is not bound to the original slot")
            mode = get_mutant_under_test()
            if (
                type(mode) is not str
                or mode != request["native_mode"]
                or _native_dependency_depth(recheck=True) != "-1"
            ):
                _refuse("native-mode-mismatch", "dispatch")
            check = {"function_name": canonical, "observed_mode": mode, "body_index": None}
            checks.append(check)
            if mode == "fail":
                raise MutmutProgrammaticFailException(
                    "Verifying setup. At least one test should fail if mutations cause errors."
                )
            if mode not in ("", "stats", inventory["key"]):
                _refuse("native-mode-mismatch", "key outside sealed inventory")
            selected = original
            if mode == inventory["key"]:
                body_name = mode.rpartition(".")[2]
                selected = mutants_dict.get(body_name)
                resolve_function_identity(selected, inventory=inventory)
                if selected.__code__.co_name != body_name:
                    _refuse("unknown-function", "mutant body is not bound to its key")
            line, role = inventory["bodies"][selected.__code__.co_name]
            entries = runtime["body_entries"]
            index = len(entries)

            def entered(frame, event, _argument):
                if event == "call" and frame.f_code is selected.__code__ and check["body_index"] is None:
                    entries.append(
                        {
                            "function_name": canonical,
                            "source_relative_path": inventory["relative"],
                            "source_sha256": inventory["sha256"],
                            "first_line": line,
                            "role": role,
                        }
                    )
                    check["body_index"] = index
                    if mode == "stats":
                        record_child_hit(canonical, runtime=runtime)

            if sys.getprofile() is not None:
                _refuse("unsupported", "dispatch already has a profile observer")
            sys.setprofile(entered)
            try:
                value = selected(*args, **kwargs)
            finally:
                sys.setprofile(None)
            if check["body_index"] is None:
                _refuse("protocol-invalid", "selected body was not entered")
            return value

        return wrapper

    return decorator


def _verify_native_operation_events(
    root, *, run, config_ref, generation_event_ref, invocation_refs, scheduler_refs
):
    """Check coordinator events against independently observed invocations and results."""
    config_event = _read_course_ref(root, config_ref)
    native_lease_ref = _config_event_lease(root, run)
    lease = _read_course_ref(root, native_lease_ref, canonical=False)
    remaining_bytes = lease["max_bytes"] - config_ref["bytes"] - generation_event_ref["bytes"]
    invocations = [_read_course_ref(root, ref) for ref in invocation_refs]
    submit = _read_course_ref(root, scheduler_refs[0], canonical=False)
    wait = _read_course_ref(root, scheduler_refs[1], canonical=False)
    if sum(row["phase"] == "scheduled" for row in invocations) != 1:
        _refuse("incomplete", "expected exactly one scheduled invocation")
    next_sequence = 2
    refs = []

    def read_event(kind, phase, invocation, payload):
        nonlocal next_sequence, remaining_bytes
        sequence = next_sequence
        next_sequence += 1
        name = _course_event_name("native", sequence)
        ref = _ref_for_course_artifact(root, name)
        remaining_bytes -= ref["bytes"]
        if sequence >= lease["max_events"] or remaining_bytes < 0 or ref["bytes"] > _RECORD_LIMIT:
            _refuse("limit-exceeded", "native event stream exceeds its lease")
        event = _read_course_ref(root, ref)
        producer = f"pytest-{invocation['invocation_slot']:02d}"
        expected = _native_event_body(
            config_event,
            kind=kind,
            phase=phase,
            producer=producer,
            sequence=sequence,
            payload=payload,
        )
        if not _typed_equal(event, expected):
            _refuse("incomplete", "native operation or scheduler event differs")
        refs.append(ref)
        return ref

    for row in sorted(invocations, key=lambda item: item["invocation_slot"]):
        if not _typed_equal(row.get("generation_event_ref"), generation_event_ref):
            _refuse("incomplete", "pytest invocation differs from coordinator generation")
        start_ref = row.get("native_start_ref")
        expected_name = _course_event_name("native", next_sequence)
        start = _read_course_ref(root, start_ref, name=expected_name, cap=_RECORD_LIMIT)
        phase = row["phase"]
        if phase == "scheduled":
            if not _native_submit_arguments_valid(submit) or not _typed_equal(
                submit["pytest_producer_lease_ref"], row["pytest_lease_ref"]
            ):
                _refuse("incomplete", "native submit arguments differ from pytest lease")
            read_event("native-submit", phase, row, submit)
            read_event(
                "native-result",
                phase,
                row,
                {
                    "submit_ref": start_ref,
                    "mutant_name": wait["mutant_name"],
                    "exit_code": wait["exit_code"],
                },
            )
            continue
        phase = "forced-fail" if phase == "fail" else phase
        tests = start.get("payload", {}).get("tests")
        if (
            (phase in {"forced-fail", "list-all"} and tests is not None)
            or (phase == "clean" and tests is None)
            or (
                tests is not None
                and (type(tests) is not list or not _typed_equal(_operation_tests(tests), tests))
            )
        ):
            _refuse("incomplete", "invalid native operation test selection")
        read_event(
            "native-operation-start",
            phase,
            row,
            {
                "operation": phase,
                "tests": tests,
                "pytest_producer_lease_ref": row["pytest_lease_ref"],
            },
        )
        result = (
            {"kind": "list-all", "ids": sorted(row["collected"])}
            if phase == "list-all"
            else {"kind": "exit-code", "return_code": row["pytest_return"]}
        )
        read_event("native-operation-end", phase, row, {"start_ref": start_ref, "result": result})
    return refs


def _verify_generation_event(root, *, config_event_ref, seal):
    config = _read_course_ref(root, config_event_ref, cap=_RECORD_LIMIT)
    event_ref = _ref_for_course_artifact(root, _course_event_name("native", 1))
    inventory_ref = _ref_for_course_artifact(root, "generation-inventory_ref-child-000000.json")
    event = _read_course_ref(root, event_ref, cap=_RECORD_LIMIT)
    inventory = _read_course_ref(root, inventory_ref)
    expected = _native_event_body(
        config,
        kind="generation-sealed",
        phase="native",
        producer=None,
        sequence=1,
        payload={
            "config_admission_ref": seal["config_admission_ref"],
            "inventory_ref": inventory_ref,
            "initial_meta_ref": seal["initial_meta_ref"],
            "spans_ref": seal["spans_ref"],
        },
    )
    if not _typed_equal(event, expected) or not _typed_equal(inventory, seal["inventory"]):
        _refuse("incomplete", "coordinator generation event differs from sealed artifacts")
    return event_ref, [inventory_ref, seal["initial_meta_ref"], seal["spans_ref"], seal["generated_ref"]]


def _verify_native_child_course(*, descriptor, evidence_root: Path) -> dict:
    """Reconcile each waited native child and the real schedule, not the full course."""
    run = _descriptor_shape(descriptor)
    [target] = [row for row in run["declaration"]["tests"] if row["role"] == "target"]
    [node, request_id] = [target[key] for key in ("nodeid", "request_id")]
    wanted_digest = run["requested_settings_digest"]
    receipts = {}
    receipt_refs = {}
    event_refs = []
    config_event_ref = None
    seal_ref = None
    count = _child_count(run)
    pending = {}
    for slot, ordinal in ((s, o) for s in range(32) for o in range(count)):
        producer = _child_producer(slot, ordinal)
        name = f"request-consumed-{producer}-child-000000.json"
        try:
            raw = _read_course_artifact(evidence_root, name)
        except FileNotFoundError:
            continue
        row = json.loads(raw)
        if _json_bytes(row) + b"\n" != raw:
            _refuse("incomplete", "consumption encoding differs")
        receipt = _read_course_ref(
            evidence_root, row["receipt_ref"], name=f"child-complete-{producer}-child-000000.json"
        )
        request_ref = row["request_descriptor_ref"]
        request_name = _request_artifact_name(request_id, slot, ordinal)
        req = _decode_native_request(
            evidence_root,
            _read_course_ref(evidence_root, request_ref, name=request_name),
            name=request_name,
        )
        mode = req["native_mode"]
        if (
            type(mode) is not str
            or mode in receipts
            or req.get("launcher") != run["launcher"]
            or req.get("phase_kind") != "child"
            or not _typed_equal(req.get("producer_registry_ref"), run["producer_registry_ref"])
            or req.get("child_producer_id") != producer
            or receipt.get("request_descriptor_ref") != request_ref
            or row.get("generation_seal_ref") != req.get("generation_seal_ref")
            or any(
                not _typed_equal(record.get(field), expected)
                for record in (req, row, receipt)
                for field, expected in (
                    ("run_id", run["run_id"]),
                    ("invocation_slot", slot),
                    ("nodeid", node),
                    ("request_id", request_id),
                    ("requested_settings_digest", wanted_digest),
                )
            )
        ):
            _refuse("incomplete", "waited child provenance is inconsistent")
        if (
            not isinstance(req.get("effective_ref"), dict)
            or not isinstance(receipt.get("config_readback"), dict)
            or set(receipt["config_readback"])
            != (_CONFIG_FIELDS_310 if run["native_pin"] == _NATIVE_PIN_310 else _CONFIG_FIELDS)
            or not _typed_equal(receipt["config_readback"], req["effective_ref"]["snapshot"]["fields"])
            or hashlib.sha256(_json_bytes({"fields": receipt["config_readback"]}) + b"\n").hexdigest()
            != req["effective_ref"]["digest"]
            or any(
                not _typed_equal(receipt["config_readback"].get(key), value)
                for key, value in run["requested_settings"].items()
            )
        ):
            _refuse("incomplete", "effective child readback differs")
        if (
            row.get("kind") != "request-consumed"
            or receipt.get("kind") != "child-complete"
            or row.get("producer_id") != producer
            or receipt.get("producer_id") != producer
            or not _typed_equal(receipt.get("producer_pid"), row.get("pid"))
            or not _typed_equal(receipt.get("observed_parent_pid"), row.get("owner_pid"))
            or not _typed_equal(receipt.get("producer_ppid"), row.get("owner_pid"))
            or receipt.get("observed_native_mode_pre_import") != mode
            or receipt.get("observed_native_mode_at_completion") != mode
            or receipt.get("bootstrap_complete") is not True
            or not _typed_equal(row.get("hits"), receipt.get("hits"))
            or not _typed_equal(
                row.get("recorder_calls"), len(receipt["hits"]) if ordinal == count - 1 else 0
            )
        ):
            _refuse("incomplete", "consumed receipt differs from real wait or hit evidence")
        bound_run, effective, effective_digest = _load_course_config(evidence_root, req)
        vendor = _native_configuration()
        decoded = _decode_snapshot_fields(effective, vendor, bound_run)
        projected_readback = {
            name: value.value if name in _ENUM_FIELDS else _serializable(value)
            for name, value in decoded.items()
        }
        if (
            not _typed_equal(bound_run, run)
            or not _typed_equal(receipt.get("config_readback"), projected_readback)
            or receipt.get("effective_config_digest") != effective_digest
            or receipt.get("config_admission_ref") != req.get("config_admission_ref")
            or row.get("effective_config_digest") != effective_digest
            or row.get("config_admission_ref") != req.get("config_admission_ref")
        ):
            _refuse("incomplete", "consumed receipt is not bound to admitted Config")
        validate_child_record(
            receipt,
            request={"selector": mode},
            binding=run,
            wait_returncode=row["returncode"],
            waited_child_pid=row["pid"],
            wait_owner_pid=row["owner_pid"],
        )
        if config_event_ref is None:
            admission = _read_course_ref(evidence_root, req["config_admission_ref"])
            config_event_ref = _verify_config_event(evidence_root, run, admission)
        if seal_ref is None:
            seal_ref = req["generation_seal_ref"]
        if req["generation_seal_ref"] != seal_ref:
            _refuse("incomplete", "native children do not share one generation")
        seal = _check_generation_seal(evidence_root, req, seal_ref)
        _validate_dispatch_observations(receipt, req)
        if receipt.get("observed_alias") != target["import_alias"]:
            _refuse("protocol-invalid", "native child alias differs from declaration")
        event_ref = _verify_child_event(evidence_root, req, receipt, run=run)
        request = {"request_id": request_id, "nodeid": node, "request_descriptor_ref": request_ref}
        merged = mode == "stats" and ordinal == count - 1
        wait = {
            "request_id": request_id,
            "nodeid": node,
            "completion_ref": row["receipt_ref"],
            "wait_returncode": row["returncode"],
            "waited_child_pid": row["pid"],
            "wait_owner_pid": row["owner_pid"],
            "state": "merged" if merged else "validated-no-stats",
            "merged_hits": row["hits"] if merged else [],
        }
        artifacts = (_file_ref(name, raw), request_ref, row["receipt_ref"])
        values = pending.setdefault(slot, [])
        if len(values) != ordinal or any(
            prior[0] != mode
            or prior[1]["owner_pid"] != row["owner_pid"]
            or prior[1]["pid"] == row["pid"]
            or not _typed_equal(prior[1]["hits"], row["hits"])
            or not _typed_equal(prior[2]["value"], receipt["value"])
            or prior[2]["outcome"] != receipt["outcome"]
            for prior in values
        ):
            _refuse("incomplete", "sequential child wait differs from its own invocation")
        values.append((mode, row, receipt, request, wait, artifacts, event_ref))
        if ordinal != count - 1:
            continue
        invocation_name = f"native-invocation-child-{slot:06d}.json"
        invocation_ref = _file_ref(
            invocation_name, _read_course_artifact(evidence_root, invocation_name)
        )
        invocation = _read_course_ref(evidence_root, invocation_ref)
        phase = {"stats": "stats", "": "clean", "fail": "fail"}.get(mode, "scheduled")
        if (
            invocation.get("run_id") != run["run_id"]
            or not _typed_equal(invocation.get("invocation_slot"), slot)
            or not _typed_equal(invocation.get("pytest_lease_ref"), req["pytest_producer_lease_ref"])
            or not _typed_equal(invocation.get("pytest_pid"), row["owner_pid"])
            or invocation.get("phase") != phase
            or not _pytest_invocation_matches(
                invocation,
                nodeid=node,
                receipt_ref=values[0][1]["receipt_ref"],
                request=[value[3] for value in values],
                wait=[value[4] for value in values],
                target_outcome="failed" if phase in ("fail", "scheduled") else "passed",
                concurrent=_concurrent_children(run["declaration"]),
            )
        ):
            _refuse("incomplete", "native pytest invocation differs from waited child")
        receipts[mode] = (values[0][2], req["pytest_producer_lease_ref"], slot)
        receipt_refs[mode] = (*[ref for value in values for ref in value[5]], invocation_ref)
        event_refs.append([value[6] for value in values])
        del pending[slot]
    if pending:
        _refuse("incomplete", "sequential child wait is missing")
    if seal_ref is None:
        _refuse("incomplete", "no waited native children")
    key = seal["inventory"]["key"]
    if set(receipts) != {"stats", "", "fail", key}:
        _refuse("incomplete", "stats, clean, fail and scheduled child must each be consumed once")
    for mode, (receipt, _, _) in receipts.items():
        value = receipt.get("value")
        outcome = [receipt.get(field) for field in ("outcome", "exception_type", "returncode")]
        if mode == "fail":
            valid = value is None and _typed_equal(
                outcome, ["forced-fail", "MutmutProgrammaticFailException", 1]
            )
        else:
            valid = type(value) is int and _typed_equal(outcome, ["returned", None, 0])
        if not valid:
            _refuse("incomplete", "native child did not complete the required execution mode")
    facts = _native_call_facts(evidence_root, run_id=run["run_id"], key=key, exit_code=1, target=target)
    if facts is None or facts["lease_ref"] != receipts[key][1] or facts["slot"] != receipts[key][2]:
        _refuse("incomplete", "native scheduler and actual assertion do not match the waited child")
    scheduler_refs = _registered_scheduler_refs(
        evidence_root, run=run, facts=facts, invocation_ref=receipt_refs[key][-1], seal=seal
    )
    generation_event_ref, generation_refs = _verify_generation_event(
        evidence_root, config_event_ref=config_event_ref, seal=seal
    )
    list_refs = _list_all_records(evidence_root, run)
    native_event_refs = _verify_native_operation_events(
        evidence_root,
        run=run,
        config_ref=config_event_ref,
        generation_event_ref=generation_event_ref,
        invocation_refs=[
            *(refs[-1] for refs in receipt_refs.values()),
            *(ref for ref in list_refs if ref["name"].startswith("native-invocation-")),
        ],
        scheduler_refs=scheduler_refs,
    )
    native_opening_refs = []
    for ref, child_ref in [
        *(
            (refs[-1], event_ref)
            for refs, event_ref in zip(receipt_refs.values(), event_refs, strict=True)
        ),
        *((ref, None) for ref in list_refs if ref["name"].startswith("native-invocation-")),
    ]:
        native_opening_refs.extend(
            _verify_pytest_stream(
                evidence_root,
                run=run,
                run_ref=admission["run_descriptor_ref"],
                config_ref=req["config_admission_ref"],
                row=_read_course_ref(evidence_root, ref),
                child_ref=child_ref,
            )
        )
    return {
        "status": "native-child-provenance-verified",
        "run_id": run["run_id"],
        "key": key,
        "receipt_refs": receipt_refs,
        "event_refs": sorted(
            [
                *(ref for group in event_refs for ref in group),
                config_event_ref,
                generation_event_ref,
                *native_event_refs,
                *native_opening_refs,
            ],
            key=lambda ref: ref["name"],
        ),
        "generation_refs": [seal_ref, *generation_refs],
        "scheduler_refs": scheduler_refs,
        "list_refs": list_refs,
    }


def _ref_for_course_artifact(root, name):
    return _file_ref(name, _read_course_artifact(root, name))


def _registered_scheduler_refs(root, *, run, facts, invocation_ref, seal):
    """Require the normal native driver to commit this exact observed result."""
    sequence = facts["sequence"]
    names = (
        facts["submit_ref"],
        f"native-result-child-{sequence:06d}.json",
        f"native-registration-child-{sequence:06d}.json",
        f"native-registered-meta-child-{sequence:06d}.json",
    )
    refs = [_ref_for_course_artifact(root, name) for name in names]
    submit, result, registration, meta = [
        _read_course_ref(root, ref, canonical=index == 2) for index, ref in enumerate(refs)
    ]
    key = seal["inventory"]["key"]
    duration = registration.get("duration")
    if (
        type(duration) is not float
        or not math.isfinite(duration)
        or duration < 0
        or not _typed_equal(
            registration,
            {
                "kind": "native-driver-registration",
                "run_id": run["run_id"],
                "mutant_name": key,
                "duration": duration,
                "exit_code": facts["exit_code"],
                "pytest_lease_ref": facts["lease_ref"],
                "submit_ref": refs[0],
                "wait_ref": refs[1],
                "invocation_ref": invocation_ref,
                "terminal_meta_ref": refs[3],
            },
        )
        or submit.get("mutant_name") != key
        or not _typed_equal(
            result,
            {
                "submit_ref": refs[0]["name"],
                "submit_artifact": refs[0],
                "run_id": run["run_id"],
                "pytest_producer_lease_ref": facts["lease_ref"],
                "mutant_name": key,
                "exit_code": facts["exit_code"],
                "duration": duration,
                "verdict": "failed",
            },
        )
        or not _typed_equal(meta.get("exit_code_by_key"), {key: facts["exit_code"]})
        or not _typed_equal(meta.get("durations_by_key"), {key: duration})
        or not _typed_equal(
            meta.get("hash_by_function_name"), seal["inventory"]["native_function_hashes"]
        )
    ):
        _refuse("incomplete", "native driver registration differs from waited dispatch")
    return refs


def _declared_collection_matches(observed, expected):
    """Require every expected node exactly once; order is pytest's observation."""
    return len(observed) == len(expected) and set(observed) == set(expected)


def _baseline_invocation_matches(
    invocation, *, nodeid, receipt_ref, request_ref, waited, extras=(), concurrent=False
):
    """Match an ordinary baseline to every expected wait and pytest report."""
    pairs = [(receipt_ref, request_ref, waited), *extras]
    return invocation.get("phase") == "baseline" and _pytest_invocation_matches(
        invocation,
        nodeid=nodeid,
        receipt_ref=receipt_ref,
        target_outcome="passed",
        concurrent=concurrent,
        request=[
            {"request_id": row["request_id"], "nodeid": nodeid, "request_descriptor_ref": req}
            for _, req, row in pairs
        ],
        wait=[
            {
                "request_id": row["request_id"],
                "nodeid": nodeid,
                "completion_ref": ref,
                "wait_returncode": row["wait_returncode"],
                "waited_child_pid": row["waited_child_pid"],
                "wait_owner_pid": row["wait_owner_pid"],
                "state": "validated-no-stats",
                "merged_hits": [],
            }
            for ref, _, row in pairs
        ],
    )


def _pytest_invocation_matches(
    invocation, *, nodeid, receipt_ref, target_outcome, request, wait, concurrent=False
):
    """Match collection and actual phases; a target failure may stop the run."""
    from code_forge._mutation_native_pytest import _invocation_events_match

    exit_code = 1 if target_outcome == "failed" else 0
    nodes = invocation.get("collected")
    if (
        not isinstance(nodes, list)
        or not all(isinstance(node, str) for node in nodes)
        or len(set(nodes)) != len(nodes)
        or nodeid not in nodes
        or not _typed_equal(invocation.get("session_exitstatus"), exit_code)
        or not _typed_equal(invocation.get("pytest_return"), exit_code)
    ):
        return False
    reports = invocation.get("reports")
    if not isinstance(reports, list) or not all(isinstance(row, dict) for row in reports):
        return False
    expected_calls = []
    index = 0
    target_seen = False
    for node in nodes:
        if index == len(reports) and target_seen and target_outcome == "failed":
            break
        # A deliberately skipped setup does not enter the call hook.
        if reports[index : index + 2] == [
            {"nodeid": node, "when": "setup", "outcome": "skipped"},
            {"nodeid": node, "when": "teardown", "outcome": "passed"},
        ]:
            if node == nodeid:
                return False
            index += 2
            continue
        chunk = reports[index : index + 3]
        if len(chunk) != 3 or chunk[1].get("outcome") not in (
            (target_outcome,) if node == nodeid else ("passed", "skipped")
        ):
            return False
        if chunk != [
            {"nodeid": node, "when": "setup", "outcome": "passed"},
            {"nodeid": node, "when": "call", "outcome": chunk[1]["outcome"]},
            {"nodeid": node, "when": "teardown", "outcome": "passed"},
        ]:
            return False
        expected_calls.append({"nodeid": node, "receipt_ref": receipt_ref if node == nodeid else None})
        index += 3
        target_seen |= node == nodeid
        if node == nodeid and target_outcome == "failed" and index != len(reports):
            return False
    return (
        target_seen
        and index == len(reports)
        and _typed_equal(invocation.get("calls"), expected_calls)
        and _invocation_events_match(invocation, request=request, wait=wait, concurrent=concurrent)
    )


def _list_all_records(root, run):
    """Reopen each advertised list-only operation without inventing a child."""
    registry = _read_course_ref(root, run["producer_registry_ref"], canonical=False)
    refs = []
    for slot in range(32):
        name = f"native-list-start-child-{slot:06d}.json"
        try:
            raw = _read_course_artifact(root, name)
        except FileNotFoundError:
            continue
        start_ref = _file_ref(name, raw)
        start = _read_course_ref(root, start_ref)
        end_name = f"native-list-end-child-{slot:06d}.json"
        end_ref = _file_ref(end_name, _read_course_artifact(root, end_name))
        end = _read_course_ref(root, end_ref)
        lease_ref = start.get("pytest_lease_ref")
        lease = _read_course_ref(root, lease_ref, name=f"lease-pytest-{slot:02d}.json", canonical=False)
        result = end.get("result")
        if (
            start.get("run_id") != run["run_id"]
            or end.get("run_id") != run["run_id"]
            or not _typed_equal(start.get("invocation_slot"), slot)
            or end.get("start_ref") != start_ref
            or not isinstance(result, dict)
            or set(result) != {"kind", "ids"}
            or result["kind"] != "list-all"
            or lease_ref not in registry["leases"]
            or lease.get("role") != "pytest"
            or lease.get("run_id") != run["run_id"]
            or not _typed_equal(lease.get("slot"), slot)
        ):
            _refuse("incomplete", "native list operation does not match its lease")
        invocation_ref = end.get("invocation_ref")
        invocation = _read_course_ref(
            root, invocation_ref, name=f"native-invocation-child-{slot:06d}.json"
        )
        if not _list_invocation_matches(invocation, start, result["ids"]):
            _refuse("incomplete", "native list result differs from pytest collection")
        refs.extend((start_ref, end_ref, invocation_ref))
    return refs


def _list_invocation_matches(invocation, start, ids):
    from code_forge._mutation_native_pytest import _invocation_events_match

    selected = invocation.get("collected")
    deselected = invocation.get("deselected")
    if any(
        not isinstance(nodes, list)
        or len(nodes) > 32
        or not all(isinstance(node, str) and node for node in nodes)
        or len(set(nodes)) != len(nodes)
        for nodes in (selected, deselected)
    ):
        return False
    return (
        invocation.get("run_id") == start["run_id"]
        and _typed_equal(invocation.get("invocation_slot"), start["invocation_slot"])
        and _typed_equal(invocation.get("pytest_lease_ref"), start["pytest_lease_ref"])
        and invocation.get("phase") == "list-all"
        and invocation.get("collect_only") is True
        and invocation.get("calls") == []
        and invocation.get("reports") == []
        and len(selected) + len(deselected) <= 32
        and set(selected).isdisjoint(deselected)
        and _typed_equal(ids, sorted(selected))
        and _typed_equal(invocation.get("session_exitstatus"), 0)
        and _typed_equal(invocation.get("pytest_return"), 0)
        and _invocation_events_match(invocation)
    )


_OWNER_CLEANUP_NAME = "owner-cleanup-child-000000.json"
_OWNER_STATS_NAME = "owner-native-stats-child-000000.json"


def _legacy_cleanup(result, phase, *, slot=None):
    """Project the actual process-owner report without retaining command output."""
    owner = result.ownership
    return {
        "phase": phase,
        "slot": slot,
        "exit_code": result.returncode,
        "owner_pid": owner.get("owner_pid"),
        "owner_start_ticks": owner.get("owner_start_ticks"),
        "cleanup_complete": owner.get("cleanup_complete"),
        "timed_out": owner.get("timed_out"),
        "cancelled": owner.get("cancelled"),
        "remaining": sum(row.get("remaining") is not False for row in owner["owned"]),
        "observed_processes": len(owner["owned"]),
    }


def _verify_cleanup_commands(commands, launcher, baseline_slots, *, failed_native=False):
    if failed_native and launcher not in {"legacy-direct", "legacy-detached", "registered"}:
        _refuse("cleanup-incomplete", "native refusal cleanup requires an admitted owner")
    route = [("baseline", slot) for slot in baseline_slots] + [("native", None)]
    if launcher != "registered" and not failed_native:
        route.append(("results", None))
    if not isinstance(commands, list) or len(commands) != len(route):
        _refuse("cleanup-incomplete", "owner commands are missing or duplicated")
    for row, (phase, slot) in zip(commands, route, strict=True):
        if not isinstance(row, dict):
            _refuse("cleanup-incomplete", "invalid owner command record")
        exit_code = 0
        if failed_native and phase == "native":
            exit_code = row.get("exit_code")
            # Native may exit 0 while its observed pytest outcome still
            # makes the course incomplete. Preserve the real exit code.
            if type(exit_code) is not int:
                _refuse("cleanup-incomplete", "native refusal exit code was not observed")
        common = {"phase": phase, "slot": slot, "exit_code": exit_code, "timed_out": False}
        if launcher == "registered":
            if (
                type(row.get("payload_pid")) is not int
                or row["payload_pid"] <= 0
                or not _typed_equal(
                    row,
                    {
                        **common,
                        "payload_pid": row["payload_pid"],
                        "placement_verified": True,
                        "cgroup_removed": True,
                        "owner_thread_joined": True,
                    },
                )
            ):
                _refuse("cleanup-incomplete", "sandbox owner did not confirm teardown")
        else:
            fields = ("owner_pid", "owner_start_ticks", "observed_processes")
            if any(
                type(row.get(field)) is not int or row[field] <= 0 for field in fields
            ) or not _typed_equal(
                row,
                {
                    **common,
                    **{field: row[field] for field in fields},
                    "cleanup_complete": True,
                    "cancelled": False,
                    "remaining": 0,
                },
            ):
                _refuse("cleanup-incomplete", "process owner did not confirm teardown")


def _publish_outer_cleanup(evidence_root, *, launcher, baseline_slots, commands, mutants_root):
    """Publish host-side evidence only after the existing owners have returned."""
    failed_native = mutants_root is None
    _verify_cleanup_commands(commands, launcher, baseline_slots, failed_native=failed_native)
    descriptor_name = f"descriptor-native-{launcher}.json"
    descriptor = _read_course_artifact(evidence_root, descriptor_name, cap=524288)
    run = _descriptor_shape(json.loads(descriptor))
    if run["launcher"] != launcher:
        _refuse("cleanup-incomplete", "owner launcher differs from descriptor")
    stats_ref = None
    if not failed_native:
        stats = _read_course_artifact(mutants_root, "mutmut-stats.json")
        _publish_record(evidence_root, stats, {"owner_id": "owner-native-stats", "sequence": 0})
        stats_ref = _file_ref(_OWNER_STATS_NAME, stats)
    row = {
        "kind": "owner-cleanup",
        "run_id": run["run_id"],
        "launcher": launcher,
        "registry_ref": run["producer_registry_ref"],
        "descriptor_ref": _file_ref(descriptor_name, descriptor),
        "stats_ref": stats_ref,
        "commands": commands,
    }
    raw = _json_bytes(row) + b"\n"
    _publish_record(evidence_root, raw, {"owner_id": "owner-cleanup", "sequence": 0})
    return _file_ref(_OWNER_CLEANUP_NAME, raw)


def _check_outer_cleanup(root, *, run, launcher, baseline_slots, descriptor_ref):
    receipt_ref = _ref_for_course_artifact(root, _OWNER_CLEANUP_NAME)
    receipt = _read_course_ref(root, receipt_ref)
    _verify_cleanup_commands(receipt.get("commands"), launcher, baseline_slots)
    stats_ref = receipt.get("stats_ref")
    if not _typed_equal(
        receipt,
        {
            "kind": "owner-cleanup",
            "run_id": run["run_id"],
            "launcher": launcher,
            "registry_ref": run["producer_registry_ref"],
            "descriptor_ref": descriptor_ref,
            "stats_ref": stats_ref,
            "commands": receipt["commands"],
        },
    ):
        _refuse("cleanup-incomplete", "owner cleanup does not belong to this descriptor")
    stats = _read_course_ref(root, stats_ref, name=_OWNER_STATS_NAME, canonical=False)
    return receipt_ref, stats_ref, stats


def _unused_course_leases(root, run, refs):
    """Account for every reserved lease; unused pytest slots have no use marker."""
    registry = _read_course_ref(
        root, run["producer_registry_ref"], canonical=False, name="registry.json"
    )
    expected = (
        ["outer", "native"]
        + [f"pytest-{i:02d}" for i in range(32)]
        + [_child_producer(i, ordinal) for ordinal in range(_child_count(run)) for i in range(32)]
    )
    if (
        not _typed_equal(registry.get("version"), 1)
        or registry.get("run_id") != run["run_id"]
        or not isinstance(registry.get("leases"), list)
        or len(registry["leases"]) != len(expected)
    ):
        _refuse("incomplete", "departure registry differs")
    leases = {}
    for producer, ref in zip(expected, registry["leases"], strict=True):
        lease = _read_course_ref(root, ref, name=f"lease-{producer}.json", canonical=False)
        role, _, slot = producer.partition("-")
        actual_slot = int(slot) if slot else None
        if role == "child":
            actual_slot %= 32
        owner = {"outer": None, "native": "outer", "pytest": "outer"}.get(
            role, f"pytest-{actual_slot or 0:02d}"
        )
        if (
            lease.get("producer_id") != producer
            or lease.get("role") != role
            or lease.get("run_id") != run["run_id"]
            or not _typed_equal(lease.get("slot"), actual_slot)
            or lease.get("owner_producer_id") != owner
        ):
            _refuse("incomplete", "departure lease identity differs")
        leases[producer] = ref

    used = {"outer", "native"}
    markers = set()
    for ref in refs:
        name = ref["name"]
        if name.startswith(("native-invocation-", "baseline-invocation-", "child-complete-")):
            row = _read_course_ref(root, ref)
            slot = row["invocation_slot"]
            producer = f"pytest-{slot:02d}"
            if name.startswith("child-complete-"):
                used.add(row["producer_id"])
                continue
            if producer in used or not _typed_equal(row.get("pytest_lease_ref"), leases.get(producer)):
                _refuse("incomplete", "departure invocation lease is duplicate or unregistered")
            used.add(producer)
            if name.startswith("native-invocation-"):
                marker = leases[producer]["name"] + ".consumed"
                raw = _read_course_artifact(root, marker)
                observed = json.loads(raw)
                if (
                    not isinstance(observed, dict)
                    or observed.get("run_id") != run["run_id"]
                    or not _typed_equal(observed.get("slot"), slot)
                    or not _typed_equal(observed.get("pid"), row.get("pytest_pid"))
                ):
                    _refuse("incomplete", "reserved pytest use marker differs from invocation")
                markers.add(marker)
    with os.scandir(root) as entries:
        for entry in entries:
            if (
                entry.name.startswith("lease-")
                and entry.name.endswith(".consumed")
                and entry.name not in markers
            ):
                _refuse("incomplete", "unexpected use of reserved pytest slot")
    return [ref for producer, ref in leases.items() if producer not in used]


def _reconcile_departed_native_children(evidence_root: Path, *, launcher, baseline_slots):
    """Reconcile exact child evidence only after the caller's process owner returns."""
    name = f"descriptor-native-{launcher}.json"
    descriptor_raw = _read_course_artifact(evidence_root, name, cap=524288)
    run = _descriptor_shape(json.loads(descriptor_raw))
    if run["launcher"] != launcher:
        _refuse("incomplete", "departure descriptor launcher differs")
    cleanup_ref, stats_ref, stats = _check_outer_cleanup(
        evidence_root,
        run=run,
        launcher=launcher,
        baseline_slots=baseline_slots,
        descriptor_ref=_file_ref(name, descriptor_raw),
    )
    native = _verify_native_child_course(descriptor=run, evidence_root=evidence_root)
    [target] = [row for row in run["declaration"]["tests"] if row["role"] == "target"]
    refs = [ref for phase_refs in native["receipt_refs"].values() for ref in phase_refs]
    refs.extend(native["scheduler_refs"])
    refs.extend(native["event_refs"])
    refs.extend(native["generation_refs"])
    if not baseline_slots:
        _refuse("incomplete", "process owner recorded no successful baseline")
    for slot in baseline_slots:
        verify_name = f"baseline-verified-{slot:02d}-child-000000.json"
        verified_raw = _read_course_artifact(evidence_root, verify_name)
        verified_ref = _file_ref(verify_name, verified_raw)
        verified = _read_course_ref(evidence_root, verified_ref)
        child_name = f"child-{slot:02d}"
        child_ref = verified["receipt_ref"]
        child = _read_course_ref(
            evidence_root, child_ref, name=f"child-complete-{child_name}-child-000000.json"
        )
        request_ref = child["request_descriptor_ref"]
        request_name = f"request-{target['request_id']}-slot-{slot:02d}-child-000000.json"
        request = _decode_baseline_request(
            evidence_root,
            _read_course_ref(evidence_root, request_ref, name=request_name),
            name=request_name,
        )
        if (
            any(
                not _typed_equal(row.get(key), value)
                for row in (verified, child, request)
                for key, value in (
                    ("run_id", run["run_id"]),
                    ("invocation_slot", slot),
                    ("nodeid", target["nodeid"]),
                    ("request_id", target["request_id"]),
                )
            )
            or request.get("phase_kind") != "baseline-child"
            or request.get("target_sha256") != target["target_sha256"]
            or request.get("requested_settings_digest") != run["requested_settings_digest"]
            or child.get("requested_settings_digest") != run["requested_settings_digest"]
            or child.get("kind") != "child-complete"
            or child.get("phase_kind") != "baseline"
            or child.get("producer_id") != child_name
            or child.get("effective_config_digest") is not None
            or child.get("native_mode_checks") != []
            or child.get("hits") != []
            or type(child.get("value")) is not int
            or not _typed_equal(child.get("returncode"), 0)
            or not _typed_equal(verified.get("wait_returncode"), 0)
            or not _typed_equal(child.get("producer_pid"), verified.get("waited_child_pid"))
            or not _typed_equal(child.get("producer_ppid"), verified.get("wait_owner_pid"))
            or not _typed_equal(child.get("observed_parent_pid"), verified.get("wait_owner_pid"))
        ):
            _refuse("incomplete", "waited baseline differs from owner record")
        invocation_ref = verified.get("invocation_ref")
        invocation = _read_course_ref(
            evidence_root, invocation_ref, name=f"baseline-invocation-{slot:02d}-child-000000.json"
        )
        extra_waits = verified.get("sequential_waits", [])
        if type(extra_waits) is not list or len(extra_waits) != _child_count(run) - 1:
            _refuse("incomplete", "baseline sequential wait is missing")
        extras, extra_refs, extra_events = [], [], []
        for ordinal, extra in enumerate(extra_waits, start=1):
            second_producer = _child_producer(slot, ordinal)
            second_ref = extra["receipt_ref"]
            second = _read_course_ref(
                evidence_root, second_ref, name=f"child-complete-{second_producer}-child-000000.json"
            )
            second_req_ref = second["request_descriptor_ref"]
            second_name = _request_artifact_name(target["request_id"], slot, ordinal)
            second_req = _decode_baseline_request(
                evidence_root,
                _read_course_ref(evidence_root, second_req_ref, name=second_name),
                name=second_name,
            )
            identity_except_child = {"child_producer_id", "child_producer_lease_ref"}
            if (
                not _typed_equal(
                    {k: v for k, v in second_req.items() if k not in identity_except_child},
                    {k: v for k, v in request.items() if k not in identity_except_child},
                )
                or not _typed_equal(
                    second,
                    {
                        **child,
                        "producer_id": second_producer,
                        "producer_pid": extra["waited_child_pid"],
                        "request_descriptor_ref": second_req_ref,
                    },
                )
                or second["producer_pid"] == child["producer_pid"]
                or not _typed_equal(
                    extra,
                    {
                        "request_id": target["request_id"],
                        "waited_child_pid": second["producer_pid"],
                        "wait_owner_pid": verified["wait_owner_pid"],
                        "wait_returncode": 0,
                        "receipt_ref": second_ref,
                    },
                )
            ):
                _refuse("incomplete", "baseline sequential child does not match its wait")
            extra_event = _verify_child_event(evidence_root, second_req, second)
            extras.append((second_ref, second_req_ref, extra))
            extra_refs.extend((second_ref, second_req_ref, extra_event))
            extra_events.append(extra_event)
        if (
            invocation.get("run_id") != run["run_id"]
            or not _typed_equal(invocation.get("invocation_slot"), slot)
            or not _typed_equal(invocation.get("pytest_lease_ref"), request["pytest_producer_lease_ref"])
            or not _typed_equal(invocation.get("pytest_pid"), verified["wait_owner_pid"])
            or not _baseline_invocation_matches(
                invocation,
                nodeid=target["nodeid"],
                receipt_ref=child_ref,
                request_ref=request_ref,
                waited=verified,
                extras=extras,
                concurrent=_concurrent_children(run["declaration"]),
            )
        ):
            _refuse("incomplete", "ordinary pytest invocation differs from owner record")
        baseline_name = f"descriptor-baseline-{slot:02d}-child-000000.json"
        baseline_ref = _ref_for_course_artifact(evidence_root, baseline_name)
        baseline = _read_course_ref(evidence_root, baseline_ref)
        if (
            baseline.get("run_id") != run["run_id"]
            or baseline.get("phase_kind") != "baseline"
            or baseline.get("launcher") != run["launcher"]
            or not _typed_equal(baseline.get("producer_registry_ref"), run["producer_registry_ref"])
            or not _typed_equal(
                baseline.get("baseline_pytest_producer_lease_ref"), request["pytest_producer_lease_ref"]
            )
            or any(
                not _typed_equal(_baseline_contract(baseline).get(key), request[key])
                for key in _PYTEST_IDENTITY_FIELDS
            )
        ):
            _refuse("incomplete", "baseline pytest-start descriptor is not the owner descriptor")
        _read_baseline_descriptor(evidence_root, baseline, slot=slot)
        if (
            not _request_roots_match(request, baseline)
            or child["observed_cwd"] != request["outside_cwd"]
        ):
            _refuse("incomplete", "baseline child outside cwd differs from reservation")
        event_ref = _verify_child_event(evidence_root, request, child, run=baseline)
        opening_refs = _verify_pytest_stream(
            evidence_root,
            run=run,
            run_ref=baseline_ref,
            config_ref=None,
            row=invocation,
            child_ref=[event_ref, *extra_events],
        )
        refs.extend(
            (
                *extra_refs,
                verified_ref,
                child_ref,
                request_ref,
                invocation_ref,
                event_ref,
                baseline_ref,
                *opening_refs,
            )
        )
    refs.extend(native["list_refs"])
    stats_child = _read_course_ref(evidence_root, native["receipt_refs"]["stats"][2])
    [canonical] = stats_child["hits"]
    if not _typed_equal(stats.get("tests_by_mangled_function_name"), {canonical: [target["nodeid"]]}):
        _refuse("incomplete", "native stats do not attribute the hit to the requesting node")
    expected = {ref["name"] for ref in refs}
    if len(expected) != len(refs):
        _refuse("incomplete", "departure references overlap")
    observed = set()
    prefixes = (
        "child-complete-",
        "event-child-",
        "event-native-",
        "event-pytest-",
        "descriptor-baseline-",
        "generation-",
        "request-",
        "baseline-verified-",
        "baseline-invocation-",
        "native-invocation-",
        "native-list-start-",
        "native-list-end-",
        "native-submit-",
        "native-result-",
        "native-registration-",
        "native-registered-meta-",
    )
    with os.scandir(evidence_root) as entries:
        for entry, _ in _bounded_course_entries(entries):
            if entry.name.startswith(".staging-"):
                _refuse("incomplete", "unpublished staging record after process departure")
            if entry.name.startswith(prefixes):
                if not entry.is_file(follow_symlinks=False):
                    _refuse("incomplete", "nonregular child evidence after process departure")
                observed.add(entry.name)
    if observed != expected:
        _refuse("incomplete", "unclaimed or missing child records after process departure")
    for ref in refs:
        if ref["name"] == _GENERATED_SOURCE_ARTIFACT:
            _read_generated_source(evidence_root, ref)
            continue
        _read_course_ref(
            evidence_root,
            ref,
            canonical=not ref["name"].startswith(
                (
                    "native-submit-",
                    "native-result-",
                    "native-registered-meta-",
                    "generation-initial_meta_ref-",
                    "generation-spans_ref-",
                )
            ),
        )
    verdict = {
        "version": 1,
        "kind": "child-departure-reconciled",
        "run_id": run["run_id"],
        "launcher": launcher,
        "baseline_slots": list(baseline_slots),
        "record_refs": sorted(refs, key=lambda ref: ref["name"]),
        "owner_cleanup_ref": cleanup_ref,
        "stats_ref": stats_ref,
        "terminal_meta_ref": native["scheduler_refs"][-1],
        "unused_producer_lease_refs": _unused_course_leases(evidence_root, run, refs),
        "accepted": True,
    }
    _publish_record(
        evidence_root,
        _json_bytes(verdict) + b"\n",
        {"owner_id": "child-departure-reconciled", "sequence": 0},
    )
    return verdict


def _bounded_course_entries(entries, *, config=False):
    """Count protocol events separately from ordinary directory entries."""
    artifacts = events = 0
    for entry in entries:
        is_event = not config and entry.name.startswith("event-")
        if is_event:
            events += 1
            if events >= _LIMITS["event_records"]:
                _refuse("limit-exceeded", "course event entry limit exceeded")
        else:
            artifacts += 1
            if artifacts > (2 if config else 256):
                _refuse("limit-exceeded", "course evidence entry limit exceeded")
        yield entry, is_event


def _course_inventory_budget(root):
    """Enforce independent count, per-event and aggregate byte reservations."""
    total = non_events = 0
    dirs = [(root, False)]
    while dirs:
        directory, config = dirs.pop()
        with os.scandir(directory) as entries:
            for entry, is_event in _bounded_course_entries(entries, config=config):
                if not config and entry.name == "config-candidates":
                    if not entry.is_dir(follow_symlinks=False):
                        _refuse("protocol-invalid", "config candidates is not a regular directory")
                    dirs.append((Path(entry.path), True))
                    continue
                if not entry.is_file(follow_symlinks=False) or entry.name.startswith(".staging-"):
                    _refuse("protocol-incomplete", "unpublished or nonregular course artifact")
                size = entry.stat(follow_symlinks=False).st_size
                total += size
                if is_event:
                    if entry.name.startswith("event-outer-"):
                        _refuse("protocol-invalid", "outer verdict is already present")
                    if (
                        re.fullmatch(
                            r"event-(?:native|(?:pytest|child)-[0-9]{2})-[0-9]{6}\.json", entry.name
                        )
                        is None
                    ):
                        _refuse("protocol-invalid", "unexpected event file name")
                    if size > _RECORD_LIMIT:
                        _refuse("limit-exceeded", "retained event exceeds the record limit")
                elif not config and entry.name == _GENERATED_SOURCE_ARTIFACT:
                    # Source keeps a separate cap, but is still charged to the total.
                    if not 0 < size <= _LIMITS["generated_file_bytes"]:
                        _refuse("protocol-invalid", "generated artifact has wrong type or size")
                else:
                    non_events += size
                if total > _LIMITS["evidence_bytes"] - _RECORD_LIMIT or non_events > 1024 * 1024:
                    _refuse("limit-exceeded", "retained course exceeds its budget")
    # Leave one event slot and a full per-record reservation for the verdict.


def _write_course_verdict(
    root, *, run, descriptor_ref, reconciled=None, reason, refused_cleanup_ref=None
):
    registry = _read_course_ref(
        root, run["producer_registry_ref"], name="registry.json", canonical=False
    )
    if registry.get("run_id") != run["run_id"] or len(
        registry.get("leases", [])
    ) != 34 + 32 * _child_count(run):
        _refuse("protocol-invalid", "outer registry reservation differs")
    lease_ref = registry["leases"][0]
    lease = _read_course_ref(root, lease_ref, name="lease-outer.json", canonical=False)
    if not _typed_equal(
        lease,
        {
            "version": 1,
            "run_id": run["run_id"],
            "producer_id": "outer",
            "role": "outer",
            "slot": None,
            "owner_producer_id": None,
            "allowed_kinds": ["course-verdict"],
            "max_events": 256,
            "max_bytes": 262144,
            "max_staging_bytes": _RECORD_LIMIT,
        },
    ):
        _refuse("protocol-invalid", "outer event lease differs from reservation")
    if reconciled is None:
        config = {}
        required = []
        terminal_meta = stats = None
        cleanup = refused_cleanup_ref
        unused = []
    else:
        config = _read_course_ref(root, _ref_for_course_artifact(root, _course_event_name("native", 0)))
        required = [descriptor_ref]
        for ref in reconciled["record_refs"]:
            name = ref["name"]
            if name.startswith("event-native-"):
                required.append(ref)
            elif name.startswith("event-pytest-") and _read_course_ref(root, ref)["kind"] in (
                "pytest-finish",
                "pytest-return",
            ):
                required.append(ref)
        terminal_meta = reconciled["terminal_meta_ref"]
        stats = reconciled["stats_ref"]
        cleanup = reconciled["owner_cleanup_ref"]
        unused = reconciled["unused_producer_lease_refs"]
    row = {
        "version": 1,
        "kind": "course-verdict",
        "run_id": run["run_id"],
        "phase_id": None,
        "invocation_id": None,
        "request_instance_id": None,
        "nodeid": None,
        "producer_id": "outer",
        "producer_pid": os.getpid(),
        "producer_ppid": os.getppid(),
        "sequence": 0,
        **{key: run[key] for key in _PYTEST_IDENTITY_FIELDS},
        "selected_config_digest": config.get("selected_config_digest"),
        "effective_config_digest": config.get("effective_config_digest"),
        "payload": {
            "required_refs": required,
            "terminal_meta_ref": terminal_meta,
            "stats_ref": stats,
            "owner_cleanup_ref": cleanup,
            "unused_producer_lease_refs": unused,
            "accepted": reconciled is not None,
            "reason_code": reason,
        },
    }
    return _publish_course_event(root, lease_ref=lease_ref, event=row)


def _record_early_course_refusal(root, *, launcher, reason, native_failure_cleanup=None):
    """Publish a refusal, attaching verified process-owner evidence when available."""
    if root is None or reason not in {
        "unsupported",
        "native-incomplete",
        "cleanup-incomplete",
        "child-infra",
        "protocol-incomplete",
    }:
        return None
    root = Path(root)
    try:
        if os.path.lexists(root / _course_event_name("outer", 0)):
            return None
        name = f"descriptor-native-{launcher}.json"
        try:
            raw = _read_course_artifact(root, name, cap=524288)
        except FileNotFoundError:
            # Baseline is the first launch. The owner may have reserved it
            # without ever reaching the native descriptor or a cleanup row.
            name = "descriptor-baseline-00-child-000000.json"
            raw = _read_course_artifact(root, name)
            baseline = json.loads(raw)
            _read_baseline_descriptor(root, baseline, slot=0)
            if baseline["launcher"] != launcher:
                return None
            run = baseline
        else:
            run = _descriptor_shape(json.loads(raw))
            if run["launcher"] != launcher:
                return None
            pin = _read_course_artifact(
                root, f"descriptor-native-{launcher}-digest-child-000000.json", cap=65
            )
            if hashlib.sha256(raw).hexdigest().encode() + b"\n" != pin:
                return None
        cleanup_ref = None
        if native_failure_cleanup is not None:
            try:
                if name != f"descriptor-native-{launcher}.json" or reason != "native-incomplete":
                    _refuse("cleanup-incomplete", "no admitted native owner for failure cleanup")
                slots, commands = native_failure_cleanup
                _course_inventory_budget(root)
                cleanup_ref = _publish_outer_cleanup(
                    root, launcher=launcher, baseline_slots=slots, commands=commands, mutants_root=None
                )
                _course_inventory_budget(root)
            except (KeyError, OSError, TypeError, ValueError):
                reason, cleanup_ref = "cleanup-incomplete", None
        return _write_course_verdict(
            root,
            run=run,
            descriptor_ref=_file_ref(name, raw),
            reason=reason,
            refused_cleanup_ref=cleanup_ref,
        )
    except (KeyError, OSError, TypeError, ValueError):
        return None


def _record_departed_course(root, *, launcher, baseline_slots):
    """The outer owner writes one verdict after process owners have returned."""
    name = f"descriptor-native-{launcher}.json"
    raw = _read_course_artifact(root, name, cap=524288)
    descriptor_ref = _file_ref(name, raw)
    run = _descriptor_shape(json.loads(raw))
    try:
        _course_inventory_budget(root)
        reconciled = _reconcile_departed_native_children(
            root, launcher=launcher, baseline_slots=baseline_slots
        )
        _course_inventory_budget(root)
        return _write_course_verdict(
            root, run=run, descriptor_ref=descriptor_ref, reconciled=reconciled, reason="complete"
        )
    except (KeyError, OSError, TypeError, ValueError) as exc:
        reason = str(exc).partition(":")[0] if isinstance(exc, ValueError) else ""
        if reason not in {"config-mismatch", "cleanup-incomplete", "protocol-invalid", "limit-exceeded"}:
            reason = "protocol-incomplete"
        cleanup_ref = None
        if reason not in {"cleanup-incomplete", "limit-exceeded"}:
            try:
                cleanup_ref, _, _ = _check_outer_cleanup(
                    root,
                    run=run,
                    launcher=launcher,
                    baseline_slots=baseline_slots,
                    descriptor_ref=descriptor_ref,
                )
            except (KeyError, OSError, TypeError, ValueError):
                pass  # The original refusal stands; unverified cleanup is not credited.
        try:
            _write_course_verdict(
                root,
                run=run,
                descriptor_ref=descriptor_ref,
                reason=reason,
                refused_cleanup_ref=cleanup_ref,
            )
        except (KeyError, OSError, TypeError, ValueError):
            exc.add_note("Forge could not publish the refusal verdict.")
        raise


def verify_complete_native_course(
    *, binding: Mapping, evidence_root: Path, native_result: Mapping, cleanup: Mapping
) -> Mapping:
    """A course is complete only when the result and the cleanup both say so."""
    if native_result.get("status") != "complete":
        raise ValueError(
            compatibility_diagnostic("incomplete", context={"detail": "native result is not complete"})
        )
    if cleanup.get("status") != "done":
        raise ValueError(
            compatibility_diagnostic("incomplete", context={"detail": "cleanup is not done"})
        )
    return {"status": "complete", "evidence_root": str(evidence_root)}


class _ObservedRunner:
    """Record one native call, then delegate the original object unchanged."""

    def __init__(self, runner, binding, evidence=None):
        self._runner = runner
        self.binding = binding
        self.evidence = evidence
        self.observations = []
        self._sequence = 0
        self._waited = 0
        self._submitted = {}
        self._done = set()
        self._driver_waits = {}
        self._submit_events = {}

    def submit(self, mutant_name, tests, cpu_time_limit, estimated_time):
        global _dispatch  # noqa: PLW0603 - shared with the process-wide pytest hook
        copied_tests = tuple(tests)
        if mutant_name in self._submitted:
            raise ValueError(compatibility_diagnostic("duplicate-submit", context={}))
        claimed = None
        lease = None
        descriptor = self.binding.get("run_descriptor") if isinstance(self.binding, Mapping) else None
        has_registry = isinstance(descriptor, Mapping) and isinstance(
            descriptor.get("producer_registry_ref"), Mapping
        )
        if self.evidence is not None and copied_tests:
            if not has_registry:
                raise ValueError(compatibility_diagnostic("missing-registry", context={}))
            import mutmut.configuration as vendor

            if vendor.config().process_isolation != vendor.ProcessIsolation.FORK:
                raise ValueError(compatibility_diagnostic("not-fork", context={}))
            claimed = _claim_pytest_lease(self.evidence, self.binding)
            lease = {"name": claimed["name"], "bytes": claimed["bytes"], "sha256": claimed["sha256"]}
        previous = _dispatch
        controlled = None
        per_call_cache = False
        previous_cache_env = None
        controlled_spec = (
            self.binding.get("controlled_input") if isinstance(self.binding, Mapping) else None
        )
        if controlled_spec is not None:
            if claimed is None or len(copied_tests) != 1 or not isinstance(controlled_spec, Mapping):
                raise ValueError(compatibility_diagnostic("controlled-input-invalid", context={}))
            required = {
                "source_root",
                "test_source",
                "test_sha256",
                "input_destination",
                "cache_path",
                "cache_destination",
                "pytest_argv",
            }
            legacy_controlled = controlled_spec.get("proof_class") == "legacy-controlled-1.0"
            valid_keys = set(controlled_spec) == required or (
                legacy_controlled and set(controlled_spec) == required | {"proof_class"}
            )
            if not valid_keys or ("proof_class" in controlled_spec and not legacy_controlled):
                raise ValueError(compatibility_diagnostic("controlled-input-invalid", context={}))
            source_root = Path(controlled_spec["source_root"])
            cache_root = Path(controlled_spec["cache_path"])
            per_call_cache = str(cache_root) == "/cache"
            cache_path = cache_root / f"call-{self._sequence:06d}" if per_call_cache else cache_root
            test_source = controlled_spec["test_source"]
            input_destination = controlled_spec["input_destination"]
            cache_destination = controlled_spec["cache_destination"]
            if not source_root.is_absolute() or not cache_path.is_absolute():
                raise ValueError(compatibility_diagnostic("controlled-input-invalid", context={}))
            if (
                not isinstance(test_source, str)
                or Path(test_source).is_absolute()
                or ".." in Path(test_source).parts
            ):
                raise ValueError(compatibility_diagnostic("controlled-input-invalid", context={}))
            if not isinstance(input_destination, str) or not input_destination.startswith("/"):
                raise ValueError(compatibility_diagnostic("controlled-input-invalid", context={}))
            if (
                not isinstance(cache_destination, str)
                or not cache_destination.startswith("/")
                or cache_destination == input_destination
            ):
                raise ValueError(compatibility_diagnostic("controlled-input-invalid", context={}))
            if not isinstance(controlled_spec["pytest_argv"], (list, tuple)) or not all(
                isinstance(item, str) for item in controlled_spec["pytest_argv"]
            ):
                raise ValueError(compatibility_diagnostic("controlled-input-invalid", context={}))
            source_path = source_root / test_source
            try:
                source_path.resolve().relative_to(source_root.resolve())
            except (OSError, ValueError):
                raise ValueError(
                    compatibility_diagnostic("controlled-input-invalid", context={})
                ) from None
            with source_path.open("rb") as stream:
                source_bytes = stream.read(262145)
            if (
                len(source_bytes) > 262144
                or hashlib.sha256(source_bytes).hexdigest() != controlled_spec["test_sha256"]
            ):
                raise ValueError(
                    compatibility_diagnostic("controlled-input-source-mismatch", context={})
                )
            if per_call_cache:
                if not cache_root.is_dir() or cache_path.exists():
                    raise ValueError(
                        compatibility_diagnostic("controlled-input-cache-not-empty", context={})
                    )
                cache_path.mkdir()
            elif not cache_path.is_dir() or any(cache_path.iterdir()):
                raise ValueError(
                    compatibility_diagnostic("controlled-input-cache-not-empty", context={})
                )
            selected_node = copied_tests[0]
            if not isinstance(selected_node, str) or selected_node.split("::", 1)[0] != test_source:
                raise ValueError(compatibility_diagnostic("controlled-input-node-mismatch", context={}))
            start = {
                "contract_version": "legacy-controlled-1.0" if legacy_controlled else "1.1",
                "kind": "legacy-controlled-input-start"
                if legacy_controlled
                else "controlled-input-start",
                "run_id": claimed["run_id"],
                "lease_ref": lease,
                "source_copy": {
                    "file": test_source,
                    "bytes": len(source_bytes),
                    "sha256": hashlib.sha256(source_bytes).hexdigest(),
                },
                "input_mount": {
                    "source": str(source_root.resolve()),
                    "destination": input_destination,
                    "readonly_required": True,
                },
                "cache": {
                    "path": str(cache_path.resolve()),
                    "destination": cache_destination,
                    "empty_before_start": True,
                },
                "selected_node": selected_node,
                "pytest_argv": list(controlled_spec["pytest_argv"]),
                "native_submit_ref": f"native-submit-child-{self._sequence:06d}.json",
            }
            start_payload = json.dumps(start, sort_keys=True).encode() + b"\n"
            start_owner = (
                "legacy-controlled-input-start" if legacy_controlled else "controlled-input-start"
            )
            start_name = f"{start_owner}-child-{self._sequence:06d}.json"
            _publish_record(
                Path(self.evidence), start_payload, {"owner_id": start_owner, "sequence": self._sequence}
            )
            controlled = {
                "start_ref": _file_ref(start_name, start_payload),
                "input_destination": input_destination,
                "cache_destination": cache_destination,
                "selected_node": selected_node,
                "pytest_argv": list(controlled_spec["pytest_argv"]),
            }
            if per_call_cache and not legacy_controlled:
                controlled["expected_pycache_prefix"] = str(cache_path.resolve())
            if legacy_controlled:
                declared_paths = {
                    "/input/" + row["nodeid"] for row in descriptor["declaration"]["tests"]
                }
                controlled["pytest_argv"] = [
                    value
                    for value in controlled["pytest_argv"]
                    if value not in declared_paths or value == "/input/" + selected_node
                ]
                controlled["proof_class"] = "legacy-controlled-1.0"
        course = self.binding.get("native_course_events")
        submit_event = None
        record = {
            "mutant_name": mutant_name,
            "tests": list(copied_tests),
            "cpu_time_limit": cpu_time_limit,
            "estimated_time": estimated_time,
            "pytest_producer_lease_ref": lease,
        }
        if course is not None:
            if claimed is None or not _native_submit_arguments_valid(record):
                _refuse("protocol-invalid", "unsupported native submission")
            submit_event = course.publish(
                "native-submit", "scheduled", f"pytest-{claimed['slot']:02d}", record
            )
        if claimed is not None:
            requests, invocation_contexts, request_registrations = _registered_request_mappings(
                self.evidence, self.binding, claimed
            )
            _dispatch = dict(
                claimed,
                evidence=self.evidence,
                controlled_input=controlled,
                pytest_invocation_phase="scheduled",
                native_start_ref=submit_event,
                generation_event_ref=self.binding.get("generation_event_ref"),
                generation_required=self.binding.get("config_admission_ref") is not None,
                run_descriptor=self.binding.get("run_descriptor"),
                config_admission_ref=self.binding.get("config_admission_ref"),
                registered_pytest_nodes=self.binding.get("registered_pytest_nodes"),
                requests_by_node=requests,
                invocation_contexts_by_node=invocation_contexts,
                request_registrations_by_node=request_registrations,
            )
            if controlled is not None and controlled.get("proof_class") == "legacy-controlled-1.0":
                _dispatch["expected_collection"] = copied_tests
            _arm_pytest_hook()
        try:
            if per_call_cache:
                previous_cache_env = os.environ.get("PYTHONPYCACHEPREFIX")
                os.environ["PYTHONPYCACHEPREFIX"] = str(cache_path)
            returned = self._runner.submit(mutant_name, tests, cpu_time_limit, estimated_time)
        finally:
            if per_call_cache:
                if previous_cache_env is None:
                    os.environ.pop("PYTHONPYCACHEPREFIX", None)
                else:
                    os.environ["PYTHONPYCACHEPREFIX"] = previous_cache_env
            _dispatch = previous
            if claimed is not None:
                _disarm_pytest_hook()
        if claimed is not None:
            _spent.add((claimed["run_id"], claimed["name"]))
        self.observations.append(("submit", mutant_name, copied_tests, cpu_time_limit, estimated_time))
        if self.evidence is None:
            self._submitted[mutant_name] = None
            return returned
        if submit_event is not None:
            self._submit_events[mutant_name] = (submit_event, f"pytest-{claimed['slot']:02d}")
        payload = json.dumps(record, sort_keys=True).encode() + b"\n"
        try:
            _publish_record(
                Path(self.evidence), payload, {"owner_id": "native-submit", "sequence": self._sequence}
            )
        except OSError as exc:
            self._submitted[mutant_name] = "unpublished"
            raise ValueError(compatibility_diagnostic("unpublished", context={})) from exc
        self._submitted[mutant_name] = self._sequence
        self._sequence += 1
        return returned

    def wait_for_result(self, timeout=None):
        result = self._runner.wait_for_result(timeout)
        self.observations.append(("wait", timeout, result))
        name = getattr(result, "mutant_name", None)
        if name not in self._submitted or name in self._done:
            raise ValueError(compatibility_diagnostic("unmatched-result", context={}))
        if self._submitted[name] == "unpublished":
            raise ValueError(compatibility_diagnostic("unpublished", context={}))
        self._done.add(name)
        if self.evidence is None:
            return result
        exit_code = getattr(result, "exit_code", None)
        if type(exit_code) is not int:
            raise ValueError(compatibility_diagnostic("missing-exit-code", context={}))
        if name in self._submit_events:
            event_ref, producer = self._submit_events.pop(name)
            self.binding["native_course_events"].publish(
                "native-result",
                "scheduled",
                producer,
                {"submit_ref": event_ref, "mutant_name": name, "exit_code": exit_code},
            )
        sequence = self._submitted[name]
        verdict = _classify_call(Path(self.evidence), sequence)
        record = {
            "submit_ref": f"native-submit-child-{sequence:06d}.json",
            "mutant_name": name,
            "exit_code": exit_code,
            "verdict": verdict,
        }
        tracked = self.binding.get("config_admission_ref") is not None
        if tracked:
            root = Path(self.evidence)
            submit_ref = _ref_for_course_artifact(root, record["submit_ref"])
            submit = _read_course_ref(root, submit_ref, canonical=False)
            record.update(
                submit_artifact=submit_ref,
                run_id=self.binding["run_descriptor"]["run_id"],
                pytest_producer_lease_ref=submit["pytest_producer_lease_ref"],
                duration=result.duration,
            )
        payload = json.dumps(record, sort_keys=True).encode() + b"\n"
        _publish_record(
            Path(self.evidence), payload, {"owner_id": "native-result", "sequence": sequence}
        )
        if tracked:
            self._driver_waits[name] = result
        return result

    def saw_driver_result(self, result):
        return self._driver_waits.get(result.mutant_name) is result

    def record_driver_registration(self, result, data_by_name):
        name = result.mutant_name
        if not self.saw_driver_result(result):
            _refuse("incomplete", "native driver result is not the observed wait")
        del self._driver_waits[name]
        seq = self._submitted[name]
        root = Path(self.evidence)
        submit_ref = _ref_for_course_artifact(root, f"native-submit-child-{seq:06d}.json")
        wait_ref = _ref_for_course_artifact(root, f"native-result-child-{seq:06d}.json")
        submit = _read_course_ref(root, submit_ref, canonical=False)
        lease_ref = submit["pytest_producer_lease_ref"]
        lease = _read_course_ref(root, lease_ref, canonical=False)
        invocation_ref = _ref_for_course_artifact(
            root, f"native-invocation-child-{lease['slot']:06d}.json"
        )
        data = data_by_name[name]
        metadata = _read_course_artifact(data.meta_path.parent, data.meta_path.name)
        metadata_ref = _file_ref(f"native-registered-meta-child-{seq:06d}.json", metadata)
        _publish_record(root, metadata, {"owner_id": "native-registered-meta", "sequence": seq})
        payload = (
            _json_bytes(
                {
                    "kind": "native-driver-registration",
                    "run_id": lease["run_id"],
                    "mutant_name": name,
                    "exit_code": result.exit_code,
                    "duration": result.duration,
                    "pytest_lease_ref": lease_ref,
                    "submit_ref": submit_ref,
                    "wait_ref": wait_ref,
                    "invocation_ref": invocation_ref,
                    "terminal_meta_ref": metadata_ref,
                }
            )
            + b"\n"
        )
        _publish_record(root, payload, {"owner_id": "native-registration", "sequence": seq})

    def _observe_operation(self, claimed, operation, call, *args):
        course = self.binding.get("native_course_events")
        if course is None:
            return call(*args)
        producer = f"pytest-{claimed['slot']:02d}"
        start_ref = course.publish(
            "native-operation-start",
            operation,
            producer,
            {
                "operation": operation,
                "tests": _operation_tests(args[0] if args else None),
                "pytest_producer_lease_ref": {k: claimed[k] for k in ("name", "bytes", "sha256")},
            },
        )
        _dispatch["native_start_ref"] = start_ref
        _dispatch["generation_event_ref"] = self.binding.get("generation_event_ref")
        _dispatch["generation_required"] = self.binding.get("config_admission_ref") is not None
        _dispatch["run_descriptor"] = self.binding.get("run_descriptor")
        _dispatch["config_admission_ref"] = self.binding.get("config_admission_ref")
        _dispatch["registered_pytest_nodes"] = self.binding.get("registered_pytest_nodes")
        controlled = self.binding.get("controlled_input")
        if isinstance(controlled, Mapping) and controlled.get("proof_class") == "legacy-controlled-1.0":
            declared = tuple(
                entry["nodeid"] for entry in _dispatch["run_descriptor"]["declaration"]["tests"]
            )
            selected = _operation_tests(args[0] if args else None)
            if selected and not set(selected).issubset(declared):
                _refuse("collection-mismatch", "native operation selected an undeclared node")
            _dispatch["expected_collection"] = tuple(selected) if selected else declared
        try:
            result = call(*args)
        except BaseException as exc:
            error_type = type(exc).__name__
            if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", error_type):
                try:
                    course.publish(
                        "native-operation-end",
                        operation,
                        producer,
                        {
                            "start_ref": start_ref,
                            "result": {"kind": "exception", "error_type": error_type},
                        },
                    )
                except (OSError, ValueError):
                    exc.add_note("Forge could not publish the native operation failure event.")
            raise
        if operation == "list-all":
            from mutmut.runners.harness import ListAllTestsResult

            ids = result.ids if type(result) is ListAllTestsResult else None
            if type(ids) is not set or len(ids) > 32 or not all(type(node) is str for node in ids):
                return result  # no end event: cannot qualify an unsupported actual result
            observed = {"kind": "list-all", "ids": sorted(ids)}
        elif type(result) is int:
            observed = {"kind": "exit-code", "return_code": result}
        else:
            return result
        course.publish(
            "native-operation-end",
            operation,
            producer,
            {"start_ref": start_ref, "result": observed},
        )
        return result

    def collect_stats(self, tests):
        global _dispatch  # noqa: PLW0603 - shared with the process-wide pytest hook
        if self.evidence is None:
            result = self._runner.collect_stats(tests)
        else:
            if _dispatch is not None:
                raise RuntimeError("pytest dispatch already active")
            claimed = _claim_pytest_lease(self.evidence, self.binding)
            requests, contexts, registrations = _registered_request_mappings(
                self.evidence, self.binding, claimed
            )
            _arm_pytest_hook()
            _dispatch = dict(
                claimed,
                evidence=self.evidence,
                pytest_invocation_phase="stats",
                requests_by_node=requests,
                invocation_contexts_by_node=contexts,
                request_registrations_by_node=registrations,
            )
            try:
                result = self._observe_operation(claimed, "stats", self._runner.collect_stats, tests)
            finally:
                _dispatch = None
                _spent.add((claimed["run_id"], claimed["name"]))
                _disarm_pytest_hook()
        self.observations.append(("stats", tests, result))
        return result

    def _run_native_control(self, phase, call, *args):
        global _dispatch  # noqa: PLW0603 - same owned hook as stats
        if self.evidence is None:
            return call(*args)
        if _dispatch is not None:
            raise RuntimeError("pytest dispatch already active")
        claimed = _claim_pytest_lease(self.evidence, self.binding)
        requests, contexts, registrations = _registered_request_mappings(
            self.evidence, self.binding, claimed
        )
        if len(registrations) != 1:
            _refuse("control-incomplete", "expected exactly one target node")
        _arm_pytest_hook()
        _dispatch = dict(
            claimed,
            evidence=self.evidence,
            requests_by_node=requests,
            invocation_contexts_by_node=contexts,
            request_registrations_by_node=registrations,
            native_control=phase,
            pytest_invocation_phase=phase,
        )
        try:
            operation = "forced-fail" if phase == "fail" else phase
            result = self._observe_operation(claimed, operation, call, *args)
        finally:
            _dispatch = None
            _spent.add((claimed["run_id"], claimed["name"]))
            _disarm_pytest_hook()
        path = Path(self.evidence) / f"native-call-child-{claimed['slot']:06d}.json"
        raw = _read_bounded(path, _CALL_READ_LIMIT) if path.is_file() else None
        report = json.loads(raw) if raw else {}
        [node] = registrations
        if (
            result != (0 if phase == "clean" else 1)
            or report.get("run_id") != claimed["run_id"]
            or report.get("lease_sha256") != claimed["sha256"]
            or report.get("slot") != claimed["slot"]
            or report.get("teardown_failed") is not False
            or report.get("native_control") != phase
            or report.get("completed_control_nodes") != [node]
            or report.get("control_outcome_verified") is not True
        ):
            _refuse("control-incomplete", phase)
        return result

    def run_clean_tests(self, tests):
        result = self._run_native_control("clean", self._runner.run_clean_tests, tests)
        self.observations.append(("clean", tests, result))
        return result

    def run_forced_fail(self):
        result = self._run_native_control("fail", self._runner.run_forced_fail)
        self.observations.append(("fail", result))
        return result

    def list_all_tests(self):
        if self.evidence is None:
            result = self._runner.list_all_tests()
        else:
            if _dispatch is not None:
                raise RuntimeError("pytest dispatch already active")
            claimed = _claim_pytest_lease(self.evidence, self.binding)
            result = self._list_with_receipt(claimed)
        self.observations.append(("list", result))
        return result

    def _list_with_receipt(self, claimed):
        global _dispatch  # noqa: PLW0603 - shared native pytest dispatch
        from mutmut.runners.harness import ListAllTestsResult

        slot = claimed["slot"]
        root = Path(self.evidence)
        start = {
            "run_id": claimed["run_id"],
            "invocation_slot": slot,
            "pytest_lease_ref": {key: claimed[key] for key in ("name", "bytes", "sha256")},
        }
        payload = _json_bytes(start) + b"\n"
        _publish_record(root, payload, {"owner_id": "native-list-start", "sequence": slot})
        start_ref = _file_ref(f"native-list-start-child-{slot:06d}.json", payload)
        _arm_pytest_hook()
        _dispatch = dict(claimed, evidence=root, requests_by_node={}, pytest_invocation_phase="list-all")
        try:
            result = self._observe_operation(claimed, "list-all", self._runner.list_all_tests)
        finally:
            _dispatch = None
            _spent.add((claimed["run_id"], claimed["name"]))
            _disarm_pytest_hook()

        ids = result.ids if type(result) is ListAllTestsResult else None
        if type(ids) is not set or len(ids) > 32 or not all(type(node) is str for node in ids):
            if self.binding.get("native_course_events") is not None:
                return result  # the missing end event prevents positive acceptance
            _refuse("incomplete", "unsupported native list result")
        name = f"native-invocation-child-{slot:06d}.json"
        invocation_ref = _file_ref(name, _read_course_artifact(root, name))
        invocation = _read_course_ref(root, invocation_ref)
        sorted_ids = sorted(ids)
        if not _list_invocation_matches(invocation, start, sorted_ids):
            _refuse("incomplete", "native list result differs from pytest collection")
        end = {
            "run_id": claimed["run_id"],
            "start_ref": start_ref,
            "invocation_ref": invocation_ref,
            "result": {"kind": "list-all", "ids": sorted_ids},
        }
        _publish_record(
            root, _json_bytes(end) + b"\n", {"owner_id": "native-list-end", "sequence": slot}
        )
        return result

    def __getattr__(self, name):
        return getattr(self._runner, name)


_dispatch = None
_spent = set()


def _claim_pytest_lease(evidence, binding):
    """Pick one unused pytest lease from this run's frozen registry."""
    descriptor = binding.get("run_descriptor") if isinstance(binding, Mapping) else None
    registry_ref = descriptor.get("producer_registry_ref") if isinstance(descriptor, Mapping) else None
    if not isinstance(registry_ref, Mapping):
        raise ValueError(compatibility_diagnostic("missing-registry", context={}))  # noqa: TRY004 - protocol refusal
    root = Path(evidence)
    registry_bytes = (root / registry_ref["name"]).read_bytes()
    if hashlib.sha256(registry_bytes).hexdigest() != registry_ref["sha256"]:
        raise ValueError(compatibility_diagnostic("registry-mismatch", context={}))
    registry = json.loads(registry_bytes)
    for ref in registry["leases"]:
        lease_bytes = (root / ref["name"]).read_bytes()
        if hashlib.sha256(lease_bytes).hexdigest() != ref["sha256"] or len(lease_bytes) != ref["bytes"]:
            raise ValueError(compatibility_diagnostic("lease-mismatch", context={}))
        lease = json.loads(lease_bytes)
        if lease["role"] != "pytest" or lease["run_id"] != registry["run_id"]:
            continue
        if type(lease["slot"]) is not int:
            continue
        issued = root / f"issued-pytest-{lease['slot']:02d}-child-000000.json"
        if issued.is_file():
            continue
        if (lease["run_id"], ref["name"]) in _spent:
            continue
        return {
            "run_id": registry["run_id"],
            "slot": lease["slot"],
            "name": ref["name"],
            "bytes": ref["bytes"],
            "sha256": ref["sha256"],
        }
    raise ValueError(compatibility_diagnostic("no-pytest-lease", context={}))


def _registered_request_mappings(evidence, binding, claimed):
    """Build string request IDs and full invocation contexts from one registration."""
    descriptor = binding.get("run_descriptor") if isinstance(binding, Mapping) else None
    if not isinstance(descriptor, Mapping) or descriptor.get("run_id") != claimed["run_id"]:
        raise ValueError(compatibility_diagnostic("run-mismatch", context={}))
    declaration = descriptor.get("declaration")
    tests = declaration.get("tests") if isinstance(declaration, Mapping) else None
    if not isinstance(tests, list):
        raise ValueError(compatibility_diagnostic("missing-declaration", context={}))  # noqa: TRY004 - protocol refusals use ValueError in this module
    registry_ref = descriptor.get("producer_registry_ref")
    root = Path(evidence)
    registry_bytes = (root / registry_ref["name"]).read_bytes()
    if (
        len(registry_bytes) != registry_ref["bytes"]
        or hashlib.sha256(registry_bytes).hexdigest() != registry_ref["sha256"]
    ):
        raise ValueError(compatibility_diagnostic("registry-mismatch", context={}))
    registry = json.loads(registry_bytes)
    pytest_lease_bytes = (root / claimed["name"]).read_bytes()
    if (
        len(pytest_lease_bytes) != claimed["bytes"]
        or hashlib.sha256(pytest_lease_bytes).hexdigest() != claimed["sha256"]
    ):
        raise ValueError(compatibility_diagnostic("lease-mismatch", context={}))
    pytest_lease = json.loads(pytest_lease_bytes)
    if pytest_lease.get("run_id") != claimed["run_id"] or pytest_lease.get("slot") != claimed["slot"]:
        raise ValueError(compatibility_diagnostic("run-mismatch", context={}))
    pytest_producer_id = pytest_lease["producer_id"]
    child = None
    for ref in registry["leases"]:
        lease_bytes = (root / ref["name"]).read_bytes()
        if len(lease_bytes) != ref["bytes"] or hashlib.sha256(lease_bytes).hexdigest() != ref["sha256"]:
            raise ValueError(compatibility_diagnostic("lease-mismatch", context={}))
        lease = json.loads(lease_bytes)
        if (
            lease.get("role") == "child"
            and lease.get("run_id") == claimed["run_id"]
            and lease.get("slot") == claimed["slot"]
            and lease.get("owner_producer_id") == pytest_producer_id
            and lease.get("allowed_kinds") == ["child-complete"]
            and lease.get("max_events") == 1
        ):
            child = (lease, ref)
            break
    if child is None:
        raise ValueError(compatibility_diagnostic("missing-child-lease", context={}))
    lease, child_ref = child
    snapshot = {"fields": json.loads(_json_bytes(_readback_config()))}
    if set(snapshot["fields"]) != _native_config_fields(_native_configuration()):
        raise ValueError(
            compatibility_diagnostic("config-mismatch", context={"stage": "parent-snapshot"})
        )
    effective_ref = {
        "snapshot": snapshot,
        "digest": hashlib.sha256(_json_bytes(snapshot) + b"\n").hexdigest(),
    }
    requests = {}
    contexts = {}
    registrations = {}
    for entry in tests:
        if entry.get("role") != "target":
            continue
        nodeid = entry["nodeid"]
        requests[nodeid] = entry["request_id"]
        registrations[nodeid] = {
            "version": 1,
            "phase_kind": "child",
            "run_id": claimed["run_id"],
            "nodeid": nodeid,
            "request_id": entry["request_id"],
            "invocation_slot": claimed["slot"],
            "expected_parent_producer_id": pytest_producer_id,
            "child_producer_id": lease["producer_id"],
            "producer_registry_ref": copy.deepcopy(dict(registry_ref)),
            "pytest_producer_lease_ref": {
                "name": claimed["name"],
                "bytes": claimed["bytes"],
                "sha256": claimed["sha256"],
            },
            "child_producer_lease_ref": {
                "name": child_ref["name"],
                "bytes": child_ref["bytes"],
                "sha256": child_ref["sha256"],
            },
            "run_dir": str(root),
            "outside_cwd": descriptor["roots"]["outside"]["absolute_path"],
            "project_root": descriptor["roots"]["project"]["absolute_path"],
            "target_source": entry["target_source"],
            "target_sha256": entry["target_sha256"],
            "effective_ref": copy.deepcopy(effective_ref),
            "launcher": descriptor["launcher"],
            "requested_settings_digest": descriptor["requested_settings_digest"],
            "config_admission_ref": binding["config_admission_ref"],
            "generation_seal_ref": binding.get("generation_seal_ref"),
        }
        contexts[nodeid] = {
            "run_id": claimed["run_id"],
            "invocation": {
                "slot": claimed["slot"],
                "producer_id": pytest_producer_id,
                "lease_ref": {
                    "name": claimed["name"],
                    "bytes": claimed["bytes"],
                    "sha256": claimed["sha256"],
                },
            },
            "nodeid": nodeid,
            "request_id": entry["request_id"],
            "child": {
                "slot": lease["slot"],
                "producer_id": lease["producer_id"],
                "owner_producer_id": lease["owner_producer_id"],
                "lease_ref": {
                    "name": child_ref["name"],
                    "bytes": child_ref["bytes"],
                    "sha256": child_ref["sha256"],
                },
            },
        }
    return requests, contexts, registrations


_pytest_original = None


def _map_registered_pytest_nodes(args, nodes):
    """Map only exact admitted node selectors to the existing read-only /input."""
    if not nodes or not isinstance(args, list) or not all(type(value) is str for value in args):
        _refuse("config-mismatch", "registered pytest selection was not observed")
    mapped = {node: "/input/" + node for node in nodes}
    explicit = {*mapped, *mapped.values()}
    joined = " ".join(nodes) if len(nodes) > 1 else None
    found = set()
    result = []
    roots = []
    for value in args:
        if value == joined:
            selectors = tuple(mapped.values())
        elif value in explicit:
            selectors = (mapped.get(value, value),)
        else:
            if value == "--rootdir" or (
                value.startswith("--rootdir=") and value not in ("--rootdir=.", "--rootdir=/input")
            ):
                _refuse("config-mismatch", "unexpected registered pytest rootdir")
            if value.startswith("--rootdir="):
                roots.append(value)
            result.append(value)
            continue
        if found.intersection(selectors):
            _refuse("config-mismatch", "duplicate registered pytest selectors")
        found.update(selectors)
        result.extend(selectors)
    if not found:
        _refuse("config-mismatch", "registered pytest selection was not observed")
    if not roots or roots[-1] != "--rootdir=/input":
        result.append("--rootdir=/input")
    return result


def _arm_pytest_hook():
    """Wrap the signed environment's real pytest.main. Restore it afterwards."""
    global _pytest_original  # noqa: PLW0603 - restore the process-wide pytest hook
    import pytest

    from code_forge._mutation_native_pytest import _InvocationJournal

    if _pytest_original is not None:
        raise RuntimeError("pytest hook already armed")
    original = pytest.main

    class OrderedCallReportPlugin(_CallReportPlugin):
        @pytest.hookimpl(trylast=True)
        def pytest_runtest_teardown(self, item):
            super().pytest_runtest_teardown(item)

    class InvocationObserver:
        """Collect actual pytest events independently of the call classifier."""

        def __init__(self, dispatch):
            self.dispatch = dispatch
            self.collected = None
            self.list_only = dispatch["pytest_invocation_phase"] == "list-all"
            self.journal = _InvocationJournal(
                run_id=dispatch["run_id"],
                slot=dispatch["slot"],
                phase=dispatch["pytest_invocation_phase"],
                lease_ref={k: dispatch[k] for k in ("name", "bytes", "sha256")},
            )
            self.deselected = []
            self.collect_only = None
            self.calls = []
            self.reports = []
            self.exitstatus = None
            self.overflow = False
            self.course_events = None
            config_ref = dispatch.get("config_admission_ref")
            if config_ref is not None:
                root = Path(dispatch["evidence"])
                config = _read_course_ref(root, config_ref)
                self.course_events = _PytestCourseEvents(
                    root,
                    run=dispatch["run_descriptor"],
                    slot=dispatch["slot"],
                    phase=dispatch["pytest_invocation_phase"],
                    lease_ref={k: dispatch[k] for k in ("name", "bytes", "sha256")},
                    run_ref=config["run_descriptor_ref"],
                    config_ref=config_ref,
                )
                self.journal.course_events = self.course_events

        def pytest_sessionstart(self, session):
            registered = session.config.pluginmanager.is_registered(self)
            self.journal.admitted(registered)
            if self.course_events is not None:
                self.course_events.admitted(registered)

        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_collection_finish(self, session):
            yield
            self.collect_only = session.config.option.collectonly
            expected = self.dispatch.get("expected_collection")
            if len(session.items) > (32 if self.list_only else 256):
                self.overflow = True
                if expected is not None:
                    pytest.exit("declared pytest collection exceeds limit", returncode=4)
                return
            self.collected = [item.nodeid for item in session.items]
            self.journal.collect(self.collected, self.deselected.copy(), self.collect_only)
            if self.course_events is not None:
                self.course_events.collect(self.collected, self.deselected, self.collect_only)
            if expected is not None and (
                self.overflow or not _declared_collection_matches(self.collected, expected)
            ):
                pytest.exit("declared pytest collection mismatch", returncode=4)

        @pytest.hookimpl(tryfirst=True)
        def pytest_runtestloop(self, session):
            if (
                self.dispatch.get("expected_collection") is not None
                and [item.nodeid for item in session.items] != self.collected
            ):
                pytest.exit("declared pytest collection changed after collection", returncode=4)

        def pytest_deselected(self, items):
            if len(items) + len(self.deselected) > (32 if self.list_only else 256):
                self.overflow = True
            else:
                self.deselected.extend(item.nodeid for item in items)

        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_runtest_call(self, item):
            from code_forge._mutation_native_pytest import _ACTIVE_OWNER

            owner = _ACTIVE_OWNER.get()
            if self.course_events is not None:
                self.course_events.open_call(item.nodeid)
            yield
            if len(self.calls) >= 256:
                self.overflow = True
                return
            label = self.dispatch["requests_by_node"].get(item.nodeid)
            completed = owner.requests.get(label) if owner is not None else None
            self.calls.append(
                {"nodeid": item.nodeid, "receipt_ref": completed["receipt_ref"] if completed else None}
            )
            self.journal.close_call(self.calls[-1])

        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_runtest_makereport(self, item, call):
            outcome = yield
            if self.course_events is not None:
                controlled = self.dispatch.get("controlled_input")
                root = (
                    Path(controlled["input_destination"])
                    if isinstance(controlled, Mapping)
                    else Path.cwd()
                )
                self.course_events.report(outcome.get_result(), call, source_root=root)

        def pytest_runtest_logreport(self, report):
            if len(self.reports) >= 768:
                self.overflow = True
                return
            self.reports.append(
                {"nodeid": report.nodeid, "when": report.when, "outcome": report.outcome}
            )
            self.journal.report(self.reports[-1])

        def pytest_sessionfinish(self, session, exitstatus):
            self.exitstatus = int(exitstatus)
            self.journal.close(self.exitstatus)
            if self.course_events is not None:
                self.course_events.close(self.exitstatus)

        def publish(self, result):
            dispatch = self.dispatch
            self.journal.returned(int(result))
            if self.course_events is not None:
                self.course_events.returned(int(result))
            payload = (
                _json_bytes(
                    {
                        "collect_only": self.collect_only,
                        "deselected": self.deselected,
                        "events": self.journal.events,
                        "run_id": dispatch["run_id"],
                        "invocation_slot": dispatch["slot"],
                        "pytest_lease_ref": {k: dispatch[k] for k in ("name", "bytes", "sha256")},
                        "phase": dispatch["pytest_invocation_phase"],
                        "pytest_pid": os.getpid(),
                        "native_start_ref": dispatch.get("native_start_ref"),
                        "generation_event_ref": dispatch.get("generation_event_ref"),
                        "collected": self.collected,
                        "calls": self.calls,
                        "reports": self.reports,
                        "session_exitstatus": self.exitstatus,
                        "pytest_return": int(result),
                        **(self.course_events.observation() if self.course_events is not None else {}),
                    }
                )
                + b"\n"
            )
            if self.overflow or self.journal.overflow or len(payload) > _CALL_READ_LIMIT:
                _refuse("incomplete", "native pytest invocation receipt exceeds limit")
            _publish_record(
                Path(dispatch["evidence"]),
                payload,
                {"owner_id": "native-invocation", "sequence": dispatch["slot"]},
            )

    def hooked(args=None, plugins=None):
        current = _dispatch
        if current is None:
            raise RuntimeError("pytest invoked without a dispatch")
        if current.get("generation_required"):
            root = Path(current["evidence"])
            generation = _read_course_ref(
                root,
                current.get("generation_event_ref"),
                name=_course_event_name("native", 1),
                cap=_RECORD_LIMIT,
            )
            start = _read_course_ref(root, current.get("native_start_ref"), cap=_RECORD_LIMIT)
            if (
                generation.get("kind") != "generation-sealed"
                or start.get("kind") not in ("native-operation-start", "native-submit")
                or start.get("invocation_id") != f"pytest-{current['slot']:02d}"
                or not _typed_equal(
                    start.get("payload", {}).get("pytest_producer_lease_ref"),
                    {key: current[key] for key in ("name", "bytes", "sha256")},
                )
                or any(
                    not _typed_equal(generation.get(key), start.get(key))
                    for key in (
                        "run_id",
                        "producer_id",
                        "producer_pid",
                        "producer_ppid",
                        "selected_config_digest",
                        "effective_config_digest",
                    )
                )
                or generation.get("run_id") != current["run_id"]
            ):
                _refuse("incomplete", "pytest start did not read its native generation chain")
        controlled = current.get("controlled_input")
        registered_nodes = current.get("registered_pytest_nodes")
        if registered_nodes is not None:
            args = _map_registered_pytest_nodes(args, registered_nodes)
        elif isinstance(controlled, Mapping):
            supplied_args = list(args or [])
            selected = controlled["selected_node"]
            matches = [index for index, value in enumerate(supplied_args) if value == selected]
            controlled_argv = controlled["pytest_argv"]
            if len(matches) != 1 or not controlled_argv:
                raise RuntimeError("controlled pytest selection mismatch")
            supplied_args[matches[0] : matches[0] + 1] = list(controlled_argv)
            args = supplied_args
        marker = Path(current["evidence"]) / (current["name"] + ".consumed")
        if marker.exists():
            raise RuntimeError("pytest lease consumed twice")
        marker.write_text(
            json.dumps(
                {
                    "run_id": current["run_id"],
                    "slot": current["slot"],
                    "pid": os.getpid(),
                    "pytest": pytest.__file__,
                }
            ),
            encoding="utf-8",
        )
        supplied = [] if plugins is None else list(plugins)
        plugins_before = len(supplied)
        observer = None
        if "pytest_invocation_phase" in current:
            observer = InvocationObserver(current)
        if current.get("pytest_invocation_phase") != "list-all":
            reports = OrderedCallReportPlugin(current)
            reports.journal = None if observer is None else observer.journal
            supplied.append(reports)
        if observer is not None:
            supplied.append(observer)
            observer.journal.start()
            if observer.course_events is not None:
                observer.course_events.start(
                    args,
                    before=plugins_before,
                    after=len(supplied),
                    native_start_ref=current["native_start_ref"],
                )
        previous_prefix = sys.pycache_prefix
        prefix = controlled.get("expected_pycache_prefix") if isinstance(controlled, Mapping) else None
        try:
            if prefix is not None:
                sys.pycache_prefix = prefix
            result = original(args, supplied)
            if observer is not None and observer.journal.hit_delivery_failed:
                _refuse("incomplete", "native hit recorder failed")
        except BaseException as exc:
            if observer is not None and observer.course_events is not None:
                observer.course_events.raised(exc)
            raise
        finally:
            if prefix is not None:
                sys.pycache_prefix = previous_prefix
        if observer is not None:
            observer.publish(result)
        return result

    _pytest_original = original
    pytest.main = hooked


def _disarm_pytest_hook():
    """Put the real pytest.main back, even when the dispatch raised."""
    global _pytest_original  # noqa: PLW0603 - restore the process-wide pytest hook
    if _pytest_original is None:
        return
    import pytest

    pytest.main = _pytest_original
    _pytest_original = None


class _CallReportPlugin:
    """Record call-phase reports for the dispatch that armed it.

    An assertion failure is not the same as any other exception raised in
    the call phase. A teardown failure after the call means the session did
    not finish cleanly, so the row is kept but marked.
    """

    def __init__(self, dispatch):
        self.dispatch = dispatch
        self.journal = None
        self.rows = []
        self.types = {}
        self.teardown_failed = False
        self.controlled_observation = None
        self.completed_controls = []

    def pytest_runtest_setup(self, item):
        import code_forge._mutation_native_pytest as native_pytest

        native_pytest._set_active_owner(None)
        registration = self.dispatch.get("request_registrations_by_node", {}).get(item.nodeid)
        if registration is not None:
            native_pytest._set_active_owner(
                native_pytest.NativeChildFixture(
                    registration=registration,
                    evidence=self.dispatch.get("evidence"),
                    journal=self.journal,
                )
            )
        request_context = self.dispatch.get("invocation_contexts_by_node", {}).get(item.nodeid)
        if request_context is not None:
            item.forge_native_invocation = request_context
        controlled = self.dispatch.get("controlled_input")
        if not isinstance(controlled, Mapping):
            return
        mounts = {}
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            fields = line.split()
            if len(fields) > 5:
                mounts[fields[4]] = fields[5].split(",")
        input_destination = controlled["input_destination"]
        cache_destination = controlled["cache_destination"]
        input_options = mounts.get(input_destination)
        cache_options = mounts.get(cache_destination)
        self.controlled_observation = {
            "observed_pycache_prefix": sys.pycache_prefix,
            "module_file": str(Path(item.module.__file__).resolve()),
            "nodeid": item.nodeid,
            "input_mount": None
            if input_options is None
            else {
                "destination": input_destination,
                "readonly": "ro" in input_options and "rw" not in input_options,
            },
            "cache_mount": None
            if cache_options is None
            else {
                "destination": cache_destination,
                "writable": "rw" in cache_options and "ro" not in cache_options,
            },
        }

    def pytest_runtest_teardown(self, item):
        import code_forge._mutation_native_pytest as native_pytest

        owner = native_pytest._ACTIVE_OWNER.get()
        phase = self.dispatch.get("native_control")
        if phase is not None and owner is not None:
            label = self.dispatch["requests_by_node"].get(item.nodeid)
            completion = owner.requests.get(label)
            if completion is not None:
                outcome, value = completion["outcome"], completion["value"]
                if (phase == "clean" and outcome == "returned" and type(value) is int) or (
                    phase == "fail" and outcome == "forced-fail" and value is None
                ):
                    self.completed_controls.append(item.nodeid)
        native_pytest._set_active_owner(None)

    def pytest_exception_interact(self, node, call, report):
        if report.when != "call":
            return
        info = getattr(call, "excinfo", None)
        exc_type = getattr(info, "type", None)
        name = exc_type.__name__ if isinstance(exc_type, type) else None
        raised = None
        traceback = getattr(info, "traceback", None)
        if traceback:
            raw = getattr(traceback[-1], "_rawentry", None)
            frame = getattr(raw, "tb_frame", None)
            code = getattr(frame, "f_code", None)
            filename = getattr(code, "co_filename", None)
            line = getattr(raw, "tb_lineno", None)
            if isinstance(filename, str) and type(line) is int:
                controlled = self.dispatch.get("controlled_input")
                try:
                    if isinstance(controlled, Mapping):
                        relative = (
                            Path(filename).resolve().relative_to(Path(controlled["input_destination"]))
                        )
                    else:
                        relative = Path(filename).resolve().relative_to(Path.cwd().resolve())
                except (OSError, ValueError):
                    relative = None
                if relative is not None and ".." not in relative.parts:
                    raised = {"file": relative.as_posix(), "line": line}
        self.types[report.nodeid] = (name, raised)

    def pytest_runtest_logreport(self, report):
        if report.when == "teardown" and report.outcome == "failed":
            self.teardown_failed = True
            return
        if report.when != "call":
            return
        if report.outcome == "passed":
            kind = "passed"
        else:
            kind = "pending"
        self.rows.append({"nodeid": report.nodeid, "outcome": report.outcome, "kind": kind})

    def pytest_sessionfinish(self, session, exitstatus):
        for row in self.rows:
            if row["kind"] != "pending":
                continue
            recorded = self.types.get(row["nodeid"])
            name = recorded[0] if isinstance(recorded, tuple) else recorded
            raised = recorded[1] if isinstance(recorded, tuple) else None
            row["kind"] = "assertion" if name == "AssertionError" else "unknown"
            row["exc_type"] = name
            if isinstance(raised, dict):
                row["raise_file"] = raised["file"]
                row["raise_line"] = raised["line"]
        control_fields = {}
        phase = self.dispatch.get("native_control")
        if phase is not None:
            target_rows = [row for row in self.rows if row["nodeid"] in self.completed_controls]
            expected_outcome = "passed" if phase == "clean" else "failed"
            verified = (
                len(target_rows) == 1
                and target_rows[0]["outcome"] == expected_outcome
                and (
                    phase == "clean"
                    or target_rows[0].get("exc_type") == "MutmutProgrammaticFailException"
                )
                and all(row is target_rows[0] or row["outcome"] == "passed" for row in self.rows)
            )
            control_fields = {
                "native_control": phase,
                "completed_control_nodes": self.completed_controls,
                "control_outcome_verified": verified,
            }
        payload = (
            json.dumps(
                {
                    **control_fields,
                    "run_id": self.dispatch["run_id"],
                    "lease": self.dispatch["name"],
                    "lease_sha256": self.dispatch["sha256"],
                    "slot": self.dispatch["slot"],
                    "reports": self.rows,
                    "teardown_failed": self.teardown_failed,
                },
                sort_keys=True,
            ).encode()
            + b"\n"
        )
        _publish_record(
            Path(self.dispatch["evidence"]),
            payload,
            {"owner_id": "native-call", "sequence": self.dispatch["slot"]},
        )
        controlled = self.dispatch.get("controlled_input")
        if isinstance(controlled, Mapping):
            legacy_controlled = controlled.get("proof_class") == "legacy-controlled-1.0"
            observation = self.controlled_observation or {}
            finish = {
                "contract_version": "legacy-controlled-1.0" if legacy_controlled else "1.1",
                "kind": "legacy-controlled-input-finish"
                if legacy_controlled
                else "controlled-input-finish",
                "run_id": self.dispatch["run_id"],
                "start_ref": controlled["start_ref"],
                "lease": self.dispatch["name"],
                "lease_sha256": self.dispatch["sha256"],
                "slot": self.dispatch["slot"],
                "module_file": observation.get("module_file"),
                "nodeid": observation.get("nodeid"),
                "input_mount": observation.get("input_mount"),
                "cache_mount": observation.get("cache_mount"),
                "session_exitstatus": int(exitstatus),
            }
            if not legacy_controlled:
                observed_prefix = observation.get("observed_pycache_prefix")
                finish["observed_pycache_prefix"] = (
                    observed_prefix if observed_prefix == sys.pycache_prefix else None
                )
            finish_payload = json.dumps(finish, sort_keys=True).encode() + b"\n"
            finish_owner = (
                "legacy-controlled-input-finish" if legacy_controlled else "controlled-input-finish"
            )
            _publish_record(
                Path(self.dispatch["evidence"]),
                finish_payload,
                {"owner_id": finish_owner, "sequence": self.dispatch["slot"]},
            )


def observe_native_runner(runner, *, binding: Mapping, evidence=None):
    """Wrap the actual runner without replacing its four submit values."""
    return _ObservedRunner(runner, binding, evidence)


def observe_pytest_invocation(execute_pytest, *, binding: Mapping, invocation: Mapping):
    """Append one plugin while retaining every plugin the caller supplied."""

    def wrapper(params, **kwargs):
        if "plugins" not in kwargs or kwargs["plugins"] is None:
            supplied = []
        elif isinstance(kwargs["plugins"], (list, tuple)):
            supplied = list(kwargs["plugins"])
        else:
            raise ValueError(
                compatibility_diagnostic(
                    "unsupported-plugins", context={"shape": type(kwargs["plugins"]).__name__}
                )
            )
        if any(getattr(plugin, "_forge_native_plugin", False) for plugin in supplied):
            raise ValueError(compatibility_diagnostic("duplicate-plugin", context={}))
        copied = dict(kwargs)
        plugin_invocation = dict(invocation)
        plugin_invocation["stats"] = any(_is_native_stats_collector(plugin) for plugin in supplied)
        copied["plugins"] = [*supplied, _NativePytestPlugin(binding, plugin_invocation)]
        return execute_pytest(params, **copied)

    return wrapper


def _is_native_stats_collector(plugin):
    return type(plugin).__qualname__ == "PytestRunner.run_stats.<locals>.StatsCollector"


class _NativePytestPlugin:
    """Complete one waited request before the native stats teardown."""

    _forge_native_plugin = True

    def __init__(self, binding, invocation):
        self.binding = binding
        self.invocation = invocation
        self.completions = 0

    def pytest_runtest_teardown(self, item):
        if not self.invocation.get("stats"):
            return
        import code_forge._mutation_native_pytest as native_pytest

        label = self.invocation["requests_by_node"].get(item.nodeid)
        if label is None:
            return
        fixture = native_pytest.OWNER or native_pytest._ACTIVE_OWNER.get()
        if fixture is None:
            raise ValueError("request-mismatch")
        if label in getattr(fixture, "requests", {}):
            return
        if label not in fixture.pending:
            if hasattr(fixture, "requests"):
                return
            raise ValueError("request-mismatch")
        pending = fixture.pending[label]
        fixture.complete_child(label, process=pending["process"], receipt_path=pending["receipt_path"])
        self.completions += 1
