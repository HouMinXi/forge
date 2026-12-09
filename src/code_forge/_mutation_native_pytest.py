"""Pytest fixture seam for one waited native child.

The fixture does not launch or wait itself. The owning test creates the Popen,
waits for it, and passes that same object back. complete_child reads the
receipt the child wrote. It does not accept a caller-supplied hit list.
"""

import contextvars
import copy
import json
from pathlib import Path
import os
import subprocess
import sys

OWNER = None
_ACTIVE_OWNER = contextvars.ContextVar("forge_native_child_owner", default=None)


def _set_active_owner(owner):
    """Set the owner for the current pytest node only."""
    _ACTIVE_OWNER.set(owner)


def record_trampoline_hit(hit):
    from mutmut.stats import record_trampoline_hit as record_native_hit

    return record_native_hit(hit)


def is_baseline_child_request():
    owner = _ACTIVE_OWNER.get()
    return owner is not None and owner._registration["phase_kind"] == "baseline-child"


def has_active_child_request():
    """Tell the fixture whether this is a registered native invocation."""
    return _ACTIVE_OWNER.get() is not None


def child_command(request_label, *, code=None, script=None, target_args=None):
    """Use the owner established from the current validated node registration."""
    owner = _ACTIVE_OWNER.get()
    if owner is None:
        raise ValueError("request-mismatch")
    return owner.child_command(request_label, code=code, script=script, target_args=target_args)


def complete_child(request_label, *, process, receipt_path=None):
    """Consume one child receipt only after the same Popen has been waited."""
    owner = _ACTIVE_OWNER.get()
    if owner is None:
        raise ValueError("request-mismatch")
    return owner.complete_child(request_label, process=process, receipt_path=receipt_path)


_MAX_INVOCATION_EVENTS = 96


class _InvocationJournal:
    """A bounded record of actual pytest hook order, sealed after pytest returns."""

    def __init__(self, *, run_id, slot, lease_ref, phase):
        self.identity = {
            "run_id": run_id,
            "slot": slot,
            "phase": phase,
            "lease_ref": lease_ref,
            "producer_pid": os.getpid(),
        }
        self.events = []
        self.course_events = None
        self.overflow = False
        self.hit_delivery_failed = False
        self.collection = None
        self.calls = []
        self.reports = []
        self.closed = None
        self.finish = None
        self.requests = []
        self.consumed = []

    def append(self, kind, payload):
        sequence = len(self.events)
        if sequence >= _MAX_INVOCATION_EVENTS:
            self.overflow = True
            return None
        self.events.append({**self.identity, "kind": kind, "sequence": sequence, "payload": payload})
        return sequence

    def start(self):
        self.append("pytest-start", {})

    def admitted(self, admitted):
        self.append("plugin-admitted", {"registered": admitted})

    def collect(self, selected, deselected, collect_only):
        self.collection = self.append(
            "collection-complete",
            {"selected": selected, "deselected": deselected, "collect_only": collect_only},
        )

    def request(self, *, label, nodeid, ref):
        if self.course_events is not None:
            self.course_events.request(label=label, nodeid=nodeid, ref=ref)
        self.requests.append(
            self.append(
                "request-registered",
                {"request_id": label, "nodeid": nodeid, "request_descriptor_ref": ref},
            )
        )

    def consume(self, observation, *, child_ref=None):
        if len(self.events) >= _MAX_INVOCATION_EVENTS:
            self.overflow = True
            raise ValueError("limit-exceeded: pytest wait journal is full")
        if self.course_events is not None:
            self.course_events.consume(observation, child_ref)
        self.consumed.append(self.append("request-consumed", observation))

    def close_call(self, call):
        if self.course_events is not None:
            self.course_events.close_call(call)
        self.calls.append(
            self.append(
                "call-closed",
                {
                    "call": call,
                    "collection": self.collection,
                    "registered": self.requests.copy(),
                    "consumed": self.consumed.copy(),
                    "last_sequence": len(self.events) - 1,
                },
            )
        )

        self.requests.clear()
        self.consumed.clear()

    def report(self, report):
        self.reports.append(self.append("test-phase-report", report))

    def close(self, exitstatus):
        self.closed = self.append(
            "invocation-closed",
            {
                "collection": self.collection,
                "calls": self.calls.copy(),
                "reports": self.reports.copy(),
                "last_sequence": len(self.events) - 1,
            },
        )
        self.finish = self.append("pytest-finish", {"exitstatus": exitstatus, "closed": self.closed})

    def returned(self, result):
        self.append("pytest-return", {"return_code": result, "finish": self.finish})


def _invocation_events_match(invocation, *, request=None, wait=None, concurrent=False):
    """Independently replay the hooks against the verified invocation projection."""
    from code_forge._mutation_native_compat import _typed_equal

    events = invocation.get("events")
    collect_only = invocation.get("collect_only")
    deselected = invocation.get("deselected")
    if (
        not isinstance(events, list)
        or len(events) > _MAX_INVOCATION_EVENTS
        or type(collect_only) is not bool
        or not isinstance(deselected, list)
        or any(type(node) is not str for node in deselected)
        or len(set(deselected)) != len(deselected)
        or set(deselected).intersection(invocation["collected"])
    ):
        return False
    if type(invocation.get("pytest_pid")) is not int or invocation["pytest_pid"] <= 0:
        return False
    if collect_only != (invocation.get("phase") == "list-all"):
        return False

    def event(kind, payload):
        index = len(expected)
        expected.append(
            {
                "run_id": invocation["run_id"],
                "slot": invocation["invocation_slot"],
                "phase": invocation["phase"],
                "lease_ref": invocation["pytest_lease_ref"],
                "producer_pid": invocation["pytest_pid"],
                "kind": kind,
                "sequence": index,
                "payload": payload,
            }
        )
        return index

    expected = []
    event("pytest-start", {})
    event("plugin-admitted", {"registered": True})
    collection = event(
        "collection-complete",
        {
            "selected": invocation["collected"],
            "deselected": deselected,
            "collect_only": collect_only,
        },
    )
    calls = iter(invocation["calls"])
    call_refs = []
    report_refs = []
    for report in invocation["reports"]:
        if report["when"] == "call":
            call = next(calls, None)
            if call is None or call["nodeid"] != report["nodeid"]:
                return False
            registered, consumed = [], []
            if call["receipt_ref"] is not None:
                if request is None or wait is None:
                    return False
                if concurrent:
                    if (
                        not isinstance(request, list)
                        or not isinstance(wait, list)
                        or (len(request) != 2 or len(wait) != 2)
                    ):
                        return False
                    registered.extend(event("request-registered", req) for req in request)
                    consumed.extend(event("request-consumed", waited) for waited in wait)
                else:
                    pairs = (
                        zip(request, wait, strict=True)
                        if isinstance(request, list)
                        else [(request, wait)]
                    )
                    for req, waited in pairs:
                        registered.append(event("request-registered", req))
                        consumed.append(event("request-consumed", waited))
            call_refs.append(
                event(
                    "call-closed",
                    {
                        "call": call,
                        "collection": collection,
                        "registered": registered,
                        "consumed": consumed,
                        "last_sequence": len(expected) - 1,
                    },
                )
            )
        report_refs.append(event("test-phase-report", report))
    if next(calls, None) is not None:
        return False
    closed = event(
        "invocation-closed",
        {
            "collection": collection,
            "calls": call_refs,
            "reports": report_refs,
            "last_sequence": len(expected) - 1,
        },
    )
    finish = event("pytest-finish", {"exitstatus": invocation["session_exitstatus"], "closed": closed})
    event("pytest-return", {"return_code": invocation["pytest_return"], "finish": finish})
    return _typed_equal(events, expected)


class NativeChildFixture:
    """One request and its actual waited child."""

    def __init__(self, *, registration=None, evidence=None, journal=None):
        self.requests = {}
        self.pending = {}
        self._registration = copy.deepcopy(registration)
        self._evidence = evidence
        self._journal = journal
        self._issued = []
        self._validated_for_delivery = False
        self._hit_delivery_failed = False
        self._completed = []
        events = journal.course_events if journal else None
        self._child_count = events.child_count if events else 1
        self._concurrent = events.concurrent if events else False

    def _require_matching_child_result(self, record):
        from code_forge._mutation_native_compat import _typed_equal

        if any(
            not _typed_equal(prior[field], record[field])
            for prior in self._completed
            for field in ("value", "outcome", "hits")
        ):
            raise ValueError("child-pair-results-differ")

    def _commit_completion(self, request_label, record):
        # The fixture returns records to callers; retain the validated values.
        self._completed.append(copy.deepcopy(record))
        if len(self._completed) == self._child_count:
            self.requests[request_label] = self._completed[0]

    def register(self, request_label, *, process, receipt_path):
        """Record the child this request is waiting for. Does not forward."""
        if request_label in self.requests:
            raise ValueError("request-consumed")
        if request_label in self.pending:
            raise ValueError("request-registered")
        self.pending[request_label] = {"process": process, "receipt_path": receipt_path}

    def publish_request(self, path, request_label, *, process, receipt_path):
        """Write the waited child so the stats process can read the same request."""
        path.write_text(
            json.dumps(
                {
                    "request": request_label,
                    "pid": process.pid,
                    "returncode": process.returncode,
                    "receipt": str(receipt_path),
                }
            ),
            encoding="utf-8",
        )

    def load_request(self, path):
        """Read one published request. A second label is a different request."""
        record = json.loads(Path(path).read_text(encoding="utf-8"))
        return record["request"], record

    def child_command(self, request_label, *, code=None, script=None, target_args=None):
        """Publish this node's request before returning its Forge bootstrap argv."""
        if (
            not isinstance(self._registration, dict)
            or self._evidence is None
            or request_label != self._registration.get("request_id")
        ):
            raise ValueError("request-mismatch")
        if (code is None) == (script is None):
            raise TypeError("choose either inline child code or the declared test script")
        if code is not None and (type(code) is not str or not code):
            raise TypeError("child code must be a non-empty string")
        if script is not None and (type(script) is not str or not script.startswith("/")):
            raise TypeError("child script must be an absolute path string")
        args = list(target_args or [])
        if any(type(arg) is not str for arg in args):
            raise TypeError("child arguments must be strings")
        from code_forge._mutation_native_compat import (
            _baseline_request_wire,
            _check_generation_seal,
            _child_producer,
            _decode_baseline_request,
            _decode_native_request,
            _dispatch_inventory_projection,
            _file_ref,
            _json_bytes,
            _native_request_wire,
            _publish_record,
            _read_course_ref,
            _request_artifact_name,
            _require_empty_sandbox_outside,
            _typed_equal,
            bind_generated_inventory,
        )

        descriptor = copy.deepcopy(self._registration)
        _require_empty_sandbox_outside(descriptor["outside_cwd"])
        if self._journal is not None and self._journal.course_events is not None:
            self._journal.course_events.require_open_request(descriptor["nodeid"], pending=False)
        if descriptor["phase_kind"] == "baseline-child":
            descriptor["native_mode"] = ""
            descriptor["generation"] = None
        else:
            from mutmut.mutation.trampoline import get_mutant_under_test

            descriptor["native_mode"] = get_mutant_under_test()
            if type(descriptor["native_mode"]) is not str:
                raise ValueError("native-mode-mismatch")
            native_root = Path(descriptor["project_root"])
            inventory = bind_generated_inventory(descriptor, native_root=native_root)["inventory"]
            descriptor["generation"] = _dispatch_inventory_projection(inventory)
            seal = _check_generation_seal(
                Path(self._evidence), descriptor, descriptor["generation_seal_ref"]
            )
        tail = ["-c", code, *args] if script is None else [script, *args]
        evidence = Path(self._evidence)
        slot = descriptor["invocation_slot"]
        ordinal = len(self._issued)
        if ordinal >= self._child_count or (not self._concurrent and ordinal != len(self._completed)):
            raise ValueError("request-not-available")
        filename = _request_artifact_name(request_label, slot, ordinal)
        owner_id = filename.removesuffix("-child-000000.json")
        descriptor_path = evidence / filename
        if ordinal:
            child_id = _child_producer(slot, ordinal)
            registry = _read_course_ref(evidence, descriptor["producer_registry_ref"], canonical=False)
            [child_ref] = [ref for ref in registry["leases"] if ref["name"] == f"lease-{child_id}.json"]
            descriptor.update(child_producer_id=child_id, child_producer_lease_ref=child_ref)
        if descriptor["phase_kind"] == "baseline-child":
            run_ref = descriptor["run_descriptor_ref"]
            run = _read_course_ref(evidence, run_ref, cap=524288)
            wire = _baseline_request_wire(
                run, run_ref, slot, descriptor["child_producer_lease_ref"], tail
            )
            descriptor = _decode_baseline_request(evidence, wire, name=descriptor_path.name)
        else:
            config_ref = descriptor["config_admission_ref"]
            admission = _read_course_ref(evidence, config_ref, name="config-admitted-child-000000.json")
            run_ref = admission["run_descriptor_ref"]
            run = _read_course_ref(evidence, run_ref, canonical=False, cap=524288)
            wire = _native_request_wire(
                run,
                run_ref,
                slot,
                descriptor["child_producer_lease_ref"],
                tail,
                config_ref=config_ref,
                generation_ref=descriptor["generation_seal_ref"],
                seal=seal,
                mode=descriptor["native_mode"],
            )
            bound = _decode_native_request(evidence, wire, name=descriptor_path.name)
            differing = [
                key for key, value in descriptor.items() if not _typed_equal(bound.get(key), value)
            ]
            if differing:
                raise ValueError(f"request-mismatch: {', '.join(differing)}")
            descriptor = bound
        payload = _json_bytes(wire) + b"\n"
        _publish_record(evidence, payload, {"owner_id": owner_id, "sequence": 0})
        argv = [
            sys.executable,
            "-B",
            str(Path(__file__).with_name("_mutation_native_bootstrap.py").resolve(strict=True)),
            "child",
            "--descriptor",
            str(descriptor_path),
            "--request",
            request_label,
            "--",
            *tail,
        ]
        descriptor_ref = _file_ref(descriptor_path.name, payload)
        if self._journal is not None:
            self._journal.request(label=request_label, nodeid=descriptor["nodeid"], ref=descriptor_ref)
        self._issued.append((list(argv), descriptor, descriptor_ref))
        return argv

    def complete_child(self, request_label, *, process, receipt_path=None):
        if not isinstance(process, subprocess.Popen):
            raise ValueError("wait evidence must be the actual Popen")  # noqa: TRY004 - invalid wait evidence
        if type(process.returncode) is not int:
            raise ValueError("child has not been waited")
        if not isinstance(process.pid, int) or process.pid <= 0:
            raise ValueError("child pid is not positive")
        ordinal = len(self._completed)
        if not isinstance(self._registration, dict) or request_label != self._registration.get(
            "request_id"
        ):
            raise ValueError("request-mismatch")
        if self._hit_delivery_failed:
            raise ValueError("child-hit-delivery-failed")
        if request_label in self.requests:
            raise ValueError("request-consumed")
        if ordinal >= len(self._issued):
            raise ValueError("request-mismatch")
        argv, descriptor, descriptor_ref = self._issued[ordinal]
        if list(process.args) != argv:
            raise ValueError("request-mismatch")
        if self._journal is not None and self._journal.course_events is not None:
            self._journal.course_events.require_open_request(self._registration["nodeid"], pending=True)
        self._validated_for_delivery = False
        try:
            return self._complete_waited_child(
                request_label, process, receipt_path, descriptor, descriptor_ref
            )
        except (KeyError, OSError, TypeError, ValueError) as exc:
            if (
                self._journal is not None
                and self._journal.course_events is not None
                and not self._validated_for_delivery
                and request_label not in self.requests
            ):
                try:
                    self._record_wait(
                        request_label, process, {"receipt_ref": None}, "rejected", [], None
                    )
                except (OSError, ValueError):
                    exc.add_note("Forge could not publish the rejected wait event.")
            raise

    def _complete_waited_child(self, request_label, process, receipt_path, descriptor, descriptor_ref):
        producer_id = descriptor["child_producer_id"]
        path = Path(self._evidence) / f"child-complete-{producer_id}-child-000000.json"
        if receipt_path is not None and Path(receipt_path) != path:
            raise ValueError("receipt-mismatch")
        if path.is_symlink() or not path.is_file():
            raise ValueError("receipt-missing")
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("receipt-mismatch")
        from code_forge._mutation_native_compat import (
            _check_generation_seal,
            _file_ref,
            _json_bytes,
            _observe_course_config,
            _publish_record,
            _validate_dispatch_observations,
            _verify_child_event,
            validate_child_record,
        )

        try:
            receipt = json.loads(raw)
            if not isinstance(receipt, dict) or raw != _json_bytes(receipt) + b"\n":
                raise ValueError("receipt-mismatch")
        except (ValueError, TypeError) as exc:
            raise ValueError("receipt-mismatch") from exc
        from code_forge._mutation_native_compat import (
            _decode_baseline_request,
            _decode_native_request,
            _read_course_ref,
            _typed_equal,
        )

        root = Path(self._evidence)
        decode = (
            _decode_baseline_request
            if descriptor["phase_kind"] == "baseline-child"
            else _decode_native_request
        )
        bound = decode(
            root,
            _read_course_ref(root, descriptor_ref),
            name=descriptor_ref["name"],
        )
        if not _typed_equal(bound, descriptor):
            raise ValueError("request-mismatch")
        event_ref = _verify_child_event(Path(self._evidence), descriptor, receipt)
        if descriptor["phase_kind"] == "baseline-child":
            record = self._complete_baseline_child(
                request_label, process, path, raw, receipt, descriptor, descriptor_ref
            )
            self._require_matching_child_result(record)
            self._record_wait(request_label, process, record, "validated-no-stats", [], event_ref)
            self._commit_completion(request_label, record)
            return record
        expected_keys = {
            "version",
            "kind",
            "run_id",
            "invocation_slot",
            "request_id",
            "nodeid",
            "producer_id",
            "producer_pid",
            "producer_ppid",
            "request_descriptor_ref",
            "requested_settings_digest",
            "observed_selector",
            "observed_native_mode_pre_import",
            "observed_native_mode_at_completion",
            "bootstrap_complete",
            "native_mode_checks",
            "body_entries",
            "observed_cwd",
            "observed_alias",
            "pythonpath_present",
            "dependency_depth",
            "observed_parent_pid",
            "config_readback",
            "config_admission_ref",
            "effective_config_digest",
            "hits",
            "value",
            "outcome",
            "exception_type",
            "returncode",
        }
        if (
            set(receipt) != expected_keys
            or receipt.get("version") != 1
            or receipt.get("kind") != "child-complete"
        ):
            raise ValueError("receipt-mismatch")
        request = dict(self._registration)
        request.update(
            child_producer_id=descriptor["child_producer_id"],
            child_producer_lease_ref=descriptor["child_producer_lease_ref"],
        )
        from mutmut.mutation.trampoline import get_mutant_under_test

        request["selector"] = get_mutant_under_test()
        binding = {"producer_registry_ref": self._registration["producer_registry_ref"]}
        native_mode = descriptor.get("native_mode")
        if (
            type(native_mode) is not str
            or request["selector"] != native_mode
            or receipt.get("observed_native_mode_pre_import") != native_mode
            or receipt.get("observed_native_mode_at_completion") != native_mode
            or receipt.get("observed_parent_pid") != os.getpid()
            or receipt.get("bootstrap_complete") is not True
            or receipt.get("observed_cwd") != descriptor["outside_cwd"]
            or type(receipt.get("pythonpath_present")) is not bool
            or receipt.get("dependency_depth") != "-1"
        ):
            raise ValueError("receipt-mismatch")
        validation = validate_child_record(
            receipt,
            request=request,
            binding=binding,
            wait_returncode=process.returncode,
            waited_child_pid=process.pid,
            wait_owner_pid=os.getpid(),
        )
        forced_fail = native_mode == "fail"
        outcome_ok = (
            receipt.get("outcome") == "forced-fail"
            and receipt.get("exception_type") == "MutmutProgrammaticFailException"
            and receipt.get("value") is None
            and process.returncode == 1
            if forced_fail
            else receipt.get("outcome") == "returned"
            and receipt.get("exception_type") is None
            and type(receipt.get("value")) is int
            and process.returncode == 0
        )
        if (
            receipt.get("run_id") != self._registration["run_id"]
            or receipt.get("invocation_slot") != self._registration["invocation_slot"]
            or receipt.get("request_id") != request_label
            or receipt.get("nodeid") != self._registration["nodeid"]
            or receipt.get("producer_id") != producer_id
            or receipt.get("producer_pid") != process.pid
            or receipt.get("producer_ppid") != os.getpid()
            or receipt.get("request_descriptor_ref") != descriptor_ref
            or receipt.get("requested_settings_digest")
            != self._registration["requested_settings_digest"]
            or receipt.get("config_readback")
            != self._registration["effective_ref"]["snapshot"]["fields"]
            or not outcome_ok
        ):
            raise ValueError("receipt-mismatch")
        _check_generation_seal(Path(self._evidence), descriptor, descriptor["generation_seal_ref"])
        if receipt["config_admission_ref"] != descriptor["config_admission_ref"] or receipt[
            "effective_config_digest"
        ] != _observe_course_config(descriptor):
            raise ValueError("config-mismatch")
        _validate_dispatch_observations(receipt, descriptor)
        self._require_matching_child_result(receipt)
        # Once publication starts, an error may leave a partial record. Do not
        # write a conflicting rejected wait or expose its hit to mutmut.
        self._validated_for_delivery = True
        hits = receipt["hits"]
        to_deliver = hits if len(self._completed) + 1 == self._child_count else []
        record = {
            "run_id": self._registration["run_id"],
            "invocation_slot": self._registration["invocation_slot"],
            "request_id": request_label,
            "producer_id": producer_id,
            "pid": process.pid,
            "returncode": process.returncode,
            "owner_pid": os.getpid(),
            "hits": hits.copy(),
            "recorder_calls": len(to_deliver),
            "body_entries": receipt["body_entries"],
            "native_mode_checks": receipt["native_mode_checks"],
            "value": receipt["value"],
            "outcome": receipt["outcome"],
            "exception_type": receipt["exception_type"],
            "receipt_ref": _file_ref(path.name, raw),
            "request_descriptor_ref": descriptor_ref,
            "requested_settings_digest": receipt["requested_settings_digest"],
            "config_admission_ref": receipt["config_admission_ref"],
            "effective_config_digest": receipt["effective_config_digest"],
            "validation": validation,
        }
        waited_record = {
            **record,
            "version": 1,
            "kind": "request-consumed",
            "nodeid": self._registration["nodeid"],
            "generation_seal_ref": descriptor["generation_seal_ref"],
        }
        _publish_record(
            Path(self._evidence),
            _json_bytes(waited_record) + b"\n",
            {"owner_id": f"request-consumed-{producer_id}", "sequence": 0},
        )
        self._record_wait(
            request_label,
            process,
            record,
            "merged" if native_mode == "stats" and to_deliver else "validated-no-stats",
            to_deliver,
            event_ref,
        )
        try:
            for hit in to_deliver:
                record_trampoline_hit(hit)
        except BaseException:
            # It may already have updated mutmut's in-memory stats. Invalidate
            # the invocation even if the owning test catches the exception.
            self._hit_delivery_failed = True
            if self._journal is not None:
                self._journal.hit_delivery_failed = True
            raise
        self._commit_completion(request_label, record)
        return record

    def _record_wait(self, label, process, record, state, hits, event_ref):
        if self._journal is not None:
            self._journal.consume(
                {
                    "request_id": label,
                    "nodeid": self._registration["nodeid"],
                    "completion_ref": record["receipt_ref"],
                    "wait_returncode": process.returncode,
                    "waited_child_pid": process.pid,
                    "wait_owner_pid": os.getpid(),
                    "state": state,
                    "merged_hits": hits.copy(),
                },
                child_ref=event_ref,
            )

    def _complete_baseline_child(
        self, request_label, process, path, raw, receipt, descriptor, descriptor_ref
    ):
        """Match a completed original execution and its actual wait to the request."""
        import ast
        import hashlib
        from pathlib import PurePosixPath

        from code_forge._mutation_native_compat import _baseline_function, _file_ref, _typed_equal

        d = descriptor
        root = Path(d["project_root"])
        relative = d["target_source"]
        source = root / relative
        if source.resolve(strict=True) != source or not source.is_file():
            raise ValueError("baseline-source-mismatch")
        raw_source = source.read_bytes()
        if hashlib.sha256(raw_source).hexdigest() != d["target_sha256"]:
            raise ValueError("baseline-source-mismatch")
        tree = ast.parse(raw_source)
        function = _baseline_function(tree, main_target=d.get("main_target", False))
        expected = {
            "version": 1,
            "kind": "child-complete",
            "phase_kind": "baseline",
            **{
                key: d[key]
                for key in (
                    "run_id",
                    "invocation_slot",
                    "nodeid",
                    "request_id",
                    "requested_settings_digest",
                )
            },
            "producer_id": d["child_producer_id"],
            "producer_pid": process.pid,
            "producer_ppid": os.getpid(),
            "observed_parent_pid": os.getpid(),
            "request_descriptor_ref": descriptor_ref,
            "observed_cwd": d["outside_cwd"],
            "dependency_depth": None,
            "observed_alias": d["import_alias"],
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
                    "source_sha256": d["target_sha256"],
                    "first_line": function.lineno,
                    "role": "original",
                }
            ],
            "value": receipt.get("value"),
            "outcome": "returned",
            "exception_type": None,
            "bootstrap_complete": True,
            "returncode": 0,
        }
        observed = dict(receipt)
        if (
            process.returncode != 0
            or type(receipt.get("value")) is not int
            or type(observed.pop("pythonpath_present", None)) is not bool
            or not _typed_equal(observed, expected)
        ):
            raise ValueError("baseline-child-receipt-mismatch")
        result = {**receipt, "receipt_ref": _file_ref(path.name, raw), "recorder_calls": 0}
        return result

    def read_completion(self, request_label):
        """Return the stored record. Reading it again does not complete it."""
        return dict(self.requests[request_label])
