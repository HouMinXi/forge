"""Child bootstrap. Parses the frozen argv and runs one child command.

The preimport check runs before exec. Native and baseline are separate entries
and neither is routed through the child command.
"""

import hashlib
import json
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

# The child uses an absolute script path in the admitted source mount, not -m:
# resolve the sibling package before any editable installation can supply it.
if __name__ == "__main__" and __package__ is None:
    sys.path[0] = str(Path(__file__).resolve().parents[1])

from code_forge._mutation_native_compat import _json_bytes, _readback_config  # noqa: E402


def _snapshot_digest(fields) -> str:
    """SHA-256 of the canonical JSON plus its trailing newline."""
    return hashlib.sha256(_json_bytes(fields) + b"\n").hexdigest()


def _check_preimport(effective_ref) -> bool:
    """Rebuild the whole snapshot and compare its digest, not just the fields."""
    if not isinstance(effective_ref, dict) or "digest" not in effective_ref:
        return False
    frozen = effective_ref.get("snapshot")
    if not isinstance(frozen, dict) or "fields" not in frozen:
        return False
    live = _readback_config()
    if live != frozen["fields"]:
        return False
    rebuilt = dict(frozen)
    rebuilt["fields"] = live
    return _snapshot_digest(rebuilt) == effective_ref["digest"]


def _install_child_config(effective_ref, request) -> bool:
    """Apply the declared overlay in this new interpreter before readback."""
    from code_forge._mutation_native_compat import _observe_course_config

    try:
        _observe_course_config(request, install=True)
        return _check_preimport(effective_ref)
    except (KeyError, OSError, TypeError, ValueError):
        return False


def _child_request_admitted(descriptor, request_id, tail):
    """Validate the exact wire record against issued artifacts before target import."""
    from code_forge._mutation_native_compat import (
        _concurrent_children,
        _decode_baseline_request,
        _decode_native_request,
        _file_ref,
        _read_course_artifact,
        _read_course_ref,
        _require_open_child_registration,
        _verify_sandbox_launch_roots,
    )

    if (
        not isinstance(descriptor, str)
        or not isinstance(request_id, str)
        or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id) is None
    ):
        return None
    path = Path(descriptor)
    root = path.parent
    if not root.is_absolute() or ".." in root.parts or root.is_symlink():
        return None
    try:
        data = _read_course_artifact(root, path.name, cap=262144)
        parsed = json.loads(data)
        if not isinstance(parsed, dict) or data != _json_bytes(parsed) + b"\n":
            return None
        baseline = parsed.get("phase_id") == "baseline"
        decode = _decode_baseline_request if baseline else _decode_native_request
        admitted = decode(root, parsed, name=path.name, argv=list(tail))
        if admitted["request_id"] != request_id:
            return None
        run = _read_course_ref(root, parsed["run_descriptor_ref"], canonical=baseline, cap=524288)
        producer = admitted["expected_parent_producer_id"] if baseline else "native"
        _verify_sandbox_launch_roots(run, root, producer, child=True)
        concurrent = _concurrent_children(run["declaration"])
        _require_open_child_registration(
            root,
            {**parsed, "producer_ppid": os.getppid()},
            _file_ref(path.name, data),
            concurrent=concurrent,
        )
    except (KeyError, OSError, TypeError, ValueError):
        return None
    if concurrent:
        admitted = {**admitted, "_concurrent_children": True}
    return admitted


def _read_child_script(admitted, filename, *, generated_digest=None):
    from code_forge._mutation_native_compat import _LIMITS, _read_course_artifact

    path = Path(filename)
    root = Path(admitted["project_root"])
    if not path.is_relative_to(root) or path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("child script path differs from admitted regular file")
    limit = _LIMITS["test_source_bytes" if generated_digest is None else "generated_file_bytes"]
    raw = _read_course_artifact(path.parent, path.name, cap=limit)
    expected = admitted["script_sha256"] if generated_digest is None else generated_digest
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("child script bytes differ from the declared test source")
    return raw


@contextmanager
def _child_program(admitted, tail, *, baseline=False, inventory=None):
    if "script_sha256" not in admitted:
        filename = "<baseline-child>" if baseline else "<child>"
        namespace = {"__name__": "__main__", "__spec__": None, "__package__": None}
        if baseline:
            yield compile(tail[1], filename, "exec"), namespace
        else:
            saved_argv, saved_path = sys.argv, sys.path[0]
            try:
                sys.argv, sys.path[0] = ["-c", *tail[2:]], ""
                yield compile(tail[1], filename, "exec"), namespace
            finally:
                sys.argv, sys.path[0] = saved_argv, saved_path
        return

    from types import ModuleType

    filename = tail[0]
    raw = _read_child_script(admitted, filename)
    source, source_digest = filename, None
    if admitted.get("main_target") and not baseline:
        source, source_digest = inventory["source"], inventory["sha256"]
        raw = _read_child_script(admitted, source, generated_digest=source_digest)
    module = ModuleType("__main__")
    module.__file__ = filename
    saved_main = sys.modules["__main__"]
    saved_argv, saved_path = sys.argv, sys.path[0]
    try:
        sys.modules["__main__"] = module
        sys.argv, sys.path[0] = list(tail), str(Path(filename).parent)
        yield compile(raw, str(source), "exec"), module.__dict__
    finally:
        sys.modules["__main__"] = saved_main
        sys.argv, sys.path[0] = saved_argv, saved_path
        _read_child_script(admitted, filename)
        if source_digest is not None:
            _read_child_script(admitted, source, generated_digest=source_digest)


def _run_baseline_child(admitted, descriptor, tail):
    """Run the declared original bytes and observe the actual return from its body."""
    import ast
    from types import CodeType, ModuleType

    from code_forge._mutation_native_compat import (
        _baseline_function,
        _file_ref,
        _publish_child_event,
        _publish_record,
        _relative,
    )

    if sys.getprofile() is not None:
        return 3
    root = Path(admitted["project_root"])
    relative = _relative(admitted["target_source"], "baseline-source")
    source = root / relative
    if source.resolve(strict=True) != source or not source.is_file():
        return 3
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != admitted["target_sha256"]:
        return 3
    tree = ast.parse(raw, filename=str(source))
    main_target = admitted.get("main_target", False)
    function = _baseline_function(tree, main_target=main_target)
    alias = admitted["import_alias"]
    observed = []

    def observe(frame, event, value):
        if frame.f_code is code and event in ("call", "return"):
            observed.append((event, value))
            if len(observed) > 2:
                raise ValueError("baseline-body-count")

    if main_target:
        with _child_program(admitted, tail, baseline=True) as (program, namespace):
            [code] = [
                item
                for item in program.co_consts
                if isinstance(item, CodeType)
                and item.co_name == function.name
                and item.co_firstlineno == function.lineno
            ]
            sys.setprofile(observe)
            try:
                exec(program, namespace)  # noqa: S102 - verified declared target script
            finally:
                sys.setprofile(None)
    else:
        if alias in sys.modules:
            return 3
        module = ModuleType(alias)
        module.__file__ = str(source)
        exec(compile(tree, str(source), "exec"), module.__dict__)  # noqa: S102 - verified original bytes
        code = module.__dict__[function.name].__code__
        sys.modules[alias] = module
        sys.setprofile(observe)
        try:
            with _child_program(admitted, tail, baseline=True) as (program, namespace):
                exec(program, namespace)  # noqa: S102 - verified admitted child program
        finally:
            sys.setprofile(None)
            del sys.modules[alias]
    if (
        len(observed) != 2
        or observed[0] != ("call", None)
        or observed[1][0] != "return"
        or type(observed[1][1]) is not int
        or os.getcwd() != admitted["outside_cwd"]
        or source.read_bytes() != raw
        or any(name == "mutmut" or name.startswith("mutmut.") for name in sys.modules)
    ):
        return 3
    path = Path(descriptor)
    record = {
        "version": 1,
        "kind": "child-complete",
        "phase_kind": "baseline",
        **{
            key: admitted[key]
            for key in ("run_id", "invocation_slot", "request_id", "nodeid", "requested_settings_digest")
        },
        "producer_id": admitted["child_producer_id"],
        "producer_pid": os.getpid(),
        "producer_ppid": os.getppid(),
        "observed_parent_pid": os.getppid(),
        "request_descriptor_ref": _file_ref(path.name, path.read_bytes()),
        "observed_cwd": os.getcwd(),
        "pythonpath_present": "PYTHONPATH" in os.environ,
        "dependency_depth": None,
        "observed_alias": alias,
        "observed_native_mode_pre_import": None,
        "observed_native_mode_at_completion": None,
        "native_mode_checks": [],
        "hits": [],
        "effective_config_digest": None,
        "body_entries": [
            {
                "function_name": ".".join(PurePosixPath(relative).with_suffix("").parts)
                + "."
                + function.name,
                "source_relative_path": relative,
                "source_sha256": digest,
                "first_line": code.co_firstlineno,
                "role": "original",
            }
        ],
        "value": observed[1][1],
        "outcome": "returned",
        "exception_type": None,
        "bootstrap_complete": True,
        "returncode": 0,
    }
    _publish_record(
        Path(admitted["run_dir"]),
        _json_bytes(record) + b"\n",
        {"owner_id": f"child-complete-{admitted['child_producer_id']}", "sequence": 0},
    )
    _publish_child_event(Path(admitted["run_dir"]), admitted, record)
    return 0


def _run_child_command(*, descriptor, request_id, tail, effective_ref):
    """Run the target code only after request and frozen snapshot admission."""
    admitted = _child_request_admitted(descriptor, request_id, tail)
    if admitted is None:
        return 2
    if admitted.get("phase_kind") == "baseline-child":
        try:
            return _run_baseline_child(admitted, descriptor, tail)
        except (KeyError, OSError, SyntaxError, TypeError, ValueError):
            return 3
    admitted_ref = admitted["effective_ref"]
    if effective_ref is not None and effective_ref != admitted_ref:
        return 3
    if not _install_child_config(admitted_ref, admitted):
        return 3
    from mutmut.mutation.trampoline import get_mutant_under_test

    from mutmut.core import MutmutProgrammaticFailException

    observed_mode = get_mutant_under_test()
    from code_forge._mutation_native_compat import _native_dependency_depth

    dependency_depth = _native_dependency_depth()
    if (
        type(observed_mode) is not str
        or observed_mode != admitted["native_mode"]
        or dependency_depth != "-1"
    ):
        return 3
    from code_forge._mutation_native_compat import (
        _check_generation_seal,
        _dispatch_inventory_projection,
        _file_ref,
        bind_generated_inventory,
        finalize_child_record,
        install_child_runtime,
    )

    try:
        _check_generation_seal(Path(admitted["run_dir"]), admitted, admitted["generation_seal_ref"])
        binding = bind_generated_inventory(admitted, native_root=Path(admitted["project_root"]))
        if _dispatch_inventory_projection(binding["inventory"]) != admitted["generation"]:
            return 3
    except (KeyError, OSError, SyntaxError, TypeError, ValueError):
        return 3

    observed_cwd = os.getcwd()
    pythonpath_present = "PYTHONPATH" in os.environ
    forced_fail = False
    try:
        with (
            _child_program(admitted, tail, inventory=binding["inventory"]) as (program, namespace),
            install_child_runtime(binding=binding, request=admitted) as runtime,
        ):
            exec(program, namespace)  # noqa: S102 - verified admitted child program
    except MutmutProgrammaticFailException:
        if observed_mode != "fail" or not runtime["native_mode_checks"] or runtime["body_entries"]:
            return 3
        forced_fail = True
    except (OSError, SyntaxError, ValueError):
        return 3
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1
    if os.getcwd() != admitted["outside_cwd"]:
        return 3
    descriptor_path = Path(descriptor)
    runtime.update(
        {
            "request": admitted,
            "request_descriptor_ref": _file_ref(descriptor_path.name, descriptor_path.read_bytes()),
            "producer_pid": os.getpid(),
            "producer_ppid": os.getppid(),
            "observed_native_mode_pre_import": observed_mode,
            "observed_cwd": observed_cwd,
            "pythonpath_present": pythonpath_present,
            "dependency_depth": dependency_depth,
            "value": None if forced_fail else namespace.get("value"),
            "outcome": "forced-fail" if forced_fail else "returned",
            "exception_type": "MutmutProgrammaticFailException" if forced_fail else None,
        }
    )
    if not forced_fail and (observed_mode == "fail" or not runtime["body_entries"]):
        return 3
    exit_code = int(forced_fail)
    outcome = {
        "returncode": exit_code,
        "effective_ref": admitted_ref,
        "evidence_dir": Path(admitted["run_dir"]),
        "owner_id": f"child-complete-{admitted['child_producer_id']}",
        "sequence": 0,
    }
    try:
        finalize_child_record(runtime=runtime, outcome=outcome)
    except (OSError, ValueError):
        return 3
    return exit_code


def _run_native(*, descriptor, tail, publish=None):
    """Delegate one native course to the installed mutmut CLI."""
    import json
    from pathlib import Path
    from code_forge._mutation_native_compat import (
        _file_ref,
        _publish_course_config,
        _verify_sandbox_launch_roots,
        apply_requested_native_config,
        select_requested_native_config,
        verify_effective_native_config,
        verify_native_launch_artifacts,
    )

    parsed = json.loads(descriptor)
    binding = parsed["binding"]
    config_binding = {key: binding[key] for key in ("native_exec_raw", "run_descriptor")}
    run_descriptor = binding["run_descriptor"]
    try:
        evidence = Path(parsed["run_dir"])
        verify_native_launch_artifacts(run_descriptor, evidence)
        if publish is not None:
            _verify_sandbox_launch_roots(run_descriptor, evidence, "native")
    except (OSError, ValueError) as exc:
        print(f"native artifact admission refused: {exc}", file=sys.stderr)
        return 3
    root = Path(run_descriptor["roots"]["project"]["absolute_path"])
    selected, snapshot, candidates = select_requested_native_config(
        project_root=root, binding=config_binding
    )
    if binding["run_descriptor"]["launcher"] == "registered":
        declared = binding["run_descriptor"]["declaration"]["tests"]
        target = next(entry for entry in declared if entry["role"] == "target")
        nodes = tuple(entry["nodeid"] for entry in declared)
        mapped = tuple("/input/" + node for node in nodes)
        if selected.source_paths != [Path(target["target_source"])]:
            print(
                "config-mismatch: selected registered source differs from declaration", file=sys.stderr
            )
            return 3
        # The ordinary setup writer joins its node list on one ini line;
        # the pinned loader retains that line as a single argv token.
        selected_nodes = tuple(selected.pytest_add_cli_args_test_selection)
        if selected_nodes not in ((" ".join(nodes),), nodes, mapped):
            print("config-mismatch: selected registered tests differ from declaration", file=sys.stderr)
            return 3
        controlled = binding.get("controlled_input")
        if (
            publish is None
            or not isinstance(controlled, dict)
            or controlled.get("source_root") != "/input"
            or controlled.get("input_destination") != "/input"
        ):
            print("config-mismatch: registered test input is not bound to /input", file=sys.stderr)
            return 3
        binding = {**binding, "registered_pytest_nodes": nodes}
    effective = apply_requested_native_config(
        selected, requested_settings=binding["run_descriptor"]["requested_settings"]
    )
    import mutmut.configuration as vendor

    if vendor.config() is not effective or vendor.config().mutate_only_covered_lines:
        return 3
    import hashlib
    from code_forge._mutation_native_compat import _publish_record

    evidence = Path(parsed["run_dir"])
    launcher = parsed["launcher"]
    descriptor_path = evidence / f"descriptor-native-{launcher}.json"
    descriptor_bytes = descriptor_path.read_bytes()
    if publish is not None:
        verified_effective = verify_effective_native_config(
            effective,
            selected=selected,
            binding={"native_binding": config_binding, "selected_snapshot": snapshot},
        )
        binding = {
            **binding,
            "config_admission_ref": _publish_course_config(
                evidence,
                run_descriptor,
                _file_ref(descriptor_path.name, descriptor_bytes),
                snapshot,
                verified_effective,
                candidates,
            ),
        }
    descriptor_digest = hashlib.sha256(descriptor_bytes).hexdigest()
    receipt = json.dumps({"descriptor_sha256": descriptor_digest}, sort_keys=True).encode() + b"\n"
    _publish_record(evidence, receipt, {"owner_id": f"receipt-native-{launcher}", "sequence": 0})
    (evidence / f"receipt-native-{launcher}-child-000000.json").rename(
        evidence / f"receipt-native-{launcher}.json"
    )
    import mutmut.workers.isolation as isolation
    import mutmut.__main__ as mutmut_main
    from code_forge._mutation_native_compat import (
        _NativeCourseEvents,
        _seal_native_generation,
        observe_native_runner,
    )

    if publish is not None:
        binding["native_course_events"] = _NativeCourseEvents(
            evidence, run_descriptor, binding["config_admission_ref"]
        )
    original = isolation.get_mutant_runner
    saved = getattr(mutmut_main, "get_mutant_runner", None)
    original_registration = mutmut_main._register_mutant_result
    observed_runners = []

    def registered(result, data_by_name):
        returned = original_registration(result, data_by_name)
        matches = [runner for runner in observed_runners if runner.saw_driver_result(result)]
        if len(matches) != 1:
            raise ValueError("native registration has no uniquely observed wait")
        matches[0].record_driver_registration(result, data_by_name)
        return returned

    def wrapped(*args, **kwargs):
        evidence = parsed["run_dir"] if publish is not None else None
        if publish is not None and "generation_event_ref" not in binding:
            binding["generation_seal_ref"], binding["generation_event_ref"] = _seal_native_generation(
                root=root, run=run_descriptor, binding=binding
            )
        runner = observe_native_runner(original(*args, **kwargs), binding=binding, evidence=evidence)
        if publish is not None:
            observed_runners.append(runner)
        return runner

    isolation.get_mutant_runner = wrapped
    mutmut_main.get_mutant_runner = wrapped
    if publish is not None:
        mutmut_main._register_mutant_result = registered
    try:
        from mutmut.__main__ import cli

        return cli.main(args=list(tail), prog_name="mutmut", standalone_mode=True) or 0
    finally:
        isolation.get_mutant_runner = original
        mutmut_main._register_mutant_result = original_registration
        if saved is None:
            del mutmut_main.get_mutant_runner
        else:
            mutmut_main.get_mutant_runner = saved


def _run_baseline(*, descriptor, tail):
    """Delegate the unmutated tests to the installed pytest CLI."""
    import pytest

    parsed = json.loads(descriptor)
    if "roots" not in parsed:
        return int(pytest.main(list(tail)))

    from code_forge._mutation_native_compat import (
        _PytestCourseEvents,
        _baseline_contract,
        _declared_collection_matches,
        _file_ref,
        _publish_record,
        _read_baseline_descriptor,
        verify_baseline_launch_artifacts,
    )
    from code_forge._mutation_native_pytest import (
        NativeChildFixture,
        _InvocationJournal,
        _set_active_owner,
    )

    root = Path("/native-evidence")
    try:
        slot, run_ref = _read_baseline_descriptor(root, parsed)
        verify_baseline_launch_artifacts(parsed, root, slot)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        print(f"ordinary baseline refused: {exc}", file=sys.stderr)
        return 3
    contract = _baseline_contract(parsed)
    lease_name = f"lease-child-{slot:02d}.json"
    lease_path = root / lease_name
    if lease_path.is_symlink() or not lease_path.is_file():
        return 3
    registration = {
        **contract,
        "version": 1,
        "phase_kind": "baseline-child",
        "run_id": parsed["run_id"],
        "invocation_slot": slot,
        "run_dir": str(root),
        "outside_cwd": parsed["roots"]["outside"]["absolute_path"],
        "project_root": parsed["roots"]["project"]["absolute_path"],
        "expected_parent_producer_id": f"pytest-{slot:02d}",
        "child_producer_id": f"child-{slot:02d}",
        "producer_registry_ref": parsed["producer_registry_ref"],
        "pytest_producer_lease_ref": parsed["baseline_pytest_producer_lease_ref"],
        "child_producer_lease_ref": _file_ref(lease_name, lease_path.read_bytes()),
        "effective_ref": None,
        "run_descriptor_ref": run_ref,
    }
    course_events = _PytestCourseEvents(
        root,
        run={**parsed, "baseline_contract": contract},
        slot=slot,
        phase="baseline",
        lease_ref=registration["pytest_producer_lease_ref"],
        run_ref=run_ref,
        config_ref=None,
    )
    journal = _InvocationJournal(
        run_id=parsed["run_id"],
        slot=slot,
        lease_ref=registration["pytest_producer_lease_ref"],
        phase="baseline",
    )
    journal.course_events = course_events
    owner = NativeChildFixture(registration=registration, evidence=root, journal=journal)

    expected_nodes = tuple(entry["nodeid"] for entry in parsed["declaration"]["tests"])

    class BaselineChildPlugin:
        def __init__(self):
            self.collection = None
            self.deselected = []
            self.collect_only = None
            self.calls = []
            self.reports = []
            self.exitstatus = None
            self.overflow = False

        def pytest_sessionstart(self, session):
            registered = session.config.pluginmanager.is_registered(self)
            journal.admitted(registered)
            course_events.admitted(registered)

        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_collection_finish(self, session):
            yield
            if len(session.items) > 256:
                self.overflow = True
                pytest.exit("declared pytest collection exceeds limit", returncode=4)
            self.collection = [item.nodeid for item in session.items]
            self.collect_only = session.config.option.collectonly
            journal.collect(self.collection, self.deselected.copy(), self.collect_only)
            course_events.collect(self.collection, self.deselected, self.collect_only)
            if self.overflow or not _declared_collection_matches(self.collection, expected_nodes):
                pytest.exit("declared pytest collection mismatch", returncode=4)

        @pytest.hookimpl(tryfirst=True)
        def pytest_runtestloop(self, session):
            if [item.nodeid for item in session.items] != self.collection:
                pytest.exit("declared pytest collection changed after collection", returncode=4)

        def pytest_deselected(self, items):
            if len(self.deselected) + len(items) > 256:
                self.overflow = True
            else:
                self.deselected.extend(item.nodeid for item in items)

        def pytest_runtest_setup(self, item):
            _set_active_owner(owner if item.nodeid == contract["nodeid"] else None)

        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_runtest_call(self, item):
            course_events.open_call(item.nodeid)
            yield
            completion = (
                owner.requests.get(contract["request_id"]) if item.nodeid == contract["nodeid"] else None
            )
            if len(self.calls) >= 256:
                self.overflow = True
                return
            self.calls.append(
                {
                    "nodeid": item.nodeid,
                    "receipt_ref": completion["receipt_ref"] if completion is not None else None,
                }
            )
            journal.close_call(self.calls[-1])

        def pytest_runtest_teardown(self, item):
            _set_active_owner(None)

        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_runtest_makereport(self, item, call):
            outcome = yield
            course_events.report(outcome.get_result(), call, source_root=Path.cwd())

        def pytest_runtest_logreport(self, report):
            if len(self.reports) >= 768:
                self.overflow = True
                return
            self.reports.append(
                {"nodeid": report.nodeid, "when": report.when, "outcome": report.outcome}
            )
            journal.report(self.reports[-1])

        def pytest_sessionfinish(self, session, exitstatus):
            self.exitstatus = int(exitstatus)
            journal.close(self.exitstatus)
            course_events.close(self.exitstatus)

    plugin = BaselineChildPlugin()
    journal.start()
    course_events.start(tail, before=0, after=1)
    try:
        result = int(pytest.main(list(tail), plugins=[plugin]))
    except BaseException as exc:
        course_events.raised(exc)
        raise
    finally:
        _set_active_owner(None)
    journal.returned(result)
    course_events.returned(result)
    if result == 0:
        from code_forge._mutation_native_compat import (
            _CALL_READ_LIMIT,
            _baseline_invocation_matches,
            _concurrent_children,
        )

        completion = owner.requests.get(contract["request_id"])
        invocation = {
            "run_id": parsed["run_id"],
            "invocation_slot": slot,
            "pytest_lease_ref": registration["pytest_producer_lease_ref"],
            "phase": "baseline",
            "pytest_pid": os.getpid(),
            "collect_only": plugin.collect_only,
            "deselected": plugin.deselected,
            "events": journal.events,
            "collected": plugin.collection,
            "calls": plugin.calls,
            "reports": plugin.reports,
            "session_exitstatus": plugin.exitstatus,
            "pytest_return": result,
            **course_events.observation(),
        }
        if completion is None:
            print("baseline-child-receipt-missing", file=sys.stderr)
            return 3
        waited = {
            "request_id": contract["request_id"],
            "waited_child_pid": completion["producer_pid"],
            "wait_owner_pid": completion["observed_parent_pid"],
            "wait_returncode": 0,
        }
        extras = []
        for child in owner._completed[1:]:
            extra = {
                "request_id": contract["request_id"],
                "waited_child_pid": child["producer_pid"],
                "wait_owner_pid": child["observed_parent_pid"],
                "wait_returncode": child["returncode"],
                "receipt_ref": child["receipt_ref"],
            }
            extras.append((child["receipt_ref"], child["request_descriptor_ref"], extra))
        if (
            plugin.overflow
            or journal.overflow
            or not _baseline_invocation_matches(
                invocation,
                nodeid=contract["nodeid"],
                receipt_ref=completion["receipt_ref"],
                request_ref=completion["request_descriptor_ref"],
                waited=waited,
                extras=extras,
                concurrent=_concurrent_children(parsed["declaration"]),
            )
        ):
            print("baseline-child-receipt-missing", file=sys.stderr)
            return 3
        invocation_data = _json_bytes(invocation) + b"\n"
        if len(invocation_data) > _CALL_READ_LIMIT:
            print("baseline-invocation-receipt-too-large", file=sys.stderr)
            return 3
        invocation_owner = f"baseline-invocation-{slot:02d}"
        _publish_record(root, invocation_data, {"owner_id": invocation_owner, "sequence": 0})
        verified = {
            "run_id": parsed["run_id"],
            "invocation_slot": slot,
            "nodeid": contract["nodeid"],
            **waited,
            "receipt_ref": completion["receipt_ref"],
            "invocation_ref": _file_ref(f"{invocation_owner}-child-000000.json", invocation_data),
        }
        if extras:
            verified["sequential_waits"] = [extra for _, _, extra in extras]
        _publish_record(
            root,
            _json_bytes(verified) + b"\n",
            {"owner_id": f"baseline-verified-{slot:02d}", "sequence": 0},
        )
    return result


def _published(ref, root):
    """Read one relative artifact and check its published length and digest."""
    import hashlib

    name = ref.get("name") if isinstance(ref, dict) else None
    if not isinstance(name, str) or name.startswith("/") or ".." in PurePosixPath(name).parts:
        return None
    path = root / name
    if path.is_symlink() or not path.is_file():
        return None
    data = path.read_bytes()
    if len(data) != ref.get("bytes") or hashlib.sha256(data).hexdigest() != ref.get("sha256"):
        return None
    return json.loads(data)


def _descriptor_admitted(descriptor, phase):
    """Refuse a lease that was not reserved in this run's one registry."""
    import json

    try:
        parsed = json.loads(descriptor) if isinstance(descriptor, str) else None
    except ValueError:
        return False
    if not isinstance(parsed, dict) or parsed.get("phase_kind") != phase:
        return False
    if phase == "baseline" and "roots" in parsed:
        from code_forge._mutation_native_compat import _descriptor_shape, _json_bytes

        try:
            return bool(_descriptor_shape(parsed)) and _json_bytes(parsed).decode() == descriptor
        except (KeyError, TypeError, ValueError):
            return False
    if phase == "baseline" and (
        set(parsed)
        != {
            "version",
            "run_id",
            "launcher",
            "phase_kind",
            "run_dir",
            "producer_registry_ref",
            "baseline_pytest_producer_lease_ref",
            "attempt",
        }
        or type(parsed["attempt"]) is not int
        or not 0 <= parsed["attempt"] < 32
    ):
        return False
    root = Path(parsed["run_dir"]) if isinstance(parsed.get("run_dir"), str) else None
    if root is None:
        return False
    registry = _published(parsed.get("producer_registry_ref"), root)
    ref_key = (
        "baseline_pytest_producer_lease_ref" if phase == "baseline" else "native_producer_lease_ref"
    )
    lease = _published(parsed.get(ref_key), root)
    lease_name = parsed.get(ref_key, {}).get("name")
    if registry is None or lease is None:
        return False
    if phase == "native":
        launcher = parsed.get("launcher")
        log = root / f"issued-native-{launcher}.json"
        data = log.read_bytes() if log.is_file() and not log.is_symlink() else b""
        pin = root / f"issued-native-{launcher}-digest-child-000000.json"
        pinned = (
            pin.read_text(encoding="utf-8").strip() if pin.is_file() and not pin.is_symlink() else ""
        )
        issued = json.loads(data) if data and hashlib.sha256(data).hexdigest() == pinned else None
    else:
        issued_path = root / f"issued-pytest-{parsed.get('attempt'):02d}-child-000000.json"
        pin = root / f"issued-pytest-{parsed.get('attempt'):02d}-digest-child-000000.json"
        data = (
            issued_path.read_bytes() if issued_path.is_file() and not issued_path.is_symlink() else b""
        )
        pinned = (
            pin.read_text(encoding="utf-8").strip() if pin.is_file() and not pin.is_symlink() else ""
        )
        issued = json.loads(data) if data and hashlib.sha256(data).hexdigest() == pinned else None
    if issued is None:
        return False
    listed = parsed[ref_key] in registry.get("leases", [])
    same = (
        issued.get("lease") == lease_name and issued.get("launcher") == parsed.get("launcher")
        if phase == "native"
        else issued.get("slot") == lease.get("slot")
    )
    if phase == "native":
        frozen = (
            parsed.get("binding", {}).get("run_descriptor")
            if isinstance(parsed.get("binding"), dict)
            else None
        )
        if isinstance(frozen, dict):
            expected = json.dumps(frozen, sort_keys=True).encode() + b"\n"
            projected = root / f"descriptor-native-{parsed.get('launcher')}.json"
            actual = (
                projected.read_bytes() if projected.is_file() and not projected.is_symlink() else b""
            )
            if actual != expected:
                return False
    return bool(issued) and (
        same
        if phase == "native"
        else listed
        and issued.get("run_id") == registry.get("run_id")
        and issued.get("phase_kind") == phase
        and set(issued) == {"run_id", "phase_kind", "slot"}
        and same
    )


def _expected_descriptor(phase):
    """The descriptor the launcher issued for this run."""
    if "--issued" not in sys.argv:
        return {}
    import json

    return json.loads(sys.argv[sys.argv.index("--issued") + 1])


def main(argv=None, *, effective_ref=None):
    """Parse the frozen child argv. Anything else is refused."""
    argv = list(sys.argv if argv is None else argv)
    if len(argv) > 1 and argv[1] in ("baseline", "native"):
        if "--" not in argv:
            return 2
        tail = argv[argv.index("--") + 1 :]
        descriptor = argv[3] if len(argv) > 3 and argv[2] == "--descriptor" else None
        if not _descriptor_admitted(descriptor, argv[1]):
            return 2
        if argv[1] == "baseline":
            return _run_baseline(descriptor=descriptor, tail=tail)
        import json as _json

        admitted = _json.loads(descriptor)
        binding = admitted.get("binding", {})
        controlled = binding.get("controlled_input", {}) if isinstance(binding, dict) else {}
        legacy_controlled = controlled.get("proof_class") == "legacy-controlled-1.0"
        publish = (
            admitted.get("run_dir")
            if admitted.get("launcher") == "registered" or legacy_controlled
            else None
        )
        return _run_native(descriptor=descriptor, tail=tail, publish=publish)
    if len(argv) < 2 or argv[1] != "child":
        return 2
    if len(argv) < 6 or "--" not in argv:
        return 2
    if argv[2] != "--descriptor" or argv[4] != "--request":
        return 2
    terminator = argv.index("--")
    return _run_child_command(
        descriptor=argv[3],
        request_id=argv[5],
        tail=argv[terminator + 1 :],
        effective_ref=effective_ref,
    )


if __name__ == "__main__":
    raise SystemExit(main())
