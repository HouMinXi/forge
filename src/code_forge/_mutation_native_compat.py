# SPDX-License-Identifier: Apache-2.0
"""Opt-in declaration and Config primitives; no launcher or runtime admission.

Binding validation here covers schema and in-memory identities only. Published
reference custody and child runtime admission are intentionally not implemented.
"""

from __future__ import annotations

import copy
import inspect
import hashlib
import importlib
import json
import math
import os
import platform
import re
import stat
import sys
import tomllib
from collections.abc import Mapping
from configparser import ConfigParser, Error as ConfigError
from dataclasses import fields, replace
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn, cast

UNSET = object()
_NATIVE_PIN = "14a7230049a5c8abd90c2bb0f7438e30da6471f5"
_CONFIG_SHA256 = "c9933b8da52e69604daf509ffb6f08904bdca408aefce3cfc3568c01ff6f1af7"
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


def measure_native_installation(python: Path) -> dict:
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
    return measure_native_artifacts(python, native_root)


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
    value = _closed(value, ("schema_version", "mode", "native_settings", "tests"), reason)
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
            if (
                type(entry["import_alias"]) is not str
                or entry["import_alias"] != "skill_evolution_mutants"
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


def _binding_inputs(context: object, roots: object, limits: object, launcher: str, phase: str) -> None:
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
    if type(context["native_pin"]) is not str or context["native_pin"] != _NATIVE_PIN:
        _refuse(reason, "unadmitted native revision")
    sources = _closed(context["native_source_digests"], _SOURCE_NAMES, reason)
    for digest in sources.values():
        _digest(digest, reason)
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
    _binding_inputs(
        {key: descriptor[key] for key in _CONTEXT_KEYS},
        descriptor["roots"],
        descriptor["limits"],
        descriptor["launcher"],
        descriptor["phase_kind"],
    )
    try:
        declaration = _declaration(descriptor["declaration"])
    except ValueError as exc:
        raise ValueError("protocol-invalid: malformed bound declaration") from exc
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


def _native_configuration() -> Any:
    """Check the exact private implementation before relying on its schema."""
    vendor = importlib.import_module("mutmut.configuration")
    source = vendor.__file__
    if source is None:
        _refuse("unsupported", "native configuration has no source identity")
    try:
        raw = Path(source).read_bytes()
    except OSError as exc:
        raise ValueError("unsupported: native configuration source is unreadable") from exc
    if hashlib.sha256(raw).hexdigest() != _CONFIG_SHA256:
        _refuse("unsupported", "unadmitted native configuration source")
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
    try:
        actual = {field.name: field.type for field in fields(vendor.Config)}
    except TypeError as exc:
        raise ValueError("unsupported: unknown native Config dataclass") from exc
    if actual != annotations:
        _refuse("unsupported", "unknown native Config field schema")
    if {item.value for item in vendor.ProcessIsolation} != {"fork", "forkserver"} or {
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


def _expected_native_fields(selector: str, options: Mapping, vendor) -> dict:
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
    expected["pytest_add_cli_args_test_selection"] = list(
        value("pytest_add_cli_args_test_selection")
    ) + list(value("tests_dir"))
    return expected


def _join_captured_fields(config: object, selector: str, options: Mapping, vendor) -> None:
    """Refuse a returned Config that the captured options and pinned defaults do not pin."""
    expected = _expected_native_fields(selector, options, vendor)
    config = cast(Any, config)
    for name in _CONFIG_FIELDS:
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
    if type(config) is not vendor.Config or set(vars(config)) != _CONFIG_FIELDS:
        _refuse(reason, "actual native Config type or field inventory mismatch")
    result = {}
    config = cast(Any, config)
    for name in sorted(_CONFIG_FIELDS):
        value = getattr(config, name)
        if name in _PATH_FIELDS:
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
        "native_pin": _NATIVE_PIN,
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
    vendor = _native_configuration()
    candidates = tuple(_read_candidate(root / name) for name in ("pyproject.toml", "setup.cfg"))
    selector, options = _parsed_options(candidates)
    _check_disk_options(selector, options)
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


def _snapshot_fields(snapshot: Mapping, vendor, descriptor: Mapping) -> dict:
    """Validate wire types before reconstructing a temporary, uninstalled Config."""
    reason = "protocol-invalid"
    values = _closed(snapshot["fields"], _CONFIG_FIELDS, reason)
    root = Path(descriptor["roots"]["project"]["absolute_path"])
    decoded = {}
    for name, value in values.items():
        if name in _PATH_FIELDS:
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
    return projected


def _selected_snapshot(value: object, vendor, descriptor: Mapping) -> Mapping:
    reason = "protocol-invalid"
    value = _closed(value, _SNAPSHOT_KEYS, reason)
    expected_header = {
        "version": 1,
        "native_pin": _NATIVE_PIN,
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
    _snapshot_fields(value, vendor, descriptor)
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
    vendor = _native_configuration()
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
    """Reread config() and check identity, digest and all 27 fields."""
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
    if set(live) != set(fields) or len(live) != 27:
        raise ValueError(
            compatibility_diagnostic("config-mismatch", context={"stage": stage, "check": "fields"})
        )
    for name in live:
        if _field_readback_differs(live[name], fields[name]):
            raise ValueError(
                compatibility_diagnostic("config-mismatch", context={"stage": stage, "field": name})
            )
    return {"stage": stage, "fields": len(live)}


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
        record = _serializable(
            {
                "version": 1,
                "kind": "child-complete",
                "run_id": request["run_id"],
                "invocation_slot": request["invocation_slot"],
                "request_id": request["request_id"],
                "nodeid": request["nodeid"],
                "producer_id": request["child_producer_id"],
                "producer_pid": runtime["producer_pid"],
                "producer_ppid": runtime["producer_ppid"],
                "request_descriptor_ref": runtime["request_descriptor_ref"],
                "observed_selector": get_mutant_under_test(),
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


def issue_baseline(evidence, *, slot, run_dir=None):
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
        rows.append(("native", None, "native", "outer", ["config-admitted"], 256, 262144))
        rows.extend(
            ("pytest", index, f"pytest-{index:02d}", "outer", ["pytest-start"], 96, 131072)
            for index in range(32)
        )
        rows.extend(
            ("child", index, f"child-{index:02d}", f"pytest-{index:02d}", ["child-complete"], 1, 16384)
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
    issued = {"run_id": registry["run_id"], "phase_kind": "baseline", "slot": slot}
    issued_bytes = json.dumps(issued, sort_keys=True).encode() + b"\n"
    _publish_record(evidence, issued_bytes, {"owner_id": f"issued-pytest-{slot:02d}", "sequence": 0})
    digest = hashlib.sha256(issued_bytes).hexdigest()
    _publish_record(
        evidence,
        (digest + "\n").encode(),
        {"owner_id": f"issued-pytest-{slot:02d}-digest", "sequence": 0},
    )
    return {
        "lease": json.loads(lease_bytes),
        "registry_name": registry_name,
        "registry_bytes": registry_bytes,
        "descriptor": json.dumps(descriptor, sort_keys=True),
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
    """Read the generated mutant files and their meta. Never import the target."""
    mutants = Path(native_root) / "mutants"
    if not mutants.is_dir():
        raise ValueError(
            compatibility_diagnostic("no-inventory", context={"detail": "mutants directory is missing"})
        )
    inventory = {}
    for meta_path in sorted(mutants.glob("*.meta")):
        source = meta_path.with_suffix("")
        if not source.is_file():
            raise ValueError(
                compatibility_diagnostic("no-inventory", context={"detail": "meta without source"})
            )
        meta = json.loads(meta_path.read_text())
        inventory[source.name] = {
            "source": str(source),
            "keys": sorted(meta.get("exit_code_by_key", {})),
            "functions": sorted(meta.get("hash_by_function_name", {})),
        }
    if not inventory:
        raise ValueError(
            compatibility_diagnostic("no-inventory", context={"detail": "no generated mutants"})
        )
    binding = dict(binding)
    binding["inventory"] = inventory
    return binding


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
    """Name the function from the admitted source, not from its runtime name."""
    source = Path(inspect.getsourcefile(function) or "")
    for entry in inventory.values():
        if Path(entry["source"]).name == source.name:
            for name in entry["functions"]:
                if name == function.__name__:
                    return f"{source.stem}.{name}"
    raise ValueError(compatibility_diagnostic("unknown-function", context={"detail": function.__name__}))


def install_child_runtime(*, binding: Mapping, request: Mapping) -> Mapping:
    """Install the verified config. The descriptor never decides the mode."""
    if "selector" not in request:
        raise ValueError(
            compatibility_diagnostic("protocol-invalid", context={"detail": "request has no selector"})
        )
    return {"selector": request["selector"], "config": _readback_config(), "mode": "child"}


def compat_wrap_in_trampoline(mutants_dict, is_classmethod=False):
    """Admit only ordinary synchronous functions. Reject the rest before the body."""
    if is_classmethod:
        raise ValueError(
            compatibility_diagnostic("unsupported", context={"detail": "classmethod is not admitted"})
        )

    def decorator(function):
        if not inspect.isfunction(function) or inspect.iscoroutinefunction(function):
            raise ValueError(
                compatibility_diagnostic("unsupported", context={"detail": "not an ordinary function"})
            )
        mutants_dict[function.__name__] = function

        def wrapper(*args, **kwargs):
            from code_forge._mutation_native_bootstrap import _check_preimport

            if not _check_preimport(mutants_dict.get("_effective_ref")):
                raise ValueError(
                    compatibility_diagnostic("config-mismatch", context={"stage": "dispatch"})
                )
            return function(*args, **kwargs)

        return wrapper

    return decorator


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
            if legacy_controlled:
                controlled["proof_class"] = "legacy-controlled-1.0"
        if claimed is not None:
            requests, invocation_contexts, request_registrations = _registered_request_mappings(
                self.evidence, self.binding, claimed
            )
            _dispatch = dict(
                claimed,
                evidence=self.evidence,
                controlled_input=controlled,
                requests_by_node=requests,
                invocation_contexts_by_node=invocation_contexts,
                request_registrations_by_node=request_registrations,
            )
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
        record = {
            "mutant_name": mutant_name,
            "tests": list(copied_tests),
            "cpu_time_limit": cpu_time_limit,
            "estimated_time": estimated_time,
            "pytest_producer_lease_ref": lease,
        }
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
        sequence = self._submitted[name]
        verdict = _classify_call(Path(self.evidence), sequence)
        record = {
            "submit_ref": f"native-submit-child-{sequence:06d}.json",
            "mutant_name": name,
            "exit_code": exit_code,
            "verdict": verdict,
        }
        payload = json.dumps(record, sort_keys=True).encode() + b"\n"
        _publish_record(
            Path(self.evidence), payload, {"owner_id": "native-result", "sequence": sequence}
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
                requests_by_node=requests,
                invocation_contexts_by_node=contexts,
                request_registrations_by_node=registrations,
            )
            try:
                result = self._runner.collect_stats(tests)
            finally:
                _dispatch = None
                _spent.add((claimed["run_id"], claimed["name"]))
                _disarm_pytest_hook()
        self.observations.append(("stats", tests, result))
        return result

    def run_clean_tests(self, tests):
        result = self._runner.run_clean_tests(tests)
        self.observations.append(("clean", tests, result))
        return result

    def run_forced_fail(self):
        result = self._runner.run_forced_fail()
        self.observations.append(("fail", result))
        return result

    def list_all_tests(self):
        result = self._runner.list_all_tests()
        self.observations.append(("list", result))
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
    snapshot = {"fields": copy.deepcopy(dict(_readback_config()))}
    if len(snapshot["fields"]) != 27:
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
            "effective_ref": copy.deepcopy(effective_ref),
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


def _arm_pytest_hook():
    """Wrap the signed environment's real pytest.main. Restore it afterwards."""
    global _pytest_original  # noqa: PLW0603 - restore the process-wide pytest hook
    import pytest

    if _pytest_original is not None:
        raise RuntimeError("pytest hook already armed")
    original = pytest.main

    class OrderedCallReportPlugin(_CallReportPlugin):
        @pytest.hookimpl(trylast=True)
        def pytest_runtest_teardown(self, item):
            super().pytest_runtest_teardown(item)

    def hooked(args=None, plugins=None):
        current = _dispatch
        if current is None:
            raise RuntimeError("pytest invoked without a dispatch")
        controlled = current.get("controlled_input")
        if isinstance(controlled, Mapping):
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
            )
        )
        supplied = [] if plugins is None else list(plugins)
        supplied.append(OrderedCallReportPlugin(current))
        return original(args, supplied)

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
        self.rows = []
        self.types = {}
        self.teardown_failed = False
        self.controlled_observation = None

    def pytest_runtest_setup(self, item):
        import code_forge._mutation_native_pytest as native_pytest

        native_pytest._set_active_owner(None)
        registration = self.dispatch.get("request_registrations_by_node", {}).get(item.nodeid)
        if registration is not None:
            native_pytest._set_active_owner(
                native_pytest.NativeChildFixture(
                    registration=registration,
                    evidence=self.dispatch.get("evidence"),
                )
            )
        request_context = self.dispatch.get("invocation_contexts_by_node", {}).get(item.nodeid)
        if request_context is not None:
            item.forge_native_invocation = request_context
        controlled = self.dispatch.get("controlled_input")
        if not isinstance(controlled, Mapping):
            return
        mounts = {}
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            fields = line.split()
            if len(fields) > 5:
                mounts[fields[4]] = fields[5].split(",")
        input_destination = controlled["input_destination"]
        cache_destination = controlled["cache_destination"]
        input_options = mounts.get(input_destination)
        cache_options = mounts.get(cache_destination)
        self.controlled_observation = {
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
        payload = (
            json.dumps(
                {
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
