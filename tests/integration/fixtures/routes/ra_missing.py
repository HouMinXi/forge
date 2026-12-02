import shutil
from pathlib import Path
import dataclasses
import hashlib
import json
import os
import sys
import traceback
from code_forge.mutation_engines.adapters.base import ExecutionContext, InputEntry, InputSnapshot
from code_forge.mutation_engines.adapters.python_mutmut import ADAPTER_ID, MutmutAdapter
from code_forge.mutation_engines.schemas import Budget, TargetDeclaration
from code_forge.mutation_engines.targets import TargetSelection

root, fixture, native = map(Path, sys.argv[1:])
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
needle = b'    value = receipt["value"]\n    try:'
assert test.count(needle) == 1
test = test.replace(
    needle,
    b'    value = receipt["value"]\n    Path("fixture-input-not-present.txt").read_text()\n    try:',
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
raw = json.dumps(decl, sort_keys=True)
(root / "declaration.json").write_text(raw + "\n")
os.environ["FORGE_MUTMUT_NATIVE_EXEC"] = raw
files = tuple(
    InputEntry(path=name, digest=sha((project / name).read_bytes()), mode=0o644, symlink_target=None)
    for name in ("subject.py", "tests/test_exec_child.py")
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
    tests=(node,),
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
    target_id="py-t", granularity="full", files=("subject.py",), line_ranges={}, reasons=("test",)
)
context = ExecutionContext(
    run_id="ra-arithmetic",
    config_digest=sha(b"c"),
    execution_policy_digest=sha(b"e"),
    toolchain_fingerprint=sha(native.read_bytes()),
    cgroup_root="/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service",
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
    receipt = original(self, workspace, *args, **kwargs)
    preserved = root / "preserved"
    preserved.mkdir()
    for name in (
        "mutants/mutmut-stats.json",
        "mutants/subject.py.meta",
        "observations/stats-observation.json",
        "observations/scheduled-observation.json",
        "observations/scheduled-call-phase.json",
    ):
        path = workspace / name
        if path.is_file():
            shutil.copyfile(path, preserved / path.name)
    return receipt


MutmutAdapter._run_mutmut = observed
try:
    result = MutmutAdapter().run(target, selection, snap, context)
    record = dataclasses.asdict(result)
except Exception as e:  # noqa: BLE001 - preserve unexpected adapter failures as diagnostic evidence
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
