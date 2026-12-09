import json
import os
from pathlib import Path
import subprocess
import sys


INJECT_RECORDER_FAILURE = False


def _project_root():
    cwd = Path.cwd()
    return cwd.parent if cwd.name == "mutants" else cwd


def _child_code():
    generated = str(_project_root() / "mutants" / "subject.py")
    return (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        "spec = importlib.util.spec_from_file_location("
        f"'skill_evolution_mutants', Path({generated!r}))\n"
        "target = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = target\n"
        "spec.loader.exec_module(target)\n"
        "value = target.canonical()\n"
    )


def _launch(request_id):
    from code_forge._mutation_native_pytest import child_command

    from code_forge._mutation_native_pytest import is_baseline_child_request

    code = (
        "from skill_evolution_mutants import canonical\ncanonical()\n"
        if is_baseline_child_request()
        else _child_code()
    )
    argv = child_command(request_id, code=code)
    descriptor_path = Path(argv[argv.index("--descriptor") + 1])
    descriptor = json.loads(descriptor_path.read_text())
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
    }
    for name in ("MUTANT_UNDER_TEST", "MUTMUT_DEPENDENCY_DEPTH", "PY_IGNORE_IMPORTMISMATCH"):
        if name in os.environ:
            env[name] = os.environ[name]
    outside = Path(descriptor["outside_cwd"])
    _require(outside.is_mount() and not any(outside.iterdir()), "child cwd is not a private empty mount")
    process = subprocess.Popen(argv, cwd=outside, env=env)
    process.wait(timeout=15)
    if is_baseline_child_request():
        return argv, process, None
    lease = json.loads(
        (descriptor_path.parent / descriptor["child_producer_lease_ref"]["name"]).read_bytes()
    )
    receipt = descriptor_path.parent / ("child-complete-" + lease["producer_id"] + "-child-000000.json")
    return argv, process, receipt


def _write_observation(name, payload):
    root = Path(os.environ["FORGE_OBSERVATION_DIR"])
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _complete_with_recorder_failure(request_id, process, receipt_path):
    from code_forge import _mutation_native_pytest as native
    from mutmut.stats import state

    real_recorder = native.record_trampoline_hit
    attempts = []
    fault = OSError("injected recorder failure after recording hit")

    def record_then_raise(hit):
        real_recorder(hit)
        attempts.append(hit)
        raise fault

    native.record_trampoline_hit = record_then_raise
    try:
        native.complete_child(request_id, process=process, receipt_path=receipt_path)
    except OSError as exc:
        if exc is not fault:
            raise
        _write_observation(
            "caught-recorder-failure.json",
            {
                "attempts": attempts,
                "recorded": "subject.x_canonical" in state()._stats,
            },
        )
    else:
        raise AssertionError("fault did not reach the fixture")
    finally:
        native.record_trampoline_hit = real_recorder


def test_exec_child():
    selector = os.environ.get("MUTANT_UNDER_TEST", "")
    from code_forge._mutation_native_pytest import has_active_child_request, is_baseline_child_request

    if not selector and not has_active_child_request():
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
    request_id = "request-legacy-direct"
    argv, process, receipt_path = _launch(request_id)
    if is_baseline_child_request():
        from code_forge._mutation_native_pytest import complete_child

        completion = complete_child(request_id, process=process, receipt_path=receipt_path)
        _require(completion["value"] == 7, "ordinary baseline child value differed")
        return
    if selector in ("", "fail"):
        from code_forge._mutation_native_pytest import complete_child

        completion = complete_child(request_id, process=process, receipt_path=receipt_path)
        _write_observation(
            "fail-observation.json" if selector == "fail" else "clean-observation.json",
            completion,
        )
        if selector == "fail":
            from mutmut.core import MutmutProgrammaticFailException

            raise MutmutProgrammaticFailException("validated native child self-check")
        _require(completion["value"] == 7, "native clean did not return the original value")
        return
    if selector == "stats":
        if INJECT_RECORDER_FAILURE:
            _complete_with_recorder_failure(request_id, process, receipt_path)
            return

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
    from code_forge._mutation_native_pytest import complete_child

    completion = complete_child(request_id, process=process, receipt_path=receipt_path)
    _require(completion["recorder_calls"] == 0, "scheduled execution forwarded a stats hit")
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
