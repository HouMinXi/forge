"""Pin which signals the cleanup handlers attach to.

Import installs the handlers. The saved previous handler lives on the
module, so the test reads that instead of guessing a closure cell.
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


_CHILD = textwrap.dedent("""
    import signal
    import code_forge.llm_invoke as invoke
    order = []
    invoke._kill_tree = lambda proc: order.append(("kill", proc))
    def previous(signum, frame):
        order.append(("previous", signum, frame))
    signal.signal(signal.SIGINT, previous)
    signal.signal(signal.SIGTERM, previous)
    invoke._handlers_installed = False
    invoke._install_signal_handlers()
    invoke._active_proc = "active"
    signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
    signal.getsignal(signal.SIGTERM)(signal.SIGTERM, "frame")
    assert order == [
        ("kill", "active"), ("previous", signal.SIGINT, None),
        ("kill", "active"), ("previous", signal.SIGTERM, "frame"),
    ]
    invoke._handlers_installed = False
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    invoke._original_sigint = signal.SIG_IGN
    invoke._install_signal_handlers()
    signal.getsignal(signal.SIGINT)(signal.SIGINT, "frame")
""")


def test_handler_kills_then_forwards_in_a_fresh_process():
    env = dict(os.environ)
    env["PYTHONPATH"] = "src"
    result = subprocess.run(
        [sys.executable, "-c", _CHILD],
        cwd=os.getcwd(),
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_cleanup_handlers_attach_to_sigint_and_sigterm():
    # Verify import-time registration before another test or runner plugin
    # can change the parent interpreter's process-wide handlers.
    source = Path(__file__).resolve().parents[1] / "src"
    child = textwrap.dedent("""
        import signal
        import sys
        sys.path.insert(0, sys.argv[1])
        import code_forge.llm_invoke as invoke
        sigint = signal.getsignal(signal.SIGINT)
        sigterm = signal.getsignal(signal.SIGTERM)
        assert callable(sigint)
        assert callable(sigterm)
        assert sigint is not signal.SIG_DFL
        assert sigterm is not signal.SIG_DFL
        saved_int = invoke._original_sigint
        saved_term = invoke._original_sigterm
        assert saved_int is not None
        assert saved_term is not None
        invoke._install_signal_handlers()
        assert invoke._original_sigint is saved_int
        assert invoke._original_sigterm is saved_term
        assert signal.getsignal(signal.SIGINT) is sigint
        assert signal.getsignal(signal.SIGTERM) is sigterm
    """)
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", child, str(source)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


_SRC = Path(__file__).resolve().parents[1] / "src"

_SIGHUP_CHILD = textwrap.dedent("""
    import signal, sys
    signal.signal(signal.SIGHUP, getattr(signal, sys.argv[1]))
    before = signal.getsignal(signal.SIGHUP)
    import code_forge.llm_invoke as invoke
    assert invoke.__file__.startswith(sys.argv[2]), invoke.__file__  # this checkout's code
    invoke._handlers_installed = False
    invoke._install_signal_handlers()
    after = signal.getsignal(signal.SIGHUP)
    assert after is before, (before, after)
""")


@pytest.mark.parametrize("start", ["SIG_DFL", "SIG_IGN"])
def test_cleanup_handlers_leave_sighup_as_inherited(start):
    # #249: compare before/after in a fresh child, so the result doesn't depend
    # on how the suite was launched (nohup hands SIGHUP=SIG_IGN down).
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_SRC), env.get("PYTHONPATH")]))
    result = subprocess.run(
        [sys.executable, "-c", _SIGHUP_CHILD, start, str(_SRC)],
        cwd=_SRC.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
