"""The target-line record observes execution and refuses a bad target."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

CLI = Path(__file__).with_name("target_hits.py")

MODULE = """\
VALUE = 1


def hit():
    return VALUE


def other():
    return 0
"""

TESTS = """\
import threading

import mod


def test_hits_the_line():
    assert mod.hit() == 1


def test_misses_the_line():
    assert mod.other() == 0


def test_hits_from_a_thread():
    worker = threading.Thread(target=mod.hit)
    worker.start()
    worker.join()
"""


ORDERED = """\
import threading

import pytest

import mod

release = threading.Event()
done = threading.Event()


def _work():
    release.wait(5)
    mod.hit()
    done.set()


def test_a_starts_a_waiting_thread():
    worker = threading.Thread(target=_work)
    worker.start()


@pytest.fixture()
def released():
    release.set()
    assert done.wait(5)
    yield


def test_b_releases_the_thread(released):
    assert mod.other() == 0
"""


DUPLICATED = """\
import threading

import mod

runs = 0
release = threading.Event()
done = threading.Event()


def _work():
    release.wait(5)
    mod.hit()
    done.set()


def test_pending_thread():
    global runs
    runs += 1
    if runs == 1:
        worker = threading.Thread(target=_work)
        worker.start()
    else:
        release.set()
        assert done.wait(5)
"""


def _target_line(source: str, needle: str) -> int:
    for number, text in enumerate(source.splitlines(), start=1):
        if text.strip() == needle:
            return number
    raise AssertionError(f"{needle} not found")


@pytest.fixture()
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "mod.py").write_text(MODULE, encoding="utf-8")
    (root / "test_mod.py").write_text(TESTS, encoding="utf-8")
    return root


def _run(root: Path, target: Path, line: int, *nodes: str, output: Path | None = None):
    record = output or (root.parent / "record.json")
    command = [
        sys.executable,
        str(CLI),
        "--root",
        str(root),
        "--file",
        str(target),
        "--line",
        str(line),
        "--output",
        str(record),
        *nodes,
    ]
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    return subprocess.run(command, capture_output=True, text=True, env=env)


def _record(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_a_passing_node_that_runs_the_line_is_recorded(project):
    line = _target_line(MODULE, "return VALUE")
    result = _run(project, project / "mod.py", line, "test_mod.py::test_hits_the_line")
    assert result.returncode == 0, result.stderr
    data = _record(project.parent / "record.json")
    assert data["schema"] == "forge-r3-target-hits-v1"
    assert data["target"] == {"path": "mod.py", "line": line}
    assert data["collected"] == ["test_mod.py::test_hits_the_line"]
    assert data["hits"]["test_mod.py::test_hits_the_line"] == 1
    assert data["pytest_exit"] == 0


def test_a_passing_node_that_never_runs_the_line_records_zero(project):
    line = _target_line(MODULE, "return VALUE")
    result = _run(project, project / "mod.py", line, "test_mod.py::test_misses_the_line")
    assert result.returncode == 0, result.stderr
    data = _record(project.parent / "record.json")
    assert data["hits"]["test_mod.py::test_misses_the_line"] == 0


def test_a_line_reached_from_another_thread_is_counted(project):
    line = _target_line(MODULE, "return VALUE")
    result = _run(project, project / "mod.py", line, "test_mod.py::test_hits_from_a_thread")
    assert result.returncode == 0, result.stderr
    data = _record(project.parent / "record.json")
    assert data["hits"]["test_mod.py::test_hits_from_a_thread"] == 1


def test_counts_stay_separate_per_node(project):
    line = _target_line(MODULE, "return VALUE")
    result = _run(
        project,
        project / "mod.py",
        line,
        "test_mod.py::test_hits_the_line",
        "test_mod.py::test_misses_the_line",
    )
    assert result.returncode == 0, result.stderr
    data = _record(project.parent / "record.json")
    assert data["hits"] == {
        "test_mod.py::test_hits_the_line": 1,
        "test_mod.py::test_misses_the_line": 0,
    }


def test_a_leading_separator_before_the_selection_is_accepted(project):
    line = _target_line(MODULE, "return VALUE")
    result = _run(project, project / "mod.py", line, "--", "test_mod.py::test_hits_the_line")
    assert result.returncode == 0, result.stderr
    data = _record(project.parent / "record.json")
    assert data["hits"]["test_mod.py::test_hits_the_line"] == 1


def test_a_late_thread_hit_is_not_credited_to_another_node(project):
    (project / "test_thread_order.py").write_text(ORDERED, encoding="utf-8")
    line = _target_line(MODULE, "return VALUE")
    result = _run(
        project,
        project / "mod.py",
        line,
        "test_thread_order.py::test_a_starts_a_waiting_thread",
        "test_thread_order.py::test_b_releases_the_thread",
    )
    assert result.returncode == 0, result.stderr
    data = _record(project.parent / "record.json")
    assert data["hits"] == {
        "test_thread_order.py::test_a_starts_a_waiting_thread": 0,
        "test_thread_order.py::test_b_releases_the_thread": 0,
    }


def test_a_node_run_twice_does_not_reuse_the_earlier_callback(project):
    (project / "test_dup.py").write_text(DUPLICATED, encoding="utf-8")
    line = _target_line(MODULE, "return VALUE")
    result = _run(
        project,
        project / "mod.py",
        line,
        "--",
        "--keep-duplicates",
        "test_dup.py",
        "test_dup.py",
    )
    assert result.returncode == 0, result.stderr
    data = _record(project.parent / "record.json")
    assert data["collected"] == ["test_dup.py::test_pending_thread"] * 2
    assert data["hits"] == {"test_dup.py::test_pending_thread": 0}


def test_a_target_outside_the_root_is_refused(project, tmp_path):
    other = tmp_path / "elsewhere.py"
    other.write_text("value = 1\n", encoding="utf-8")
    result = _run(project, other, 1, "test_mod.py")
    assert result.returncode == 2
    assert "must live under the given root" in result.stderr
    assert not (project.parent / "record.json").exists()


def test_a_line_past_the_end_of_the_file_is_refused(project):
    result = _run(project, project / "mod.py", 99, "test_mod.py")
    assert result.returncode == 2
    assert "past the end of the file" in result.stderr


def test_a_missing_target_is_refused(project):
    result = _run(project, project / "absent.py", 1, "test_mod.py")
    assert result.returncode == 2
    assert "does not exist" in result.stderr


def test_a_record_written_inside_the_checkout_is_refused(project):
    line = _target_line(MODULE, "return VALUE")
    result = _run(
        project,
        project / "mod.py",
        line,
        "test_mod.py::test_hits_the_line",
        output=project / "record.json",
    )
    assert result.returncode == 2
    assert "outside the checkout" in result.stderr
    assert not (project / "record.json").exists()


def _tracer_child(which, root, line, output, send):
    import importlib.util

    spec = importlib.util.spec_from_file_location("r3_target_child", CLI)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)

    def prior(frame, event, arg):
        return prior

    if which == "sys":
        sys.settrace(prior)
    else:
        threading.settrace(prior)
    try:
        try:
            observer.run(root, root / "mod.py", line, output, ["test_mod.py::test_hits_the_line"])
            refused = False
        except observer.TargetError as exc:
            refused = "another trace function is installed" in str(exc)
        kept = (sys.gettrace() if which == "sys" else threading.gettrace()) is prior
    finally:
        sys.settrace(None)
        threading.settrace(None)
    send.send({"refused": refused, "kept": kept, "written": output.exists()})
    send.close()


@pytest.mark.parametrize("which", ["sys", "threading"])
def test_an_existing_tracer_is_kept_and_no_record_is_written(project, tmp_path, which):
    import multiprocessing

    output = tmp_path / "record.json"
    context = multiprocessing.get_context("spawn")
    recv, send = context.Pipe(duplex=False)
    proc = context.Process(
        target=_tracer_child,
        args=(which, project, _target_line(MODULE, "return VALUE"), output, send),
    )
    proc.start()
    send.close()
    proc.join(60)
    assert proc.exitcode == 0, proc.exitcode
    assert recv.recv() == {"refused": True, "kept": True, "written": False}


def _midrun_child(root, line, output, send):
    import importlib.util

    (root / "test_mod.py").write_text(
        "import sys\nimport mod\n"
        "def other(frame, event, arg):\n    return other\n"
        "def test_hits_the_line():\n"
        "    sys.settrace(other)\n    assert mod.hit() == 1\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("r3_target_midrun", CLI)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    try:
        observer.run(root, root / "mod.py", line, output, ["test_mod.py::test_hits_the_line"])
        refused = False
    except observer.TargetError as exc:
        refused = "changed during the call" in str(exc)
    send.send({"refused": refused, "written": output.exists()})
    send.close()


def test_a_tracer_swapped_mid_run_writes_no_record(project, tmp_path):
    import multiprocessing

    output = tmp_path / "record.json"
    context = multiprocessing.get_context("spawn")
    recv, send = context.Pipe(duplex=False)
    proc = context.Process(
        target=_midrun_child,
        args=(project, _target_line(MODULE, "return VALUE"), output, send),
    )
    proc.start()
    send.close()
    proc.join(60)
    assert proc.exitcode == 0, proc.exitcode
    assert recv.recv() == {"refused": True, "written": False}


def _threading_swap_child(root, line, output, captured, send):
    import contextlib
    import importlib.util
    import io

    (root / "test_mod.py").write_text(
        "import threading\nimport mod\n"
        "def other(frame, event, arg):\n    return other\n"
        "def test_hits_the_line():\n"
        "    threading.settrace(other)\n    assert mod.hit() == 2\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("r3_target_threadswap", CLI)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            observer.run(root, root / "mod.py", line, output, ["test_mod.py::test_hits_the_line"])
        refused = False
    except observer.TargetError as exc:
        refused = "changed during the call" in str(exc)
    captured.write_text(buffer.getvalue(), encoding="utf-8")
    send.send({"refused": refused, "written": output.exists()})
    send.close()


def test_a_threading_tracer_swapped_mid_run_keeps_the_pytest_failure(project, tmp_path):
    import multiprocessing

    output = tmp_path / "record.json"
    captured = tmp_path / "pytest.txt"
    context = multiprocessing.get_context("spawn")
    recv, send = context.Pipe(duplex=False)
    proc = context.Process(
        target=_threading_swap_child,
        args=(project, _target_line(MODULE, "return VALUE"), output, captured, send),
    )
    proc.start()
    send.close()
    proc.join(60)
    assert proc.exitcode == 0, proc.exitcode
    assert recv.recv() == {"refused": True, "written": False}
    assert "assert mod.hit() == 2" in captured.read_text(encoding="utf-8")


def _thread_swap_child(root, line, output, send):
    import importlib.util

    (root / "test_mod.py").write_text(
        "import sys\nimport threading\nimport mod\n"
        "def other(frame, event, arg):\n    return other\n"
        "def worker():\n    sys.settrace(other)\n    assert mod.hit() == 1\n"
        "def test_hits_the_line():\n"
        "    thread = threading.Thread(target=worker)\n"
        "    thread.start()\n    thread.join()\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("r3_target_threadswap", CLI)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    try:
        observer.run(root, root / "mod.py", line, output, ["test_mod.py::test_hits_the_line"])
        refused = False
    except observer.TargetError as exc:
        refused = "changed during the call" in str(exc)
    send.send({"refused": refused, "written": output.exists()})
    send.close()


def test_a_tracer_swapped_in_another_thread_writes_no_record(project, tmp_path):
    import multiprocessing

    output = tmp_path / "record.json"
    context = multiprocessing.get_context("spawn")
    recv, send = context.Pipe(duplex=False)
    proc = context.Process(
        target=_thread_swap_child,
        args=(project, _target_line(MODULE, "return VALUE"), output, send),
    )
    proc.start()
    send.close()
    proc.join(60)
    assert proc.exitcode == 0, proc.exitcode
    assert recv.recv() == {"refused": True, "written": False}


def _thread_clear_child(root, line, output, send):
    import importlib.util

    (root / "test_mod.py").write_text(
        "import sys\nimport threading\nimport mod\n"
        "def worker():\n    sys.settrace(None)\n    assert mod.hit() == 1\n"
        "def test_hits_the_line():\n"
        "    thread = threading.Thread(target=worker)\n"
        "    thread.start()\n    thread.join()\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("r3_target_threadclear", CLI)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    try:
        observer.run(root, root / "mod.py", line, output, ["test_mod.py::test_hits_the_line"])
        refused = False
    except observer.TargetError as exc:
        refused = "changed during the call" in str(exc)
    send.send({"refused": refused, "written": output.exists()})
    send.close()


def test_a_tracer_cleared_in_another_thread_writes_no_record(project, tmp_path):
    import multiprocessing

    output = tmp_path / "record.json"
    context = multiprocessing.get_context("spawn")
    recv, send = context.Pipe(duplex=False)
    proc = context.Process(
        target=_thread_clear_child,
        args=(project, _target_line(MODULE, "return VALUE"), output, send),
    )
    proc.start()
    send.close()
    proc.join(60)
    assert proc.exitcode == 0, proc.exitcode
    assert recv.recv() == {"refused": True, "written": False}


def _stale_wrapper_child(root, line, output, send):
    import importlib.util

    (root / "test_mod.py").write_text(
        "import sys\nimport mod\nSAVED = None\n"
        "def test_one():\n    global SAVED\n    SAVED = sys.settrace\n    assert mod.hit() == 1\n"
        "def test_two():\n    assert mod.hit() == 1\n"
        "def teardown_function(function):\n"
        "    if function.__name__ == 'test_one' and SAVED is not None:\n        SAVED(None)\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("r3_target_stale", CLI)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    try:
        observer.run(root, root / "mod.py", line, output, ["test_mod.py"])
        refused = False
    except observer.TargetError as exc:
        refused = "changed during the call" in str(exc)
    send.send({"refused": refused, "written": output.exists()})
    send.close()


def test_a_stale_wrapper_does_not_refuse_the_next_call(project, tmp_path):
    import multiprocessing

    output = tmp_path / "record.json"
    context = multiprocessing.get_context("spawn")
    recv, send = context.Pipe(duplex=False)
    proc = context.Process(
        target=_stale_wrapper_child,
        args=(project, _target_line(MODULE, "return VALUE"), output, send),
    )
    proc.start()
    send.close()
    proc.join(60)
    assert proc.exitcode == 0, proc.exitcode
    assert recv.recv() == {"refused": False, "written": True}


def _setter_child(root, line, output, send):
    import importlib.util
    import sys

    (root / "test_mod.py").write_text(
        "import sys\nimport mod\nORIGINAL = sys.settrace\n"
        "def mine(trace):\n    return ORIGINAL(trace)\n"
        "def test_replaces_the_setter():\n    sys.settrace = mine\n    assert mod.hit() == 1\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("r3_target_setter", CLI)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    try:
        observer.run(root, root / "mod.py", line, output, ["test_mod.py::test_replaces_the_setter"])
        refused = False
    except observer.TargetError as exc:
        refused = "changed during the call" in str(exc)
    send.send({"refused": refused, "written": output.exists(), "setter": sys.settrace.__name__})
    send.close()


def test_a_replaced_setter_is_kept_and_no_record_is_written(project, tmp_path):
    import multiprocessing

    output = tmp_path / "record.json"
    context = multiprocessing.get_context("spawn")
    recv, send = context.Pipe(duplex=False)
    proc = context.Process(
        target=_setter_child,
        args=(project, _target_line(MODULE, "return VALUE"), output, send),
    )
    proc.start()
    send.close()
    proc.join(60)
    assert proc.exitcode == 0, proc.exitcode
    assert recv.recv() == {"refused": True, "written": False, "setter": "mine"}


def _revived_wrapper_child(root, line, output, send):
    import importlib.util

    (root / "test_mod.py").write_text(
        "import sys\nimport threading\nimport mod\nSAVED = None\ngo = threading.Event()\ndone = threading.Event()\n"
        "def sleeper():\n    go.wait()\n    assert SAVED is not None\n    SAVED(None)\n    done.set()\n"
        "def test_one():\n    global SAVED\n    SAVED = sys.settrace\n    assert mod.hit() == 1\n"
        "def test_two():\n    go.set()\n    assert done.wait(timeout=10), 'saved setter did not complete'\n    assert mod.hit() == 1\n"
        "threading.Thread(target=sleeper, daemon=True).start()\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("r3_target_revived", CLI)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    status = None
    try:
        status = observer.run(
            root, root / "mod.py", line, output, ["test_mod.py::test_one", "test_mod.py::test_two"]
        )
        refused = False
    except observer.TargetError as exc:
        refused = "changed during the call" in str(exc)
    send.send({"refused": refused, "written": output.exists(), "status": status})
    send.close()


def test_a_revived_wrapper_does_not_refuse_the_next_call(project, tmp_path):
    import multiprocessing

    output = tmp_path / "record.json"
    context = multiprocessing.get_context("spawn")
    recv, send = context.Pipe(duplex=False)
    proc = context.Process(
        target=_revived_wrapper_child,
        args=(project, _target_line(MODULE, "return VALUE"), output, send),
    )
    proc.start()
    send.close()
    proc.join(60)
    assert proc.exitcode == 0, proc.exitcode
    assert recv.recv() == {"refused": False, "written": True, "status": 0}


def _raising_setter_child(root, line, output, send):
    import importlib.util
    import io
    from contextlib import redirect_stdout

    (root / "test_mod.py").write_text(
        "import sys\nimport mod\nORIGINAL = sys.settrace\n"
        "def mine(trace):\n"
        "    if trace is None:\n        raise RuntimeError('replacement refuses None')\n"
        "    return ORIGINAL(trace)\n"
        "def test_replaces_the_setter():\n    sys.settrace = mine\n    assert mod.hit() == 2\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("r3_target_raising", CLI)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    captured = io.StringIO()
    try:
        with redirect_stdout(captured):
            observer.run(root, root / "mod.py", line, output, ["test_mod.py::test_replaces_the_setter"])
        refused = False
    except observer.TargetError as exc:
        refused = "changed during the call" in str(exc)
    send.send(
        {
            "refused": refused,
            "written": output.exists(),
            "assertion": "assert mod.hit() == 2" in captured.getvalue(),
        }
    )
    send.close()


def test_a_raising_setter_writes_no_record_and_keeps_the_assertion(project, tmp_path):
    import multiprocessing

    output = tmp_path / "record.json"
    context = multiprocessing.get_context("spawn")
    recv, send = context.Pipe(duplex=False)
    proc = context.Process(
        target=_raising_setter_child,
        args=(project, _target_line(MODULE, "return VALUE"), output, send),
    )
    proc.start()
    send.close()
    proc.join(60)
    assert proc.exitcode == 0, proc.exitcode
    assert recv.recv() == {"refused": True, "written": False, "assertion": True}
