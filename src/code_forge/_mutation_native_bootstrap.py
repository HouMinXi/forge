"""Child bootstrap. Parses the frozen argv and runs one child command.

The preimport check runs before exec. Native and baseline are separate entries
and neither is routed through the child command.
"""

import hashlib
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath

from code_forge._mutation_native_compat import _json_bytes, _readback_config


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
    if len(live) != 27 or live != frozen["fields"]:
        return False
    rebuilt = dict(frozen)
    rebuilt["fields"] = live
    return _snapshot_digest(rebuilt) == effective_ref["digest"]


def _install_child_config(effective_ref) -> bool:
    """Apply the declared overlay in this new interpreter before readback."""
    from code_forge._mutation_native_compat import (
        _SETTINGS,
        _native_configuration,
        apply_requested_native_config,
    )

    snapshot = effective_ref.get("snapshot")
    if not isinstance(snapshot, dict) or _snapshot_digest(snapshot) != effective_ref.get("digest"):
        return False
    fields = snapshot.get("fields")
    if not isinstance(fields, dict) or not _SETTINGS.keys() <= fields.keys():
        return False
    try:
        vendor = _native_configuration()
        apply_requested_native_config(
            vendor.config(), requested_settings={name: fields[name] for name in _SETTINGS}
        )
    except (OSError, ValueError):
        return False
    return _check_preimport(effective_ref)


def _child_request_admitted(descriptor, request_id, tail):
    """Validate the published request and its registry/lease chain before exec."""
    if (
        not isinstance(descriptor, str)
        or not isinstance(request_id, str)
        or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id) is None
    ):
        return None
    path = Path(descriptor)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        return None
    try:
        data = path.read_bytes()
        if len(data) > 262144:
            return None
        parsed = json.loads(data)
        if not isinstance(parsed, dict) or data != _json_bytes(parsed) + b"\n":
            return None
    except (OSError, ValueError, TypeError):
        return None
    expected = {
        "version",
        "phase_kind",
        "run_id",
        "nodeid",
        "request_id",
        "invocation_slot",
        "expected_parent_producer_id",
        "child_producer_id",
        "producer_registry_ref",
        "pytest_producer_lease_ref",
        "child_producer_lease_ref",
        "run_dir",
        "effective_ref",
        "child_argv",
    }
    if set(parsed) != expected or parsed.get("version") != 1 or parsed.get("phase_kind") != "child":
        return None
    if parsed.get("request_id") != request_id or parsed.get("child_argv") != list(tail):
        return None
    if re.fullmatch(r"[0-9a-f]{32}", parsed.get("run_id", "")) is None:
        return None
    if not isinstance(parsed.get("nodeid"), str) or not parsed["nodeid"]:
        return None
    slot = parsed.get("invocation_slot")
    if type(slot) is not int or not 0 <= slot <= 31:
        return None
    root_value = parsed.get("run_dir")
    if not isinstance(root_value, str):
        return None
    root = Path(root_value)
    if not root.is_absolute() or ".." in root.parts or root.is_symlink() or not root.is_dir():
        return None
    if path.parent != root or path.name != f"request-{request_id}-slot-{slot:02d}-child-000000.json":
        return None
    registry = _published(parsed.get("producer_registry_ref"), root)
    pytest_lease = _published(parsed.get("pytest_producer_lease_ref"), root)
    child_lease = _published(parsed.get("child_producer_lease_ref"), root)
    if (
        not isinstance(registry, dict)
        or not isinstance(pytest_lease, dict)
        or not isinstance(child_lease, dict)
    ):
        return None
    if registry.get("run_id") != parsed["run_id"]:
        return None
    listed = registry.get("leases", [])
    if (
        parsed["pytest_producer_lease_ref"] not in listed
        or parsed["child_producer_lease_ref"] not in listed
    ):
        return None
    if (
        pytest_lease.get("run_id") != parsed["run_id"]
        or pytest_lease.get("role") != "pytest"
        or pytest_lease.get("slot") != slot
        or pytest_lease.get("producer_id") != parsed.get("expected_parent_producer_id")
    ):
        return None
    if (
        child_lease.get("run_id") != parsed["run_id"]
        or child_lease.get("role") != "child"
        or child_lease.get("slot") != slot
        or child_lease.get("producer_id") != parsed.get("child_producer_id")
        or child_lease.get("owner_producer_id") != pytest_lease.get("producer_id")
        or child_lease.get("allowed_kinds") != ["child-complete"]
        or child_lease.get("max_events") != 1
    ):
        return None
    return parsed if isinstance(parsed.get("effective_ref"), dict) else None


def _run_child_command(*, descriptor, request_id, tail, effective_ref):
    """Run the target code only after request and frozen snapshot admission."""
    admitted = _child_request_admitted(descriptor, request_id, tail)
    if admitted is None:
        return 2
    admitted_ref = admitted["effective_ref"]
    if effective_ref is not None and effective_ref != admitted_ref:
        return 3
    if not _install_child_config(admitted_ref):
        return 3
    if not tail or tail[0] != "-c" or len(tail) < 2:
        return 2
    code, args = tail[1], tail[2:]
    namespace = {"__name__": "__main__", "__spec__": None, "__package__": None}
    saved_argv = sys.argv
    saved_path = sys.path[0]
    sys.argv = ["-c", *args]
    sys.path[0] = ""
    try:
        exec(compile(code, "<child>", "exec"), namespace)  # noqa: S102 - run the admitted child command
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1
    finally:
        sys.argv = saved_argv
        sys.path[0] = saved_path
    from code_forge._mutation_native_compat import (
        _child_native_hits,
        _file_ref,
        finalize_child_record,
    )

    native_hits = _child_native_hits(namespace)
    descriptor_path = Path(descriptor)
    runtime = {
        "request": admitted,
        "request_descriptor_ref": _file_ref(descriptor_path.name, descriptor_path.read_bytes()),
        "producer_pid": os.getpid(),
        "producer_ppid": os.getppid(),
        "hits": native_hits,
        "value": namespace.get("value"),
        "outcome": "returned",
        "exception_type": None,
    }
    outcome = {
        "returncode": 0,
        "effective_ref": admitted_ref,
        "evidence_dir": Path(admitted["run_dir"]),
        "owner_id": f"child-complete-{admitted['child_producer_id']}",
        "sequence": 0,
    }
    try:
        finalize_child_record(runtime=runtime, outcome=outcome)
    except (OSError, ValueError):
        return 3
    return 0


def _run_native(*, descriptor, tail, publish=None):
    """Delegate one native course to the installed mutmut CLI."""
    import json
    from pathlib import Path
    from code_forge._mutation_native_compat import (
        apply_requested_native_config,
        select_requested_native_config,
        verify_native_launch_artifacts,
    )

    parsed = json.loads(descriptor)
    binding = parsed["binding"]
    config_binding = {key: binding[key] for key in ("native_exec_raw", "run_descriptor")}
    run_descriptor = binding["run_descriptor"]
    try:
        verify_native_launch_artifacts(run_descriptor, Path(parsed["run_dir"]))
    except (OSError, ValueError) as exc:
        print(f"native artifact admission refused: {exc}", file=sys.stderr)
        return 3
    root = Path(run_descriptor["roots"]["project"]["absolute_path"])
    selected, _snapshot, _candidates = select_requested_native_config(
        project_root=root, binding=config_binding
    )
    if binding["run_descriptor"]["launcher"] == "registered":
        declared = binding["run_descriptor"]["declaration"]["tests"]
        target = next(entry for entry in declared if entry["role"] == "target")
        selected_nodes = ["/input/" + entry["nodeid"] for entry in declared]
        if selected.source_paths != [Path(target["target_source"])]:
            print(
                "config-mismatch: selected registered source differs from declaration", file=sys.stderr
            )
            return 3
        if selected.pytest_add_cli_args_test_selection != selected_nodes:
            print("config-mismatch: selected registered tests differ from declaration", file=sys.stderr)
            return 3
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
    descriptor_digest = hashlib.sha256(descriptor_bytes).hexdigest()
    receipt = json.dumps({"descriptor_sha256": descriptor_digest}, sort_keys=True).encode() + b"\n"
    _publish_record(evidence, receipt, {"owner_id": f"receipt-native-{launcher}", "sequence": 0})
    (evidence / f"receipt-native-{launcher}-child-000000.json").rename(
        evidence / f"receipt-native-{launcher}.json"
    )
    import mutmut.workers.isolation as isolation
    import mutmut.__main__ as mutmut_main
    from code_forge._mutation_native_compat import observe_native_runner

    original = isolation.get_mutant_runner
    saved = getattr(mutmut_main, "get_mutant_runner", None)

    def wrapped(*args, **kwargs):
        evidence = parsed["run_dir"] if publish is not None else None
        return observe_native_runner(original(*args, **kwargs), binding=binding, evidence=evidence)

    isolation.get_mutant_runner = wrapped
    mutmut_main.get_mutant_runner = wrapped
    try:
        from mutmut.__main__ import cli

        return cli.main(args=list(tail), prog_name="mutmut", standalone_mode=True) or 0
    finally:
        isolation.get_mutant_runner = original
        if saved is None:
            del mutmut_main.get_mutant_runner
        else:
            mutmut_main.get_mutant_runner = saved


def _run_baseline(*, descriptor, tail):
    """Delegate the unmutated tests to the installed pytest CLI."""
    import pytest

    return int(pytest.main(list(tail)))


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
        pinned = pin.read_text().strip() if pin.is_file() and not pin.is_symlink() else ""
        issued = json.loads(data) if data and hashlib.sha256(data).hexdigest() == pinned else None
    else:
        issued_path = root / f"issued-pytest-{parsed.get('attempt'):02d}-child-000000.json"
        pin = root / f"issued-pytest-{parsed.get('attempt'):02d}-digest-child-000000.json"
        data = (
            issued_path.read_bytes() if issued_path.is_file() and not issued_path.is_symlink() else b""
        )
        pinned = pin.read_text().strip() if pin.is_file() and not pin.is_symlink() else ""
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
