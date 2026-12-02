import argparse
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def jsonable(value):
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def line_number(text, needle):
    lines = text.splitlines()
    matches = [index for index, line in enumerate(lines, 1) if line == needle]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one source line for {needle!r}: {matches}")
    return matches[0]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--template", required=True)
    parser.add_argument("--arm", choices=["declared", "absent"], required=True)
    parser.add_argument("--run-root", required=True)
    parser.add_argument("--result", required=True)
    parser.add_argument("--native-python", required=True, type=Path)
    args = parser.parse_args()
    native = args.native_python
    if not native.is_absolute() or not native.is_file():
        raise SystemExit("native interpreter must be a real absolute executable")
    if native.resolve() == Path(sys.executable).resolve():
        raise SystemExit("outer and native interpreters must differ")
    template = Path(args.template).resolve()
    run_root = Path(args.run_root).resolve()
    result_path = Path(args.result).resolve()
    if run_root.exists():
        raise SystemExit(f"refusing existing run root: {run_root}")
    project = run_root / "project"
    shutil.copytree(template, project)
    retained = run_root / "retained"
    retained.mkdir()
    os.environ["TMPDIR"] = str(retained)
    observations = project / "observations"
    preserved = observations / "preserved"
    observations.mkdir()
    preserved.mkdir()

    test_path = project / "tests/test_exec_child.py"
    if args.arm == "absent":
        (project / "tests/conftest.py").unlink()
        test_path.write_text(
            "from subject import canonical\n\ndef test_exec_child():\n    assert canonical() == 7\n"
        )
    subject_path = project / "subject.py"
    test_text = test_path.read_text()
    raw = None
    if args.arm == "declared":
        declaration = {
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
                    "nodeid": "tests/test_exec_child.py::test_exec_child",
                    "role": "target",
                    "test_source": "tests/test_exec_child.py",
                    "test_sha256": sha(test_path),
                    "request_id": "request-legacy-direct",
                    "target_source": "subject.py",
                    "target_sha256": sha(subject_path),
                    "import_alias": "skill_evolution_mutants",
                    "value_oracle_line": line_number(
                        test_text, '        assert completion["value"] == 7'
                    ),
                    "expected_fail_line": line_number(test_text, "        assert value == 7"),
                }
            ],
        }
        raw = json.dumps(declaration, sort_keys=True)
        (run_root / "declaration.json").write_text(raw + "\n")
    baseline_cmd = [str(native), "-m", "pytest", "-q", "tests/test_exec_child.py::test_exec_child"]
    command_record = {
        "production_entry": "code_forge.mutation.run_mutation",
        "launcher": "legacy-direct",
        "outer_python": sys.executable,
        "native_python": str(native),
        "cwd": str(project),
        "diff_files": ["subject.py"],
        "baseline_cmd": baseline_cmd,
        "also_copy": ["tests/"],
        "max_children": 1,
        "timeout": 180,
        "baseline_timeout": 60,
    }
    (run_root / "COMMAND.json").write_text(json.dumps(command_record, indent=2, sort_keys=True) + "\n")

    import ast
    import subprocess
    from code_forge.mutation import launch_detached_mutation
    from code_forge._mutation_native_compat import (
        canonicalize_native_exec_declaration,
        validate_native_exec_declaration,
    )

    name = "FORGE_MUTMUT_NATIVE_EXEC"
    if raw is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = raw
    os.environ["FORGE_OBSERVATION_DIR"] = "/workspace/observations"
    os.environ["FORGE_ASSERTION_LOG"] = "/workspace/observations/scheduled-call-phase.json"
    original = subprocess.Popen
    seen = []

    def intercept(argv, *args, **kw):
        if (
            isinstance(argv, list)
            and len(argv) == 3
            and argv[1] == "-c"
            and "native_exec_raw =" in argv[2]
        ):
            assert not seen and "env" not in kw
            tree = ast.parse(argv[2])
            literals = {}
            for item in tree.body:
                if isinstance(item, ast.Assign) and isinstance(item.targets[0], ast.Name):
                    key = item.targets[0].id
                    if key.startswith("native_exec_"):
                        literals[key] = ast.literal_eval(item.value)
            assert literals["native_exec_raw"] == raw
            if raw is None:
                assert all(v is None for v in literals.values())
            else:
                assert (
                    literals["native_exec_expected_raw_sha256"]
                    == hashlib.sha256(raw.encode()).hexdigest()
                )
                canonical = canonicalize_native_exec_declaration(validate_native_exec_declaration(raw))
                assert (
                    literals["native_exec_expected_canonical_sha256"]
                    == hashlib.sha256(canonical).hexdigest()
                )
            # The child receives this different value from its inherited environment.
            os.environ[name] = "{this is not a declaration"
            seen.append(
                {
                    "expected_hashes": {k: v for k, v in literals.items() if k != "native_exec_raw"},
                    "ambient_value_at_subprocess_launch": os.environ[name],
                }
            )
        return original(argv, *args, **kw)

    subprocess.Popen = intercept
    try:
        started = launch_detached_mutation(
            ["subject.py"],
            baseline_cmd,
            project,
            result_path,
            baseline_timeout=60,
            also_copy=["tests/"],
            max_children=1,
            timeout=180,
        )
    finally:
        subprocess.Popen = original
    assert started and len(seen) == 1
    (run_root / "LX-launch-observation.json").write_text(json.dumps(seen[0], indent=2) + "\n")
    deadline = time.monotonic() + 270
    pid_id = None

    def identity(pid):
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            return (int(fields[19]), fields[0])
        except FileNotFoundError:
            return None

    while time.monotonic() < deadline:
        try:
            current = json.loads(result_path.read_bytes())
        except (FileNotFoundError, ValueError):
            current = {}
        if current.get("pid") and pid_id is None:
            record = identity(current["pid"])
            if record:
                pid_id = (current["pid"], record[0])
        if current.get("status") in ("done", "error", "failed"):
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("did not observe terminal worker result")
    print(json.dumps(current, sort_keys=True), flush=True)
    assert (
        current["status"] == "done" and current["baseline_passed"] and current["completed_measurement"]
    )
    assert current["infra_errors"] == [] and current["inventory"] == {
        "subject.x_canonical__mutmut_1": "killed"
    }
    assert pid_id is not None
    residual = None
    for _ in range(50):
        residual = identity(pid_id[0])
        if residual is None or residual[0] != pid_id[1]:
            break
        time.sleep(0.1)
    (run_root / "LX-exit-observation.json").write_text(
        json.dumps(
            {
                "worker_pid": pid_id[0],
                "worker_start_ticks": pid_id[1],
                "identity_remaining": residual is not None and residual[0] == pid_id[1],
                "final_process_state": residual,
            },
            indent=2,
        )
        + "\n"
    )
    if args.arm == "declared":
        (descriptor_path,) = retained.glob(
            "forge-native-evidence-*/receipts/descriptor-native-legacy-detached.json"
        )
        descriptor = json.loads(descriptor_path.read_bytes())
        assert descriptor["launcher"] == "legacy-detached"
        call = json.loads((observations / "scheduled-call-phase.json").read_bytes())
        assert call["longrepr"] == "assert 8 == 7"
    else:
        assert not list(project.rglob("descriptor-*.json"))
    print("LX diagnostic passed", args.arm, flush=True)


if __name__ == "__main__":
    main()
