import json
import os
from pathlib import Path
import subprocess
import sys


def _project_root():
    cwd = Path.cwd()
    return cwd.parent if cwd.name == "mutants" else cwd


def _child_code():
    return (
        "import sys\nsys.path.insert(0, 'mutants')\nfrom subject import canonical\nvalue = canonical()\n"
    )


def _launch(request_id):
    from code_forge._mutation_native_pytest import child_command

    argv = child_command(request_id, code=_child_code())
    descriptor_path = Path(argv[argv.index("--descriptor") + 1])
    descriptor = json.loads(descriptor_path.read_text())
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
        "HOME": os.environ.get("HOME", ""),
    }
    for name in ("MUTANT_UNDER_TEST", "MUTMUT_DEPENDENCY_DEPTH", "PY_IGNORE_IMPORTMISMATCH"):
        if name in os.environ:
            env[name] = os.environ[name]
    process = subprocess.Popen(argv, cwd=_project_root(), env=env)
    process.wait(timeout=15)
    receipt = descriptor_path.parent / (
        "child-complete-" + descriptor["child_producer_id"] + "-child-000000.json"
    )
    return argv, process, receipt


def _write_observation(name, payload):
    root = Path(os.environ["FORGE_OBSERVATION_DIR"])
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def test_exec_child():
    selector = os.environ.get("MUTANT_UNDER_TEST", "")
    if not selector:
        original = subprocess.run(
            [sys.executable, "-c", "from subject import canonical; print(canonical())"],
            cwd=_project_root(),
            capture_output=True,
            check=True,
            text=True,
            timeout=15,
        )
        assert original.stdout.strip() == "7"
        return
    if selector == "fail":
        raise AssertionError("forced-fail setup control")

    request_id = "request-legacy-direct"
    argv, process, receipt_path = _launch(request_id)
    if selector == "stats":
        from code_forge._mutation_native_pytest import complete_child

        completion = complete_child(request_id, process=process, receipt_path=receipt_path)
        _write_observation(
            "stats-observation.json",
            {
                "selector": selector,
                "process_pid": process.pid,
                "process_returncode": process.returncode,
                "receipt_path": str(receipt_path),
                "completion": completion,
            },
        )
        assert completion["value"] == 7
        return

    receipt = json.loads(receipt_path.read_text())
    _write_observation(
        "scheduled-observation.json",
        {
            "selector": selector,
            "process_pid": process.pid,
            "process_returncode": process.returncode,
            "receipt_path": str(receipt_path),
            "receipt": receipt,
        },
    )
    _require(process.returncode == 0, "child process failed before the arithmetic comparison")
    _require(receipt.get("outcome") == "returned", "child did not return normally")
    _require(receipt.get("exception_type") is None, "child raised before the arithmetic comparison")
    _require(receipt.get("observed_selector") == selector, "child selector mismatch")
    _require(receipt.get("producer_pid") == process.pid, "child PID mismatch")
    _require(receipt.get("producer_ppid") == os.getpid(), "child parent PID mismatch")
    value = receipt["value"]
    try:
        assert value == 7
    except AssertionError as exc:
        _write_observation(
            "scheduled-call-phase.json",
            {
                "nodeid": "tests/test_exec_child.py::test_exec_child",
                "when": "call",
                "selector": selector,
                "exception_type": type(exc).__name__,
                "longrepr": str(exc),
                "value": value,
            },
        )
        raise
