# SPDX-License-Identifier: Apache-2.0
"""Contract for the real 3.10.0 wheel; the earlier 3.8.0 contract stays frozen."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

from code_forge import _mutation_native_compat as compat
from code_forge.mutation import _native_binding_context, _native_binding_limits, _native_binding_roots

_PIN = "b533ee208f1c6e84e39f240e41c4d0d6b02ba002"
_ARRAYS = (
    "disable_mutation_types",
    "preload_modules",
    "pytest_add_cli_args_clean_run",
    "pytest_add_cli_args_stats_run",
)


@pytest.fixture
def course(monkeypatch, tmp_path):
    assert version("mutmut") == "3.10.0"
    monkeypatch.chdir(tmp_path)
    native = compat._native_configuration(expected_pin=_PIN)
    monkeypatch.setattr(native, "_config", None)
    (tmp_path / "subject.py").write_text("def canonical():\n    return 7\n", encoding="utf-8")
    (tmp_path / "setup.cfg").write_text("[mutmut]\nsource_paths=subject.py\n", encoding="utf-8")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    declaration = json.dumps(
        {
            "schema_version": 1,
            "mode": "cooperative-prefix",
            "native_settings": compat._SETTINGS,
            "tests": [
                {
                    "nodeid": "test_subject.py::test_value",
                    "role": "target",
                    "test_source": "test_subject.py",
                    "test_sha256": "a" * 64,
                    "target_source": "subject.py",
                    "target_sha256": "b" * 64,
                    "request_id": "value",
                    "import_alias": "subject",
                    "value_oracle_line": 2,
                    "expected_fail_line": 3,
                }
            ],
        }
    )
    context = _native_binding_context("native")
    context.update(compat.measure_native_installation(Path(sys.executable)))
    assert context["native_pin"] == _PIN
    bound = compat.prepare_native_binding(
        raw=declaration,
        launcher="legacy-direct",
        phase_kind="native",
        context=context,
        roots=_native_binding_roots(tmp_path, evidence),
        limits=_native_binding_limits(),
    )
    return native, bound


def test_selected_effective_and_wire_projection_are_versioned(course, tmp_path):
    native, bound = course
    selected, captured, _ = compat.select_requested_native_config(project_root=tmp_path, binding=bound)
    assert captured["native_pin"] == _PIN
    assert len(captured["fields"]) == 32
    assert captured["fields"]["mutants_dir"] == {
        "form": "relative",
        "root": "project",
        "value": "mutants",
    }
    assert all(captured["fields"][name] == [] for name in _ARRAYS)
    effective = compat.apply_requested_native_config(selected, requested_settings=compat._SETTINGS)
    projected = compat.verify_effective_native_config(
        effective, selected=selected, binding={"native_binding": bound, "selected_snapshot": captured}
    )
    assert native.config() is effective
    assert projected["fields"]["track_dependencies"] is False
    assert projected["native_pin"] == _PIN
    changed = copy.deepcopy(captured)
    changed["fields"].pop("preload_modules")
    with pytest.raises(ValueError, match="unexpected mapping member"):
        compat._decode_snapshot_fields(changed, native, bound["run_descriptor"])


@pytest.mark.parametrize(
    "config",
    [
        'mutants_dir = "other"',
        'disable_mutation_types = ["string.lower"]',
        'preload_modules = ["math"]',
        'pytest_add_cli_args_clean_run = ["-q"]',
        'pytest_add_cli_args_stats_run = ["-q"]',
        'process_isolation = "spawn"',
    ],
)
def test_rejects_unqualified_options_before_vendor_load(course, tmp_path, config, monkeypatch):
    native, bound = course
    (tmp_path / "pyproject.toml").write_text(
        '[tool.mutmut]\nsource_paths=["subject.py"]\n' + config + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(native, "_load_config", lambda: pytest.fail("unqualified config loaded"))
    with pytest.raises(ValueError, match="unsupported-setting"):
        compat.select_requested_native_config(project_root=tmp_path, binding=bound)


@pytest.mark.parametrize("change", ["source", "pin"])
def test_rejects_cross_version_or_drifted_source_receipt(course, change):
    _, bound = course
    descriptor = bound["run_descriptor"]
    if change == "source":
        descriptor["native_source_digests"]["runners/harness.py"] = "c" * 64
    else:
        descriptor["native_pin"] = "14a7230049a5c8abd90c2bb0f7438e30da6471f5"
    with pytest.raises(ValueError, match="source identities|cannot use"):
        compat.validate_native_binding(bound, roots=descriptor["roots"], phase_kind="native")


def test_env_does_not_override_actual_imported_depth():
    env = {**os.environ, "MUTMUT_DEPENDENCY_DEPTH": "2"}
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; "
            "from mutmut.mutation.trampoline import get_dependency_tracking_depth; "
            "from code_forge._mutation_native_compat import _native_dependency_depth; "
            "assert get_dependency_tracking_depth() == 2; "
            "assert _native_dependency_depth() == '2'; "
            "os.environ['MUTMUT_DEPENDENCY_DEPTH'] = '-1'; "
            "assert get_dependency_tracking_depth() == 2; "
            "assert _native_dependency_depth() is None",
        ],
        env=env,
        check=True,
        timeout=15,
    )


@pytest.mark.parametrize("metadata_versions", [(), ("3.8.0", "3.10.0")])
def test_incomplete_run_does_not_claim_a_version_from_missing_or_ambiguous_metadata(
    tmp_path, monkeypatch, metadata_versions
):
    from code_forge.mutation_engines import isolate
    from code_forge.mutation_engines.adapters import python_mutmut as adapter
    from code_forge.mutation_engines.adapters.base import ExecutionContext, InputEntry, InputSnapshot
    from code_forge.mutation_engines.schemas import Budget, RunState, TargetDeclaration
    from code_forge.mutation_engines.targets import TargetSelection

    python = tmp_path / "venv/bin/python"
    python.parent.mkdir(parents=True)
    site = python.parent.parent / "lib/python3.14/site-packages"
    package = site / "mutmut"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    for release in metadata_versions:
        info = site / f"mutmut-{release}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: mutmut\nVersion: {release}\n", encoding="utf-8"
        )
    assert compat._native_installation_root(python) == package
    assert compat._installed_mutmut_version(package) is None
    monkeypatch.delenv("FORGE_MUTMUT_NATIVE_EXEC", raising=False)

    def refuse_baseline(*args, **kwargs):
        raise isolate.IsolationUnavailable("no delegated cgroup")

    monkeypatch.setattr(adapter.MutmutAdapter, "_run_baseline", refuse_baseline)
    original = tmp_path / "subject.py"
    original.write_bytes(b"def canonical():\n    return 7\n")
    snapshot = InputSnapshot(
        reviewed_source_id="rev",
        manifest_digest="m" * 64,
        selection_digest="s" * 64,
        root=str(tmp_path),
        files=(InputEntry("subject.py", compat._artifact_digest(original), 0o644, None),),
    )
    result = adapter.MutmutAdapter().run(
        TargetDeclaration(
            id="t1",
            adapter=adapter.ADAPTER_ID,
            root=".",
            sources=("subject.py",),
            tests=("test_subject.py::test_value",),
            inputs=(),
            oracle="test",
            command=("true",),
            execution_profile="p",
            environment="e",
            budget=Budget(
                total_seconds=60,
                baseline_seconds=30,
                mutant_seconds=30,
                concurrency=1,
                memory_mb=512,
                processes=8,
                workspace_mb=64,
                evidence_mb=16,
            ),
        ),
        TargetSelection("t1", "full", ("subject.py",), {}, ("source-change",)),
        snapshot,
        ExecutionContext(
            run_id="run-a",
            config_digest="c",
            execution_policy_digest="e",
            toolchain_fingerprint="t",
            cgroup_root="/sys/fs/cgroup/forge",
            state_root=str(tmp_path / "state"),
            approved_python=str(python),
            memory_mb=512,
            pids=16,
            workspace_mb=64,
            process_headroom_mb=64,
        ),
    )
    receipt = result.to_dict()
    assert result.run_state is RunState.INCOMPLETE
    assert receipt["tool_version"] == receipt["identity"]["tool_version"] == "unknown"
