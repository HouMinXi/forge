# SPDX-License-Identifier: Apache-2.0
"""Frozen declaration and native Config source contracts, not runtime receipts.

Only the named helpers with a specified input/output contract are called here.
Binding construction and artifact-chain verification need coordinator clarification;
see the accompanying requirement inventory. Missing APIs are never skipped.
"""

import ast
import copy
import hashlib
import importlib
import json
import math
import os
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import fields
from importlib.metadata import version
from pathlib import Path

import pytest


_ENV_KEY = "FORGE_MUTMUT_NATIVE_EXEC"
_CONFIG_SOURCE_SHA256 = "c9933b8da52e69604daf509ffb6f08904bdca408aefce3cfc3568c01ff6f1af7"
_SETTINGS_BYTES = (
    b'{"dependency_tracking_depth":-1,"max_stack_depth":-1,'
    b'"mutate_only_covered_lines":false,"process_isolation":"fork",'
    b'"track_dependencies":false}'
)
_SETTINGS_SHA256 = "c9160140a0e1dc22378b82f57a5ab501b54f21a21937870201993a27c03e65a3"
_SETTINGS = {
    "track_dependencies": False,
    "max_stack_depth": -1,
    "dependency_tracking_depth": -1,
    "mutate_only_covered_lines": False,
    "process_isolation": "fork",
}
_CANONICAL_DECLARATION = (
    b'{"mode":"cooperative-prefix","native_settings":'
    + _SETTINGS_BYTES
    + b',"schema_version":1,"tests":[{"expected_fail_line":11,'
    b'"import_alias":"skill_evolution_mutants",'
    b'"nodeid":"tests/test_subject.py::test_caf\xc3\xa9",'
    b'"request_id":"answer-1","role":"target","target_sha256":"'
    b'759f5fb11925215ee2bc95d02023cfe53d37e988d2a9bb55693984fddcf72631",'
    b'"target_source":"subject.py","test_sha256":"'
    b'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
    b'"test_source":"tests/test_subject.py","value_oracle_line":10},'
    b'{"nodeid":"tests/test_subject.py::test_no_target","role":"no-target",'
    b'"test_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
    b'"test_source":"tests/test_subject.py"}]}'
)

_PATH_FIELDS = ("also_copy", "source_paths", "resolved_mutated_source_paths")
_STRING_ARRAY_FIELDS = (
    "only_mutate",
    "do_not_mutate",
    "do_not_mutate_patterns",
    "pytest_add_cli_args",
    "pytest_add_cli_args_test_selection",
    "type_check_command",
    "cache_invalidation_files",
    "cache_invalidation_exclude",
)
_INT_FIELDS = ("max_stack_depth", "dependency_tracking_depth", "max_forkserver_restarts")
_BOOL_FIELDS = (
    "debug",
    "mutate_only_covered_lines",
    "use_setproctitle",
    "track_dependencies",
    "use_git_change_detection",
    "log_to_file",
)
_NUMBER_FIELDS = ("timeout_multiplier", "timeout_constant")
_STRING_FIELDS = ("on_dependency_change", "log_file_path")
_ALL_FIELDS = frozenset(
    _PATH_FIELDS
    + _STRING_ARRAY_FIELDS
    + _INT_FIELDS
    + _BOOL_FIELDS
    + _NUMBER_FIELDS
    + _STRING_FIELDS
    + ("process_isolation", "forkserver_warmup", "preload_modules_file")
)
_OVERLAY_FIELDS = frozenset(_SETTINGS)


def _raw(declaration):
    """Producer input may deliberately retain whitespace and Unicode escapes."""
    return " \n" + json.dumps(declaration, ensure_ascii=True, indent=2) + "\n "


def _changed(declaration, path, value):
    result = copy.deepcopy(declaration)
    cursor = result
    for part in path[:-1]:
        cursor = cursor[part]
    cursor[path[-1]] = value
    return result


@contextmanager
def _refused(reason):
    """The contract fixes reason codes, not a public exception class."""
    with pytest.raises(Exception, match=rf"\b(?:{reason})\b") as caught:
        yield
    assert not isinstance(caught.value, (AssertionError, AttributeError, ImportError, NameError)), (
        "an API/import/assertion failure is not a compatibility refusal"
    )


@pytest.fixture
def compat():
    # Collection must succeed without the future module; execution must not skip it.
    return importlib.import_module("code_forge._mutation_native_compat")


@pytest.fixture
def declaration():
    # Parsing tests need schema-shaped identities, not target imports or file IO.
    return json.loads(_CANONICAL_DECLARATION)


@pytest.fixture
def counted_environment():
    class Environment(Mapping):
        def __init__(self, values):
            self._data = values
            self.lookups = []

        def __getitem__(self, key):
            self.lookups.append(key)
            return self._data[key]

        def __contains__(self, key):
            self.lookups.append(key)
            return key in self._data

        def __iter__(self):
            raise AssertionError("capture must not enumerate the environment")

        def __len__(self):
            return len(self._data)

    return Environment


@pytest.fixture
def native_configuration(tmp_path):
    """Use installed, hash-pinned vendor code; restore state independently."""
    assert version("mutmut") == "3.8.0", "install the isolated native test requirements"
    configuration = importlib.import_module("mutmut.configuration")
    source_file = configuration.__file__
    assert source_file is not None
    source = Path(source_file).read_bytes()
    assert hashlib.sha256(source).hexdigest() == _CONFIG_SOURCE_SHA256
    assert len(fields(configuration.Config)) == 27
    assert {field.name for field in fields(configuration.Config)} == _ALL_FIELDS
    previous_cwd = Path.cwd()
    # Preserve dynamic native state access from the frozen tests.
    previous_cache = getattr(configuration, "_config")  # noqa: B009
    try:
        os.chdir(tmp_path)
        setattr(configuration, "_config", None)  # noqa: B010
        yield configuration
    finally:
        setattr(configuration, "_config", previous_cache)  # noqa: B010
        os.chdir(previous_cwd)


def _write_native_candidates(root, *, pyproject=None, setup_extra=""):
    (root / "subject.py").write_bytes(b"def canonical():\n    return 7\n")
    (root / "tests").mkdir(exist_ok=True)
    setup = (
        "[mutmut]\nsource_paths=subject.py\n"
        "pytest_add_cli_args_test_selection=tests/test_subject.py::test_target\n" + setup_extra
    )
    (root / "setup.cfg").write_text(setup, encoding="utf-8")
    if pyproject is not None:
        (root / "pyproject.toml").write_text(pyproject, encoding="utf-8")


def _assert_complete_types(config, vendor):
    assert type(config) is vendor.Config
    assert set(vars(config)) == _ALL_FIELDS
    for name in _PATH_FIELDS:
        assert type(getattr(config, name)) is list, name
        assert all(isinstance(item, Path) for item in getattr(config, name)), name
    for name in _STRING_ARRAY_FIELDS:
        assert type(getattr(config, name)) is list, name
        assert all(type(item) is str for item in getattr(config, name)), name
    for name in _INT_FIELDS:
        assert type(getattr(config, name)) is int, name
    for name in _BOOL_FIELDS:
        assert type(getattr(config, name)) is bool, name
    for name in _NUMBER_FIELDS:
        assert type(getattr(config, name)) in (int, float), name
        assert type(getattr(config, name)) is int or math.isfinite(getattr(config, name)), name
    for name in _STRING_FIELDS:
        assert type(getattr(config, name)) is str, name
    assert type(config.process_isolation) is vendor.ProcessIsolation
    assert type(config.forkserver_warmup) is vendor.ForkServerWarmup
    assert config.preload_modules_file is None or type(config.preload_modules_file) is str


def _assert_typed_equal(actual, expected):
    assert type(actual) is type(expected)
    if isinstance(actual, list):
        assert len(actual) == len(expected)
        for left, right in zip(actual, expected, strict=True):
            _assert_typed_equal(left, right)
    else:
        assert actual == expected


# The opening docstring belongs to the preserved partial predecessor.
# The accepted successor contracts below supply its former missing seam shapes.
# Successor seam fixtures are synthetic shapes, not runtime custody evidence.
_NATIVE_PIN = "14a7230049a5c8abd90c2bb0f7438e30da6471f5"
_NATIVE_SOURCE_NAMES = (
    "configuration.py",
    "stats.py",
    "mutation/trampoline.py",
    "mutation/trampoline_templates.py",
    "runners/harness.py",
    "workers/isolation.py",
    "__main__.py",
)
_LEGACY_IDENTITIES = (
    "reviewed_source_id",
    "input_manifest_digest",
    "selection_digest",
    "existing_config_digest",
    "execution_policy_digest",
    "target_id",
)
_LIMIT_VALUES = {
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
_DERIVED_DESCRIPTOR_KEYS = frozenset(
    {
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
    }
)
_SNAPSHOT_KEYS = frozenset(
    {
        "version",
        "native_pin",
        "phase",
        "project_root_id",
        "candidate_files",
        "selector",
        "fields",
    }
)
_DEFAULT_COPIES = (
    "tests",
    "test",
    "setup.cfg",
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "pdm.lock",
)
_DISK_BAD_OPTIONS = (
    ("also_copy", [1]),
    ("source_paths", [1]),
    ("paths_to_mutate", [1]),
    ("only_mutate", [1]),
    ("do_not_mutate", [1]),
    ("do_not_mutate_patterns", [1]),
    ("pytest_add_cli_args", [1]),
    ("pytest_add_cli_args_test_selection", [1]),
    ("tests_dir", [1]),
    ("type_check_command", [1]),
    ("cache_invalidation_files", [1]),
    ("cache_invalidation_exclude", [1]),
    ("max_stack_depth", False),
    ("dependency_tracking_depth", False),
    ("max_forkserver_restarts", False),
    ("debug", 0),
    ("mutate_only_covered_lines", 0),
    ("use_setproctitle", 0),
    ("track_dependencies", 0),
    ("use_git_change_detection", 0),
    ("log_to_file", 0),
    ("timeout_multiplier", True),
    ("timeout_constant", True),
    ("timeout_multiplier", float("nan")),
    ("timeout_constant", float("inf")),
    ("process_isolation", "invalid"),
    ("forkserver_warmup", "invalid"),
    ("on_dependency_change", 1),
    ("log_file_path", 1),
    ("preload_modules_file", 1),
)


def _json_bytes(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _source_ref(role, value):
    if value is None:
        return None
    digest = hashlib.sha256(value).hexdigest()
    extension = "toml" if role == "pyproject" else "cfg"
    return {
        "name": f"config-candidates/{role}-{digest}.{extension}",
        "bytes": len(value),
        "sha256": digest,
    }


def _synthetic_ref(name):
    # Shape only; no physical file or live producer/lease is claimed.
    return {"name": name, "bytes": 3, "sha256": hashlib.sha256(b"{}\n").hexdigest()}


def _binding_arguments(root, declaration, *, phase="native", launcher="legacy-direct"):
    registered = launcher == "registered"
    namespace = "sandbox" if registered else "host"
    project = Path("/workspace") if registered else root
    roots = {
        "project": {"namespace": namespace, "absolute_path": str(project), "custody_id": "1" * 32},
        "evidence": {
            "namespace": namespace,
            "absolute_path": str(project.parent / "evidence"),
            "custody_id": "2" * 32,
        },
        "outside": {
            "namespace": namespace,
            "absolute_path": str(project.parent / (project.name + "-outside")),
            "custody_id": "3" * 32,
        },
    }
    context = {
        "run_id": "4" * 32,
        **{name: ("synthetic-" + name if registered else None) for name in _LEGACY_IDENTITIES},
        "native_pin": _NATIVE_PIN,
        "native_source_digests": {
            name: (
                _CONFIG_SOURCE_SHA256
                if name == "configuration.py"
                else hashlib.sha256(name.encode("ascii")).hexdigest()
            )
            for name in _NATIVE_SOURCE_NAMES
        },
        "implementation_digest": "5" * 64,
        "interpreter_digest": "6" * 64,
        "selected_config_ref": None,
        "effective_config_ref": None,
        "generation_ref": None,
        "producer_registry_ref": _synthetic_ref("producer-registry.json"),
        "baseline_pytest_producer_lease_ref": (
            _synthetic_ref("leases/pytest-00.json") if phase == "baseline" else None
        ),
    }
    return {
        "raw": _raw(declaration),
        "launcher": launcher,
        "phase_kind": phase,
        "context": context,
        "roots": roots,
        "limits": dict(_LIMIT_VALUES, owner_limits_ref=_synthetic_ref("owner-limits.json")),
    }


@contextmanager
def _value_error(reason):
    with pytest.raises(ValueError, match=rf"^{reason}:") as caught:
        yield caught
    assert type(caught.value) is ValueError


def _assert_json_exact(actual, expected):
    if isinstance(expected, dict):
        assert isinstance(actual, Mapping)
        assert set(actual) == set(expected)
        assert all(type(key) is str for key in actual)
        for key in expected:
            _assert_json_exact(actual[key], expected[key])
    elif isinstance(expected, list):
        assert type(actual) is list
        assert len(actual) == len(expected)
        for left, right in zip(actual, expected, strict=True):
            _assert_json_exact(left, right)
    else:
        assert type(actual) is type(expected)
        assert actual == expected


def _tree_state(root):
    return {
        p.relative_to(root).as_posix(): (
            ("link", os.readlink(p))
            if p.is_symlink()
            else ("dir",)
            if p.is_dir()
            else ("file", p.read_bytes())
        )
        for p in root.rglob("*")
    }


def _project_fields(config, root, vendor):
    _assert_complete_types(config, vendor)
    result = {}
    for name in sorted(_ALL_FIELDS):
        value = getattr(config, name)
        if name in _PATH_FIELDS:
            result[name] = []
            for path in value:
                if path.is_absolute():
                    suffix = path.relative_to(root).as_posix()
                    form = "absolute"
                else:
                    assert ".." not in path.parts
                    suffix, form = path.as_posix(), "relative"
                result[name].append({"form": form, "root": "project", "value": suffix})
        elif name in ("process_isolation", "forkserver_warmup"):
            result[name] = value.value
        else:
            result[name] = copy.deepcopy(value)
    assert config.resolved_mutated_source_paths == [
        root / "mutants" / path for path in config.source_paths
    ]
    assert all(path.is_absolute() for path in config.resolved_mutated_source_paths)
    return result


def _assert_snapshot(snapshot, config, root, vendor, binding, candidates, selector, phase):
    assert set(snapshot) == _SNAPSHOT_KEYS
    assert set(snapshot["fields"]) == _ALL_FIELDS
    expected = {
        "version": 1,
        "native_pin": _NATIVE_PIN,
        "phase": phase,
        "project_root_id": binding["run_descriptor"]["roots"]["project"]["custody_id"],
        "candidate_files": {
            role: _source_ref(role, data)
            for role, data in zip(("pyproject", "setup"), candidates, strict=True)
        },
        "selector": selector,
        "fields": _project_fields(config, root, vendor),
    }
    _assert_json_exact(snapshot, expected)
    return expected


def _toml_text(declaration, options=None):
    values = {
        "source_paths": [declaration["tests"][0]["target_source"]],
        "pytest_add_cli_args_test_selection": [entry["nodeid"] for entry in declaration["tests"]],
    }
    values.update(options or {})

    def encode(value):
        if type(value) is float and not math.isfinite(value):
            return "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")
        return json.dumps(value, ensure_ascii=False)

    return "[tool.mutmut]\n" + "".join(f"{key}={encode(value)}\n" for key, value in values.items())


def _selection_project(root, declaration, *, pyproject=None, setup_extra="", setup=True):
    source = root / declaration["tests"][0]["target_source"]
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"def canonical():\n    return 7\n")
    (root / "tests").mkdir(exist_ok=True)
    text = (
        "[mutmut]\nsource_paths=" + declaration["tests"][0]["target_source"] + "\n"
        "pytest_add_cli_args_test_selection=\n"
        + "".join("    " + item["nodeid"] + "\n" for item in declaration["tests"])
        + setup_extra
    )
    if setup:
        (root / "setup.cfg").write_bytes(text.encode("utf-8"))
    if pyproject is not None:
        (root / "pyproject.toml").write_bytes(pyproject.encode("utf-8"))


@contextmanager
def _native_calls(vendor):
    # Observe real function entries without replacing the native loader/getter.
    import sys

    previous = sys.getprofile()
    counts = {"load": 0, "getter": 0}
    codes = {vendor._load_config.__code__: "load", vendor.config.__code__: "getter"}

    def profile(frame, event, arg):
        if event == "call" and frame.f_code in codes:
            counts[codes[frame.f_code]] += 1

    try:
        sys.setprofile(profile)
        yield counts
    finally:
        sys.setprofile(previous)


def _make_unpublished(compat, vendor, root, declaration, *, equal=False, kind="int", warmup="collect"):
    options = {
        "also_copy": [".", "assets", str(root / "contained-assets")],
        "only_mutate": ["subject.py"],
        "do_not_mutate": ["excluded.py"],
        "do_not_mutate_patterns": ["literal/../pattern*"],
        "pytest_add_cli_args": ["-q"],
        "max_stack_depth": -1 if equal else 7,
        "dependency_tracking_depth": -1 if equal else 5,
        "track_dependencies": not equal,
        "mutate_only_covered_lines": not equal,
        "process_isolation": "fork" if equal else "forkserver",
        "forkserver_warmup": warmup,
        "max_forkserver_restarts": 4,
        "debug": True,
        "use_setproctitle": False,
        "use_git_change_detection": False,
        "type_check_command": [],
        "cache_invalidation_files": ["lock.txt"],
        "cache_invalidation_exclude": ["ignored*"],
        "on_dependency_change": "warn",
        "log_to_file": False,
        "log_file_path": "mutants/retained.log",
        "timeout_multiplier": 17 if kind == "int" else 17.0,
        "timeout_constant": 3.0,
    }
    _selection_project(root, declaration, pyproject=_toml_text(declaration, options))
    args = _binding_arguments(root, declaration)
    native_binding = compat.prepare_native_binding(**args)
    selected, snapshot, candidates = compat.select_requested_native_config(
        project_root=root, binding=native_binding
    )
    assert type(selected) is vendor.Config
    selected_values = copy.deepcopy(vars(selected))
    selected_snapshot = copy.deepcopy(snapshot)
    requested = copy.deepcopy(_SETTINGS)
    effective = compat.apply_requested_native_config(selected, requested_settings=requested)
    assert type(effective) is vendor.Config
    assert effective is not selected
    assert vendor._config is effective
    assert vendor.config() is effective
    return {
        "selected": selected,
        "effective": effective,
        "native_binding": native_binding,
        "view": {"native_binding": native_binding, "selected_snapshot": snapshot},
        "selected_values": selected_values,
        "selected_snapshot": selected_snapshot,
        "candidates": candidates,
        "requested": requested,
        "options": options,
    }


@pytest.fixture
def unpublished(compat, native_configuration, tmp_path, declaration):
    return _make_unpublished(compat, native_configuration, tmp_path, declaration)


def _mutable_ids(value):
    if isinstance(value, Mapping):
        return {id(value)} | set().union(*(_mutable_ids(v) for v in value.values()), set())
    if isinstance(value, list):
        return {id(value)} | set().union(*(_mutable_ids(v) for v in value), set())
    return set()


class TestDeclaration:
    @pytest.mark.parametrize(
        ("field", "change", "reason"),
        [
            ("native_exec_raw", "space", "source-drift: original declaration identity mismatch"),
            (
                "native_exec_expected_raw_sha256",
                "digest",
                "source-drift: original declaration identity mismatch",
            ),
            (
                "native_exec_expected_canonical_sha256",
                "digest",
                "source-drift: canonical declaration identity mismatch",
            ),
            (
                "native_exec_expected_canonical_sha256",
                "null",
                "protocol-invalid: expected a lowercase SHA-256 identity",
            ),
        ],
        ids=["raw-text", "raw-digest", "canonical-digest", "mixed-null"],
    )
    def test_detached_refusal_publishes_terminal_result(
        self, tmp_path, monkeypatch, run_detached_payload, declaration, field, change, reason
    ):
        from unittest.mock import Mock

        from code_forge import mutation

        raw = _raw(declaration)
        monkeypatch.setenv(_ENV_KEY, raw)
        spawn = Mock()
        spawn.return_value.wait.return_value = 0
        monkeypatch.setattr(subprocess, "Popen", spawn)
        result_path = tmp_path / "result.json"
        assert mutation.launch_detached_mutation(["subject.py"], ["pytest"], tmp_path, result_path)
        script = spawn.call_args.args[0][2]
        (assignment,) = [
            node
            for node in ast.parse(script).body
            if isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == field
        ]
        value = {"space": raw + " ", "digest": "0" * 64, "null": None}[change]
        if change == "space":
            assert json.loads(value) == declaration
        assert ast.literal_eval(assignment.value) != value
        lines = script.splitlines(keepends=True)
        lines[assignment.lineno - 1 : assignment.end_lineno] = [f"{field} = {value!r}\n"]
        run = Mock()
        monkeypatch.setattr(mutation, "run_mutation", run)
        run_detached_payload("".join(lines))

        run.assert_not_called()
        result = json.loads(result_path.read_text())
        assert result["status"] == "error"
        assert result["message"] == reason
        assert result["infra_errors"] == [reason]
        assert result["completed_measurement"] is False
        assert result["baseline_passed"] is False
        assert result["inventory"] == {}

    @pytest.mark.parametrize("present", [False, True], ids=["absent", "present"])
    def test_capture_one_lookup_exact_text(self, compat, declaration, counted_environment, present):
        raw = _raw(declaration)
        env = counted_environment({_ENV_KEY: raw} if present else {})
        captured = compat.capture_native_exec_declaration(environ=env)
        assert env.lookups == [_ENV_KEY]
        assert captured == (raw if present else None)
        assert captured is None or type(captured) is str

    @pytest.mark.parametrize(
        "raw",
        ["", " \t\n", "null", "false", "{"],
        ids=["empty", "whitespace", "null", "false", "broken-json"],
    )
    def test_capture_does_not_replace_present_malformed_text(self, compat, counted_environment, raw):
        env = counted_environment({_ENV_KEY: raw})
        assert compat.capture_native_exec_declaration(environ=env) == raw
        assert env.lookups == [_ENV_KEY]
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(raw)

    def test_explicit_absence_does_not_read_later_environment(self, compat, declaration, monkeypatch):
        monkeypatch.setenv(_ENV_KEY, _raw(declaration))
        assert compat.validate_native_exec_declaration(None) is None
        assert (
            compat.validate_native_exec_declaration(
                None, expected_raw_sha256=None, expected_canonical_sha256=None
            )
            is None
        )

    def test_valid_noncanonical_text_yields_exact_mapping(self, compat, declaration):
        validated = compat.validate_native_exec_declaration(_raw(declaration))
        assert isinstance(validated, Mapping)
        assert validated == declaration
        assert type(validated["schema_version"]) is int
        assert type(validated["native_settings"]["track_dependencies"]) is bool

    def test_declared_import_alias_is_a_bounded_module_name(self, compat, declaration):
        for alias in ("skill_evolution_mutants", "alternate_subject_2", "_local", "a" * 64):
            candidate = _changed(declaration, ("tests", 0, "import_alias"), alias)
            assert compat.validate_native_exec_declaration(_raw(candidate)) == candidate
        for alias in ("", "a" * 65, "a.b", "a/b", "1name", "__other__", "class", "caf\u00e9", True):
            candidate = _changed(declaration, ("tests", 0, "import_alias"), alias)
            with _refused("invalid-declaration"):
                compat.validate_native_exec_declaration(_raw(candidate))

    def test_canonicalization_exact_utf8_bytes_without_lf(self, compat, declaration):
        result = compat.canonicalize_native_exec_declaration(declaration)
        assert type(result) is bytes
        assert result == _CANONICAL_DECLARATION
        assert not result.endswith(b"\n")
        assert b"caf\xc3\xa9" in result
        assert b"\\u00e9" not in result

    @pytest.mark.parametrize("raw_present", [False, True], ids=["absent", "present"])
    @pytest.mark.parametrize("raw_digest_state", ["null", "correct", "mismatch"])
    @pytest.mark.parametrize("canonical_digest_state", ["null", "correct", "mismatch"])
    def test_strict_detached_triples(
        self, compat, declaration, raw_present, raw_digest_state, canonical_digest_state
    ):
        text = _raw(declaration)
        raw = text if raw_present else None
        raw_states = {
            "null": None,
            "correct": hashlib.sha256(text.encode()).hexdigest(),
            "mismatch": "0" * 64,
        }
        canonical_states = {
            "null": None,
            "correct": hashlib.sha256(_CANONICAL_DECLARATION).hexdigest(),
            "mismatch": "f" * 64,
        }
        kwargs = {
            "expected_raw_sha256": raw_states[raw_digest_state],
            "expected_canonical_sha256": canonical_states[canonical_digest_state],
        }
        accepted = (raw_present and raw_digest_state == canonical_digest_state == "correct") or (
            not raw_present and raw_digest_state == canonical_digest_state == "null"
        )
        if accepted:
            assert compat.validate_native_exec_declaration(raw, **kwargs) == (
                declaration if raw_present else None
            )
        else:
            with _refused("invalid-declaration|source-drift|protocol-invalid"):
                compat.validate_native_exec_declaration(raw, **kwargs)

    @pytest.mark.parametrize("parameter", ["expected_raw_sha256", "expected_canonical_sha256"])
    @pytest.mark.parametrize("raw_present", [False, True], ids=["absent", "present"])
    @pytest.mark.parametrize("value", [None, "a" * 64], ids=["null", "digest"])
    def test_exactly_one_expected_parameter_is_invalid(
        self, compat, declaration, parameter, raw_present, value
    ):
        raw = _raw(declaration) if raw_present else None
        with _refused("invalid-declaration|protocol-invalid"):
            compat.validate_native_exec_declaration(raw, **{parameter: value})

    @pytest.mark.parametrize("parameter", ["expected_raw_sha256", "expected_canonical_sha256"])
    @pytest.mark.parametrize(
        "bad",
        ["", "a" * 63, "a" * 65, "A" * 64, "g" * 64, 0, False, b"a" * 64, []],
        ids=["empty", "short", "long", "uppercase", "nonhex", "int", "bool", "bytes", "array"],
    )
    def test_expected_digest_types_and_spelling(self, compat, declaration, parameter, bad):
        raw = _raw(declaration)
        kwargs = {
            "expected_raw_sha256": hashlib.sha256(raw.encode()).hexdigest(),
            "expected_canonical_sha256": hashlib.sha256(_CANONICAL_DECLARATION).hexdigest(),
        }
        kwargs[parameter] = bad
        with _refused("invalid-declaration|protocol-invalid"):
            compat.validate_native_exec_declaration(raw, **kwargs)

    def test_canonical_equivalent_raw_tamper_refuses_raw_digest(self, compat, declaration):
        raw = _raw(declaration)
        changed = raw + " "
        # Only the raw comparison can detect this: canonical content is unchanged.
        assert json.loads(changed) == json.loads(raw)
        with _refused("invalid-declaration|source-drift|protocol-invalid"):
            compat.validate_native_exec_declaration(
                changed,
                expected_raw_sha256=hashlib.sha256(raw.encode()).hexdigest(),
                expected_canonical_sha256=hashlib.sha256(_CANONICAL_DECLARATION).hexdigest(),
            )

    def test_canonical_digest_is_checked_independently(self, compat, declaration):
        raw = _raw(declaration)
        with _refused("invalid-declaration|source-drift|protocol-invalid"):
            compat.validate_native_exec_declaration(
                raw,
                expected_raw_sha256=hashlib.sha256(raw.encode()).hexdigest(),
                expected_canonical_sha256="0" * 64,
            )

    def test_already_canonical_input_may_have_equal_digests(self, compat, declaration):
        raw = _CANONICAL_DECLARATION.decode("utf-8")
        digest = hashlib.sha256(_CANONICAL_DECLARATION).hexdigest()
        assert (
            compat.validate_native_exec_declaration(
                raw, expected_raw_sha256=digest, expected_canonical_sha256=digest
            )
            == declaration
        )

    @pytest.mark.parametrize(
        "raw",
        ["", " \t\n", "null", "false", "[]", "1", '"text"', "{}", "{", b"{}", {}, False, 1, "\ud800"],
        ids=[
            "empty",
            "space",
            "null",
            "false-json",
            "array",
            "number",
            "string",
            "empty-object",
            "syntax",
            "bytes",
            "mapping",
            "python-bool",
            "python-int",
            "surrogate-input",
        ],
    )
    def test_absent_is_not_malformed_or_wrong_type(self, compat, raw):
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(raw)

    @pytest.mark.parametrize(
        "needle,replacement",
        [
            ('"schema_version": 1', '"schema_version": 1, "schema_version": 1'),
            ('"track_dependencies": false', '"track_dependencies": false, "track_dependencies": false'),
            ('"role": "target"', '"role": "target", "role": "target"'),
        ],
        ids=["root", "settings", "test-entry"],
    )
    def test_duplicate_keys_refuse_even_if_values_equal(self, compat, declaration, needle, replacement):
        raw = json.dumps(declaration)
        assert raw.count(needle) == 1
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(raw.replace(needle, replacement))

    @pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
    def test_nonfinite_json_refuses(self, compat, declaration, token):
        raw = json.dumps(declaration).replace('"schema_version": 1', '"schema_version": ' + token)
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(raw)

    @pytest.mark.parametrize(
        "path,bad",
        [
            (("schema_version",), True),
            (("schema_version",), 1.0),
            (("schema_version",), "1"),
            (("schema_version",), 2),
            (("mode",), "other"),
            (("mode",), None),
            (("native_settings",), None),
            (("tests",), None),
            (("tests",), {}),
            (("tests", 0), None),
            (("tests", 0, "role"), "unknown"),
            (("tests", 0, "value_oracle_line"), True),
            (("tests", 0, "value_oracle_line"), 0),
            (("tests", 0, "expected_fail_line"), -1),
            (("tests", 0, "expected_fail_line"), 1.5),
            (("tests", 0, "expected_fail_line"), 10),
            (("tests", 0, "import_alias"), "subject.module"),
            (("tests", 0, "nodeid"), ""),
            (("tests", 0, "nodeid"), "tests/*::test_target"),
            (("tests", 0, "nodeid"), "tests/test_subject.py::test_?"),
            (("tests", 0, "nodeid"), "tests/x.py::test_\n"),
            (("tests", 0, "nodeid"), "tests/x.py::test_\x7f"),
            (("tests", 0, "test_sha256"), "A" * 64),
            (("tests", 0, "test_sha256"), "g" * 64),
            (("tests", 0, "target_sha256"), "a" * 63),
            (("tests", 0, "target_sha256"), None),
            (("tests", 0, "request_id"), ""),
            (("tests", 0, "request_id"), "a" * 65),
            (("tests", 0, "request_id"), "caf\u00e9"),
            (("tests", 0, "request_id"), "a/b"),
            (("tests", 0, "target_source"), "subject.txt"),
            (("tests", 0, "nodeid"), "tests/x.py::test_\ud800"),
        ],
        ids=[
            "version-bool",
            "version-float",
            "version-string",
            "version-unknown",
            "mode-unknown",
            "mode-null",
            "settings-null",
            "tests-null",
            "tests-object",
            "entry-null",
            "role-unknown",
            "line-bool",
            "line-zero",
            "line-negative",
            "line-float",
            "same-lines",
            "alias-unsupported",
            "node-empty",
            "node-star",
            "node-question",
            "node-control",
            "node-del",
            "hash-uppercase",
            "hash-nonhex",
            "hash-short",
            "hash-null",
            "request-empty",
            "request-long",
            "request-nonascii",
            "request-slash",
            "target-extension",
            "escaped-surrogate",
        ],
    )
    def test_closed_schema_types_values_and_node_bounds(self, compat, declaration, path, bad):
        with _refused("invalid-declaration|unsupported-setting|unsupported"):
            compat.validate_native_exec_declaration(_raw(_changed(declaration, path, bad)))

    @pytest.mark.parametrize("section", ["root", "target", "no-target"])
    def test_every_required_field_is_required(self, compat, declaration, section):
        original = (
            declaration if section == "root" else declaration["tests"][0 if section == "target" else 1]
        )
        for key in original:
            changed = copy.deepcopy(declaration)
            target = changed if section == "root" else changed["tests"][0 if section == "target" else 1]
            del target[key]
            with _refused("invalid-declaration"):
                compat.validate_native_exec_declaration(_raw(changed))

    @pytest.mark.parametrize("section", ["root", "target", "no-target"])
    def test_every_required_field_rejects_null(self, compat, declaration, section):
        original = (
            declaration if section == "root" else declaration["tests"][0 if section == "target" else 1]
        )
        for key in original:
            changed = copy.deepcopy(declaration)
            target = changed if section == "root" else changed["tests"][0 if section == "target" else 1]
            target[key] = None
            with _refused("invalid-declaration"):
                compat.validate_native_exec_declaration(_raw(changed))

    @pytest.mark.parametrize("section", ["root", "target", "no-target"])
    def test_unknown_fields_refuse(self, compat, declaration, section):
        target = (
            declaration if section == "root" else declaration["tests"][0 if section == "target" else 1]
        )
        target["unexpected"] = "no implicit extension"
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(_raw(declaration))

    @pytest.mark.parametrize(
        "key",
        [
            "request_id",
            "target_source",
            "target_sha256",
            "import_alias",
            "value_oracle_line",
            "expected_fail_line",
        ],
    )
    def test_no_target_forbids_each_target_only_field(self, compat, declaration, key):
        declaration["tests"][1][key] = declaration["tests"][0][key]
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(_raw(declaration))

    @pytest.mark.parametrize("field", ["test_source", "target_source"])
    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "/subject.py",
            "C:subject.py",
            "C:/subject.py",
            "a\\subject.py",
            "a//subject.py",
            "./subject.py",
            "a/../subject.py",
            "../subject.py",
            "a/./subject.py",
            "a/subject.py/",
            "a/\x00subject.py",
            "a/\x01subject.py",
            "a/\x7fsubject.py",
        ],
        ids=[
            "empty",
            "absolute",
            "drive-relative",
            "drive-absolute",
            "backslash",
            "empty-segment",
            "dot-prefix",
            "parent-inside",
            "parent-prefix",
            "dot-inside",
            "trailing-slash",
            "nul",
            "control",
            "del",
        ],
    )
    def test_relative_path_bounds(self, compat, declaration, field, bad):
        declaration["tests"][0][field] = bad
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(_raw(declaration))

    @pytest.mark.parametrize("count", [1, 32])
    def test_allowed_test_counts(self, compat, declaration, count):
        target, no_target = declaration["tests"]
        declaration["tests"] = [target] + [
            dict(no_target, nodeid=f"tests/test_subject.py::test_no_target_{i}")
            for i in range(count - 1)
        ]
        declaration["tests"][0]["request_id"] = "A_" + "a" * 61 + "-"
        assert compat.validate_native_exec_declaration(_raw(declaration)) == declaration

    @pytest.mark.parametrize("kind", ["empty", "too-many", "no-target", "two-targets", "same-node"])
    def test_count_role_and_uniqueness_errors(self, compat, declaration, kind):
        target, no_target = declaration["tests"]
        if kind == "empty":
            declaration["tests"] = []
        elif kind == "too-many":
            declaration["tests"] = [target] + [
                dict(no_target, nodeid=f"tests/test_subject.py::test_no_target_{i}") for i in range(32)
            ]
        elif kind == "no-target":
            declaration["tests"] = [no_target]
        elif kind == "two-targets":
            declaration["tests"].append(
                dict(target, nodeid="tests/x.py::test_second", request_id="other")
            )
        else:
            no_target["nodeid"] = target["nodeid"]
        with _refused("invalid-declaration|limit-exceeded"):
            compat.validate_native_exec_declaration(_raw(declaration))

    def test_payload_boundary_counts_utf8_bytes_not_characters(self, compat, declaration):
        raw = _CANONICAL_DECLARATION.decode("utf-8")
        padded = raw + " " * (65536 - len(raw.encode("utf-8")))
        assert len(padded.encode("utf-8")) == 65536
        assert compat.validate_native_exec_declaration(padded) == declaration
        with _refused("invalid-declaration|limit-exceeded"):
            compat.validate_native_exec_declaration(padded + " ")
        # The node fits the character bound but exceeds its UTF-8 byte bound.
        declaration["tests"][0]["nodeid"] = "x" * 4090 + "\u00e9" * 6
        with _refused("invalid-declaration|limit-exceeded"):
            compat.validate_native_exec_declaration(json.dumps(declaration, ensure_ascii=False))

    def test_multibyte_declaration_limit_is_independent_of_string_limit(self, compat, declaration):
        target, no_target = declaration["tests"]
        target["nodeid"] = "tests/x.py::test_" + "\u00e9" * 1500
        declaration["tests"] = [target] + [
            dict(no_target, nodeid=f"tests/x.py::test_{i}_" + "\u00e9" * 1500) for i in range(31)
        ]
        raw = json.dumps(declaration, ensure_ascii=False, separators=(",", ":"))
        assert len(raw) < 65536 < len(raw.encode("utf-8"))
        assert all(len(node["nodeid"].encode("utf-8")) <= 4096 for node in declaration["tests"])
        with _refused("invalid-declaration|limit-exceeded"):
            compat.validate_native_exec_declaration(raw)

    @pytest.mark.parametrize("field", ["test_source", "target_source"])
    def test_path_string_byte_limit(self, compat, declaration, field):
        declaration["tests"][0][field] = "x" * (4096 - len(".py")) + ".py"
        assert compat.validate_native_exec_declaration(_raw(declaration)) == declaration
        declaration["tests"][0][field] = "x" + declaration["tests"][0][field]
        with _refused("invalid-declaration|limit-exceeded"):
            compat.validate_native_exec_declaration(_raw(declaration))

    def test_nodeid_string_byte_limit(self, compat, declaration):
        declaration["tests"][0]["nodeid"] = "tests/x.py::" + "x" * (4096 - len("tests/x.py::"))
        assert compat.validate_native_exec_declaration(_raw(declaration)) == declaration
        declaration["tests"][0]["nodeid"] += "x"
        with _refused("invalid-declaration|limit-exceeded"):
            compat.validate_native_exec_declaration(_raw(declaration))

    @pytest.mark.parametrize("launcher", ["legacy-direct", "legacy-detached", "registered"])
    @pytest.mark.parametrize("phase", ["baseline", "native"])
    @pytest.mark.parametrize("canonical", [False, True])
    def test_binding_exact_projection_phase_and_independent_raw_identity(
        self, compat, tmp_path, declaration, launcher, phase, canonical
    ):
        args = _binding_arguments(tmp_path, declaration, phase=phase, launcher=launcher)
        if canonical:
            args["raw"] = _CANONICAL_DECLARATION.decode("utf-8")
        before = copy.deepcopy(args)
        result = compat.prepare_native_binding(**args)
        assert set(result) == {"native_exec_raw", "run_descriptor"}
        descriptor = result["run_descriptor"]
        assert set(descriptor) == set(args["context"]) | _DERIVED_DESCRIPTOR_KEYS
        assert set(descriptor["roots"]) == {"project", "evidence", "outside"}
        assert set(descriptor["limits"]) == set(_LIMIT_VALUES) | {"owner_limits_ref"}
        expected = dict(
            args["context"],
            version=1,
            launcher=launcher,
            phase_kind=phase,
            original_input_sha256=hashlib.sha256(args["raw"].encode("utf-8")).hexdigest(),
            declaration_sha256=hashlib.sha256(_CANONICAL_DECLARATION).hexdigest(),
            requested_settings_digest=_SETTINGS_SHA256,
            declaration=declaration,
            roots=args["roots"],
            requested_settings=_SETTINGS,
            limits=args["limits"],
        )
        _assert_json_exact(result, {"native_exec_raw": args["raw"], "run_descriptor": expected})
        assert (descriptor["original_input_sha256"] == descriptor["declaration_sha256"]) is canonical
        for name in ("selected_config_ref", "effective_config_ref", "generation_ref"):
            assert descriptor[name] is None
        assert (descriptor["baseline_pytest_producer_lease_ref"] is None) is (phase == "native")
        assert descriptor["producer_registry_ref"] is not None
        for name in _LEGACY_IDENTITIES:
            assert (descriptor[name] is None) is (launcher != "registered")
        _assert_json_exact(args, before)
        checked = compat.validate_native_binding(result, roots=args["roots"], phase_kind=phase)
        _assert_json_exact(checked, result)
        assert checked is not result
        assert checked["run_descriptor"] is not descriptor

    def test_binding_deep_copies_inputs_and_validation_never_repairs(
        self, compat, tmp_path, declaration
    ):
        args = _binding_arguments(tmp_path, declaration)
        result = compat.prepare_native_binding(**args)
        frozen = copy.deepcopy(result)
        assert not (_mutable_ids(result) & _mutable_ids(args))
        args["roots"]["project"]["custody_id"] = "changed-input"
        args["limits"]["owner_limits_ref"]["name"] = "changed-input.json"
        args["context"]["native_source_digests"]["stats.py"] = "0" * 64
        args["context"]["producer_registry_ref"]["name"] = "changed-input.json"
        _assert_json_exact(result, frozen)
        roots = copy.deepcopy(frozen["run_descriptor"]["roots"])
        checked = compat.validate_native_binding(result, roots=roots, phase_kind="native")
        _assert_json_exact(result, frozen)
        assert not (_mutable_ids(checked) & _mutable_ids(result))
        assert not (_mutable_ids(checked) & _mutable_ids(roots))
        checked["run_descriptor"]["declaration"]["tests"][0]["nodeid"] = "changed-output"
        checked["run_descriptor"]["requested_settings"]["track_dependencies"] = True
        checked["run_descriptor"]["roots"]["project"]["custody_id"] = "changed-output"
        checked["run_descriptor"]["limits"]["owner_limits_ref"]["name"] = "changed-output"
        checked["run_descriptor"]["native_source_digests"]["stats.py"] = "1" * 64
        checked["run_descriptor"]["producer_registry_ref"]["name"] = "changed-output"
        _assert_json_exact(result, frozen)
        _assert_json_exact(roots, frozen["run_descriptor"]["roots"])

    @pytest.mark.parametrize("section", ["context", "roots", "root-project", "limits", "source-map"])
    @pytest.mark.parametrize("change", ["missing", "extra"])
    def test_binding_producer_closed_input_key_sets(
        self, compat, tmp_path, declaration, section, change
    ):
        original = _binding_arguments(tmp_path, declaration)

        def locate(args):
            return (
                args["roots"]["project"]
                if section == "root-project"
                else args["context"]["native_source_digests"]
                if section == "source-map"
                else args[section]
            )

        keys = list(locate(original)) if change == "missing" else ["unexpected"]
        for key in keys:
            args = copy.deepcopy(original)
            target = locate(args)
            if change == "missing":
                del target[key]
            else:
                target[key] = None
            before = copy.deepcopy(args)
            with _value_error("protocol-invalid"):
                compat.prepare_native_binding(**args)
            _assert_json_exact(args, before)

    @pytest.mark.parametrize("section", ["carrier", "descriptor"])
    @pytest.mark.parametrize("change", ["missing", "extra"])
    def test_binding_consumer_closed_carrier_and_descriptor(
        self, compat, tmp_path, declaration, section, change
    ):
        args = _binding_arguments(tmp_path, declaration)
        original = compat.prepare_native_binding(**args)
        source = original if section == "carrier" else original["run_descriptor"]
        keys = list(source) if change == "missing" else ["unexpected"]
        for key in keys:
            result = copy.deepcopy(original)
            target = result if section == "carrier" else result["run_descriptor"]
            if change == "missing":
                del target[key]
            else:
                target[key] = None
            before = copy.deepcopy(result)
            with _value_error("protocol-invalid"):
                compat.validate_native_binding(result, roots=args["roots"], phase_kind="native")
            _assert_json_exact(result, before)

    @pytest.mark.parametrize(
        "path,bad",
        [
            (("context", "run_id"), True),
            (("context", "run_id"), "A" * 32),
            (("context", "native_pin"), "unadmitted"),
            (("context", "implementation_digest"), False),
            (("context", "interpreter_digest"), "A" * 64),
            (("context", "native_source_digests", "stats.py"), "g" * 64),
            (("context", "selected_config_ref"), {}),
            (("context", "effective_config_ref"), {}),
            (("context", "generation_ref"), {}),
            (("context", "producer_registry_ref"), None),
            (("context", "producer_registry_ref", "bytes"), True),
            (("context", "producer_registry_ref", "bytes"), -1),
            (("context", "producer_registry_ref", "name"), "../escape.json"),
            (("context", "producer_registry_ref", "sha256"), "A" * 64),
            (
                ("context", "baseline_pytest_producer_lease_ref"),
                {"name": "lease.json", "bytes": 0, "sha256": "a" * 64},
            ),
            (("roots", "project", "absolute_path"), "relative"),
            (("roots", "project", "namespace"), "unknown"),
            (("roots", "project", "custody_id"), ""),
            (("limits", "test_nodes"), True),
            (("limits", "test_nodes"), 33),
            (("limits", "owner_limits_ref", "name"), "/absolute.json"),
        ],
    )
    def test_binding_producer_reachable_shape_and_type_refusals(
        self, compat, tmp_path, declaration, path, bad
    ):
        args = _changed(_binding_arguments(tmp_path, declaration), path, bad)
        before = copy.deepcopy(args)
        with _value_error("protocol-invalid"):
            compat.prepare_native_binding(**args)
        _assert_json_exact(args, before)

    @pytest.mark.parametrize("identity", _LEGACY_IDENTITIES)
    def test_binding_registered_requires_each_existing_identity(
        self, compat, tmp_path, declaration, identity
    ):
        args = _binding_arguments(tmp_path, declaration, launcher="registered")
        args["context"][identity] = None
        before = copy.deepcopy(args)
        with _value_error("protocol-invalid"):
            compat.prepare_native_binding(**args)
        _assert_json_exact(args, before)

    @pytest.mark.parametrize(
        "kind", ["roots", "phase", "raw", "canonical", "settings", "version", "declaration"]
    )
    def test_binding_consumer_independent_checks_keep_other_fields_valid(
        self, compat, tmp_path, declaration, kind
    ):
        args = _binding_arguments(tmp_path, declaration)
        result = compat.prepare_native_binding(**args)
        roots, phase = copy.deepcopy(args["roots"]), "native"
        if kind == "roots":
            roots["project"]["custody_id"] = "separate-expected-root"
        elif kind == "phase":
            phase = "baseline"
        elif kind == "raw":
            result["native_exec_raw"] += " "
        elif kind == "canonical":
            result["run_descriptor"]["declaration_sha256"] = "0" * 64
        elif kind == "settings":
            result["run_descriptor"]["requested_settings"]["track_dependencies"] = 0
        elif kind == "declaration":
            result["run_descriptor"]["declaration"]["tests"][0]["nodeid"] += "_changed"
        else:
            result["run_descriptor"]["version"] = True
        before = copy.deepcopy(result)
        expected_roots = copy.deepcopy(roots)
        with _value_error("protocol-invalid"):
            compat.validate_native_binding(result, roots=roots, phase_kind=phase)
        _assert_json_exact(result, before)
        _assert_json_exact(roots, expected_roots)

    @pytest.mark.parametrize("phase", ["baseline", "native"])
    def test_binding_baseline_and_native_lease_shape_is_not_optional(
        self, compat, tmp_path, declaration, phase
    ):
        args = _binding_arguments(tmp_path, declaration, phase=phase)
        args["context"]["baseline_pytest_producer_lease_ref"] = (
            None if phase == "baseline" else _synthetic_ref("leases/pytest-00.json")
        )
        before = copy.deepcopy(args)
        with _value_error("protocol-invalid"):
            compat.prepare_native_binding(**args)
        _assert_json_exact(args, before)

    @pytest.mark.parametrize(
        "container", ["producer_registry_ref", "baseline_pytest_producer_lease_ref", "owner_limits_ref"]
    )
    @pytest.mark.parametrize("change", ["missing", "extra"])
    def test_binding_every_reference_key_is_required_and_closed(
        self, compat, tmp_path, declaration, container, change
    ):
        original = _binding_arguments(tmp_path, declaration, phase="baseline")
        for key in ["name", "bytes", "sha256"] if change == "missing" else ["unexpected"]:
            args = copy.deepcopy(original)
            ref = (
                args["limits"][container]
                if container == "owner_limits_ref"
                else args["context"][container]
            )
            if change == "missing":
                del ref[key]
            else:
                ref[key] = None
            before = copy.deepcopy(args)
            with _value_error("protocol-invalid"):
                compat.prepare_native_binding(**args)
            _assert_json_exact(args, before)

    @pytest.mark.parametrize("role", ["project", "evidence", "outside"])
    @pytest.mark.parametrize(
        "member,bad", [("namespace", False), ("absolute_path", 1), ("custody_id", None)]
    )
    def test_binding_each_root_rejects_wrong_member_types(
        self, compat, tmp_path, declaration, role, member, bad
    ):
        args = _binding_arguments(tmp_path, declaration)
        args["roots"][role][member] = bad
        before = copy.deepcopy(args)
        with _value_error("protocol-invalid"):
            compat.prepare_native_binding(**args)
        _assert_json_exact(args, before)

    def test_binding_each_numeric_limit_is_exact_int_and_fixed_value(
        self, compat, tmp_path, declaration
    ):
        original = _binding_arguments(tmp_path, declaration)
        for name, value in _LIMIT_VALUES.items():
            for bad in (True, float(value), value + 1):
                args = copy.deepcopy(original)
                args["limits"][name] = bad
                before = copy.deepcopy(args)
                with _value_error("protocol-invalid"):
                    compat.prepare_native_binding(**args)
                _assert_json_exact(args, before)

    @pytest.mark.parametrize("raw", [None, False, 1, b"{}", {}])
    def test_binding_producer_requires_actual_raw_text_not_absence_or_parsed_value(
        self, compat, tmp_path, declaration, raw
    ):
        args = _binding_arguments(tmp_path, declaration)
        args["raw"] = raw
        before = copy.deepcopy(args)
        with _value_error("invalid-declaration"):
            compat.prepare_native_binding(**args)
        _assert_json_exact(args, before)

    @pytest.mark.parametrize("section", ["carrier", "descriptor"])
    @pytest.mark.parametrize("bad", [None, [], "not-a-mapping"])
    def test_binding_consumer_requires_mapping_carrier_and_descriptor(
        self, compat, tmp_path, declaration, section, bad
    ):
        args = _binding_arguments(tmp_path, declaration)
        result = compat.prepare_native_binding(**args)
        if section == "carrier":
            result = bad
        else:
            result["run_descriptor"] = bad
        before = copy.deepcopy(result)
        with _value_error("protocol-invalid"):
            compat.validate_native_binding(result, roots=args["roots"], phase_kind="native")
        _assert_json_exact(result, before)


class TestRequestedSettings:
    def test_canonical_member_known_answer_bytes_and_sha256(self, compat, declaration):
        canonical = compat.canonicalize_native_exec_declaration(declaration)
        # Inspect product bytes directly; reserializing json.loads would hide a bad encoder.
        start = canonical.index(b'"native_settings":') + len(b'"native_settings":')
        member = canonical[start : canonical.index(b"}", start) + 1]
        assert member == _SETTINGS_BYTES
        assert len(member) == 141
        assert not member.endswith(b"\n")
        assert hashlib.sha256(member).hexdigest() == _SETTINGS_SHA256
        assert hashlib.sha256(member + b"\n").hexdigest() != _SETTINGS_SHA256
        assert hashlib.sha256(canonical).hexdigest() != _SETTINGS_SHA256

    @pytest.mark.parametrize(
        "field,bad",
        [
            ("track_dependencies", 0),
            ("track_dependencies", "false"),
            ("track_dependencies", None),
            ("mutate_only_covered_lines", 0),
            ("mutate_only_covered_lines", "false"),
            ("mutate_only_covered_lines", None),
            ("max_stack_depth", False),
            ("max_stack_depth", -1.0),
            ("max_stack_depth", "-1"),
            ("dependency_tracking_depth", False),
            ("dependency_tracking_depth", -1.0),
            ("dependency_tracking_depth", "-1"),
            ("process_isolation", None),
            ("process_isolation", 0),
            ("process_isolation", False),
        ],
        ids=[
            "tracking-int-zero",
            "tracking-string",
            "tracking-null",
            "coverage-int-zero",
            "coverage-string",
            "coverage-null",
            "stack-bool",
            "stack-float",
            "stack-string",
            "depth-bool",
            "depth-float",
            "depth-string",
            "isolation-null",
            "isolation-int",
            "isolation-bool",
        ],
    )
    def test_wrong_types_do_not_coerce(self, compat, declaration, field, bad):
        declaration["native_settings"][field] = bad
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(_raw(declaration))

    @pytest.mark.parametrize(
        "field,bad",
        [
            ("track_dependencies", True),
            ("mutate_only_covered_lines", True),
            ("max_stack_depth", 0),
            ("dependency_tracking_depth", 1),
            ("process_isolation", "forkserver"),
        ],
    )
    def test_unadmitted_typed_values_refuse(self, compat, declaration, field, bad):
        declaration["native_settings"][field] = bad
        with _refused("unsupported-setting"):
            compat.validate_native_exec_declaration(_raw(declaration))

    @pytest.mark.parametrize("field", sorted(_SETTINGS))
    def test_each_setting_is_required(self, compat, declaration, field):
        del declaration["native_settings"][field]
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(_raw(declaration))

    def test_extra_setting_refuses(self, compat, declaration):
        declaration["native_settings"]["worker_count"] = 1
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(_raw(declaration))

    def test_validation_preserves_false_as_bool_and_depth_as_int(self, compat, declaration):
        settings = compat.validate_native_exec_declaration(_raw(declaration))["native_settings"]
        assert set(settings) == set(_SETTINGS)
        for name in ("track_dependencies", "mutate_only_covered_lines"):
            assert settings[name] is False
            assert type(settings[name]) is bool
        for name in ("max_stack_depth", "dependency_tracking_depth"):
            assert settings[name] == -1
            assert type(settings[name]) is int
        assert type(settings["process_isolation"]) is str
        assert settings["process_isolation"] == "fork"

    def test_prepare_stores_direct_settings_digest_known_answer(self, compat, tmp_path, declaration):
        args = _binding_arguments(tmp_path, declaration)
        assert len(_SETTINGS_BYTES) == 141
        assert not _SETTINGS_BYTES.endswith(b"\n")
        assert hashlib.sha256(_SETTINGS_BYTES).hexdigest() == _SETTINGS_SHA256
        produced = compat.prepare_native_binding(**args)
        # Direct producer owner: no consumer revalidation can mask this equality.
        assert produced["run_descriptor"]["requested_settings_digest"] == _SETTINGS_SHA256
        assert type(produced["run_descriptor"]["requested_settings_digest"]) is str

    @pytest.mark.parametrize("domain", ["settings-plus-LF", "whole-declaration"])
    def test_binding_consumer_rejects_wrong_settings_digest_without_repair(
        self, compat, tmp_path, declaration, domain
    ):
        args = _binding_arguments(tmp_path, declaration)
        produced = compat.prepare_native_binding(**args)
        assert produced["run_descriptor"]["requested_settings_digest"] == _SETTINGS_SHA256
        wrong = hashlib.sha256(
            _SETTINGS_BYTES + b"\n" if domain == "settings-plus-LF" else _CANONICAL_DECLARATION
        ).hexdigest()
        assert wrong != _SETTINGS_SHA256
        changed = copy.deepcopy(produced)
        changed["run_descriptor"]["requested_settings_digest"] = wrong
        assert {
            key
            for key in changed["run_descriptor"]
            if changed["run_descriptor"][key] != produced["run_descriptor"][key]
        } == {"requested_settings_digest"}
        before = copy.deepcopy(changed)
        with _value_error("protocol-invalid"):
            compat.validate_native_binding(changed, roots=args["roots"], phase_kind="native")
        _assert_json_exact(changed, before)
        assert changed["run_descriptor"]["requested_settings_digest"] == wrong


class TestConfig:
    @pytest.mark.parametrize(
        "branch", ["setup", "pyproject-without-tool", "pyproject-true", "pyproject-false"]
    )
    def test_actual_vendor_selector_and_inactive_default(self, tmp_path, native_configuration, branch):
        pyproject = None
        if branch == "pyproject-without-tool":
            pyproject = '[project]\nname="selection-fixture"\n'
        elif branch.startswith("pyproject-"):
            tracking = "true" if branch == "pyproject-true" else "false"
            pyproject = (
                '[tool.mutmut]\nsource_paths=["subject.py"]\n'
                'pytest_add_cli_args_test_selection=["tests/test_subject.py::test_target"]\n'
                "timeout_multiplier=23\ntrack_dependencies=" + tracking + "\n"
            )
        _write_native_candidates(tmp_path, pyproject=pyproject, setup_extra="timeout_multiplier=17\n")
        before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
        selected = native_configuration.config()
        assert native_configuration._config is selected
        assert native_configuration.config() is selected
        _assert_complete_types(selected, native_configuration)
        assert selected.track_dependencies is (branch != "pyproject-false")
        assert selected.source_paths == [Path("subject.py")]
        assert selected.resolved_mutated_source_paths == [tmp_path / "mutants/subject.py"]
        assert selected.timeout_multiplier == (
            23 if branch.startswith("pyproject-") and branch != "pyproject-without-tool" else 17.0
        )
        assert type(selected.timeout_multiplier) is (
            int if branch in ("pyproject-true", "pyproject-false") else float
        )
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before

    @pytest.mark.parametrize(
        "pyproject,exception",
        [
            ("[tool.mutmut\n", tomllib.TOMLDecodeError),
            ('[tool.mutmut]\nsource_paths=["subject.py"]\nprocess_isolation="invalid"\n', ValueError),
            ('[tool.mutmut]\nsource_paths=["subject.py"]\nforkserver_warmup="invalid"\n', ValueError),
        ],
        ids=["toml-syntax", "isolation-enum", "warmup-enum"],
    )
    def test_actual_vendor_malformed_selected_pyproject_never_falls_back(
        self, tmp_path, native_configuration, pyproject, exception
    ):
        _write_native_candidates(tmp_path, pyproject=pyproject)
        before = (tmp_path / "setup.cfg").read_bytes()
        with pytest.raises(exception):
            native_configuration.config()
        assert native_configuration._config is None
        assert (tmp_path / "setup.cfg").read_bytes() == before

    @pytest.mark.parametrize(
        "entry",
        [
            "max_stack_depth=not-an-int\n",
            "process_isolation=invalid\n",
            "forkserver_warmup=invalid\n",
            "timeout_multiplier=not-a-number\n",
        ],
    )
    def test_actual_vendor_malformed_selected_setup_refuses(self, tmp_path, native_configuration, entry):
        _write_native_candidates(tmp_path, setup_extra=entry)
        with pytest.raises(ValueError):
            native_configuration.config()
        assert native_configuration._config is None

    def test_explicit_overlay_assigns_actual_cache_and_preserves_selected(
        self, compat, tmp_path, native_configuration
    ):
        _write_native_candidates(
            tmp_path,
            setup_extra=(
                "max_stack_depth=7\ndependency_tracking_depth=5\n"
                "mutate_only_covered_lines=true\nprocess_isolation=forkserver\n"
                "forkserver_warmup=none\ntimeout_multiplier=17\ntimeout_constant=3\n"
                "max_forkserver_restarts=4\ndebug=true\n"
                "only_mutate=subject.py\ndo_not_mutate=excluded.py\n"
                "do_not_mutate_patterns=sentinel*\nalso_copy=assets\n"
                "pytest_add_cli_args=-q\ncache_invalidation_files=lock.txt\n"
                "cache_invalidation_exclude=ignored*\non_dependency_change=warn\n"
                "use_setproctitle=false\nuse_git_change_detection=false\n"
                "log_to_file=false\nlog_file_path=mutants/retained.log\n"
            ),
        )
        selected = native_configuration.config()
        _assert_complete_types(selected, native_configuration)
        assert selected.track_dependencies is True
        assert selected.mutate_only_covered_lines is True
        original = copy.deepcopy(vars(selected))
        settings = copy.deepcopy(_SETTINGS)
        files_before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
        effective = compat.apply_requested_native_config(selected, requested_settings=settings)
        assert type(effective) is native_configuration.Config
        assert effective is not selected
        # This readback owns the real cache-assignment omission injection.
        assert native_configuration.config() is effective
        assert native_configuration._config is effective
        # Equality alone accepts 0 == False; require typed boolean identity.
        assert effective.track_dependencies is False
        assert effective.mutate_only_covered_lines is False
        _assert_complete_types(effective, native_configuration)
        assert type(effective.max_stack_depth) is int and effective.max_stack_depth == -1
        assert type(effective.dependency_tracking_depth) is int
        assert effective.dependency_tracking_depth == -1
        assert effective.process_isolation is native_configuration.ProcessIsolation.FORK
        changed = {name for name in _ALL_FIELDS if getattr(effective, name) != original[name]}
        assert changed == _OVERLAY_FIELDS
        for name in _ALL_FIELDS - _OVERLAY_FIELDS:
            _assert_typed_equal(getattr(effective, name), original[name])
        for name in _ALL_FIELDS:
            _assert_typed_equal(getattr(selected, name), original[name])
        assert settings == _SETTINGS
        assert settings["track_dependencies"] is False
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == files_before

    @pytest.mark.parametrize("source_tracking", [True, False], ids=["selected-true", "selected-false"])
    def test_pyproject_selected_value_changes_only_under_explicit_request(
        self, compat, tmp_path, native_configuration, source_tracking
    ):
        _write_native_candidates(
            tmp_path,
            pyproject=(
                '[tool.mutmut]\nsource_paths=["subject.py"]\ntrack_dependencies='
                + ("true" if source_tracking else "false")
                + "\n"
            ),
        )
        selected = native_configuration.config()
        assert selected.track_dependencies is source_tracking
        assert native_configuration.config() is selected
        effective = compat.apply_requested_native_config(
            selected, requested_settings=copy.deepcopy(_SETTINGS)
        )
        assert selected.track_dependencies is source_tracking
        assert effective.track_dependencies is False
        assert native_configuration.config() is effective

    @pytest.mark.parametrize(
        "field,bad",
        [
            ("track_dependencies", 0),
            ("mutate_only_covered_lines", 0),
            ("max_stack_depth", False),
            ("dependency_tracking_depth", False),
            ("process_isolation", 0),
        ],
        ids=["tracking-zero", "coverage-zero", "stack-bool", "depth-bool", "mode-int"],
    )
    def test_overlay_refuses_untyped_requested_settings(
        self, compat, tmp_path, native_configuration, field, bad
    ):
        _write_native_candidates(tmp_path)
        selected = native_configuration.config()
        original = copy.deepcopy(vars(selected))
        requested = dict(_SETTINGS, **{field: bad})
        with _refused("invalid-declaration|config-mismatch"):
            compat.apply_requested_native_config(selected, requested_settings=requested)
        assert native_configuration.config() is selected
        for name in _ALL_FIELDS:
            _assert_typed_equal(getattr(selected, name), original[name])

    @pytest.mark.parametrize("kind", ["int", "float"])
    @pytest.mark.parametrize("warmup", ["collect", "import", "none"])
    def test_overlay_preserves_numeric_kind_paths_and_enum(
        self, compat, tmp_path, native_configuration, kind, warmup
    ):
        number = "17" if kind == "int" else "17.0"
        _write_native_candidates(
            tmp_path,
            pyproject=(
                '[tool.mutmut]\nsource_paths=["subject.py"]\n'
                'also_copy=[".", "assets"]\ntimeout_multiplier=' + number + "\n"
                'forkserver_warmup="' + warmup + '"\n'
            ),
        )
        selected = native_configuration.config()
        original = copy.deepcopy(vars(selected))
        effective = compat.apply_requested_native_config(
            selected, requested_settings=copy.deepcopy(_SETTINGS)
        )
        assert type(effective.timeout_multiplier) is (int if kind == "int" else float)
        assert effective.timeout_multiplier == 17
        assert effective.forkserver_warmup is native_configuration.ForkServerWarmup(warmup)
        for name in _PATH_FIELDS:
            _assert_typed_equal(getattr(effective, name), original[name])
        assert effective.also_copy[:2] == [Path("."), Path("assets")]
        assert effective.resolved_mutated_source_paths == [tmp_path / "mutants/subject.py"]
        assert native_configuration.config() is effective

    @pytest.mark.parametrize("branch", ["setup", "no-tool", "pyproject-omitted", "pyproject-false"])
    def test_product_selector_three_tuple_precedence_provenance_and_no_cache_write(
        self, compat, tmp_path, declaration, native_configuration, branch
    ):
        pyproject = None
        if branch == "no-tool":
            pyproject = '[project]\nname="candidate-fixture"\n'
        elif branch.startswith("pyproject"):
            options = {"timeout_multiplier": 23}
            if branch == "pyproject-false":
                options["track_dependencies"] = False
            pyproject = _toml_text(declaration, options)
        _selection_project(
            tmp_path,
            declaration,
            pyproject=pyproject,
            setup_extra="timeout_multiplier=17\ntrack_dependencies=true\n",
        )
        # A genuine cached object makes config()-instead-of-_load_config observable.
        stale = native_configuration.config()
        before_cache = copy.deepcopy(vars(stale))
        args = _binding_arguments(tmp_path, declaration)
        binding = compat.prepare_native_binding(**args)
        before_binding = copy.deepcopy(binding)
        before = _tree_state(tmp_path)
        cwd = Path.cwd()
        with _native_calls(native_configuration) as calls:
            returned = compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        assert type(returned) is tuple and len(returned) == 3
        selected, snapshot, candidates = returned
        assert type(candidates) is tuple and len(candidates) == 2
        assert all(value is None or type(value) is bytes for value in candidates)
        expected_candidates = tuple(
            (tmp_path / name).read_bytes() if (tmp_path / name).exists() else None
            for name in ("pyproject.toml", "setup.cfg")
        )
        assert candidates == expected_candidates
        assert calls == {"load": 1, "getter": 0}
        assert selected is not stale
        assert native_configuration._config is stale
        for name in _ALL_FIELDS:
            _assert_typed_equal(getattr(stale, name), before_cache[name])
        selector = "pyproject" if branch.startswith("pyproject") else "setup-default"
        _assert_snapshot(
            snapshot, selected, tmp_path, native_configuration, binding, candidates, selector, "selected"
        )
        assert selected.track_dependencies is (branch != "pyproject-false")
        assert selected.timeout_multiplier == (23 if selector == "pyproject" else 17.0)
        assert type(selected.timeout_multiplier) is (int if selector == "pyproject" else float)
        if selector == "pyproject":
            parsed = tomllib.loads(candidates[0].decode("utf-8"))["tool"]["mutmut"]
            assert ("track_dependencies" in parsed) is (branch == "pyproject-false")
            if branch == "pyproject-false":
                assert parsed["track_dependencies"] is selected.track_dependencies is False
        else:
            assert b"track_dependencies=true" in candidates[1]
        _assert_json_exact(binding, before_binding)
        assert Path.cwd() == cwd
        assert _tree_state(tmp_path) == before
        snapshot_before = copy.deepcopy(snapshot)
        selected.track_dependencies = not selected.track_dependencies
        binding["run_descriptor"]["roots"]["project"]["custody_id"] = "changed-input"
        (tmp_path / "setup.cfg").write_bytes(b"changed after capture\n")
        _assert_json_exact(snapshot, snapshot_before)
        assert candidates == expected_candidates

    @pytest.mark.parametrize("py_state", ["absent", "empty", "no-tool"])
    @pytest.mark.parametrize("setup_state", ["absent", "empty", "present"])
    def test_product_selector_absent_empty_and_present_candidate_domains(
        self, compat, tmp_path, declaration, native_configuration, py_state, setup_state
    ):
        declaration = copy.deepcopy(declaration)
        declaration["tests"][0]["target_source"] = tmp_path.name + ".py"
        py = None if py_state == "absent" else "" if py_state == "empty" else "[project]\n"
        _selection_project(tmp_path, declaration, pyproject=py, setup=setup_state != "absent")
        if setup_state == "empty":
            (tmp_path / "setup.cfg").write_bytes(b"")
        args = _binding_arguments(tmp_path, declaration)
        binding = compat.prepare_native_binding(**args)
        before = _tree_state(tmp_path)
        selected, snapshot, candidates = compat.select_requested_native_config(
            project_root=tmp_path, binding=binding
        )
        assert candidates[0] is None if py_state == "absent" else candidates[0] == py.encode()
        assert candidates[1] is None if setup_state == "absent" else type(candidates[1]) is bytes
        if setup_state == "empty":
            assert candidates[1] == b""
        _assert_snapshot(
            snapshot,
            selected,
            tmp_path,
            native_configuration,
            binding,
            candidates,
            "setup-default",
            "selected",
        )
        assert selected.source_paths == [Path(declaration["tests"][0]["target_source"])]
        assert selected.track_dependencies is True
        assert native_configuration._config is None
        assert _tree_state(tmp_path) == before

    @pytest.mark.parametrize("kind", ["int", "float"])
    @pytest.mark.parametrize("warmup", ["collect", "import", "none"])
    def test_product_selector_full_field_values_aliases_defaults_and_typed_projection(
        self, compat, tmp_path, declaration, native_configuration, kind, warmup
    ):
        options = {
            "paths_to_mutate": ["unused-alias.py"],
            "tests_dir": [],
            "also_copy": [".", "assets", str(tmp_path / "absolute-assets")],
            "only_mutate": ["subject.py"],
            "do_not_mutate": ["excluded.py"],
            "do_not_mutate_patterns": ["literal/../pattern*"],
            "pytest_add_cli_args": ["-q"],
            "max_stack_depth": 7,
            "dependency_tracking_depth": 5,
            "max_forkserver_restarts": 4,
            "debug": True,
            "mutate_only_covered_lines": True,
            "track_dependencies": False,
            "use_setproctitle": False,
            "use_git_change_detection": False,
            "timeout_multiplier": 17 if kind == "int" else 17.0,
            "timeout_constant": 3.0,
            "type_check_command": [],
            "cache_invalidation_files": ["lock.txt"],
            "cache_invalidation_exclude": ["ignored*"],
            "on_dependency_change": "warn",
            "process_isolation": "forkserver",
            "forkserver_warmup": warmup,
            "log_to_file": False,
            "log_file_path": "mutants/retained.log",
        }
        _selection_project(tmp_path, declaration, pyproject=_toml_text(declaration, options))
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        before = _tree_state(tmp_path)
        selected, snapshot, candidates = compat.select_requested_native_config(
            project_root=tmp_path, binding=binding
        )
        _assert_snapshot(
            snapshot,
            selected,
            tmp_path,
            native_configuration,
            binding,
            candidates,
            "pyproject",
            "selected",
        )
        for name, value in options.items():
            if (
                name not in _ALL_FIELDS
                or name in _PATH_FIELDS
                or name in ("process_isolation", "forkserver_warmup")
            ):
                continue
            _assert_typed_equal(getattr(selected, name), value)
        assert selected.source_paths == [Path("subject.py")]
        assert selected.resolved_mutated_source_paths == [tmp_path / "mutants/subject.py"]
        assert selected.also_copy == [Path("."), Path("assets"), tmp_path / "absolute-assets"] + [
            Path(value) for value in _DEFAULT_COPIES
        ]
        assert selected.pytest_add_cli_args_test_selection == [x["nodeid"] for x in declaration["tests"]]
        assert selected.preload_modules_file is None
        assert selected.process_isolation is native_configuration.ProcessIsolation.FORKSERVER
        assert selected.forkserver_warmup is native_configuration.ForkServerWarmup(warmup)
        assert type(snapshot["fields"]["timeout_multiplier"]) is (int if kind == "int" else float)
        assert snapshot["fields"]["also_copy"][0] == {
            "form": "relative",
            "root": "project",
            "value": ".",
        }
        assert snapshot["fields"]["also_copy"][2] == {
            "form": "absolute",
            "root": "project",
            "value": "absolute-assets",
        }
        assert snapshot["fields"]["do_not_mutate_patterns"] == ["literal/../pattern*"]
        assert native_configuration._config is None
        assert _tree_state(tmp_path) == before

    def test_product_selector_consumes_deprecated_source_and_tests_aliases(
        self, compat, tmp_path, declaration, native_configuration
    ):
        options = {
            "source_paths": [],
            "paths_to_mutate": ["subject.py"],
            "pytest_add_cli_args_test_selection": [],
            "tests_dir": [x["nodeid"] for x in declaration["tests"]],
        }
        _selection_project(tmp_path, declaration, pyproject=_toml_text(declaration, options))
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        selected, snapshot, candidates = compat.select_requested_native_config(
            project_root=tmp_path, binding=binding
        )
        assert selected.source_paths == [Path("subject.py")]
        assert selected.pytest_add_cli_args_test_selection == options["tests_dir"]
        _assert_snapshot(
            snapshot,
            selected,
            tmp_path,
            native_configuration,
            binding,
            candidates,
            "pyproject",
            "selected",
        )
        assert native_configuration._config is None

    @pytest.mark.parametrize("option,bad", _DISK_BAD_OPTIONS)
    def test_product_selector_reachable_consumed_option_refusals(
        self, compat, tmp_path, declaration, native_configuration, option, bad
    ):
        options = {option: bad}
        if option == "paths_to_mutate":
            options["source_paths"] = []
        _selection_project(tmp_path, declaration, pyproject=_toml_text(declaration, options))
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        before, before_binding = _tree_state(tmp_path), copy.deepcopy(binding)
        with _value_error("config-mismatch"):
            compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        assert native_configuration._config is None
        assert Path.cwd() == tmp_path
        assert _tree_state(tmp_path) == before
        _assert_json_exact(binding, before_binding)

    @pytest.mark.parametrize(
        "text",
        [
            "[tool.mutmut\n",
            '[tool]\nmutmut="not-a-table"\n',
            '[tool.mutmut]\nsource_paths=["subject.py"]\nprocess_isolation="invalid"\n',
        ],
    )
    def test_product_selector_malformed_pyproject_refuses_without_setup_fallback(
        self, compat, tmp_path, declaration, native_configuration, text
    ):
        _selection_project(tmp_path, declaration, pyproject=text)
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        before = _tree_state(tmp_path)
        with _value_error("config-mismatch"):
            compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        assert native_configuration._config is None
        assert _tree_state(tmp_path) == before

    @pytest.mark.parametrize(
        "entry",
        [
            "max_stack_depth=bad\n",
            "timeout_multiplier=bad\n",
            "process_isolation=invalid\n",
            "forkserver_warmup=invalid\n",
        ],
    )
    def test_product_selector_malformed_setup_refuses_at_product_boundary(
        self, compat, tmp_path, declaration, native_configuration, entry
    ):
        _selection_project(tmp_path, declaration, setup_extra=entry)
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        before = _tree_state(tmp_path)
        with _value_error("config-mismatch"):
            compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        assert native_configuration._config is None
        assert _tree_state(tmp_path) == before

    @pytest.mark.parametrize(
        "option,value",
        [
            ("also_copy", ["../escape"]),
            ("also_copy", ["/outside-assets"]),
            ("source_paths", ["../escape.py"]),
            ("source_paths", ["/outside.py"]),
            ("preload_modules_file", "modules.txt"),
            ("log_to_file", True),
            ("log_file_path", "/outside.log"),
            ("type_check_command", ["checker"]),
        ],
    )
    def test_product_selector_root_and_supported_subset_refusals(
        self, compat, tmp_path, declaration, native_configuration, option, value
    ):
        _selection_project(tmp_path, declaration, pyproject=_toml_text(declaration, {option: value}))
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        before = _tree_state(tmp_path)
        with _value_error("config-mismatch"):
            compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        assert native_configuration._config is None
        assert Path.cwd() == tmp_path
        assert _tree_state(tmp_path) == before

    @pytest.mark.parametrize("kind", ["argument-root", "bound-root", "wrong-cwd"])
    def test_product_selector_requires_argument_binding_and_current_root_agreement(
        self, compat, tmp_path, declaration, native_configuration, kind
    ):
        _selection_project(tmp_path, declaration)
        other = tmp_path / "other"
        other.mkdir()
        args = _binding_arguments(other if kind == "bound-root" else tmp_path, declaration)
        binding = compat.prepare_native_binding(**args)
        root = other if kind == "argument-root" else tmp_path
        previous = Path.cwd()
        try:
            if kind == "wrong-cwd":
                os.chdir(other)
            cwd, before = Path.cwd(), _tree_state(tmp_path)
            with _value_error("config-mismatch"):
                compat.select_requested_native_config(project_root=root, binding=binding)
            assert Path.cwd() == cwd
            assert native_configuration._config is None
            assert _tree_state(tmp_path) == before
        finally:
            os.chdir(previous)

    @pytest.mark.parametrize("candidate", ["pyproject.toml", "setup.cfg"])
    @pytest.mark.parametrize("kind", ["directory", "symlink", "invalid-utf8"])
    def test_product_selector_candidate_admission_refuses_without_rewrite(
        self, compat, tmp_path, declaration, native_configuration, candidate, kind
    ):
        _selection_project(tmp_path, declaration)
        path = tmp_path / candidate
        if path.exists():
            path.unlink()
        if kind == "directory":
            path.mkdir()
        elif kind == "symlink":
            path.symlink_to(tmp_path / "subject.py")
        else:
            path.write_bytes(b"\xff")
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        before = _tree_state(tmp_path)
        with _value_error("config-mismatch"):
            compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        assert native_configuration._config is None
        assert _tree_state(tmp_path) == before

    @pytest.mark.parametrize("size", [262144, 262145])
    @pytest.mark.parametrize("candidate", ["pyproject.toml", "setup.cfg"])
    def test_product_selector_candidate_exact_byte_limit(
        self, compat, tmp_path, declaration, native_configuration, size, candidate
    ):
        _selection_project(tmp_path, declaration, pyproject=_toml_text(declaration))
        path = tmp_path / candidate
        raw = path.read_bytes()
        raw += b"#" + b"x" * (size - len(raw) - 2) + b"\n"
        assert len(raw) == size
        path.write_bytes(raw)
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        before = _tree_state(tmp_path)
        if size == 262144:
            selected, snapshot, candidates = compat.select_requested_native_config(
                project_root=tmp_path, binding=binding
            )
            assert candidates[0 if candidate == "pyproject.toml" else 1] == raw
            _assert_snapshot(
                snapshot,
                selected,
                tmp_path,
                native_configuration,
                binding,
                candidates,
                "pyproject",
                "selected",
            )
        else:
            with _value_error("limit-exceeded"):
                compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        assert native_configuration._config is None
        assert _tree_state(tmp_path) == before

    def test_product_selector_snapshot_growth_overflows_before_candidate_limit(
        self, compat, tmp_path, declaration, native_configuration
    ):
        # Short Path options expand into tagged objects, unlike raw config bytes.
        options = {"also_copy": ["assets"] * 6000}
        text = _toml_text(declaration, options)
        assert len(text.encode("utf-8")) < 262144
        assert (
            len(_json_bytes([{"form": "relative", "root": "project", "value": "assets"}] * 6000))
            > 262144
        )
        _selection_project(tmp_path, declaration, pyproject=text)
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        before = _tree_state(tmp_path)
        with _value_error("limit-exceeded"):
            compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        assert native_configuration._config is None
        assert _tree_state(tmp_path) == before

    @pytest.mark.parametrize("size", [262144, 262145])
    def test_product_selector_complete_snapshot_exact_serialized_byte_limit(
        self, compat, tmp_path, declaration, native_configuration, size
    ):
        patterns = ["x" * 4000] * 63 + [""] * 3
        _selection_project(
            tmp_path,
            declaration,
            pyproject=_toml_text(declaration, {"do_not_mutate_patterns": patterns}),
        )
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        _, base, _ = compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        expected = copy.deepcopy(base)
        delta = size - len(_json_bytes(expected) + b"\n")
        assert 0 < delta <= 12000
        for index in range(63, 66):
            count = min(delta, 4000)
            patterns[index] = "y" * count
            delta -= count
        assert delta == 0
        text = _toml_text(declaration, {"do_not_mutate_patterns": patterns})
        raw = text.encode("utf-8")
        assert len(raw) < 262144
        (tmp_path / "pyproject.toml").write_bytes(raw)
        expected["fields"]["do_not_mutate_patterns"] = patterns
        expected["candidate_files"]["pyproject"] = _source_ref("pyproject", raw)
        # Ref names/digests have fixed lengths; both byte counts retain six digits.
        assert len(_json_bytes(expected) + b"\n") == size
        before = _tree_state(tmp_path)
        if size == 262144:
            selected, snapshot, candidates = compat.select_requested_native_config(
                project_root=tmp_path, binding=binding
            )
            assert len(_json_bytes(snapshot) + b"\n") == size
            _assert_json_exact(snapshot, expected)
            _assert_snapshot(
                snapshot,
                selected,
                tmp_path,
                native_configuration,
                binding,
                candidates,
                "pyproject",
                "selected",
            )
        else:
            with _value_error("limit-exceeded"):
                compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        assert native_configuration._config is None
        assert _tree_state(tmp_path) == before

    def test_product_selector_observed_candidate_drift_refuses_without_repair(
        self, compat, tmp_path, declaration, native_configuration
    ):
        import sys

        _selection_project(tmp_path, declaration, pyproject=_toml_text(declaration))
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        path = tmp_path / "setup.cfg"
        original = path.read_bytes()
        changed = original + b"# observed drift\n"
        prior = sys.getprofile()
        calls = []

        def profile(frame, event, arg):
            if event == "return" and frame.f_code is native_configuration._load_config.__code__:
                calls.append("real-loader-returned")
                path.write_bytes(changed)

        before_binding = copy.deepcopy(binding)
        try:
            sys.setprofile(profile)
            with _value_error("source-drift"):
                compat.select_requested_native_config(project_root=tmp_path, binding=binding)
        finally:
            sys.setprofile(prior)
        assert calls == ["real-loader-returned"]
        assert path.read_bytes() == changed
        assert native_configuration._config is None
        _assert_json_exact(binding, before_binding)

    @pytest.mark.parametrize("equal", [False, True], ids=["five-differ", "already-equal"])
    @pytest.mark.parametrize("kind", ["int", "float"])
    @pytest.mark.parametrize("warmup", ["collect", "import", "none"])
    def test_unpublished_real_select_apply_verify_complete_independent_return(
        self, compat, tmp_path, declaration, native_configuration, equal, kind, warmup
    ):
        case = _make_unpublished(
            compat, native_configuration, tmp_path, declaration, equal=equal, kind=kind, warmup=warmup
        )
        selected, effective, view = case["selected"], case["effective"], case["view"]
        before_view, before_files = copy.deepcopy(view), _tree_state(tmp_path)
        before_effective = copy.deepcopy(vars(effective))
        with _native_calls(native_configuration) as calls:
            returned = compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert calls["load"] == 0
        assert calls["getter"] >= 1
        assert native_configuration._config is effective
        assert native_configuration.config() is effective
        expected = _assert_snapshot(
            returned,
            effective,
            tmp_path,
            native_configuration,
            case["native_binding"],
            case["candidates"],
            "pyproject",
            "effective",
        )
        assert returned is not view["selected_snapshot"]
        changed = {
            name
            for name in _ALL_FIELDS
            if type(getattr(effective, name)) is not type(case["selected_values"][name])
            or getattr(effective, name) != case["selected_values"][name]
        }
        assert changed <= _OVERLAY_FIELDS
        assert changed == (set() if equal else _OVERLAY_FIELDS)
        assert effective.track_dependencies is False
        assert effective.mutate_only_covered_lines is False
        assert type(effective.max_stack_depth) is int and effective.max_stack_depth == -1
        assert type(effective.dependency_tracking_depth) is int
        assert effective.dependency_tracking_depth == -1
        assert effective.process_isolation is native_configuration.ProcessIsolation.FORK
        for name in _ALL_FIELDS - _OVERLAY_FIELDS:
            _assert_typed_equal(getattr(effective, name), case["selected_values"][name])
        for name in _ALL_FIELDS:
            _assert_typed_equal(getattr(selected, name), case["selected_values"][name])
            _assert_typed_equal(getattr(effective, name), before_effective[name])
        _assert_json_exact(view, before_view)
        _assert_json_exact(case["requested"], _SETTINGS)
        assert Path.cwd() == tmp_path
        assert _tree_state(tmp_path) == before_files
        returned["fields"]["also_copy"][0]["value"] = "changed-return"
        returned["candidate_files"]["setup"]["name"] = "changed-return"
        assert effective.also_copy[0] == selected.also_copy[0] == Path(".")
        _assert_json_exact(view, before_view)
        second = compat.verify_effective_native_config(effective, selected=selected, binding=view)
        _assert_json_exact(second, expected)
        assert second is not returned
        assert second["fields"] is not returned["fields"]

    @pytest.mark.parametrize("fault", ["reset", "equal-replacement", "corrupt-non-overlay"])
    def test_unpublished_retained_effective_detects_cache_and_value_drift(
        self, compat, unpublished, tmp_path, native_configuration, fault
    ):
        case = unpublished
        selected, effective, view = case["selected"], case["effective"], case["view"]
        # Validate the prerequisite before faulting the retained object/cache.
        valid = compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert valid["phase"] == "effective"
        if fault == "reset":
            native_configuration.reset_config()
        elif fault == "equal-replacement":
            replacement = copy.deepcopy(effective)
            assert replacement is not effective
            for name in _ALL_FIELDS:
                _assert_typed_equal(getattr(replacement, name), getattr(effective, name))
            native_configuration._config = replacement
        else:
            effective.debug = not effective.debug
        expected_cache = native_configuration._config
        before_view, before_files = copy.deepcopy(view), _tree_state(tmp_path)
        before_effective = repr(vars(effective))
        with _native_calls(native_configuration) as calls:
            with _value_error("config-mismatch"):
                compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert calls["load"] == 0
        if fault == "corrupt-non-overlay":
            assert calls["getter"] >= 1
        else:
            assert calls["getter"] == 0
        assert native_configuration._config is expected_cache
        assert repr(vars(effective)) == before_effective
        _assert_json_exact(view, before_view)
        assert _tree_state(tmp_path) == before_files

    @pytest.mark.parametrize("name", sorted(_ALL_FIELDS))
    def test_unpublished_actual_config_each_field_rejects_wrong_type(
        self, compat, unpublished, tmp_path, native_configuration, name
    ):
        case = unpublished
        effective, selected, view = case["effective"], case["selected"], case["view"]
        assert (
            compat.verify_effective_native_config(effective, selected=selected, binding=view)["phase"]
            == "effective"
        )
        if name in _PATH_FIELDS:
            bad = ["subject.py"]
        elif name in _STRING_ARRAY_FIELDS:
            bad = [1]
        elif name in _INT_FIELDS:
            bad = False
        elif name in _BOOL_FIELDS:
            bad = 0
        elif name in _NUMBER_FIELDS:
            bad = True
        elif name in ("process_isolation", "forkserver_warmup"):
            bad = getattr(effective, name).value
        else:
            bad = 1
        setattr(effective, name, bad)
        before_value, before_view = repr(vars(effective)), copy.deepcopy(view)
        before_files = _tree_state(tmp_path)
        with _value_error("config-mismatch"):
            compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert native_configuration._config is effective
        assert repr(vars(effective)) == before_value
        _assert_json_exact(view, before_view)
        assert _tree_state(tmp_path) == before_files

    @pytest.mark.parametrize("name", _NUMBER_FIELDS)
    @pytest.mark.parametrize(
        "bad", [float("nan"), float("inf"), -float("inf")], ids=["nan", "positive-inf", "negative-inf"]
    )
    def test_unpublished_actual_numeric_nonfinite_refuses_without_repair(
        self, compat, unpublished, native_configuration, name, bad
    ):
        effective, selected, view = (unpublished[k] for k in ("effective", "selected", "view"))
        setattr(effective, name, bad)
        before_view = copy.deepcopy(view)
        with _value_error("config-mismatch"):
            compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert getattr(effective, name) is bad
        assert native_configuration._config is effective
        _assert_json_exact(view, before_view)

    @pytest.mark.parametrize("name", _NUMBER_FIELDS)
    def test_unpublished_numeric_kind_drift_refuses_even_when_values_compare_equal(
        self, compat, unpublished, native_configuration, name
    ):
        effective, selected, view = (unpublished[k] for k in ("effective", "selected", "view"))
        old = getattr(effective, name)
        changed = float(old) if type(old) is int else int(old)
        assert changed == old and type(changed) is not type(old)
        setattr(effective, name, changed)
        with _value_error("config-mismatch"):
            compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert type(getattr(effective, name)) is type(changed)
        assert native_configuration._config is effective

    @pytest.mark.parametrize("name", _PATH_FIELDS)
    @pytest.mark.parametrize("fault", ["escape", "absolute-outside", "contained-value-drift"])
    def test_unpublished_actual_paths_reject_escape_and_resolved_invariant_drift(
        self, compat, unpublished, tmp_path, native_configuration, name, fault
    ):
        effective, selected, view = (unpublished[k] for k in ("effective", "selected", "view"))
        if fault == "escape":
            bad = [Path("../escape.py")]
        elif fault == "absolute-outside":
            bad = [tmp_path.parent / "outside.py"]
        else:
            bad = (
                [tmp_path / "subject.py"]
                if name == "resolved_mutated_source_paths"
                else [Path("other.py")]
            )
        setattr(effective, name, bad)
        before = repr(vars(effective))
        with _value_error("config-mismatch"):
            compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert repr(vars(effective)) == before
        assert native_configuration._config is effective

    @pytest.mark.parametrize("owner", ["selected", "effective"])
    @pytest.mark.parametrize("shape", ["missing", "extra"])
    def test_unpublished_actual_config_instance_field_inventory_is_closed(
        self, compat, unpublished, native_configuration, owner, shape
    ):
        obj = unpublished[owner]
        if shape == "missing":
            delattr(obj, "debug")
        else:
            obj.unexpected = "no extension"
        before = repr(vars(obj))
        with _value_error("config-mismatch"):
            compat.verify_effective_native_config(
                unpublished["effective"], selected=unpublished["selected"], binding=unpublished["view"]
            )
        assert repr(vars(obj)) == before
        assert native_configuration._config is unpublished["effective"]

    @pytest.mark.parametrize("owner", ["selected", "effective"])
    @pytest.mark.parametrize("kind", ["mapping", "tuple", "none", "plain-object"])
    def test_unpublished_requires_actual_objects_not_wrappers_or_lookups(
        self, compat, unpublished, native_configuration, owner, kind
    ):
        selected, effective, view = (unpublished[k] for k in ("selected", "effective", "view"))
        actual = selected if owner == "selected" else effective
        value = (
            dict(vars(actual))
            if kind == "mapping"
            else (actual,)
            if kind == "tuple"
            else None
            if kind == "none"
            else object()
        )
        before = copy.deepcopy(view)
        with _value_error("config-mismatch"):
            compat.verify_effective_native_config(
                value if owner == "effective" else effective,
                selected=value if owner == "selected" else selected,
                binding=view,
            )
        assert native_configuration._config is effective
        _assert_json_exact(view, before)

    def test_unpublished_mutated_selected_cannot_redefine_non_overlay_expectation(
        self, compat, unpublished, native_configuration
    ):
        selected, effective, view = (unpublished[k] for k in ("selected", "effective", "view"))
        selected.debug = not selected.debug
        # Even matching selected/effective corruption cannot replace captured provenance.
        effective.debug = selected.debug
        before = copy.deepcopy(view)
        with _value_error("config-mismatch"):
            compat.verify_effective_native_config(effective, selected=selected, binding=view)
        _assert_json_exact(view, before)
        assert native_configuration._config is effective

    @pytest.mark.parametrize("kind", ["missing", "extra", "mixed", "carrier", "none", "list"])
    def test_unpublished_verification_view_key_set_and_type_refuse(
        self, compat, unpublished, native_configuration, kind
    ):
        view = copy.deepcopy(unpublished["view"])
        if kind == "missing":
            del view["selected_snapshot"]
        elif kind == "extra":
            view["unexpected"] = None
        elif kind == "mixed":
            view["run_descriptor_ref"] = _synthetic_ref("root.json")
        elif kind == "carrier":
            view = view["native_binding"]
        elif kind == "none":
            view = None
        else:
            view = []
        before = copy.deepcopy(view)
        with _value_error("protocol-invalid"):
            compat.verify_effective_native_config(
                unpublished["effective"], selected=unpublished["selected"], binding=view
            )
        _assert_json_exact(view, before)
        assert native_configuration._config is unpublished["effective"]

    @pytest.mark.parametrize(
        "kind",
        [
            "none",
            "list",
            "missing-header",
            "extra-header",
            "phase",
            "version-bool",
            "pin",
            "root-id",
            "selector",
            "candidate-role",
            "candidate-name",
            "candidate-bytes",
            "candidate-digest",
        ],
    )
    def test_unpublished_selected_snapshot_header_and_reference_schema_refuse(
        self, compat, unpublished, native_configuration, kind
    ):
        view = copy.deepcopy(unpublished["view"])
        snapshot = view["selected_snapshot"]
        if kind == "none":
            view["selected_snapshot"] = None
        elif kind == "list":
            view["selected_snapshot"] = []
        elif kind == "missing-header":
            del snapshot["version"]
        elif kind == "extra-header":
            snapshot["unexpected"] = None
        elif kind == "phase":
            snapshot["phase"] = "effective"
        elif kind == "version-bool":
            snapshot["version"] = True
        elif kind == "pin":
            snapshot["native_pin"] = "unadmitted"
        elif kind == "root-id":
            snapshot["project_root_id"] = "wrong-logical-root"
        elif kind == "selector":
            snapshot["selector"] = "unknown"
        elif kind == "candidate-role":
            snapshot["candidate_files"]["unknown"] = None
        elif kind == "candidate-name":
            snapshot["candidate_files"]["pyproject"]["name"] = "config-candidates/setup-wrong.cfg"
        elif kind == "candidate-bytes":
            snapshot["candidate_files"]["pyproject"]["bytes"] = True
        else:
            snapshot["candidate_files"]["pyproject"]["sha256"] = "A" * 64
        before = copy.deepcopy(view)
        with _value_error("protocol-invalid"):
            compat.verify_effective_native_config(
                unpublished["effective"], selected=unpublished["selected"], binding=view
            )
        _assert_json_exact(view, before)
        assert native_configuration._config is unpublished["effective"]

    @pytest.mark.parametrize("name", sorted(_ALL_FIELDS))
    @pytest.mark.parametrize("kind", ["missing", "wrong-type"])
    def test_unpublished_selected_snapshot_every_field_has_schema_validation(
        self, compat, unpublished, native_configuration, name, kind
    ):
        view = copy.deepcopy(unpublished["view"])
        values = view["selected_snapshot"]["fields"]
        if kind == "missing":
            del values[name]
        else:
            values[name] = (
                ["not-a-tag"]
                if name in _PATH_FIELDS
                else [1]
                if name in _STRING_ARRAY_FIELDS
                else False
                if name in _INT_FIELDS
                else 0
                if name in _BOOL_FIELDS
                else True
                if name in _NUMBER_FIELDS
                else 1
            )
        before = copy.deepcopy(view)
        with _value_error("protocol-invalid"):
            compat.verify_effective_native_config(
                unpublished["effective"], selected=unpublished["selected"], binding=view
            )
        _assert_json_exact(view, before)
        assert native_configuration._config is unpublished["effective"]

    @pytest.mark.parametrize(
        "kind",
        [
            "extra-field",
            "fields-list",
            "nonfinite",
            "invalid-enum",
            "tag-missing",
            "tag-extra",
            "tag-form",
            "tag-root",
            "tag-escape",
            "resolved-relative",
            "resolved-outside-mutants",
        ],
    )
    def test_unpublished_snapshot_typed_tags_enums_and_numbers_refuse(
        self, compat, unpublished, native_configuration, kind
    ):
        view = copy.deepcopy(unpublished["view"])
        values = view["selected_snapshot"]["fields"]
        if kind == "extra-field":
            values["unexpected"] = None
        elif kind == "fields-list":
            view["selected_snapshot"]["fields"] = []
        elif kind == "nonfinite":
            values["timeout_constant"] = float("inf")
        elif kind == "invalid-enum":
            values["forkserver_warmup"] = "invalid"
        else:
            tag = values[
                "resolved_mutated_source_paths" if kind.startswith("resolved") else "also_copy"
            ][0]
            if kind == "tag-missing":
                del tag["form"]
            elif kind == "tag-extra":
                tag["unexpected"] = None
            elif kind == "tag-form":
                tag["form"] = "unknown"
            elif kind == "tag-root":
                tag["root"] = "outside"
            elif kind == "tag-escape":
                tag["value"] = "../escape"
            elif kind == "resolved-relative":
                tag["form"] = "relative"
            else:
                tag["value"] = "subject.py"
        before = copy.deepcopy(view)
        with _value_error("protocol-invalid"):
            compat.verify_effective_native_config(
                unpublished["effective"], selected=unpublished["selected"], binding=view
            )
        _assert_json_exact(view, before)
        assert native_configuration._config is unpublished["effective"]

    @pytest.mark.parametrize("name", ["debug", "timeout_multiplier", "forkserver_warmup", "also_copy"])
    def test_unpublished_well_typed_snapshot_drift_is_not_silently_echoed(
        self, compat, unpublished, native_configuration, name
    ):
        view = copy.deepcopy(unpublished["view"])
        values = view["selected_snapshot"]["fields"]
        values[name] = (
            False
            if name == "debug"
            else 19
            if name == "timeout_multiplier"
            else "none"
            if name == "forkserver_warmup"
            else [{"form": "relative", "root": "project", "value": "other-assets"}]
        )
        before = copy.deepcopy(view)
        with _value_error("config-mismatch"):
            compat.verify_effective_native_config(
                unpublished["effective"], selected=unpublished["selected"], binding=view
            )
        _assert_json_exact(view, before)
        assert native_configuration._config is unpublished["effective"]

    def test_unpublished_projection_uses_bound_project_not_outside_current_directory(
        self, compat, unpublished, tmp_path, native_configuration
    ):
        outside = tmp_path.parent / (tmp_path.name + "-outside")
        outside.mkdir()
        previous = Path.cwd()
        view = unpublished["view"]
        before = copy.deepcopy(view)
        try:
            os.chdir(outside)
            with _native_calls(native_configuration) as calls:
                returned = compat.verify_effective_native_config(
                    unpublished["effective"], selected=unpublished["selected"], binding=view
                )
            assert calls["load"] == 0
            assert calls["getter"] >= 1
            _assert_snapshot(
                returned,
                unpublished["effective"],
                tmp_path,
                native_configuration,
                unpublished["native_binding"],
                unpublished["candidates"],
                "pyproject",
                "effective",
            )
            assert Path.cwd() == outside
            assert list(outside.iterdir()) == []
            _assert_json_exact(view, before)
        finally:
            os.chdir(previous)

    def test_admitted_view_a2_not_ready_is_not_chain_validation_or_mutation_credit(
        self, compat, unpublished, tmp_path, native_configuration
    ):
        view = {
            "run_descriptor": copy.deepcopy(unpublished["native_binding"]["run_descriptor"]),
            "run_descriptor_ref": _synthetic_ref("run-descriptor.json"),
            "config_admission_ref": _synthetic_ref("events/config-admitted.json"),
        }
        before, files_before = copy.deepcopy(view), _tree_state(tmp_path)
        with _value_error("unsupported") as caught:
            compat.verify_effective_native_config(
                unpublished["effective"], selected=unpublished["selected"], binding=view
            )
        message = str(caught.value).lower()
        assert all(word in message for word in ("unimplemented", "admitted", "config", "chain"))
        _assert_json_exact(view, before)
        assert native_configuration._config is unpublished["effective"]
        assert _tree_state(tmp_path) == files_before

    @pytest.mark.parametrize("kind", ["missing", "extra", "mixed", "baseline", "ref-shape", "ref-null"])
    def test_admitted_view_local_invalid_shapes_refuse_before_not_ready(
        self, compat, unpublished, tmp_path, native_configuration, kind
    ):
        view = {
            "run_descriptor": copy.deepcopy(unpublished["native_binding"]["run_descriptor"]),
            "run_descriptor_ref": _synthetic_ref("run-descriptor.json"),
            "config_admission_ref": _synthetic_ref("events/config-admitted.json"),
        }
        if kind == "missing":
            del view["config_admission_ref"]
        elif kind == "extra":
            view["unexpected"] = None
        elif kind == "mixed":
            view["selected_snapshot"] = copy.deepcopy(unpublished["selected_snapshot"])
        elif kind == "baseline":
            descriptor = view["run_descriptor"]
            descriptor["phase_kind"] = "baseline"
            descriptor["baseline_pytest_producer_lease_ref"] = _synthetic_ref("leases/pytest-00.json")
        elif kind == "ref-shape":
            view["run_descriptor_ref"]["bytes"] = True
        else:
            view["config_admission_ref"] = None
        before, files_before = copy.deepcopy(view), _tree_state(tmp_path)
        with _value_error("protocol-invalid"):
            compat.verify_effective_native_config(
                unpublished["effective"], selected=unpublished["selected"], binding=view
            )
        _assert_json_exact(view, before)
        assert native_configuration._config is unpublished["effective"]
        assert _tree_state(tmp_path) == files_before

    @pytest.mark.parametrize(
        "name,bad",
        [
            ("track_dependencies", True),
            ("mutate_only_covered_lines", True),
            ("max_stack_depth", 0),
            ("dependency_tracking_depth", 0),
            ("process_isolation", "forkserver-enum"),
            ("preload_modules_file", "modules.txt"),
            ("log_to_file", True),
            ("log_file_path", "/outside.log"),
            ("type_check_command", ["checker"]),
        ],
    )
    def test_unpublished_correctly_typed_but_unadmitted_effective_values_refuse(
        self, compat, unpublished, native_configuration, name, bad
    ):
        effective, selected, view = (unpublished[k] for k in ("effective", "selected", "view"))
        if name == "process_isolation":
            bad = native_configuration.ProcessIsolation.FORKSERVER
        setattr(effective, name, bad)
        before, before_view = repr(vars(effective)), copy.deepcopy(view)
        with _value_error("config-mismatch"):
            compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert repr(vars(effective)) == before
        assert native_configuration._config is effective
        _assert_json_exact(view, before_view)

    def test_unpublished_baseline_carrier_is_not_native_readback(
        self, compat, unpublished, tmp_path, declaration, native_configuration
    ):
        view = copy.deepcopy(unpublished["view"])
        view["native_binding"] = compat.prepare_native_binding(
            **_binding_arguments(tmp_path, declaration, phase="baseline")
        )
        before = copy.deepcopy(view)
        with _value_error("protocol-invalid"):
            compat.verify_effective_native_config(
                unpublished["effective"], selected=unpublished["selected"], binding=view
            )
        _assert_json_exact(view, before)
        assert native_configuration._config is unpublished["effective"]

    def test_unpublished_distinct_typed_equal_selected_config_is_accepted(
        self, compat, unpublished, native_configuration, tmp_path
    ):
        case = unpublished
        selected, effective, view = case["selected"], case["effective"], case["view"]
        replacement = copy.deepcopy(selected)
        assert replacement is not selected
        _assert_complete_types(selected, native_configuration)
        _assert_complete_types(replacement, native_configuration)
        for name in _ALL_FIELDS:
            _assert_typed_equal(getattr(selected, name), case["selected_values"][name])
            _assert_typed_equal(getattr(replacement, name), getattr(selected, name))
        before_replacement = copy.deepcopy(vars(replacement))
        before_effective = copy.deepcopy(vars(effective))
        before_view, before_files = copy.deepcopy(view), _tree_state(tmp_path)
        with _native_calls(native_configuration) as calls:
            returned = compat.verify_effective_native_config(
                effective, selected=replacement, binding=view
            )
        assert calls["load"] == 0
        assert calls["getter"] >= 1
        _assert_snapshot(
            returned,
            effective,
            tmp_path,
            native_configuration,
            case["native_binding"],
            case["candidates"],
            "pyproject",
            "effective",
        )
        assert returned is not view["selected_snapshot"]
        assert native_configuration._config is effective
        assert native_configuration.config() is effective
        _assert_complete_types(selected, native_configuration)
        _assert_complete_types(replacement, native_configuration)
        for name in _ALL_FIELDS:
            _assert_typed_equal(getattr(selected, name), case["selected_values"][name])
            _assert_typed_equal(getattr(replacement, name), before_replacement[name])
            _assert_typed_equal(getattr(effective, name), before_effective[name])
        _assert_json_exact(view, before_view)
        assert Path.cwd() == tmp_path
        assert _tree_state(tmp_path) == before_files

    @pytest.mark.parametrize("name", _NUMBER_FIELDS)
    @pytest.mark.parametrize("sign", [1, -1], ids=["positive", "negative"])
    def test_large_exact_integer_timeout_survives_selection_overlay_and_readback(
        self, compat, native_configuration, tmp_path, declaration, name, sign
    ):
        number = sign * 10**400
        options = {name: number}
        _selection_project(tmp_path, declaration, pyproject=_toml_text(declaration, options))
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        before_binding = copy.deepcopy(binding)
        before_files, cwd = _tree_state(tmp_path), Path.cwd()
        assert native_configuration._config is None
        with _native_calls(native_configuration) as calls:
            selected, snapshot, candidates = compat.select_requested_native_config(
                project_root=tmp_path, binding=binding
            )
        assert calls == {"load": 1, "getter": 0}
        assert native_configuration._config is None
        expected_candidates = tuple(
            (tmp_path / path).read_bytes() for path in ("pyproject.toml", "setup.cfg")
        )
        assert candidates == expected_candidates
        assert all(len(raw) < _LIMIT_VALUES["config_file_bytes"] for raw in candidates)
        assert type(getattr(selected, name)) is int
        assert getattr(selected, name) == number
        _assert_snapshot(
            snapshot,
            selected,
            tmp_path,
            native_configuration,
            binding,
            candidates,
            "pyproject",
            "selected",
        )
        assert type(snapshot["fields"][name]) is int
        assert snapshot["fields"][name] == number
        assert len(_json_bytes(snapshot) + b"\n") < _LIMIT_VALUES["config_snapshot_bytes"]
        selected_values, snapshot_before = copy.deepcopy(vars(selected)), copy.deepcopy(snapshot)
        requested = copy.deepcopy(_SETTINGS)
        with _native_calls(native_configuration) as calls:
            effective = compat.apply_requested_native_config(selected, requested_settings=requested)
        assert calls == {"load": 0, "getter": 0}
        assert effective is not selected
        assert native_configuration._config is effective
        assert native_configuration.config() is effective
        assert type(getattr(effective, name)) is int
        assert getattr(effective, name) == number
        for field in _ALL_FIELDS:
            _assert_typed_equal(getattr(selected, field), selected_values[field])
            if field not in _OVERLAY_FIELDS:
                _assert_typed_equal(getattr(effective, field), selected_values[field])
        view = {"native_binding": binding, "selected_snapshot": snapshot}
        before_view = copy.deepcopy(view)
        with _native_calls(native_configuration) as calls:
            returned = compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert calls["load"] == 0 and calls["getter"] >= 1
        _assert_snapshot(
            returned,
            effective,
            tmp_path,
            native_configuration,
            binding,
            candidates,
            "pyproject",
            "effective",
        )
        expected_effective = copy.deepcopy(snapshot)
        expected_effective["phase"] = "effective"
        expected_effective["fields"].update(copy.deepcopy(_SETTINGS))
        _assert_json_exact(returned, expected_effective)
        assert type(returned["fields"][name]) is int
        assert returned["fields"][name] == number
        _assert_json_exact(view, before_view)
        _assert_json_exact(snapshot, snapshot_before)
        _assert_json_exact(binding, before_binding)
        assert candidates == expected_candidates
        assert requested == _SETTINGS
        assert native_configuration._config is effective
        assert Path.cwd() == cwd
        assert _tree_state(tmp_path) == before_files

    @pytest.mark.parametrize("name", _NUMBER_FIELDS)
    @pytest.mark.parametrize("sign", [1, -1], ids=["positive", "negative"])
    def test_valid_numeric_readback_then_large_integer_corruption_reaches_owning_mismatch(
        self, compat, unpublished, native_configuration, tmp_path, name, sign
    ):
        selected, effective, view = (unpublished[key] for key in ("selected", "effective", "view"))
        before_view, before_files = copy.deepcopy(view), _tree_state(tmp_path)
        selected_values = copy.deepcopy(vars(selected))
        cwd = Path.cwd()
        with _native_calls(native_configuration) as calls:
            returned = compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert calls["load"] == 0 and calls["getter"] >= 1
        _assert_snapshot(
            returned,
            effective,
            tmp_path,
            native_configuration,
            unpublished["native_binding"],
            unpublished["candidates"],
            "pyproject",
            "effective",
        )
        changed = sign * 10**400
        assert type(changed) is int and changed != getattr(effective, name)
        setattr(effective, name, changed)
        _assert_complete_types(effective, native_configuration)
        changed_values = copy.deepcopy(vars(effective))
        with _native_calls(native_configuration) as calls:
            with _value_error("config-mismatch"):
                compat.verify_effective_native_config(effective, selected=selected, binding=view)
        assert calls["load"] == 0 and calls["getter"] >= 1
        assert native_configuration._config is effective
        assert native_configuration.config() is effective
        for field in _ALL_FIELDS:
            _assert_typed_equal(getattr(selected, field), selected_values[field])
            _assert_typed_equal(getattr(effective, field), changed_values[field])
        assert type(getattr(effective, name)) is int
        assert getattr(effective, name) == changed
        _assert_json_exact(view, before_view)
        assert Path.cwd() == cwd
        assert _tree_state(tmp_path) == before_files

    @pytest.mark.parametrize("branch", ["pyproject", "setup-default"])
    @pytest.mark.parametrize("fault", [False, True], ids=["genuine", "returned-value-contrast"])
    @pytest.mark.parametrize(
        "scenario",
        [
            "tracking-explicit-false",
            "tracking-omitted-true",
            "tracking-one",
            "tracking-t",
            "tracking-mixed-true",
            "tracking-yes-is-false",
            "tracking-zero",
            "debug",
            "covered-lines",
            "setproctitle",
            "git-explicit-false",
            "git-omitted-true",
            "stack-int",
            "depth-int",
            "restarts-int",
            "multiplier-int-input",
            "multiplier-float-input",
            "constant-int-input",
            "constant-float-input",
            "dependency-action-string",
            "log-path-string",
            "only-mutate-array",
            "do-not-mutate-array",
            "patterns-array",
            "pytest-args-array",
            "pytest-single-arg",
            "cache-files-array",
            "cache-excludes-array",
            "copy-paths-and-defaults",
            "copy-paths-defaults-and-glob",
            "isolation-fork",
            "isolation-forkserver",
            "warmup-collect",
            "warmup-import",
            "warmup-none",
            "source-direct",
            "source-wins-alias",
            "empty-source-alias",
            "missing-source-alias",
            "empty-both-source-options",
            "missing-both-source-options",
            "selection-only",
            "selection-plus-tests-dir",
            "tests-dir-only",
            "empty-selection-tests-dir",
        ],
    )
    def test_captured_source_values_join_real_loader_return_with_native_conversions(
        self, compat, native_configuration, tmp_path, declaration, branch, fault, scenario
    ):
        import sys

        declaration = copy.deepcopy(declaration)
        if scenario in ("empty-both-source-options", "missing-both-source-options"):
            declaration["tests"][0]["target_source"] = tmp_path.name + ".py"
        source = declaration["tests"][0]["target_source"]
        nodes = [item["nodeid"] for item in declaration["tests"]]
        options = {
            "source_paths": [source],
            "pytest_add_cli_args_test_selection": nodes,
            "use_setproctitle": False,
        }
        setup_lexemes = {}
        field, expected, changed = "track_dependencies", True, False
        expected_source = [Path(source)]
        expected_selection = nodes
        expected_copies = [Path(value) for value in _DEFAULT_COPIES]
        if Path(source).match("test*.py"):
            # The guessed module itself also matches the loader's copy glob.
            expected_copies.append(Path(source))
        if scenario.startswith("tracking-"):
            explicit = scenario != "tracking-omitted-true"
            expected = scenario in (
                "tracking-omitted-true",
                "tracking-one",
                "tracking-t",
                "tracking-mixed-true",
            )
            if explicit:
                options[field] = expected
                setup_lexemes[field] = {
                    "tracking-explicit-false": "FaLsE",
                    "tracking-one": "1",
                    "tracking-t": "t",
                    "tracking-mixed-true": "TrUe",
                    "tracking-yes-is-false": "yes",
                    "tracking-zero": "0",
                }[scenario]
            changed = not expected
        elif scenario in (
            "debug",
            "covered-lines",
            "setproctitle",
            "git-explicit-false",
            "git-omitted-true",
        ):
            field = {
                "debug": "debug",
                "covered-lines": "mutate_only_covered_lines",
                "setproctitle": "use_setproctitle",
                "git-explicit-false": "use_git_change_detection",
                "git-omitted-true": "use_git_change_detection",
            }[scenario]
            expected = scenario in ("debug", "covered-lines", "git-omitted-true")
            if scenario != "git-omitted-true":
                options[field] = expected
            changed = not expected
        elif scenario in ("stack-int", "depth-int", "restarts-int"):
            field, expected, lexeme = {
                "stack-int": ("max_stack_depth", 7, "+007"),
                "depth-int": ("dependency_tracking_depth", -3, "-03"),
                "restarts-int": ("max_forkserver_restarts", 4, "+004"),
            }[scenario]
            options[field], setup_lexemes[field], changed = expected, lexeme, expected + 1
        elif scenario.startswith(("multiplier-", "constant-")):
            field = "timeout_multiplier" if scenario.startswith("multiplier-") else "timeout_constant"
            raw_number = 17 if scenario.endswith("int-input") else 17.0
            options[field] = raw_number
            expected = float(raw_number) if branch == "setup-default" else raw_number
            changed = float(expected) if type(expected) is int else int(expected)
            assert changed == expected and type(changed) is not type(expected)
        elif scenario in ("dependency-action-string", "log-path-string"):
            field, expected, changed = {
                "dependency-action-string": ("on_dependency_change", "warn", "ignore"),
                "log-path-string": ("log_file_path", "mutants/retained.log", "mutants/other.log"),
            }[scenario]
            options[field] = expected
        elif scenario.endswith("-array") or scenario == "pytest-single-arg":
            field, expected = {
                "only-mutate-array": ("only_mutate", ["subject.py", "included*.py"]),
                "do-not-mutate-array": ("do_not_mutate", ["excluded.py", "skip*.py"]),
                "patterns-array": ("do_not_mutate_patterns", ["literal/../pattern*", "ignored*"]),
                "pytest-args-array": ("pytest_add_cli_args", ["-q", "--tb=short"]),
                "pytest-single-arg": ("pytest_add_cli_args", ["-q"]),
                "cache-files-array": ("cache_invalidation_files", ["first.lock", "second.lock"]),
                "cache-excludes-array": ("cache_invalidation_exclude", ["first*", "second*"]),
            }[scenario]
            options[field] = expected
            changed = list(reversed(expected)) if len(expected) > 1 else ["--tb=long"]
        elif scenario.startswith("copy-"):
            field = "also_copy"
            options[field] = ["assets", "."]
            expected_copies = [Path("assets"), Path(".")] + expected_copies
            if scenario == "copy-paths-defaults-and-glob":
                (tmp_path / "test_companion.py").write_bytes(b"# copied, never imported\n")
                expected_copies += [Path("test_companion.py")]
            expected = expected_copies
            changed = [Path("other-assets")] + expected_copies[1:]
        elif scenario.startswith("isolation-"):
            field = "process_isolation"
            options[field] = scenario.removeprefix("isolation-")
            expected = native_configuration.ProcessIsolation(options[field])
            changed = native_configuration.ProcessIsolation(
                "fork" if options[field] == "forkserver" else "forkserver"
            )
        elif scenario.startswith("warmup-"):
            field = "forkserver_warmup"
            options[field] = scenario.removeprefix("warmup-")
            expected = native_configuration.ForkServerWarmup(options[field])
            changed = native_configuration.ForkServerWarmup(
                "none" if options[field] != "none" else "collect"
            )
        elif scenario in (
            "source-direct",
            "source-wins-alias",
            "empty-source-alias",
            "missing-source-alias",
            "empty-both-source-options",
            "missing-both-source-options",
        ):
            field = "source_paths"
            if scenario == "source-wins-alias":
                options["paths_to_mutate"] = ["unused-alias.py"]
            elif scenario in ("empty-source-alias", "missing-source-alias"):
                options["paths_to_mutate"] = [source]
                if scenario == "empty-source-alias":
                    options[field] = []
                else:
                    del options[field]
            elif scenario == "empty-both-source-options":
                options[field], options["paths_to_mutate"] = [], []
            elif scenario == "missing-both-source-options":
                del options[field]
            if branch == "setup-default" and scenario in (
                "empty-source-alias",
                "empty-both-source-options",
            ):
                # Empty setup list text becomes [""], then the genuine Path(".").
                expected_source = [Path(".")]
            expected = expected_source
            changed = [Path("unused-alias.py" if scenario == "source-wins-alias" else "different.py")]
        else:
            field = "pytest_add_cli_args_test_selection"
            if scenario == "selection-plus-tests-dir":
                options[field], options["tests_dir"] = nodes[:1], nodes[1:]
            elif scenario == "tests-dir-only":
                del options[field]
                options["tests_dir"] = nodes
            elif scenario == "empty-selection-tests-dir":
                options[field], options["tests_dir"] = [], nodes
                if branch == "setup-default":
                    expected_selection = [""] + nodes
            else:
                assert scenario == "selection-only"
            expected, changed = expected_selection, list(reversed(expected_selection))

        pyproject = (
            "[tool.mutmut]\n" + "".join(f"{key}={json.dumps(value)}\n" for key, value in options.items())
            if branch == "pyproject"
            else '[project]\nname="setup-reader-fixture"\n'
        )
        _selection_project(tmp_path, declaration, pyproject=pyproject, setup=False)
        setup_lines = ["[mutmut]\n"]
        for key, value in options.items():
            if type(value) is list:
                text = "\n" + "".join("    " + item + "\n" for item in value)
            else:
                text = (
                    setup_lexemes.get(key, str(value).lower() if type(value) is bool else str(value))
                    + "\n"
                )
            setup_lines.append(f"{key}={text}")
        (tmp_path / "setup.cfg").write_bytes("".join(setup_lines).encode("utf-8"))
        expected_values = {
            "also_copy": expected_copies,
            "only_mutate": [],
            "do_not_mutate": [],
            "do_not_mutate_patterns": [],
            "max_stack_depth": -1,
            "debug": False,
            "source_paths": expected_source,
            "resolved_mutated_source_paths": [tmp_path / "mutants" / path for path in expected_source],
            "pytest_add_cli_args": [],
            "pytest_add_cli_args_test_selection": expected_selection,
            "mutate_only_covered_lines": False,
            "timeout_multiplier": 15.0,
            "timeout_constant": 1.0,
            "type_check_command": [],
            "use_setproctitle": False,
            "track_dependencies": True,
            "dependency_tracking_depth": -1,
            "cache_invalidation_files": [],
            "cache_invalidation_exclude": [],
            "on_dependency_change": "warn",
            "use_git_change_detection": True,
            "process_isolation": native_configuration.ProcessIsolation.FORK,
            "forkserver_warmup": native_configuration.ForkServerWarmup.COLLECT,
            "max_forkserver_restarts": 3,
            "preload_modules_file": None,
            "log_to_file": False,
            "log_file_path": "mutants/mutmut-debug.log",
        }
        expected_values[field] = expected
        assert set(expected_values) == _ALL_FIELDS
        assert type(changed) is not type(expected) or changed != expected
        if branch == "pyproject":
            parsed = tomllib.loads(pyproject)["tool"]["mutmut"]
            assert ("track_dependencies" in parsed) is ("track_dependencies" in options)
            assert ("source_paths" in parsed) is ("source_paths" in options)
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        before_binding, before_files = copy.deepcopy(binding), _tree_state(tmp_path)
        expected_candidates = tuple(
            (tmp_path / path).read_bytes() for path in ("pyproject.toml", "setup.cfg")
        )
        cwd, cache = Path.cwd(), native_configuration._config
        assert cache is None
        loader, getter = native_configuration._load_config, native_configuration.config
        prior = sys.getprofile()
        counts, observed, observed_values = {"load": 0, "getter": 0}, [], []

        def profile(frame, event, arg):
            if event == "call":
                if frame.f_code is loader.__code__:
                    counts["load"] += 1
                elif frame.f_code is getter.__code__:
                    counts["getter"] += 1
            if event != "return" or frame.f_code is not loader.__code__:
                return
            observed.append(arg)
            _assert_complete_types(arg, native_configuration)
            for name in _ALL_FIELDS:
                _assert_typed_equal(getattr(arg, name), expected_values[name])
            assert native_configuration._config is cache
            assert Path.cwd() == cwd and _tree_state(tmp_path) == before_files
            if fault:
                # Change only the real returned object, never code or candidate bytes.
                setattr(arg, field, copy.deepcopy(changed))
                if field == "source_paths":
                    arg.resolved_mutated_source_paths = [
                        tmp_path / "mutants" / path for path in arg.source_paths
                    ]
            _assert_complete_types(arg, native_configuration)
            _project_fields(arg, tmp_path, native_configuration)
            assert arg.preload_modules_file is None and arg.log_to_file is False
            assert arg.type_check_command == []
            difference = {
                name
                for name in _ALL_FIELDS
                if type(getattr(arg, name)) is not type(expected_values[name])
                or getattr(arg, name) != expected_values[name]
            }
            expected_difference = (
                {field, "resolved_mutated_source_paths"} if field == "source_paths" else {field}
            )
            assert difference == (expected_difference if fault else set())
            observed_values.append(copy.deepcopy(vars(arg)))
            assert native_configuration._config is cache
            assert Path.cwd() == cwd and _tree_state(tmp_path) == before_files

        try:
            sys.setprofile(profile)
            if fault:
                with _value_error("config-mismatch"):
                    compat.select_requested_native_config(project_root=tmp_path, binding=binding)
            else:
                selected, snapshot, candidates = compat.select_requested_native_config(
                    project_root=tmp_path, binding=binding
                )
        finally:
            sys.setprofile(prior)
        assert sys.getprofile() is prior
        assert counts == {"load": 1, "getter": 0}
        assert len(observed) == len(observed_values) == 1
        assert native_configuration._load_config is loader
        assert native_configuration.config is getter
        assert native_configuration._config is cache
        for name in _ALL_FIELDS:
            _assert_typed_equal(getattr(observed[0], name), observed_values[0][name])
        if not fault:
            assert selected is observed[0]
            assert candidates == expected_candidates
            for name in _ALL_FIELDS:
                _assert_typed_equal(getattr(selected, name), expected_values[name])
            _assert_snapshot(
                snapshot,
                selected,
                tmp_path,
                native_configuration,
                binding,
                candidates,
                branch,
                "selected",
            )
        _assert_json_exact(binding, before_binding)
        assert (
            tuple((tmp_path / path).read_bytes() for path in ("pyproject.toml", "setup.cfg"))
            == expected_candidates
        )
        assert Path.cwd() == cwd
        assert _tree_state(tmp_path) == before_files

    def test_single_source_guard_rejects_two_contained_loader_sources_without_state_changes(
        self, compat, native_configuration, tmp_path, declaration
    ):
        """Cover the join's single-source refusal on the selector path.

        The snapshot method covers the separate _project_config cardinality guard.
        """
        import sys

        declaration = copy.deepcopy(declaration)
        options = {"use_setproctitle": False}
        _selection_project(tmp_path, declaration, pyproject=_toml_text(declaration, options))
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        with _native_calls(native_configuration) as calls:
            baseline, baseline_snapshot, baseline_candidates = compat.select_requested_native_config(
                project_root=tmp_path, binding=binding
            )
        assert calls == {"load": 1, "getter": 0}
        _assert_complete_types(baseline, native_configuration)
        source = Path(declaration["tests"][0]["target_source"])
        _assert_typed_equal(baseline.source_paths, [source])
        _assert_snapshot(
            baseline_snapshot,
            baseline,
            tmp_path,
            native_configuration,
            binding,
            baseline_candidates,
            "pyproject",
            "selected",
        )
        assert baseline_candidates == tuple(
            (tmp_path / name).read_bytes() for name in ("pyproject.toml", "setup.cfg")
        )
        baseline_values = copy.deepcopy(vars(baseline))

        companion = Path("companion.py")
        companion_bytes = b"def test_companion():\n    assert True\n"
        (tmp_path / companion).write_bytes(companion_bytes)
        declaration["tests"].append(
            {
                "role": "no-target",
                "nodeid": "companion.py::test_companion",
                "test_source": companion.as_posix(),
                "test_sha256": hashlib.sha256(companion_bytes).hexdigest(),
            }
        )
        _selection_project(tmp_path, declaration, pyproject=_toml_text(declaration, options))
        binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
        expected_values = copy.deepcopy(baseline_values)
        expected_values["pytest_add_cli_args_test_selection"] = [
            entry["nodeid"] for entry in declaration["tests"]
        ]
        sources = [source, companion]
        assert len(set(sources)) == 2
        for path in sources:
            assert not path.is_absolute() and ".." not in path.parts
            assert (tmp_path / path).resolve(strict=True).is_relative_to(tmp_path.resolve(strict=True))
            assert (tmp_path / path).is_file()
        expected_candidates = tuple(
            (tmp_path / name).read_bytes() for name in ("pyproject.toml", "setup.cfg")
        )
        before_binding, before_files = copy.deepcopy(binding), _tree_state(tmp_path)
        cwd, cache = Path.cwd(), native_configuration._config
        assert cache is None
        loader, getter = native_configuration._load_config, native_configuration.config
        projector = compat._project_config
        prior = sys.getprofile()

        for fault in (False, True):
            counts = {"load": 0, "getter": 0}
            observed, observed_values, projected = [], [], []
            returned = None

            def profile(
                frame,
                event,
                arg,
                *,
                fault=fault,
                counts=counts,
                observed=observed,
                observed_values=observed_values,
                projected=projected,
            ):
                if event == "call":
                    if frame.f_code is loader.__code__:
                        counts["load"] += 1
                    elif frame.f_code is getter.__code__:
                        counts["getter"] += 1
                    elif frame.f_code is projector.__code__:
                        projected.append(frame.f_locals["config"])
                if event != "return" or frame.f_code is not loader.__code__:
                    return
                observed.append(arg)
                assert arg is not baseline and arg is not cache
                _assert_complete_types(arg, native_configuration)
                for name in _ALL_FIELDS:
                    _assert_typed_equal(getattr(arg, name), expected_values[name])
                if fault:
                    # Keep containment and resolution valid; only cardinality is invalid.
                    arg.source_paths = list(sources)
                    arg.resolved_mutated_source_paths = [
                        tmp_path / "mutants" / path for path in arg.source_paths
                    ]
                _assert_complete_types(arg, native_configuration)
                _project_fields(arg, tmp_path, native_configuration)
                difference = {
                    name
                    for name in _ALL_FIELDS
                    if type(getattr(arg, name)) is not type(expected_values[name])
                    or getattr(arg, name) != expected_values[name]
                }
                assert difference == (
                    {"source_paths", "resolved_mutated_source_paths"} if fault else set()
                )
                _assert_typed_equal(arg.source_paths, sources if fault else [source])
                observed_values.append(copy.deepcopy(vars(arg)))
                assert native_configuration._config is cache
                assert Path.cwd() == cwd and _tree_state(tmp_path) == before_files

            try:
                sys.setprofile(profile)
                if fault:
                    with _value_error("config-mismatch"):
                        compat.select_requested_native_config(project_root=tmp_path, binding=binding)
                else:
                    returned = compat.select_requested_native_config(
                        project_root=tmp_path, binding=binding
                    )
            finally:
                sys.setprofile(prior)
            assert sys.getprofile() is prior
            assert counts == {"load": 1, "getter": 0}
            assert len(observed) == len(observed_values) == 1
            assert native_configuration._load_config is loader
            assert native_configuration.config is getter
            assert compat._project_config is projector
            assert native_configuration._config is cache
            for name in _ALL_FIELDS:
                _assert_typed_equal(getattr(observed[0], name), observed_values[0][name])
                _assert_typed_equal(getattr(baseline, name), baseline_values[name])
            _assert_json_exact(binding, before_binding)
            _assert_typed_equal(
                tuple((tmp_path / name).read_bytes() for name in ("pyproject.toml", "setup.cfg")),
                expected_candidates,
            )
            assert Path.cwd() == cwd
            assert _tree_state(tmp_path) == before_files
            if fault:
                # The join refuses before snapshot projection on the selector path.
                assert projected == [], "join refusal must precede _project_config"
            else:
                assert len(projected) == 1
                assert projected[0] is observed[0]
            if not fault:
                assert type(returned) is tuple and len(returned) == 3
                selected, snapshot, candidates = returned
                assert selected is observed[0] and selected is not baseline
                _assert_typed_equal(selected.source_paths, [source])
                _assert_typed_equal(candidates, expected_candidates)
                _assert_snapshot(
                    snapshot,
                    selected,
                    tmp_path,
                    native_configuration,
                    binding,
                    candidates,
                    "pyproject",
                    "selected",
                )

    def test_unpublished_snapshot_rejects_two_contained_sources_at_single_source_guard(
        self, compat, unpublished, native_configuration, tmp_path
    ):
        """Decode a real selected snapshot; only its source cardinality is faulted."""
        selected, effective = unpublished["selected"], unpublished["effective"]
        original = unpublished["selected_snapshot"]
        _assert_snapshot(
            original,
            selected,
            tmp_path,
            native_configuration,
            unpublished["native_binding"],
            unpublished["candidates"],
            "pyproject",
            "selected",
        )
        assert len(selected.source_paths) == 1
        source = selected.source_paths[0]
        companion = Path("companion.py")
        (tmp_path / companion).write_bytes(b"def companion():\n    return 11\n")
        assert source != companion
        for path in (source, companion):
            assert not path.is_absolute() and ".." not in path.parts
            assert (tmp_path / path).is_file()
            assert (tmp_path / path).resolve(strict=True).is_relative_to(tmp_path.resolve(strict=True))
        tags = [
            {"form": "relative", "root": "project", "value": path.as_posix()}
            for path in (source, companion)
        ]
        _assert_json_exact(original["fields"]["source_paths"], tags[:1])
        before_view = copy.deepcopy(unpublished["view"])
        before_selected, before_effective = copy.deepcopy(vars(selected)), copy.deepcopy(vars(effective))
        candidates = tuple((tmp_path / name).read_bytes() for name in ("pyproject.toml", "setup.cfg"))
        _assert_typed_equal(candidates, unpublished["candidates"])
        before_files, cwd, cache = _tree_state(tmp_path), Path.cwd(), native_configuration._config
        assert cache is effective

        for fault in (False, True, False):
            snapshot = copy.deepcopy(original)
            if fault:
                snapshot["fields"]["source_paths"] = copy.deepcopy(tags)
            _assert_json_exact(
                {key: value for key, value in snapshot.items() if key != "fields"},
                {key: value for key, value in original.items() if key != "fields"},
            )
            for name in _ALL_FIELDS - {"source_paths"}:
                _assert_json_exact(snapshot["fields"][name], original["fields"][name])
            _assert_json_exact(snapshot["fields"]["source_paths"], tags if fault else tags[:1])
            view = {"native_binding": unpublished["native_binding"], "selected_snapshot": snapshot}
            before = copy.deepcopy(view)
            with _native_calls(native_configuration) as calls:
                if fault:
                    with _value_error("protocol-invalid") as caught:
                        compat.verify_effective_native_config(effective, selected=selected, binding=view)
                    # A later resolved-path refusal must not impersonate the cardinality guard.
                    assert str(caught.value) == (
                        "protocol-invalid: exactly one selected source is admitted"
                    )
                else:
                    verified = compat.verify_effective_native_config(
                        effective, selected=selected, binding=view
                    )
                    _assert_snapshot(
                        verified,
                        effective,
                        tmp_path,
                        native_configuration,
                        unpublished["native_binding"],
                        candidates,
                        "pyproject",
                        "effective",
                    )
            assert calls == {"load": 0, "getter": 0 if fault else 1}
            _assert_json_exact(view, before)
            _assert_json_exact(unpublished["view"], before_view)
            _assert_json_exact(original, before_view["selected_snapshot"])
            for name in _ALL_FIELDS:
                _assert_typed_equal(getattr(selected, name), before_selected[name])
                _assert_typed_equal(getattr(effective, name), before_effective[name])
            assert native_configuration._config is cache
            _assert_typed_equal(
                tuple((tmp_path / name).read_bytes() for name in ("pyproject.toml", "setup.cfg")),
                candidates,
            )
            assert Path.cwd() == cwd
            assert _tree_state(tmp_path) == before_files

    def test_legacy_launchers_preserve_bounded_identities(self, compat, tmp_path, declaration):
        """Legacy bindings retain each available synthetic established identity."""
        for launcher in ("legacy-direct", "legacy-detached"):
            for identity in _LEGACY_IDENTITIES:
                args = _binding_arguments(tmp_path, declaration, launcher=launcher)
                value = f"synthetic-established-{launcher}-{identity}"
                assert 0 < len(value.encode("utf-8")) <= _LIMIT_VALUES["string_bytes"]
                args["context"][identity] = value
                before = copy.deepcopy(args)
                binding = compat.prepare_native_binding(**args)
                assert binding["run_descriptor"]["launcher"] == launcher
                expected = {name: value if name == identity else None for name in _LEGACY_IDENTITIES}
                _assert_json_exact(
                    {name: binding["run_descriptor"][name] for name in _LEGACY_IDENTITIES}, expected
                )
                checked = compat.validate_native_binding(
                    binding, roots=args["roots"], phase_kind="native"
                )
                _assert_json_exact(checked, binding)
                _assert_json_exact(args, before)
            args = _binding_arguments(tmp_path, declaration, launcher=launcher)
            args["context"]["target_id"] = "synthetic-established-\ninvalid"
            before = copy.deepcopy(args)
            with _value_error("protocol-invalid"):
                compat.prepare_native_binding(**args)
            _assert_json_exact(args, before)

    def test_alias_project_root_matches_physical_root(
        self, compat, tmp_path, declaration, native_configuration
    ):
        """Equivalent bound root spellings retain the complete canonical snapshot."""
        root = tmp_path.resolve(strict=True)
        assert Path.cwd().samefile(root)
        _selection_project(root, declaration, pyproject=_toml_text(declaration))
        different = root / "different"
        different.mkdir()
        assert not different.samefile(root)
        args = _binding_arguments(root, declaration)
        before_args = copy.deepcopy(args)
        binding = compat.prepare_native_binding(**args)
        before_binding = copy.deepcopy(binding)
        cwd, before_files, cache = Path.cwd(), _tree_state(root), native_configuration._config
        with _native_calls(native_configuration) as calls:
            control = compat.select_requested_native_config(project_root=root, binding=binding)
        assert calls == {"load": 1, "getter": 0}
        assert type(control) is tuple and len(control) == 3
        canonical, canonical_snapshot, canonical_candidates = control
        _assert_snapshot(
            canonical_snapshot,
            canonical,
            root,
            native_configuration,
            binding,
            canonical_candidates,
            "pyproject",
            "selected",
        )
        _assert_json_exact(binding, before_binding)
        assert native_configuration._config is cache
        assert Path.cwd() == cwd and _tree_state(root) == before_files
        aliases = ["//" + root.as_posix().lstrip("/"), "/proc/self/cwd"]
        for alias in aliases:
            assert alias != str(root) and Path(alias).samefile(root)
            alias_args = copy.deepcopy(args)
            alias_args["roots"]["project"]["absolute_path"] = alias
            before_alias_args = copy.deepcopy(alias_args)
            alias_binding = compat.prepare_native_binding(**alias_args)
            before_alias_binding = copy.deepcopy(alias_binding)
            with _native_calls(native_configuration) as calls:
                returned = compat.select_requested_native_config(
                    project_root=root, binding=alias_binding
                )
            assert calls == {"load": 1, "getter": 0}
            assert type(returned) is tuple and len(returned) == 3
            selected, snapshot, _ = returned
            # Previously the whole snapshot was compared; the new contract compares only its 27 fields.
            assert set(snapshot) == _SNAPSHOT_KEYS
            assert set(snapshot["fields"]) == _ALL_FIELDS
            projected = _project_fields(selected, root, native_configuration)
            _assert_json_exact(snapshot["fields"], projected)
            _assert_json_exact(snapshot["fields"], canonical_snapshot["fields"])
            for name in _ALL_FIELDS:
                _assert_typed_equal(getattr(selected, name), getattr(canonical, name))
            _assert_json_exact(alias_binding, before_alias_binding)
            _assert_json_exact(alias_args, before_alias_args)
            assert native_configuration._config is cache
            assert Path.cwd() == cwd and _tree_state(root) == before_files
        different_args = copy.deepcopy(args)
        different_args["roots"]["project"]["absolute_path"] = str(different)
        before_different_args = copy.deepcopy(different_args)
        different_binding = compat.prepare_native_binding(**different_args)
        before_different_binding = copy.deepcopy(different_binding)
        with _native_calls(native_configuration) as calls:
            with _value_error("config-mismatch"):
                compat.select_requested_native_config(project_root=root, binding=different_binding)
        assert calls == {"load": 0, "getter": 0}
        _assert_json_exact(different_binding, before_different_binding)
        _assert_json_exact(different_args, before_different_args)
        _assert_json_exact(binding, before_binding)
        _assert_json_exact(args, before_args)
        assert native_configuration._config is cache
        assert Path.cwd() == cwd and _tree_state(root) == before_files


def test_legacy_baseline_retry_owns_a_new_slot_and_separate_runs(tmp_path, monkeypatch, declaration):
    from code_forge import mutation
    from code_forge import _mutation_legacy_controlled as controlled

    project = tmp_path / "project"
    outside = tmp_path / "outside"
    (project / "tests").mkdir(parents=True)
    outside.mkdir()
    (project / "subject.py").write_text("def canonical():\n    return 7\n")
    test_source = b"def test_ok():\n    assert True\n"
    (project / "tests/test_subject.py").write_bytes(test_source)
    declaration["tests"] = [declaration["tests"][0]]
    declaration["tests"][0]["test_sha256"] = hashlib.sha256(test_source).hexdigest()
    monkeypatch.chdir(outside)
    retained = tmp_path / "retained"
    retained.mkdir()
    monkeypatch.setattr(mutation.tempfile, "gettempdir", lambda: str(retained))

    def git(*args):
        return subprocess.check_output(["git", "-C", str(project), *args], text=True)

    git("init", "-q")
    git("add", "subject.py", "tests/test_subject.py")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "--no-gpg-sign",
        "-qm",
        "fixture",
    )
    assert not git("status", "--porcelain")

    attempts = []

    def capture(argv, *, cwd):
        assert Path(cwd) == project
        descriptor = json.loads(argv[argv.index("--descriptor") + 1])
        path = Path(descriptor["roots"]["evidence"]["absolute_path"])
        assert path == Path(controlled.EVIDENCE_MOUNT)
        binds = {argv[i + 2]: Path(argv[i + 1]) for i, arg in enumerate(argv) if arg == "--bind"}
        evidence = binds[str(path)]
        assert evidence.parent.parent == retained
        assert evidence.name == "receipts"
        assert evidence.is_dir()
        snapshot = (evidence / "registry.json").read_bytes()
        attempts.append((evidence, descriptor, snapshot))
        result = subprocess.CompletedProcess(argv, 1)
        result.ownership = {"cleanup_complete": True}
        return result

    def guard(argv, env, cwd, *, allow_strip_retry, retry_cause=None, run_command, **kwargs):
        for _ in range(2 if allow_strip_retry else 3):
            run_command(argv, cwd=cwd)
        if allow_strip_retry:
            retry_cause.append("simulated missing baseline module")
            return "needs_strip_retry", [], []
        return "skip", [], []

    interpreter_dir = tmp_path / "interpreter" / "bin"
    interpreter_dir.mkdir(parents=True)
    native_root = Path(importlib.import_module("mutmut").__file__).resolve().parent
    fixture_site = interpreter_dir.parent / "lib/python-fixture/site-packages"
    fixture_site.mkdir(parents=True)
    (fixture_site / "mutmut").symlink_to(native_root, target_is_directory=True)
    (interpreter_dir / "python3").symlink_to(Path(sys.executable).resolve())
    python = interpreter_dir / "python"
    python.symlink_to("python3")
    monkeypatch.setattr(mutation, "run_owned_command", capture)
    monkeypatch.setattr(mutation, "_run_baseline_guard", guard)
    for _ in range(2):
        assert mutation.run_mutation(
            ["subject.py"],
            [str(python), "-m", "pytest"],
            cwd=project,
            _native_exec_declaration=_raw(declaration),
        ) == ([], [])

    assert [row[1]["baseline_pytest_producer_lease_ref"]["name"] for row in attempts] == [
        f"lease-pytest-{slot:02d}.json" for slot in range(5)
    ] * 2
    assert len({row[0] for row in attempts}) == 2
    for course in (attempts[:5], attempts[5:]):
        path, admission, registry = course[0]
        assert all(
            p == path and r == registry and d["run_id"] == admission["run_id"] for p, d, r in course
        )
        assert len({d["baseline_pytest_producer_lease_ref"]["name"] for _, d, _ in course}) == 5
        assert all((path / f"issued-pytest-{slot:02d}-child-000000.json").is_file() for slot in range(5))
    assert attempts[0][1]["run_id"] != attempts[5][1]["run_id"]
    assert not list(outside.iterdir())
    staged = git("add", "--dry-run", "-A")
    assert "forge-native-evidence-" not in staged
    assert "test_subject.py" not in staged and "controlled-baseline" not in staged
    assert not git("diff", "--cached")
    assert all(
        (path.parent / "controlled-baseline/input/tests/test_subject.py").read_bytes() == test_source
        for path in {row[0] for row in attempts}
    )


@pytest.mark.parametrize("phase", ["baseline", "native", "in-tree-temp", "sibling-temp"])
def test_legacy_controlled_input_refusal_returns_infrastructure_error(
    tmp_path, monkeypatch, declaration, phase
):
    from code_forge import mutation

    checkout = tmp_path / "checkout"
    project = checkout / "project"
    (project / "tests").mkdir(parents=True)
    (project / "subject.py").write_text("def canonical():\n    return 7\n")
    test = project / "tests/test_subject.py"
    original = b"def test_ok():\n    assert True\n"
    test.write_bytes(original)
    declaration["tests"] = [declaration["tests"][0]]
    declaration["tests"][0]["test_sha256"] = hashlib.sha256(original).hexdigest()
    if phase == "sibling-temp":
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        retained = checkout / "retained"
    else:
        retained = project / "tmp" if phase == "in-tree-temp" else tmp_path / "retained"
    retained.mkdir()
    monkeypatch.setattr(mutation.tempfile, "gettempdir", lambda: str(retained))
    monkeypatch.setattr(
        mutation, "_resolve_mutmut_invocation", lambda *a, **kw: [sys.executable, "-m", "mutmut"]
    )
    called = []

    def guard(*args, **kwargs):
        called.append(True)
        test.write_bytes(original + b"\n")
        return ("passed", [], [])

    monkeypatch.setattr(mutation, "_run_baseline_guard", guard)
    if phase == "baseline":
        test.write_bytes(original + b"\n")
    proof = {}
    findings, infra = mutation.run_mutation(
        ["subject.py"],
        [sys.executable, "-m", "pytest"],
        cwd=project,
        _native_exec_declaration=_raw(declaration),
        _evidence=proof,
    )
    code = "legacy-evidence-root" if phase.endswith("-temp") else "legacy-controlled-source-mismatch"
    assert len(findings) == len(infra) == 1
    assert findings[0].id == "MUTATION_ERROR" and code in infra[0]
    assert proof["infra_errors"] == infra and not proof["completed_measurement"]
    assert called == ([True] if phase == "native" else [])
    assert not (project / "mutants").exists()
    assert not list(checkout.rglob("forge-native-evidence-*"))


@pytest.mark.parametrize("stage", ["preimport", "completion"])
def test_native_child_wrong_observed_mode_cannot_publish_success(
    tmp_path, monkeypatch, native_configuration, stage
):
    from code_forge import _mutation_native_bootstrap as bootstrap
    from code_forge import _mutation_native_compat as compat

    descriptor = tmp_path / "request.json"
    descriptor.write_bytes(b"{}\n")
    marker = tmp_path / "target-ran"
    target_code = f"import os\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n"
    if stage == "completion":
        target_code += 'os.environ["MUTANT_UNDER_TEST"] = ""\n'
    expected = {
        "native_mode": "stats",
        "effective_ref": {},
        "outside_cwd": os.getcwd(),
        "project_root": str(tmp_path),
        "run_dir": str(tmp_path),
        "child_producer_id": "test",
        "generation": {},
        "generation_seal_ref": {},
    }

    @contextmanager
    def runtime(**_kwargs):
        yield {"body_entries": [{"role": "original"}]}

    monkeypatch.setattr(compat, "install_child_runtime", runtime)
    monkeypatch.setattr(compat, "bind_generated_inventory", lambda *a, **kw: {"inventory": {}})
    monkeypatch.setattr(compat, "_dispatch_inventory_projection", lambda inv: inv)
    monkeypatch.setattr(compat, "_check_generation_seal", lambda *a: None)
    monkeypatch.setattr(bootstrap, "_child_request_admitted", lambda *a: expected)
    monkeypatch.setattr(bootstrap, "_install_child_config", lambda *a: True)
    monkeypatch.setenv("MUTANT_UNDER_TEST", "stats" if stage == "completion" else "")
    monkeypatch.delenv("MUTMUT_DEPENDENCY_DEPTH", raising=False)
    result = bootstrap._run_child_command(
        descriptor=str(descriptor),
        request_id="test",
        tail=["-c", target_code],
        effective_ref=None,
    )
    assert result == 3
    assert marker.exists() == (stage == "completion")
    assert not list(tmp_path.glob("child-complete-*.json"))


@pytest.fixture
def c4_origins():
    """Do not credit an editable import from a different checkout."""
    from code_forge import _mutation_native_bootstrap, mutation
    from code_forge.mutation_engines.adapters import python_mutmut

    root = Path(__file__).resolve().parents[2]
    rel = (
        "src/code_forge/_mutation_native_bootstrap.py",
        "src/code_forge/mutation.py",
        "src/code_forge/mutation_engines/adapters/python_mutmut.py",
    )
    assert Path.cwd().resolve() == root
    for module, path in zip((_mutation_native_bootstrap, mutation, python_mutmut), rel, strict=True):
        assert Path(module.__file__).resolve() == root / path


class TestLegacyDirect:
    def test_bootstrap_installs_requested_settings_before_native_work(
        self, c4_origins, monkeypatch, tmp_path, native_configuration, compat
    ):
        from code_forge import _mutation_native_bootstrap as bootstrap

        _write_native_candidates(tmp_path, setup_extra="mutate_only_covered_lines=true\n")
        selected = native_configuration._load_config()
        assert selected.mutate_only_covered_lines is True
        monkeypatch.setattr(compat, "verify_native_launch_artifacts", lambda *a: None)
        monkeypatch.setattr(compat, "select_requested_native_config", lambda **kw: (selected, {}, ()))

        class ReachedNativeBoundary(Exception):
            pass

        def stop_before_cli(*_):
            assert native_configuration.config().mutate_only_covered_lines is False
            raise ReachedNativeBoundary

        monkeypatch.setattr(compat, "_publish_record", stop_before_cli)
        (tmp_path / "descriptor-native-legacy-direct.json").write_bytes(b"{}")
        descriptor = {
            "binding": {
                "native_exec_raw": "fixture",
                "run_descriptor": {
                    "launcher": "legacy-direct",
                    "roots": {"project": {"absolute_path": str(tmp_path)}},
                    "requested_settings": _SETTINGS,
                },
            },
            "run_dir": str(tmp_path),
            "launcher": "legacy-direct",
        }
        with pytest.raises(ReachedNativeBoundary):
            bootstrap._run_native(descriptor=json.dumps(descriptor), tail=["run"])


class TestLegacyDetached:
    def test_generated_worker_transfers_explicit_absence(self, c4_origins, monkeypatch, tmp_path):
        from types import SimpleNamespace
        from code_forge import mutation

        result = tmp_path / "result.json"
        passed = []
        monkeypatch.delenv(_ENV_KEY, raising=False)
        monkeypatch.setattr(mutation, "run_mutation", lambda **kw: (passed.append(kw) or [], []))
        monkeypatch.delattr(os, "fork", raising=False)

        def run_worker(argv, **_):
            monkeypatch.setenv(_ENV_KEY, _CANONICAL_DECLARATION.decode())
            monkeypatch.setattr(sys, "path", list(sys.path))
            exec(compile(argv[2], "<generated detached worker>", "exec"), {})  # noqa: S102
            return SimpleNamespace(pid=os.getpid())

        monkeypatch.setattr(subprocess, "Popen", run_worker)
        assert mutation.launch_detached_mutation(["s.py"], ["pytest"], tmp_path, result)
        [call] = passed
        assert call["_native_exec_declaration"] is None
        assert call["_native_exec_launcher"] == "legacy-detached"


class TestRegisteredBinding:
    @pytest.fixture
    def adapter_context(self, tmp_path):
        from code_forge.mutation_engines.adapters.base import ExecutionContext
        from code_forge.mutation_engines.adapters.python_mutmut import MutmutAdapter

        host = str(tmp_path / "private-host")
        context = ExecutionContext(
            "c4",
            "config",
            "policy",
            "tools",
            "/unused",
            str(tmp_path),
            sys.executable,
            1024,
            128,
            128,
            128,
            extra_python_paths=(host,),
            extra_node_paths=(host + "-node",),
        )
        return MutmutAdapter(), context, host

    def test_registered_bind_destinations_are_namespace_paths(self, c4_origins, adapter_context):
        adapter, context, host = adapter_context
        assert adapter._extra_binds(context)[1:] == (
            (host, "/opt/extra-0"),
            (host + "-node", "/opt/node-0"),
        )

    def test_registered_environment_does_not_forward_ambient_input(
        self, c4_origins, adapter_context, monkeypatch
    ):
        adapter, context, host = adapter_context
        monkeypatch.setenv(_ENV_KEY, "fixture-raw-declaration")
        monkeypatch.setenv("FORGE_C4_TEST_SENTINEL", host)
        monkeypatch.setenv("PYTHONPATH", host)
        env = dict(adapter._sandbox_env(context, control={}))
        assert _ENV_KEY not in env and "FORGE_C4_TEST_SENTINEL" not in env
        assert env["PYTHONPATH"].split(":")[-2:] == ["/opt/extra-0", "/input"]
        assert host not in env["PYTHONPATH"]

    def test_exact_registered_nodes_only(self, c4_origins, compat):
        nodes = ("tests/sample.py::test_target", "tests/sample.py::test_sibling")
        mapped = tuple("/input/" + node for node in nodes)
        prefix = ["--rootdir=.", "-q", "-p", "example_recorder"]
        supplied = [*prefix, " ".join(nodes), "--tb=native"]
        assert compat._map_registered_pytest_nodes(supplied, nodes) == [
            *prefix,
            *mapped,
            "--tb=native",
            "--rootdir=/input",
        ]
        assert supplied == [*prefix, " ".join(nodes), "--tb=native"]
        actual = [*prefix, mapped[0], "--rootdir=/input"]
        assert compat._map_registered_pytest_nodes(actual, nodes) == actual
        assert compat._map_registered_pytest_nodes([*prefix, nodes[0]], nodes)[-2:] == [
            mapped[0],
            "--rootdir=/input",
        ]
        for refused in (
            [*prefix, " ".join(reversed(nodes))],
            [*prefix, nodes[0], mapped[0]],
            [*prefix, "--rootdir=/other", nodes[0]],
            [*prefix, "tests/unknown.py::test_missing"],
        ):
            with pytest.raises(ValueError, match="config-mismatch"):
                compat._map_registered_pytest_nodes(refused, nodes)

    def test_clean_native_control_uses_the_waited_result_not_a_fixture_value(self, compat, monkeypatch):
        from contextvars import ContextVar
        from types import SimpleNamespace

        from code_forge import _mutation_native_pytest as native_pytest

        node = "test_example.py::test_target"
        item = SimpleNamespace(nodeid=node)
        plugin = compat._CallReportPlugin(
            {"native_control": "clean", "requests_by_node": {node: "requested"}}
        )
        monkeypatch.setattr(native_pytest, "_ACTIVE_OWNER", ContextVar("test-owner"))
        for result, expected in (
            ({"outcome": "returned", "value": 17}, [node]),
            ({"outcome": "forced-fail", "value": None}, []),
            ({"outcome": "returned", "value": True}, []),
        ):
            native_pytest._set_active_owner(SimpleNamespace(requests={"requested": result}))
            plugin.completed_controls.clear()
            plugin.pytest_runtest_teardown(item)
            assert plugin.completed_controls == expected

    def test_registered_pytest_observes_and_restores_cache_prefix(self, compat, monkeypatch, tmp_path):
        startup = str(tmp_path / "cache")
        observed = str(tmp_path / "cache" / "call-000000")
        monkeypatch.setattr(sys, "pycache_prefix", startup)
        monkeypatch.setenv("PYTHONPYCACHEPREFIX", observed)
        monkeypatch.setattr(
            compat,
            "_dispatch",
            {
                "controlled_input": {"expected_pycache_prefix": observed},
                "registered_pytest_nodes": ("test_example.py::test_target",),
                "evidence": str(tmp_path),
                "name": "pytest-00",
                "run_id": "run",
                "slot": 0,
            },
        )

        failure = RuntimeError("pytest failure")

        def invoke(args, plugins):
            assert sys.pycache_prefix == observed
            if (tmp_path / "raise").exists():
                raise failure
            return 0

        monkeypatch.setattr(pytest, "main", invoke)
        compat._arm_pytest_hook()
        try:
            args = ["test_example.py::test_target"]
            assert pytest.main(args) == 0
            assert sys.pycache_prefix == startup
            (tmp_path / "pytest-00.consumed").unlink()
            (tmp_path / "raise").touch()
            with pytest.raises(RuntimeError) as caught:
                pytest.main(args)
            assert caught.value is failure
            assert sys.pycache_prefix == startup
        finally:
            compat._disarm_pytest_hook()


def test_child_script_is_bound_to_the_exact_declared_test_source(compat, declaration):
    run = {
        "declaration": declaration,
        "roots": {"project": {"absolute_path": "/workspace"}},
    }
    target = next(row for row in declaration["tests"] if row["role"] == "target")
    script = "/workspace/" + target["test_source"]
    for baseline in True, False:
        assert compat._child_tail_contract(run, [script, "--fixture"], baseline=baseline) == {
            "script_sha256": target["test_sha256"],
        }
        for other in ["/tmp/other.py", "/workspace/other.py", "tests/test_subject.py", "-m"]:
            with _refused("protocol-invalid"):
                compat._child_tail_contract(run, [other], baseline=baseline)


def test_child_script_uses_main_module_and_rechecks_source(compat, tmp_path):
    import sys

    from code_forge import _mutation_native_bootstrap as bootstrap

    path = tmp_path / "test_driver.py"
    content = (
        b"import __main__, sys\n"
        b"if __name__ == '__main__':\n"
        b"    result = (__main__.__dict__ is globals(), __file__, sys.argv[:], sys.path[0])\n"
    )
    path.write_bytes(content)
    admitted = {"project_root": str(tmp_path), "script_sha256": hashlib.sha256(content).hexdigest()}
    before = sys.modules["__main__"], sys.argv, sys.path[0]
    with bootstrap._child_program(admitted, [str(path), "with space"]) as (program, state):
        exec(program, state)  # noqa: S102 - isolated test source
    assert state["result"] == (True, str(path), [str(path), "with space"], str(tmp_path))
    assert (sys.modules["__main__"], sys.argv, sys.path[0]) == before
    path.write_bytes(b"raise AssertionError('unadmitted bytes')\n")
    with pytest.raises(ValueError, match="bytes differ"):
        with bootstrap._child_program(admitted, [str(path)]):
            pytest.fail("unadmitted script entered execution")
    path.unlink()
    elsewhere = tmp_path / "other.py"
    elsewhere.write_bytes(content)
    path.symlink_to(elsewhere)
    with pytest.raises(ValueError, match="admitted regular file"):
        with bootstrap._child_program(admitted, [str(path)]):
            pytest.fail("symlink entered execution")


def test_main_target_script_binds_to_target_not_pytest_file(compat, declaration):
    target = next(row for row in declaration["tests"] if row["role"] == "target")
    target["import_alias"] = "__main__"
    assert compat.validate_native_exec_declaration(_raw(declaration)) == declaration
    run = {
        **dict.fromkeys(
            ("requested_settings_digest", "original_input_sha256", "declaration_sha256"), "0" * 64
        ),
        "declaration": declaration,
        "roots": {"project": {"absolute_path": "/workspace"}},
    }
    for baseline in (True, False):
        assert compat._child_tail_contract(run, ["/workspace/subject.py"], baseline=baseline) == {
            "script_sha256": target["target_sha256"],
            "main_target": True,
        }
        for tail in (["-c", "print(1)"], ["/workspace/tests/test_subject.py"]):
            with _refused("protocol-invalid"):
                compat._child_tail_contract(run, tail, baseline=baseline)


def test_main_target_keeps_argv_but_compiles_sealed_generated_source(compat, tmp_path):
    from code_forge import _mutation_native_bootstrap as bootstrap

    path = tmp_path / "subject.py"
    generated = tmp_path / "mutants" / "subject.py"
    generated.parent.mkdir()
    raw = b"def value():\n    return 17\nif __name__ == '__main__':\n    result = value()\n"
    changed = raw.replace(b"17", b"18")
    path.write_bytes(raw)
    generated.write_bytes(changed)
    actual = compat._baseline_function(ast.parse(raw), main_target=True)
    assert actual.name == "value"
    for invalid in (raw.split(b"if ")[0], raw.replace(b"__name__", b"other")):
        with _refused("baseline-source-mismatch"):
            compat._baseline_function(ast.parse(invalid), main_target=True)
    admitted = {
        "project_root": str(tmp_path),
        "script_sha256": hashlib.sha256(raw).hexdigest(),
        "main_target": True,
    }
    inv = {"source": generated, "sha256": hashlib.sha256(changed).hexdigest()}
    for baseline, result, compiled in ((True, 17, path), (False, 18, generated)):
        with bootstrap._child_program(
            admitted, [str(path), "argument"], baseline=baseline, inventory=inv
        ) as (program, ns):
            assert program.co_filename == str(compiled)
            exec(program, ns)  # noqa: S102 - isolated test source
            assert ns["result"] == result and ns["__file__"] == str(path)
    generated.write_bytes(raw)
    with pytest.raises(ValueError, match="bytes differ"):
        with bootstrap._child_program(admitted, [str(path)], inventory=inv):
            pytest.fail("changed generation entered execution")


def test_sequential_children_are_explicit_and_use_two_distinct_leases(compat, declaration):
    run = {"declaration": declaration}
    assert compat._child_count(run) == 1
    with _refused("protocol-invalid"):
        compat._child_ordinal(run, 3, "lease-child-35.json")
    declaration["sequential_children"] = 2
    assert compat.validate_native_exec_declaration(_raw(declaration)) == declaration
    assert compat._child_count(run) == 2
    assert compat._child_ordinal(run, 3, "lease-child-03.json") == 0
    assert compat._child_ordinal(run, 3, "lease-child-35.json") == 1
    assert compat._request_artifact_name("case", 3, 0) != compat._request_artifact_name("case", 3, 1)
    with _refused("protocol-invalid"):
        compat._child_ordinal(run, 4, "lease-child-35.json")
    for bad in (0, 1, 3, True, "2", None):
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(_raw({**declaration, "sequential_children": bad}))


def test_sequential_open_request_requires_previous_wait(compat):
    owner = object.__new__(compat._PytestCourseEvents)
    owner.open_node = owner.target_node = "test.py::test_target"
    owner.child_count = 2
    owner.concurrent = False
    owner.rejected_wait = False
    owner.registered = []
    owner.consumed = []
    node = owner.target_node
    owner.require_open_request(node, pending=False)
    owner.registered.append("first")
    with _refused("protocol-invalid"):
        owner.require_open_request(node, pending=False)
    owner.require_open_request(node, pending=True)
    owner.consumed.append("wait-first")
    owner.require_open_request(node, pending=False)
    owner.registered.append("second")
    owner.require_open_request(node, pending=True)
    owner.consumed.append("wait-second")
    with _refused("protocol-invalid"):
        owner.require_open_request(node, pending=False)


def test_concurrent_children_are_explicit_and_bound_to_two_active_requests(
    compat, declaration, tmp_path
):
    declaration["concurrent_children"] = 2
    assert compat.validate_native_exec_declaration(_raw(declaration)) == declaration
    assert compat._child_count({"declaration": declaration}) == 2
    with _refused("invalid-declaration"):
        compat.validate_native_exec_declaration(_raw({**declaration, "sequential_children": 2}))
    for bad in (0, 1, 3, True, 2.0, "2", None):
        with _refused("invalid-declaration"):
            compat.validate_native_exec_declaration(_raw({**declaration, "concurrent_children": bad}))
    binding = compat.prepare_native_binding(**_binding_arguments(tmp_path, declaration))
    run = binding["run_descriptor"]
    bound_cap = "active_waited_children_per_invocation"
    assert run["limits"][bound_cap] == 2
    assert compat._child_ordinal(run, 3, "lease-child-03.json") == 0
    assert compat._child_ordinal(run, 3, "lease-child-35.json") == 1
    with _refused("protocol-invalid"):
        compat._child_ordinal(run, 4, "lease-child-35.json")
    with _refused("protocol-invalid"):
        compat._descriptor_shape({**run, "limits": {**run["limits"], bound_cap: 1}})


def test_concurrent_open_request_requires_two_issues_before_first_wait(compat):
    owner = object.__new__(compat._PytestCourseEvents)
    owner.open_node = owner.target_node = "test.py::test_target"
    owner.concurrent = True
    owner.child_count = 2
    owner.rejected_wait = False
    owner.registered = []
    owner.consumed = []
    node = owner.target_node
    owner.require_open_request(node, pending=False)
    owner.registered.append("first")
    with _refused("protocol-invalid"):
        owner.require_open_request(node, pending=True)
    owner.require_open_request(node, pending=False)
    owner.registered.append("second")
    with _refused("protocol-invalid"):
        owner.require_open_request(node, pending=False)
    owner.require_open_request(node, pending=True)
    owner.consumed.append("wait-first")
    owner.require_open_request(node, pending=True)
    owner.consumed.append("wait-second")
    with _refused("protocol-invalid"):
        owner.require_open_request(node, pending=True)


def test_concurrent_journal_distinguishes_issue_issue_wait_wait_from_serial_or_reordered():
    module = importlib.import_module("code_forge._mutation_native_pytest")
    node = "test.py::test_target"
    reqs = [
        {"request_id": "answer", "nodeid": node, "request_descriptor_ref": f"request-{i}"}
        for i in range(2)
    ]
    waits = [{"request_id": "answer", "nodeid": node, "completion_ref": f"child-{i}"} for i in range(2)]

    def invocation(*, simultaneous, reversed_wait=False):
        journal = module._InvocationJournal(run_id="run", slot=3, lease_ref={}, phase="stats")
        journal.start()
        journal.admitted(True)
        journal.collect([node], [], False)
        reports = [
            {"nodeid": node, "when": when, "outcome": "passed"} for when in ("setup", "call", "teardown")
        ]
        journal.report(reports[0])
        journal.request(label="answer", nodeid=node, ref=reqs[0]["request_descriptor_ref"])
        if simultaneous:
            journal.request(label="answer", nodeid=node, ref=reqs[1]["request_descriptor_ref"])
        indices = (1, 0) if reversed_wait else (0, 1)
        journal.consume(waits[indices[0]])
        if not simultaneous:
            journal.request(label="answer", nodeid=node, ref=reqs[1]["request_descriptor_ref"])
        journal.consume(waits[indices[1]])
        calls = [{"nodeid": node, "receipt_ref": "child-0"}]
        journal.close_call(calls[0])
        for report in reports[1:]:
            journal.report(report)
        journal.close(0)
        journal.returned(0)
        return {
            "run_id": "run",
            "invocation_slot": 3,
            "phase": "stats",
            "pytest_lease_ref": {},
            "pytest_pid": os.getpid(),
            "events": journal.events,
            "collect_only": False,
            "collected": [node],
            "deselected": [],
            "calls": calls,
            "reports": reports,
            "session_exitstatus": 0,
            "pytest_return": 0,
        }

    check = module._invocation_events_match
    assert check(invocation(simultaneous=True), request=reqs, wait=waits, concurrent=True)
    assert not check(invocation(simultaneous=True), request=reqs, wait=waits)
    assert check(invocation(simultaneous=False), request=reqs, wait=waits)
    assert not check(invocation(simultaneous=False), request=reqs, wait=waits, concurrent=True)
    assert not check(
        invocation(simultaneous=True, reversed_wait=True), request=reqs, wait=waits, concurrent=True
    )


def test_concurrent_child_bootstrap_checks_each_live_registration_independently(
    compat, tmp_path, monkeypatch
):
    slot = 3
    owner = "pytest-03"
    phase = "baseline"
    node = "test.py::test_target"
    request = "answer"
    child = {
        "invocation_id": owner,
        "run_id": "run",
        "nodeid": node,
        "phase_id": phase,
        "producer_ppid": 42,
        "request_label": request,
    }

    def instance(ordinal):
        return compat._child_producer(slot, ordinal) + ":" + request

    refs = [{"name": "first"}, {"name": "second"}]

    def write(seq, kind, ordinal):
        payload = (
            {"request_descriptor_ref": refs[ordinal]}
            if kind == "request-registered"
            else {"state": "validated-no-stats"}
        )
        (tmp_path / compat._course_event_name(owner, seq)).write_bytes(
            compat._json_bytes(
                {
                    "kind": kind,
                    "sequence": seq,
                    "producer_pid": child["producer_ppid"],
                    "producer_id": owner,
                    "run_id": child["run_id"],
                    "phase_id": phase,
                    "nodeid": node,
                    "request_instance_id": instance(ordinal),
                    "payload": payload,
                }
            )
            + b"\n"
        )

    def admitted(ordinal, *, concurrent=True):
        compat._require_open_child_registration(
            tmp_path,
            {**child, "request_instance_id": instance(ordinal)},
            refs[ordinal],
            concurrent=concurrent,
        )

    write(0, "request-registered", 0)
    admitted(0)
    with _refused("protocol-invalid"):
        admitted(1)
    write(1, "request-registered", 1)
    admitted(0)
    admitted(1)
    with _refused("protocol-invalid"):
        admitted(0, concurrent=False)

    # Publication reuses the same live registration check and declared mode.
    monkeypatch.setattr(
        compat,
        "_child_event_body",
        lambda root, req, receipt: {**child, "request_instance_id": instance(1)},
    )
    monkeypatch.setattr(compat, "_publish_course_event", lambda root, **kw: kw["event"])
    req = {"request_id": request, "child_producer_lease_ref": {}, "_concurrent_children": True}
    event = compat._publish_child_event(tmp_path, req, {"request_descriptor_ref": refs[1]})
    assert event["request_instance_id"] == instance(1)
    with _refused("protocol-invalid"):
        compat._publish_child_event(tmp_path, req, {"request_descriptor_ref": refs[0]})
    write(2, "request-consumed", 1)
    with _refused("protocol-invalid"):
        admitted(0)
    write(2, "request-consumed", 0)
    with _refused("protocol-invalid"):
        admitted(0)
    admitted(1)
    write(3, "request-consumed", 1)
    with _refused("protocol-invalid"):
        admitted(1)


@pytest.mark.parametrize("concurrent", [False, True], ids=["sequential", "concurrent"])
@pytest.mark.parametrize(
    ("baseline", "second_value", "fault"),
    [
        pytest.param(False, 17, None, id="native-stats-matching"),
        pytest.param(False, 18, None, id="native-stats-different"),
        pytest.param(True, 17, None, id="baseline-matching"),
        pytest.param(True, 18, None, id="baseline-different"),
        pytest.param(False, 17, "artifact", id="native-stats-consumed-artifact-fails"),
        pytest.param(False, 17, "event", id="native-stats-wait-event-fails"),
        pytest.param(False, 17, "recorder", id="native-stats-recorder-fails"),
    ],
)
def test_waited_pair_checks_and_commits_before_forwarding(
    compat, tmp_path, monkeypatch, concurrent, baseline, second_value, fault
):
    from types import SimpleNamespace

    from mutmut.mutation import trampoline

    from code_forge import _mutation_native_pytest as native

    events, delivered = [], []
    course = SimpleNamespace(
        child_count=2, concurrent=concurrent, require_open_request=lambda *a, **kw: None
    )
    journal = SimpleNamespace(course_events=course, consume=lambda row, **kw: events.append(row))
    target = tmp_path / "subject.py"
    target.write_text("def value():\n    return 17\n", encoding="utf-8")
    hits = [] if baseline else ["subject.x_value"]
    config = {"dependency_tracking_depth": -1}
    registration = {
        "run_id": "pair",
        "invocation_slot": 1,
        "nodeid": "tests/test_subject.py::test_value",
        "request_id": "answer",
        "requested_settings_digest": "settings",
        "producer_registry_ref": {},
        "effective_ref": {"snapshot": {"fields": config}},
    }
    owner = native.NativeChildFixture(registration=registration, evidence=tmp_path, journal=journal)
    monkeypatch.setattr(native, "record_trampoline_hit", delivered.append)
    monkeypatch.setattr(trampoline, "get_mutant_under_test", lambda: "stats")
    monkeypatch.setattr(compat, "_read_course_ref", lambda root, ref: ref)
    monkeypatch.setattr(compat, "_verify_child_event", lambda *a, **kw: None)
    monkeypatch.setattr(compat, "_check_generation_seal", lambda *a, **kw: None)
    monkeypatch.setattr(compat, "_observe_course_config", lambda descriptor: "digest")

    descriptors = {}

    def decode(root, ref, *, name):
        return descriptors[name]

    monkeypatch.setattr(compat, "_decode_baseline_request", decode)
    monkeypatch.setattr(compat, "_decode_native_request", decode)

    def launch(ordinal, value):
        producer = f"child-{ordinal:02d}"
        argv = [sys.executable, "-I", "-B", "-c", f"assert {value} in (17, 18)"]
        ref = {"name": producer}
        shared = {
            k: registration[k]
            for k in ("run_id", "invocation_slot", "nodeid", "request_id", "requested_settings_digest")
        }
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        descriptor = {
            **shared,
            "phase_kind": "baseline-child" if baseline else "child",
            "child_producer_id": producer,
            "child_producer_lease_ref": {},
            "outside_cwd": str(tmp_path),
            "project_root": str(tmp_path),
            "target_source": target.name,
            "target_sha256": digest,
            "import_alias": "subject",
            "native_mode": "stats",
            "generation": {
                "canonical": "subject.x_value",
                "key": "subject.x_value__mutmut_1",
                "bodies": {"x_value__mutmut_orig": [1, "original"]},
                "relative": target.name,
                "sha256": digest,
            },
            "generation_seal_ref": {},
            "config_admission_ref": {},
        }
        descriptors[producer] = descriptor
        owner._issued.append((argv, descriptor, ref))
        with subprocess.Popen(argv, cwd=tmp_path) as process:
            assert process.wait(timeout=10) == 0
        mode = None if baseline else "stats"
        receipt = {
            **shared,
            "version": 1,
            "kind": "child-complete",
            "producer_id": producer,
            "producer_pid": process.pid,
            "producer_ppid": os.getpid(),
            "observed_parent_pid": os.getpid(),
            "request_descriptor_ref": ref,
            "bootstrap_complete": True,
            "observed_cwd": str(tmp_path),
            "observed_alias": "subject",
            "observed_native_mode_pre_import": mode,
            "observed_native_mode_at_completion": mode,
            "native_mode_checks": [],
            "pythonpath_present": False,
            "dependency_depth": None if baseline else "-1",
            "hits": hits,
            "body_entries": [
                {
                    "function_name": "subject.value" if baseline else "subject.x_value",
                    "source_relative_path": target.name,
                    "source_sha256": digest,
                    "first_line": 1,
                    "role": "original",
                }
            ],
            "effective_config_digest": None if baseline else "digest",
            "value": value,
            "outcome": "returned",
            "exception_type": None,
            "returncode": 0,
        }
        if baseline:
            receipt["phase_kind"] = "baseline"
        else:
            receipt.update(
                observed_selector="stats",
                config_readback=config,
                config_admission_ref={},
                native_mode_checks=[
                    {"function_name": "subject.x_value", "observed_mode": "stats", "body_index": 0}
                ],
            )
        (tmp_path / f"child-complete-{producer}-child-000000.json").write_bytes(
            compat._json_bytes(receipt) + b"\n"
        )
        return process

    first = launch(1, 17)
    if concurrent:
        second = launch(2, second_value)
    first_record = owner.complete_child("answer", process=first)
    assert first_record["recorder_calls"] == 0
    first_record["value"] = 18  # A caller's returned dict is not the validated first receipt.
    assert not owner.requests and not delivered
    if not concurrent:
        second = launch(2, second_value)
    consumed_path = tmp_path / "request-consumed-child-02-child-000000.json"
    if fault == "recorder":

        def recorder_fault(hit):
            delivered.append(hit)
            raise OSError("recorder failed after adding the hit")

        monkeypatch.setattr(native, "record_trampoline_hit", recorder_fault)
        with pytest.raises(OSError, match="recorder failed after adding the hit"):
            owner.complete_child("answer", process=second)
        assert not owner.requests and len(owner._completed) == 1
        assert journal.hit_delivery_failed
        assert consumed_path.is_file()
        with pytest.raises(ValueError, match="child-hit-delivery-failed"):
            owner.complete_child("answer", process=second)
        assert delivered == hits
    elif fault:
        if fault == "artifact":

            def publish_fault(*_args, **_kwargs):
                raise OSError("cannot publish consumed artifact")

            monkeypatch.setattr(compat, "_publish_record", publish_fault)
        else:

            def event_fault(row, **_kwargs):
                if row["state"] != "rejected":
                    raise OSError("cannot publish wait event")
                events.append(row)

            monkeypatch.setattr(journal, "consume", event_fault)

        with pytest.raises(OSError, match="cannot publish"):
            owner.complete_child("answer", process=second)
        assert not delivered and not owner.requests
        assert len(owner._completed) == 1
        assert not any(row["state"] == "merged" for row in events)
        assert consumed_path.exists() is (fault == "event")
    elif second_value != 17:
        with pytest.raises(ValueError, match="child-pair-results-differ"):
            owner.complete_child("answer", process=second)
        assert not delivered and not owner.requests
        assert len(owner._completed) == 1
        assert [row["state"] for row in events] == ["validated-no-stats", "rejected"]
        assert not events[-1]["merged_hits"]
        assert not consumed_path.exists()
    else:

        def record_hit(hit):
            assert consumed_path.is_file()
            assert events[-1]["state"] == "merged"
            assert not owner.requests
            delivered.append(hit)

        monkeypatch.setattr(native, "record_trampoline_hit", record_hit)
        assert owner.complete_child("answer", process=second)["recorder_calls"] == len(hits)
        assert owner.read_completion("answer")["value"] == 17
        assert delivered == hits
        assert len(events) == 2
        assert events[-1]["state"] == ("validated-no-stats" if baseline else "merged")


def test_wait_journal_refuses_overflow_before_publishing_course_event(monkeypatch):
    from types import SimpleNamespace

    from code_forge import _mutation_native_pytest as native

    journal = native._InvocationJournal(run_id="pair", slot=1, lease_ref={}, phase="stats")
    published = []
    journal.course_events = SimpleNamespace(consume=lambda row, _child_ref: published.append(row))
    journal.start()
    monkeypatch.setattr(native, "_MAX_INVOCATION_EVENTS", len(journal.events))
    with pytest.raises(ValueError, match="pytest wait journal is full"):
        journal.consume({"state": "merged"}, child_ref={"name": "child"})
    assert journal.overflow and not published and not journal.consumed


@pytest.mark.parametrize("failed", [False, True], ids=["success", "caught-recorder-failure"])
def test_native_stats_hook_does_not_seal_failed_hit_delivery(compat, monkeypatch, tmp_path, failed):
    monkeypatch.setattr(
        compat,
        "_dispatch",
        {
            "evidence": str(tmp_path),
            "name": "lease-pytest-01.json",
            "bytes": 1,
            "sha256": "0" * 64,
            "run_id": "pair",
            "slot": 1,
            "pytest_invocation_phase": "stats",
        },
    )

    def invoke(_args, plugins):
        [observer] = [p for p in plugins if type(p).__name__ == "InvocationObserver"]
        observer.journal.hit_delivery_failed = failed
        # A cooperative test can catch the recorder exception and still pass.
        return 0

    monkeypatch.setattr(pytest, "main", invoke)
    compat._arm_pytest_hook()
    path = tmp_path / "native-invocation-child-000001.json"
    try:
        if failed:
            with pytest.raises(ValueError, match="native hit recorder failed"):
                pytest.main([])
            assert not path.exists()
        else:
            assert pytest.main([]) == 0
            assert path.is_file()
    finally:
        compat._disarm_pytest_hook()
