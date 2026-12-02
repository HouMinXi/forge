import argparse
import dataclasses
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import traceback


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
    subject_path = project / "subject.py"
    test_text = test_path.read_text()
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
                "value_oracle_line": line_number(test_text, '        assert completion["value"] == 7'),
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

    stats = project / "mutants/mutmut-stats.json"
    meta = project / "mutants/subject.py.meta"
    generated = project / "mutants/subject.py"
    generated_test = project / "mutants/tests/test_exec_child.py"

    stop = threading.Event()
    watcher_record = {"status": "NOT_FINAL", "copies": [], "errors": []}

    def watcher():
        try:
            while not stop.is_set():
                try:
                    results = list(
                        retained.glob("forge-native-evidence-*/receipts/native-result-child-000000.json")
                    )
                    if stats.is_file() and meta.is_file() and len(results) == 1:
                        metadata = json.loads(meta.read_text())
                        if any(
                            value is not None for value in metadata.get("exit_code_by_key", {}).values()
                        ):
                            for source, name in (
                                (stats, "mutmut-stats.json"),
                                (meta, "subject.py.meta"),
                                (generated, "subject.py"),
                                (generated_test, "test_exec_child.py"),
                                (project / "mutants/setup.cfg", "setup.cfg"),
                            ):
                                data = source.read_bytes()
                                destination = preserved / name
                                destination.write_bytes(data)
                                watcher_record["copies"].append(
                                    {
                                        "source": str(source),
                                        "destination": str(destination),
                                        "bytes": len(data),
                                        "sha256": hashlib.sha256(data).hexdigest(),
                                    }
                                )
                            watcher_record["status"] = "PRESERVED_FINAL"
                            return
                except (OSError, ValueError) as exc:
                    watcher_record["errors"].append(f"{type(exc).__name__}: {exc}")
                stop.wait(0.01)
        except BaseException as exc:  # noqa: BLE001 - observation must not replace the launcher result
            watcher_record["errors"].append(f"{type(exc).__name__}: {exc}")

    thread = threading.Thread(target=watcher, name="preserve-native-artifacts", daemon=True)
    thread.start()
    saved = {
        name: os.environ.get(name)
        for name in (
            "FORGE_MUTMUT_NATIVE_EXEC",
            "FORGE_OBSERVATION_DIR",
            "FORGE_ASSERTION_LOG",
        )
    }
    os.environ["FORGE_MUTMUT_NATIVE_EXEC"] = raw
    os.environ["FORGE_OBSERVATION_DIR"] = "/workspace/observations"
    os.environ["FORGE_ASSERTION_LOG"] = "/workspace/observations/scheduled-call-phase.json"
    evidence = {}
    import code_forge.mutation as mutation_module
    import code_forge._mutation_native_compat as native_compat
    import code_forge._mutation_native_bootstrap as native_bootstrap

    result = {
        "status": "ERROR",
        "command": command_record,
        "python": sys.version,
        "outer_pytest_version": importlib.metadata.version("pytest"),
        "source_digests": {
            "code_forge/mutation.py": sha(Path(mutation_module.__file__)),
            "code_forge/_mutation_native_compat.py": sha(Path(native_compat.__file__)),
            "code_forge/_mutation_native_bootstrap.py": sha(Path(native_bootstrap.__file__)),
        },
        "declaration_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "run_root": str(run_root),
    }
    previous_cwd = Path.cwd()
    try:
        try:
            findings, infra = mutation_module.run_mutation(
                ["subject.py"],
                baseline_cmd,
                timeout=180,
                baseline_timeout=60,
                also_copy=["tests/"],
                max_children=1,
                cwd=project,
                _evidence=evidence,
            )
            result.update(
                {
                    "status": "RETURNED",
                    "findings": jsonable(findings),
                    "infra_errors": infra,
                    "evidence": jsonable(evidence),
                }
            )
        finally:
            os.chdir(previous_cwd)
    except Exception as exc:  # noqa: BLE001 - return the first production failure verbatim
        result.update(
            {
                "status": "ERROR",
                "error": type(exc).__name__,
                "message": str(exc),
                "traceback": traceback.format_exc(),
            }
        )
    finally:
        os.chdir(previous_cwd)
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        stop.set()
        thread.join(timeout=3)
        watcher_record["thread_alive_after_join"] = thread.is_alive()
        (observations / "watcher.json").write_text(
            json.dumps(watcher_record, indent=2, sort_keys=True) + "\n"
        )
        result["watcher"] = watcher_record
        result_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] == "RETURNED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
