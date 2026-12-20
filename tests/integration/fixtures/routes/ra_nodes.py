import dataclasses
import hashlib
import json
import os
import shutil
import sys
import traceback
from pathlib import Path

from code_forge.mutation_engines.adapters.base import (
    ExecutionContext,
    InputEntry,
    InputSnapshot,
)
from code_forge.mutation_engines.adapters.python_mutmut import ADAPTER_ID, MutmutAdapter
from code_forge.mutation_engines.schemas import Budget, TargetDeclaration
from code_forge.mutation_engines.targets import TargetSelection

root, fixture, native = map(Path, sys.argv[1:4])
order = sys.argv[4]
config_case = sys.argv[5] if len(sys.argv) > 5 else None
assert order in {
    "target-first",
    "sibling-first",
    "missing-file",
    "unconsumed",
    "rejected-receipt",
    "early-launch",
    "cleanup-error",
    "single",
}
project = root / "fixture"
project.mkdir()
(project / "tests").mkdir()
subject = (fixture / "subject.py").read_bytes()
test = (
    (fixture / "tests/test_exec_child.py")
    .read_text()
    .replace(
        'os.environ["FORGE_OBSERVATION_DIR"]',
        'os.environ.get("FORGE_OBSERVATION_DIR", "/workspace/observations")',
    )
    .encode()
)
test += b"""
def test_no_target():
    if os.environ.get("MUTANT_UNDER_TEST") == "stats":
        _write_observation("sibling-observation.json", {"ran": True})
    assert 3 + 4 == 7
"""
if order == "unconsumed":
    anchor = b'    if selector == "stats":\n'
    assert test.count(anchor) == 1
    test = test.replace(
        anchor,
        anchor
        + b'        _write_observation("unconsumed-observation.json", {'
        + b'"child_returncode": process.returncode, "receipt_exists": receipt_path.is_file()})\n'
        + b"        return\n",
    )
if order == "rejected-receipt":
    anchor = b'    if selector == "stats":\n'
    assert test.count(anchor) == 1
    test = test.replace(
        anchor,
        anchor
        + b"        assert process.returncode == 0 and receipt_path.is_file()\n"
        + b"        receipt_path.unlink()\n",
    )
if order == "missing-file":
    anchor = b'    value = receipt["value"]\n    try:'
    assert test.count(anchor) == 1
    test = test.replace(
        anchor,
        b'    value = receipt["value"]\n    Path("fixture-input-not-present.txt").read_text()\n    try:',
    )
if config_case is not None:
    anchor = b'    if selector == "stats":\n'
    assert test.count(anchor) == 1
    test = test.replace(
        anchor,
        anchor
        + b"        from mutmut.configuration import _load_config, config\n"
        + b"        live = config()\n"
        + b"        current = Path.cwd()\n"
        + b"        try:\n"
        + b"            os.chdir(_project_root())\n"
        + b"            selected = _load_config()\n"
        + b"        finally:\n"
        + b"            os.chdir(current)\n"
        + b"        selected_fields = vars(selected)\n"
        + b"        live_fields = vars(live)\n"
        + b'        _write_observation("config-observation.json", {\n'
        + b'            "selected_tracking": selected.track_dependencies,\n'
        + b'            "effective_tracking": live.track_dependencies,\n'
        + b'            "selected_fields": sorted(selected_fields),\n'
        + b'            "changed_fields": sorted(name for name in selected_fields if selected_fields[name] != live_fields[name]),\n'
        + b'            "test_selection": live.pytest_add_cli_args_test_selection,\n'
        + b"        })\n",
    )
(project / "subject.py").write_bytes(subject)
(project / "tests/test_exec_child.py").write_bytes(test)


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


def line(src):
    return test.decode().splitlines().index(src) + 1


node = "tests/test_exec_child.py::test_exec_child"
decl = {
    "schema_version": 1,
    "mode": "cooperative-prefix",
    "native_settings": {
        "track_dependencies": False,
        "max_stack_depth": -1,
        "dependency_tracking_depth": -1,
        "mutate_only_covered_lines": False,
        "process_isolation": "fork",
    },
    "tests": [
        {
            "nodeid": node,
            "role": "target",
            "test_source": "tests/test_exec_child.py",
            "test_sha256": sha(test),
            "request_id": "request-legacy-direct",
            "target_source": "subject.py",
            "target_sha256": sha(subject),
            "import_alias": "skill_evolution_mutants",
            "value_oracle_line": line('        assert completion["value"] == 7'),
            "expected_fail_line": line("        assert value == 7"),
        }
    ],
}
sibling = "tests/test_exec_child.py::test_no_target"
if order != "single":
    decl["tests"].append(
        {
            "nodeid": sibling,
            "role": "no-target",
            "test_source": "tests/test_exec_child.py",
            "test_sha256": sha(test),
        }
    )
if order in ("sibling-first", "missing-file"):
    decl["tests"].reverse()
nodes = tuple(entry["nodeid"] for entry in decl["tests"])
if config_case is not None:
    import_slot = "/input/" + node
    tracking = {
        "true": "true",
        "false": "false",
        "malformed": '"false"',
        "incompatible-tests": "false",
        "incompatible-source": "false",
        "absent-table": None,
    }[config_case]
    source_path = "tests/test_exec_child.py" if config_case == "incompatible-source" else "subject.py"
    test_slot = (
        "/input/tests/test_exec_child.py::test_no_target"
        if config_case == "incompatible-tests"
        else import_slot
    )
    config = '[project]\nname = "fixture"\n'
    if tracking is not None:
        config += (
            "[tool.mutmut]\n"
            f"track_dependencies = {tracking}\n"
            f'source_paths = ["{source_path}"]\n'
            'pytest_add_cli_args = ["-p code_forge.mutation_engines.pytest_report_plugin", "--rootdir=/input"]\n'
            f'pytest_add_cli_args_test_selection = ["{test_slot}"]\n'
        )
    (project / "pyproject.toml").write_text(config)
raw = json.dumps(decl, sort_keys=True)
(root / "declaration.json").write_text(raw + "\n")
os.environ["FORGE_MUTMUT_NATIVE_EXEC"] = raw
files = tuple(
    InputEntry(
        path=name,
        digest=sha((project / name).read_bytes()),
        mode=0o644,
        symlink_target=None,
    )
    for name in (
        "subject.py",
        "tests/test_exec_child.py",
        *(("pyproject.toml",) if config_case else ()),
    )
)
snap = InputSnapshot(
    reviewed_source_id="ra-arithmetic",
    manifest_digest=sha(repr(files).encode()),
    selection_digest=sha(b"subject.py"),
    root=str(project),
    files=files,
)
target = TargetDeclaration(
    id="py-t",
    adapter=ADAPTER_ID,
    root=".",
    sources=("subject.py",),
    tests=nodes,
    inputs=(),
    oracle="pytest",
    command=("python3", "-m", "pytest"),
    execution_profile="p",
    environment="e",
    budget=Budget(
        total_seconds=180,
        baseline_seconds=60,
        mutant_seconds=120,
        concurrency=1,
        memory_mb=1024,
        processes=128,
        workspace_mb=128,
        evidence_mb=32,
    ),
)
selection = TargetSelection(
    target_id="py-t",
    granularity="full",
    files=("subject.py",),
    line_ranges={},
    reasons=("test",),
)
context = ExecutionContext(
    run_id="ra-arithmetic",
    config_digest=sha(b"c"),
    execution_policy_digest=sha(b"e"),
    toolchain_fingerprint=sha(native.read_bytes()),
    cgroup_root=os.environ.get(
        "FORGE_NATIVE_TEST_CGROUP_ROOT", "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service"
    ),
    state_root=str(root / "state"),
    approved_python=str(native),
    memory_mb=1024,
    pids=128,
    workspace_mb=128,
    process_headroom_mb=128,
    extra_python_paths=(),
)
print("candidate adapter:", sys.modules[MutmutAdapter.__module__].__file__, flush=True)
original = MutmutAdapter._run_mutmut


def observed(self, workspace, *args, **kwargs):
    from code_forge.mutation_engines import isolate

    try:
        if order == "early-launch":
            raise isolate.IsolationUnavailable("fixture refused before native launch")
        receipt = original(self, workspace, *args, **kwargs)
        if order == "cleanup-error":
            # Inject the owner's error after the actual supervisor returned.
            # This tests propagation without leaving a real cgroup behind.
            failure = isolate.CgroupCleanupError("fixture cleanup failure")
            failure.receipt = receipt
            failure.exit_code = receipt.exit_code
            raise failure
        return receipt
    finally:
        preserve(workspace)


def preserve(workspace):
    preserved = root / "preserved"
    preserved.mkdir()
    for name in (
        "mutants/mutmut-stats.json",
        "mutants/subject.py.meta",
        "observations/stats-observation.json",
        "observations/scheduled-observation.json",
        "observations/scheduled-call-phase.json",
        "observations/sibling-observation.json",
        "observations/unconsumed-observation.json",
        "setup.cfg",
        "pyproject.toml",
        "observations/config-observation.json",
        "native-command.log",
    ):
        path = workspace / name
        if path.is_file():
            shutil.copyfile(path, preserved / path.name)


MutmutAdapter._run_mutmut = observed
try:
    result = MutmutAdapter().run(target, selection, snap, context)
    record = dataclasses.asdict(result)
except Exception as e:  # noqa: BLE001 - keep adapter errors in the diagnostic receipt
    traceback.print_exc()
    record = {"unhandled_error": type(e).__name__, "message": str(e)}
(root / "result.json").write_text(json.dumps(record, sort_keys=True, indent=2, default=str) + "\n")
print(
    {
        k: record[k]
        for k in (
            "run_state",
            "reason_code",
            "baseline",
            "infrastructure_errors",
            "unhandled_error",
            "message",
        )
        if k in record
    }
)
