"""Draft LD paired diagnostic. This node is not an authorization or full qualification."""

from configparser import ConfigParser
import hashlib
import io
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys

import pytest


def _assert_native_child_provenance(root, launcher, *, tamper_root=None):
    from code_forge._mutation_native_compat import (
        _candidate_ref,
        _decode_native_request,
        _file_ref,
        _json_bytes,
        _load_course_config,
        _read_baseline_descriptor,
        _verify_native_child_course,
    )

    descriptor = json.loads((root / f"descriptor-native-{launcher}.json").read_bytes())
    verified = _verify_native_child_course(descriptor=descriptor, evidence_root=root)
    assert verified["status"] == "native-child-provenance-verified"
    assert verified["key"] == "subject.x_canonical__mutmut_1"
    verdict_name = "child-departure-reconciled-child-000000.json"
    closure = json.loads((root / verdict_name).read_bytes())
    assert closure["kind"] == "child-departure-reconciled"
    assert closure["launcher"] == launcher and closure["run_id"] == descriptor["run_id"]
    expected_baseline = [0] if launcher == "registered" else [0, 1, 2]
    assert closure["baseline_slots"] == expected_baseline
    final = _read(root / "event-outer-000000.json")
    assert (final["kind"], final["producer_id"], final["sequence"]) == ("course-verdict", "outer", 0)
    assert final["payload"]["accepted"] is True
    assert final["payload"]["reason_code"] == "complete"
    for key in ("terminal_meta_ref", "stats_ref", "owner_cleanup_ref", "unused_producer_lease_refs"):
        assert final["payload"][key] == closure[key]
    terminal = [_read(root / ref["name"]) for ref in final["payload"]["required_refs"]]
    assert sum(row.get("kind") == "pytest-return" for row in terminal) == 4 + len(expected_baseline)
    assert sum(row.get("kind") == "pytest-finish" for row in terminal) == 4 + len(expected_baseline)
    assert all(row.get("kind") != "course-verdict" for row in terminal)

    assert len(closure["record_refs"]) >= 62 + 12 * len(expected_baseline)
    for ref in closure["record_refs"]:
        assert _file_ref(ref["name"], (root / ref["name"]).read_bytes()) == ref
    invocations = [
        _read(root / ref["name"])
        for ref in closure["record_refs"]
        if ref["name"].startswith("native-invocation-")
    ]
    assert len(invocations) == 4
    assert {row["phase"]: row["pytest_return"] for row in invocations} == {
        "stats": 0,
        "clean": 0,
        "fail": 1,
        "scheduled": 1,
    }
    assert len({row["invocation_slot"] for row in invocations}) == 4
    assert closure["accepted"] is True
    assert len(closure["unused_producer_lease_refs"]) == 66 - 2 - 2 * (4 + len(expected_baseline))
    event_refs = [ref for ref in closure["record_refs"] if ref["name"].startswith("event-")]
    assert len(event_refs) >= 38 + 7 * len(expected_baseline)
    events = [_read(root / ref["name"]) for ref in event_refs]
    assert all(event["run_id"] == descriptor["run_id"] for event in events)
    assert descriptor["roots"]["evidence"]["absolute_path"] == (
        "/workspace/native-evidence" if launcher == "registered" else "/native-evidence"
    )
    assert descriptor["roots"]["outside"]["namespace"] == "sandbox"
    assert descriptor["roots"]["outside"]["absolute_path"] == "/tmp"  # noqa: S108
    children = [event for event in events if event["kind"] == "child-complete"]
    assert len(children) == 4 + len(expected_baseline)
    for event in children:
        payload = event["payload"]
        assert payload["observed_cwd"] == "/tmp"  # noqa: S108
        request = _read(root / payload["request_descriptor_ref"]["name"])
        assert request["outside_cwd"] == payload["observed_cwd"]
        if event["phase_id"] == "baseline":
            from code_forge._mutation_native_compat import _decode_baseline_request

            assert set(request) == {
                "version",
                "run_id",
                "phase_id",
                "invocation_id",
                "request_instance_id",
                "request_label",
                "nodeid",
                "run_descriptor_ref",
                "config_admission_ref",
                "generation_ref",
                "original_input_sha256",
                "declaration_sha256",
                "requested_settings_digest",
                "target_relative_path",
                "target_original_sha256",
                "generated_ref",
                "import_alias",
                "native_mode",
                "child_argv",
                "outside_cwd",
                "expected_parent_producer_id",
                "child_producer_lease_ref",
            }
            assert all(
                request[key] == event[key]
                for key in (
                    "run_id",
                    "phase_id",
                    "invocation_id",
                    "request_instance_id",
                    "original_input_sha256",
                    "declaration_sha256",
                    "requested_settings_digest",
                )
            )
            assert request["native_mode"] == ""
            for key in ("config_admission_ref", "generation_ref", "generated_ref"):
                assert request[key] is None
            request_name = payload["request_descriptor_ref"]["name"]
            for change in (
                {"generation_ref": request["run_descriptor_ref"]},
                {"version": True},
                {"request_instance_id": "not-this-request"},
                {"run_descriptor_ref": request["child_producer_lease_ref"]},
            ):
                with pytest.raises(ValueError):
                    _decode_baseline_request(root, request | change, name=request_name)
            if len(expected_baseline) > 1:
                other = next(
                    slot
                    for slot in expected_baseline
                    if request["invocation_id"] != f"pytest-{slot:02d}"
                )
                other_name = f"descriptor-baseline-{other:02d}-child-000000.json"
                other_ref = _file_ref(other_name, (root / other_name).read_bytes())
                with pytest.raises(ValueError):
                    _decode_baseline_request(
                        root, request | {"run_descriptor_ref": other_ref}, name=request_name
                    )
        else:
            assert len(request) == 22
            assert all(
                request[key] == event[key]
                for key in (
                    "phase_id",
                    "invocation_id",
                    "request_instance_id",
                    "nodeid",
                    "original_input_sha256",
                    "declaration_sha256",
                    "requested_settings_digest",
                )
            )
            for key in ("run_descriptor_ref", "config_admission_ref", "generation_ref", "generated_ref"):
                ref = request[key]
                assert _file_ref(ref["name"], (root / ref["name"]).read_bytes()) == ref
            seal = _read(root / request["generation_ref"]["name"])
            admission = _read(root / request["config_admission_ref"]["name"])
            assert admission["run_descriptor_ref"] == request["run_descriptor_ref"]
            assert seal["config_admission_ref"] == request["config_admission_ref"]
            assert seal["generated_ref"] == request["generated_ref"]
            assert seal["inventory"]["sha256"] == request["generated_ref"]["sha256"]
            for change in (
                {"generated_ref": request["generation_ref"]},
                {"generation_ref": request["config_admission_ref"]},
                {"config_admission_ref": request["run_descriptor_ref"]},
                {"phase_id": "baseline"},
            ):
                with pytest.raises(ValueError):
                    _decode_native_request(
                        root, request | change, name=payload["request_descriptor_ref"]["name"]
                    )
    effective = _read(root / "config-effective-child-000000.json")
    assert effective["fields"]["resolved_mutated_source_paths"] == [
        {"form": "absolute", "root": "project", "value": "mutants/subject.py"}
    ]
    native = [event for event in events if event["producer_id"] == "native"]
    assert [event["sequence"] for event in native] == list(range(10))
    assert [event["kind"] for event in native] == [
        "config-admitted",
        "generation-sealed",
        *["native-operation-start", "native-operation-end"] * 3,
        "native-submit",
        "native-result",
    ]
    assert len({event["producer_pid"] for event in native}) == 1
    generation_path = root / "event-native-000001.json"
    generation_ref = _file_ref(generation_path.name, generation_path.read_bytes())
    assert native[1]["payload"]["inventory_ref"]["name"] == "generation-inventory_ref-child-000000.json"
    assert native[1]["invocation_id"] is None
    by_phase = {"fail": "forced-fail"}
    for invocation in invocations:
        assert invocation["generation_event_ref"] == generation_ref
        start = _read(root / invocation["native_start_ref"]["name"])
        assert start["phase_id"] == by_phase.get(invocation["phase"], invocation["phase"])
        assert start["payload"]["pytest_producer_lease_ref"] == invocation["pytest_lease_ref"]
        end = native[start["sequence"] + 1]
        assert (
            end["payload"].get("start_ref", end["payload"].get("submit_ref"))
            == invocation["native_start_ref"]
        )
    for row in invocations:
        opening = [_read(root / ref["name"]) for ref in row["pytest_event_refs"][:3]]
        assert [event["kind"] for event in opening] == [
            "pytest-start",
            "plugin-admitted",
            "collection-complete",
        ]
        assert [event["sequence"] for event in opening] == [0, 1, 2]
        assert {event["producer_pid"] for event in opening} == {row["pytest_pid"]}
        start = opening[0]["payload"]
        ref_key = "submit_ref" if row["phase"] == "scheduled" else "operation_start_ref"
        assert start[ref_key] == row["native_start_ref"]
        assert start["plugins_count_after"] - start["plugins_count_before"] == 2
        assert opening[1]["payload"]["pytest_start_ref"] == row["pytest_event_refs"][0]
        assert opening[2]["payload"]["selected_nodes"] == row["collected"]
        call_events = [_read(root / ref["name"]) for ref in row["pytest_event_refs"][3:]]
        assert [event["sequence"] for event in call_events] == list(range(3, 3 + len(call_events)))
        target = next(call for call in row["calls"] if call["receipt_ref"] is not None)
        assert [event["kind"] for event in call_events[-3:]] == [
            "invocation-closed",
            "pytest-finish",
            "pytest-return",
        ]
        assert call_events[-1]["payload"]["return_code"] == row["pytest_return"]
        assert call_events[-1]["payload"]["finish_ref"] == row["pytest_event_refs"][-2]
        assert [
            event["payload"]["when"] for event in call_events if event["kind"] == "test-phase-report"
        ] == [report["when"] for report in row["reports"]]
        linked = [
            event
            for event in call_events
            if event["nodeid"] == target["nodeid"] and event["kind"] != "test-phase-report"
        ]
        assert [event["kind"] for event in linked] == [
            "request-registered",
            "request-consumed",
            "call-closed",
        ]
        _, consumed, closed = linked
        child = _read(root / consumed["payload"]["completion_ref"]["name"])
        assert consumed["payload"]["waited_child_pid"] == child["producer_pid"]
        assert consumed["payload"]["wait_owner_pid"] == child["producer_ppid"]
        assert consumed["request_instance_id"] == child["request_instance_id"]
        assert closed["payload"]["accepted"] is True
        assert closed["payload"]["consumed_refs"] == [row["pytest_event_refs"][consumed["sequence"]]]
        for event in call_events:
            if event["kind"] == "call-closed" and event["nodeid"] != target["nodeid"]:
                assert (
                    event["payload"]["registered_request_refs"]
                    == event["payload"]["consumed_refs"]
                    == []
                )

    baseline_keys = set(
        """
        version run_id launcher phase_kind original_input_sha256 declaration_sha256
        requested_settings_digest declaration reviewed_source_id input_manifest_digest
        selection_digest existing_config_digest execution_policy_digest target_id
        native_pin native_source_digests implementation_digest interpreter_digest roots
        requested_settings selected_config_ref effective_config_ref generation_ref
        producer_registry_ref baseline_pytest_producer_lease_ref limits
    """.split()
    )
    for slot in expected_baseline:
        start = _read(root / f"event-pytest-{slot:02d}-000000.json")
        plugin = _read(root / f"event-pytest-{slot:02d}-000001.json")
        assert start["payload"]["operation_start_ref"] is start["payload"]["submit_ref"] is None
        assert plugin["payload"]["config_admission_ref"] is None
        path = root / f"descriptor-baseline-{slot:02d}-child-000000.json"
        raw = path.read_bytes()
        baseline = json.loads(raw)
        assert set(baseline) == baseline_keys
        assert raw == _json_bytes(baseline) + b"\n"
        assert (baseline["launcher"], baseline["phase_kind"]) == (launcher, "baseline")
        assert baseline["roots"]["project"]["absolute_path"] == "/workspace"
        assert baseline["roots"]["evidence"]["absolute_path"] == "/native-evidence"
        assert baseline["roots"]["outside"]["absolute_path"] == "/tmp"  # noqa: S108
        assert baseline["run_id"] == descriptor["run_id"]
        for key in ("selected_config_ref", "effective_config_ref", "generation_ref"):
            assert baseline[key] is None
        assert baseline["requested_settings"] == baseline["declaration"]["native_settings"]
        assert baseline["baseline_pytest_producer_lease_ref"]["name"] == f"lease-pytest-{slot:02d}.json"
        bounds = baseline["limits"]["owner_limits_ref"]
        assert _file_ref(bounds["name"], (root / bounds["name"]).read_bytes()) == bounds
        assert plugin["payload"]["run_descriptor_ref"] == _file_ref(path.name, raw)
        assert baseline["producer_registry_ref"] == descriptor["producer_registry_ref"]
        alternative = "legacy-detached" if launcher == "legacy-direct" else "legacy-direct"
        with pytest.raises(ValueError, match="baseline descriptor bytes differ"):
            # Use both legacy labels so the closed shape itself isn't the veto.
            changed = dict(baseline, launcher=alternative)
            _read_baseline_descriptor(root, changed)
        with pytest.raises(ValueError, match="unexpected baseline slot"):
            _read_baseline_descriptor(root, baseline, slot=(slot + 1) % 32)
    assert all(
        (event["selected_config_digest"] is None) == (event["phase_id"] == "baseline")
        for event in events
    )
    failed = next(
        event
        for event in events
        if event["phase_id"] == "forced-fail" and event["kind"] == "child-complete"
    )
    assert failed["payload"]["outcome"] == "expected-native-fail"
    assert failed["payload"]["body_entries"] == []
    cleanup_ref = closure["owner_cleanup_ref"]
    cleanup_path = root / cleanup_ref["name"]
    assert _file_ref(cleanup_path.name, cleanup_path.read_bytes()) == cleanup_ref
    cleanup = _read(cleanup_path)
    assert cleanup["stats_ref"] == closure["stats_ref"]
    assert cleanup["descriptor_ref"] == _file_ref(
        f"descriptor-native-{launcher}.json",
        (root / f"descriptor-native-{launcher}.json").read_bytes(),
    )
    commands = cleanup["commands"]
    assert [row["phase"] for row in commands] == (
        ["baseline", "native"] if launcher == "registered" else ["baseline"] * 3 + ["native", "results"]
    )
    if launcher == "registered":
        assert all(row["cgroup_removed"] and row["owner_thread_joined"] for row in commands)
    else:
        assert all(row["remaining"] == 0 and row["observed_processes"] > 0 for row in commands)
    selected_snapshot = _read(root / "config-selected-child-000000.json")
    candidates = selected_snapshot["candidate_files"]
    assert candidates["setup"] is not None
    actual = sorted(path.relative_to(root).as_posix() for path in (root / "config-candidates").iterdir())
    assert actual == sorted(ref["name"] for ref in candidates.values() if ref is not None)
    for ref in candidates.values():
        if ref is not None:
            assert _file_ref(ref["name"], (root / ref["name"]).read_bytes()) == ref
    if tamper_root is None:
        return
    duplicate = tamper_root / "replay-negative"
    shutil.copytree(root, duplicate)
    requests = sorted(duplicate.glob("request-*-slot-*-child-000000.json"))
    request_path, wire = next(
        (path, row)
        for path in requests
        if (row := json.loads(path.read_bytes()))["native_mode"] == "stats"
    )
    request = _decode_native_request(duplicate, wire, name=request_path.name)
    with pytest.raises(ValueError, match="request differs from issued context"):
        _decode_native_request(
            duplicate, wire | {"requested_settings_digest": "0" * 64}, name=request_path.name
        )
    generated = duplicate / wire["generated_ref"]["name"]
    original_generated = generated.read_bytes()
    generated.write_bytes(original_generated + b" ")
    with pytest.raises(ValueError, match="sealed generated artifact digest or size differs"):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    generated.write_bytes(original_generated)
    assert _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate) == verified
    admission_path = duplicate / request["config_admission_ref"]["name"]
    setup = duplicate / candidates["setup"]["name"]
    setup_raw = setup.read_bytes()
    setup.unlink()
    with pytest.raises(ValueError, match="raw config artifact is missing"):
        _load_course_config(duplicate, request)
    setup.write_bytes(setup_raw + b" ")
    with pytest.raises(ValueError, match="raw config artifact digest or size differs"):
        _load_course_config(duplicate, request)
    setup.unlink()
    external = duplicate / "unbound-config"
    external.write_bytes(setup_raw)
    setup.symlink_to(external)
    with pytest.raises(ValueError, match="unexpected raw config artifact"):
        _load_course_config(duplicate, request)
    setup.unlink()
    setup.write_bytes(setup_raw)
    assert selected_snapshot["selector"] == "setup-default"
    parser = ConfigParser()
    parser.read_string(setup_raw.decode())
    parser.set("mutmut", "debug", str(not selected_snapshot["fields"]["debug"]).lower())
    serialized = io.StringIO()
    parser.write(serialized)
    substituted = serialized.getvalue().encode()
    forged_ref = _candidate_ref("setup", substituted)
    forged_path = duplicate / forged_ref["name"]
    setup.unlink()
    forged_path.write_bytes(substituted)
    selected_path = duplicate / "config-selected-child-000000.json"
    real_snapshot = selected_path.read_bytes()
    altered_snapshot = _read(selected_path)
    altered_snapshot["candidate_files"]["setup"] = forged_ref
    changed_snapshot = _json_bytes(altered_snapshot) + b"\n"
    selected_path.write_bytes(changed_snapshot)
    real_admission = admission_path.read_bytes()
    altered_admission = _read(admission_path)
    altered_admission["selected_ref"] = _file_ref(selected_path.name, changed_snapshot)
    updated_admission = _json_bytes(altered_admission) + b"\n"
    admission_path.write_bytes(updated_admission)
    real_ref = request["config_admission_ref"]
    request["config_admission_ref"] = _file_ref(admission_path.name, updated_admission)
    with pytest.raises(ValueError, match="raw config values differ from selected snapshot"):
        _load_course_config(duplicate, request)
    request["config_admission_ref"] = real_ref
    admission_path.write_bytes(real_admission)
    selected_path.write_bytes(real_snapshot)
    forged_path.unlink()
    setup.write_bytes(setup_raw)
    effective_path = duplicate / "config-effective-child-000000.json"
    effective_bytes = effective_path.read_bytes()
    current = json.loads(effective_bytes)
    current["fields"]["debug"] = not current["fields"]["debug"]
    altered = _json_bytes(current) + b"\n"
    effective_path.write_bytes(altered)
    with pytest.raises(ValueError, match="artifact digest or size differs"):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    # Fresh hashes cannot admit an effective field outside the frozen overlay.
    admission_bytes = admission_path.read_bytes()
    admission = json.loads(admission_bytes)
    admission["effective_ref"] = _file_ref(effective_path.name, altered)
    new_admission = _json_bytes(admission) + b"\n"
    admission_path.write_bytes(new_admission)
    request["config_admission_ref"] = _file_ref(admission_path.name, new_admission)
    with pytest.raises(ValueError, match="effective snapshot differs outside"):
        _load_course_config(duplicate, request)
    effective_path.write_bytes(effective_bytes)
    admission_path.write_bytes(admission_bytes)
    assert _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate) == verified
    sidecar = duplicate / "generation-spans_ref-child-000000.json"
    original = sidecar.read_bytes()
    sidecar.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="artifact digest or size differs"):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    sidecar.write_bytes(original)
    disappeared = next(duplicate.glob("request-consumed-child-*-child-000000.json"))
    from code_forge._mutation_native_compat import _reconcile_departed_native_children

    raw = disappeared.read_bytes()
    disappeared.unlink()
    with pytest.raises(ValueError, match="must each be consumed once"):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    disappeared.write_bytes(raw)
    (duplicate / verdict_name).unlink()
    admission_event = duplicate / "event-native-000000.json"
    admission_event_bytes = admission_event.read_bytes()
    changed = json.loads(admission_event_bytes)
    changed["payload"]["selected_ref"], changed["payload"]["effective_ref"] = (
        changed["payload"]["effective_ref"],
        changed["payload"]["selected_ref"],
    )
    admission_event.write_bytes(_json_bytes(changed) + b"\n")
    with pytest.raises(ValueError, match="configuration event differs from admitted snapshots"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    admission_event.write_bytes(admission_event_bytes)
    scheduled = next(row for row in invocations if row["phase"] == "scheduled")
    clean = next(row for row in invocations if row["phase"] == "clean")
    opening_ref = scheduled["pytest_event_refs"][0]
    opening_path = duplicate / opening_ref["name"]
    opening_raw = opening_path.read_bytes()
    opening_path.unlink()
    with pytest.raises(FileNotFoundError, match=opening_path.name):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    # Rehash the wrong start, while leaving the actual launch observation unchanged.
    slot = scheduled["invocation_slot"]
    invocation_path = duplicate / f"native-invocation-child-{slot:06d}.json"
    invocation_raw = invocation_path.read_bytes()
    changed_opening = json.loads(opening_raw)
    changed_opening["payload"]["submit_ref"] = clean["native_start_ref"]
    opened = _json_bytes(changed_opening) + b"\n"
    opening_path.write_bytes(opened)
    changed_invocation = json.loads(invocation_raw)
    changed_invocation["pytest_event_refs"][0] = _file_ref(opening_path.name, opened)
    # The normal driver also pins the invocation digest, so update that carrier
    # on this retained copy to reach the independent-event predicate.
    registration_path = duplicate / "native-registration-child-000000.json"
    registration_raw = registration_path.read_bytes()
    rewritten = _json_bytes(changed_invocation) + b"\n"
    invocation_path.write_bytes(rewritten)
    registration = json.loads(registration_raw)
    registration["invocation_ref"] = _file_ref(invocation_path.name, rewritten)
    registration_path.write_bytes(_json_bytes(registration) + b"\n")
    with pytest.raises(ValueError, match="pytest opening event differs"):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    invocation_path.write_bytes(invocation_raw)
    registration_path.write_bytes(registration_raw)
    opening_path.write_bytes(opening_raw)
    from code_forge._mutation_native_compat import _require_open_child_registration

    event_paths = [duplicate / ref["name"] for ref in scheduled["pytest_event_refs"]]
    consumption_path = next(path for path in event_paths if _read(path)["kind"] == "request-consumed")
    consumption_raw = consumption_path.read_bytes()
    consumption = json.loads(consumption_raw)
    child_event = _read(duplicate / consumption["payload"]["completion_ref"]["name"])
    with pytest.raises(ValueError, match="registration was already closed"):
        _require_open_child_registration(
            duplicate, child_event, child_event["payload"]["request_descriptor_ref"]
        )
    wrong = json.loads(consumption_raw)
    wrong["payload"]["waited_child_pid"] += 1
    rewritten_event = _json_bytes(wrong) + b"\n"
    consumption_path.write_bytes(rewritten_event)
    changed_invocation = json.loads(invocation_raw)
    changed_invocation["pytest_event_refs"][consumption["sequence"]] = _file_ref(
        consumption_path.name, rewritten_event
    )
    rewritten = _json_bytes(changed_invocation) + b"\n"
    invocation_path.write_bytes(rewritten)
    registration = json.loads(registration_raw)
    registration["invocation_ref"] = _file_ref(invocation_path.name, rewritten)
    registration_path.write_bytes(_json_bytes(registration) + b"\n")
    with pytest.raises(ValueError, match="pytest call event differs"):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    invocation_path.write_bytes(invocation_raw)
    registration_path.write_bytes(registration_raw)
    consumption_path.write_bytes(consumption_raw)
    generation_copy = duplicate / generation_path.name
    generation_raw = generation_copy.read_bytes()
    generation_copy.unlink()
    with pytest.raises(FileNotFoundError, match=generation_copy.name):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    changed_generation = json.loads(generation_raw)
    changed_generation["producer_pid"] += 1
    generation_copy.write_bytes(_json_bytes(changed_generation) + b"\n")
    with pytest.raises(ValueError, match="coordinator generation event differs"):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    generation_copy.write_bytes(generation_raw)
    result_event = duplicate / "event-native-000009.json"
    result_raw = result_event.read_bytes()
    result_event.unlink()
    with pytest.raises(FileNotFoundError, match=result_event.name):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    altered = json.loads(result_raw)
    altered["payload"]["exit_code"] = 0
    result_event.write_bytes(_json_bytes(altered) + b"\n")
    with pytest.raises(ValueError, match="native operation or scheduler event differs"):
        _verify_native_child_course(descriptor=descriptor, evidence_root=duplicate)
    result_event.write_bytes(result_raw)
    event_path = duplicate / "event-child-00-000000.json"
    event_raw = event_path.read_bytes()
    event_path.unlink()
    with pytest.raises(FileNotFoundError, match=event_path.name):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    changed = json.loads(event_raw)
    changed["producer_ppid"] += 1
    event_path.write_bytes(_json_bytes(changed) + b"\n")
    with pytest.raises(ValueError, match="child event differs from waited"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    event_path.write_bytes(event_raw)
    extra_event = duplicate / "event-child-00-000001.json"
    extra_event.write_bytes(event_raw)
    with pytest.raises(ValueError, match="unclaimed or missing child records"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    extra_event.unlink()
    owned = duplicate / cleanup_ref["name"]
    cleanup_raw = owned.read_bytes()
    owned.unlink()
    with pytest.raises(FileNotFoundError, match=owned.name):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    wrong = json.loads(cleanup_raw)
    wrong["run_id"] = "0" * 32 if wrong["run_id"] != "0" * 32 else "1" * 32
    owned.write_bytes(_json_bytes(wrong) + b"\n")
    with pytest.raises(ValueError, match="owner cleanup does not belong"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    incomplete = json.loads(cleanup_raw)
    if launcher == "registered":
        incomplete["commands"][-1]["cgroup_removed"] = False
    else:
        incomplete["commands"][-1]["remaining"] = 1
    owned.write_bytes(_json_bytes(incomplete) + b"\n")
    with pytest.raises(ValueError, match="owner did not confirm teardown"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    owned.write_bytes(cleanup_raw)
    stats_file = duplicate / closure["stats_ref"]["name"]
    stats_raw = stats_file.read_bytes()
    mismatched_stats = json.loads(stats_raw)
    for hits in mismatched_stats["tests_by_mangled_function_name"].values():
        hits[:] = ["tests/test_exec_child.py::test_no_target"]
    wrong_stats = _json_bytes(mismatched_stats) + b"\n"
    stats_file.write_bytes(wrong_stats)
    wrong = dict(json.loads(cleanup_raw), stats_ref=_file_ref(stats_file.name, wrong_stats))
    owned.write_bytes(_json_bytes(wrong) + b"\n")
    with pytest.raises(ValueError, match="native stats do not attribute the hit"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    stats_file.write_bytes(stats_raw)
    owned.write_bytes(cleanup_raw)
    unused_marker = duplicate / "lease-pytest-31.json.consumed"
    unused_marker.write_text("{}")
    with pytest.raises(ValueError, match="unexpected use of reserved pytest slot"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    unused_marker.unlink()
    native_invocation = next(
        path
        for path in duplicate.glob("native-invocation-*.json")
        if _read(path)["phase"] == "scheduled"
    )
    native_raw = native_invocation.read_bytes()
    native_invocation.unlink()
    with pytest.raises(FileNotFoundError):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    altered_native = json.loads(native_raw)
    altered_native["calls"][0]["receipt_ref"] = None
    native_invocation.write_bytes(_json_bytes(altered_native) + b"\n")
    with pytest.raises(ValueError, match="native pytest invocation differs"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    native_invocation.write_bytes(native_raw)

    from code_forge._mutation_native_compat import _record_departed_course

    outcome_path = duplicate / "event-outer-000000.json"
    original_outcome = outcome_path.read_bytes()
    with pytest.raises(ValueError, match="outer verdict is already present"):
        _record_departed_course(duplicate, launcher=launcher, baseline_slots=expected_baseline)
    assert outcome_path.read_bytes() == original_outcome
    outcome_path.unlink()
    return_path = duplicate / json.loads(native_raw)["pytest_event_refs"][-1]["name"]
    returned = return_path.read_bytes()
    assert json.loads(returned)["kind"] == "pytest-return"
    return_path.unlink()
    with pytest.raises(FileNotFoundError, match=return_path.name):
        _record_departed_course(duplicate, launcher=launcher, baseline_slots=expected_baseline)
    refusal = _read(outcome_path)
    assert refusal["payload"]["accepted"] is False
    assert refusal["payload"]["reason_code"] == "protocol-incomplete"
    assert refusal["payload"]["required_refs"] == []
    outcome_path.unlink()
    return_path.write_bytes(returned)

    # Change only the journal, leaving the older aggregate projection intact.
    # Renumber the reordered case so it cannot be rejected solely for a gap.
    def changed_events(case):
        events = json.loads(native_raw)["events"]
        if case == "missing-report":
            del events[next(i for i, event in enumerate(events) if event["kind"] == "test-phase-report")]
        elif case == "reordered":
            index = next(i for i, event in enumerate(events) if event["kind"] == "call-closed")
            events[index], events[index + 1] = events[index + 1], events[index]
            for sequence, event in enumerate(events):
                event["sequence"] = sequence
        elif case == "foreign-slot":
            events[1]["slot"] += 1
        elif case == "false-frontier":
            event = next(event for event in events if event["kind"] == "invocation-closed")
            event["payload"]["last_sequence"] = event["sequence"]
        elif case == "wrong-wait":
            event = next(event for event in events if event["kind"] == "request-consumed")
            event["payload"]["waited_child_pid"] += 1
        elif case == "missing-return":
            del events[-1]
        else:
            raise AssertionError(case)
        return events

    assert [event["kind"] for event in json.loads(native_raw)["events"]] == [
        "pytest-start",
        "plugin-admitted",
        "collection-complete",
        "test-phase-report",
        "request-registered",
        "request-consumed",
        "call-closed",
        "test-phase-report",
        "test-phase-report",
        "invocation-closed",
        "pytest-finish",
        "pytest-return",
    ]
    for case in (
        "missing-report",
        "reordered",
        "foreign-slot",
        "false-frontier",
        "wrong-wait",
        "missing-return",
    ):
        altered_native = dict(json.loads(native_raw), events=changed_events(case))
        native_invocation.write_bytes(_json_bytes(altered_native) + b"\n")
        with pytest.raises(ValueError, match="native pytest invocation differs"):
            _reconcile_departed_native_children(
                duplicate, launcher=launcher, baseline_slots=expected_baseline
            )
    native_invocation.write_bytes(native_raw)
    registration_path = duplicate / "native-registration-child-000000.json"
    registration_raw = registration_path.read_bytes()
    result_path = duplicate / "native-result-child-000000.json"
    result_raw = result_path.read_bytes()

    # A successful worker/pytest pair without normal driver registration
    # (e.g. a result seen only while draining) cannot close the course.
    registration_path.unlink()
    with pytest.raises(FileNotFoundError, match=registration_path.name):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    registration_path.write_bytes(registration_raw)
    result_path.unlink()
    with pytest.raises(ValueError, match="native scheduler and actual assertion"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    # Preserve the prior decoded result and its asserted exit code but make
    # it a different artifact from the one the driver actually registered.
    result_path.write_bytes(result_raw + b" ")
    with pytest.raises(ValueError, match="native driver registration differs"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    result_path.write_bytes(result_raw)
    # Even if the registration is rewired to the changed wait digest, the
    # wait itself must identify this run, not another valid-looking run.
    result = json.loads(result_raw)
    result["run_id"] = "0" * 32 if result["run_id"] != "0" * 32 else "1" * 32
    foreign_raw = _json_bytes(result) + b"\n"
    result_path.write_bytes(foreign_raw)
    rewired_registration = dict(
        json.loads(registration_raw), wait_ref=_file_ref(result_path.name, foreign_raw)
    )
    registration_path.write_bytes(_json_bytes(rewired_registration) + b"\n")
    with pytest.raises(ValueError, match="native driver registration differs"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    result_path.write_bytes(result_raw)
    registration_path.write_bytes(registration_raw)
    other_slot = next(
        path for path in duplicate.glob("native-invocation-*.json") if _read(path)["phase"] == "stats"
    )
    swapped = dict(
        json.loads(registration_raw),
        invocation_ref=_file_ref(other_slot.name, other_slot.read_bytes()),
    )
    registration_path.write_bytes(_json_bytes(swapped) + b"\n")
    with pytest.raises(ValueError, match="native driver registration differs"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    registration_path.write_bytes(registration_raw)
    extra_native = duplicate / "native-invocation-child-000031.json"
    extra_native.write_bytes(native_raw)
    with pytest.raises(ValueError, match="unclaimed or missing child records"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    extra_native.unlink()
    baseline = duplicate / "baseline-verified-00-child-000000.json"
    raw = baseline.read_bytes()
    baseline.unlink()
    with pytest.raises(FileNotFoundError):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    baseline.write_bytes(raw)
    invocation = duplicate / "baseline-invocation-00-child-000000.json"
    invocation_raw = invocation.read_bytes()
    invocation.unlink()
    with pytest.raises(FileNotFoundError):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    invocation.write_bytes(invocation_raw)
    # Even when local references are rehashed, a foreign call is not the
    # one whose child actually completed the registered target request.
    altered = _read(invocation)
    altered["calls"][0]["nodeid"] = "uncollected.py::test_wrong"
    altered_raw = _json_bytes(altered) + b"\n"
    invocation.write_bytes(altered_raw)
    changed = _read(baseline)
    changed["invocation_ref"] = _file_ref(invocation.name, altered_raw)
    baseline.write_bytes(_json_bytes(changed) + b"\n")
    with pytest.raises(ValueError, match="ordinary pytest invocation differs"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    baseline.write_bytes(raw)
    invocation.write_bytes(invocation_raw)
    unclaimed = duplicate / "baseline-invocation-00-child-000001.json"
    unclaimed.write_bytes(invocation_raw)
    with pytest.raises(ValueError, match="unclaimed or missing child records"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    unclaimed.unlink()
    original_receipt = duplicate / "child-complete-child-00-child-000000.json"
    late = duplicate / "child-complete-child-00-child-000001.json"
    late.write_bytes(original_receipt.read_bytes())
    with pytest.raises(ValueError, match="unclaimed or missing child records"):
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
    assert not (duplicate / verdict_name).exists()
    late.unlink()
    assert (
        _reconcile_departed_native_children(
            duplicate, launcher=launcher, baseline_slots=expected_baseline
        )
        == closure
    )


class TestNativeExecCourse:
    def test_ld(self, tmp_path):
        if os.environ.get("FORGE85_LD_DRAFT_OPT_IN") != "1":
            pytest.skip("LD draft is disabled outside its separately admitted slot")
        source = Path(__file__).resolve().parents[2] / "src"
        assets = Path(__file__).resolve().parent / "fixtures" / "forge85_ld"
        native = Path(os.environ["FORGE_NATIVE_PYTHON"])
        assert native.is_absolute() and native.is_file()
        assert sys.version_info[:2] == (3, 14)
        assert native.resolve() != Path(sys.executable).resolve()
        assert hashlib.sha256(native.read_bytes()).hexdigest() == os.environ["FORGE85_LD_NATIVE_SHA256"]
        assert (
            hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
            == os.environ["FORGE85_LD_OUTER_SHA256"]
        )
        env = dict(os.environ)
        for key in (
            "MUTANT_UNDER_TEST",
            "PYTEST_ADDOPTS",
            "PYTEST_PLUGINS",
            "VIRTUAL_ENV",
        ):
            env.pop(key, None)
        env.update(PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE="1")
        run = tmp_path / "run"
        report_path = tmp_path / "result.json"
        # The outer suite runner is the Forge process owner; the driver passes
        # the independently pinned native interpreter as baseline argv[0].
        # The enclosing admitted slot must enforce the lower total deadline.
        subprocess.run(
            [
                sys.executable,
                "-B",
                str(assets / "driver.py"),
                "--native-python",
                str(native),
                "--template",
                str(assets / "project"),
                "--run-root",
                str(run),
                "--result",
                str(report_path),
            ],
            check=True,
            cwd=tmp_path,
            env=env,
        )
        report = json.loads(report_path.read_bytes())
        assert report["status"] == "RETURNED" and report["infra_errors"] == []
        assert report["command"]["baseline_cmd"][0] == str(native)
        node = "tests/test_exec_child.py::test_exec_child"
        key = "subject.x_canonical__mutmut_1"
        assert report["evidence"]["baseline_passed"]
        assert report["evidence"]["completed_measurement"]
        assert report["evidence"]["inventory"] == {key: "killed"}
        (receipts,) = (run / "retained").glob("forge-native-evidence-*/receipts")
        completions = [_read(path) for path in receipts.glob("child-complete-*-child-000000.json")]
        assert len(completions) == 7
        for completion in completions:
            assert completion["pythonpath_present"] is False
            request = _read(receipts / completion["request_descriptor_ref"]["name"])
            assert request["outside_cwd"] == completion["observed_cwd"]
        root = run / "project"
        obs = root / "observations"
        stats = json.loads((obs / "preserved/mutmut-stats.json").read_bytes())
        assert stats["tests_by_mangled_function_name"] == {"subject.x_canonical": [node]}
        meta = json.loads((obs / "preserved/subject.py.meta").read_bytes())
        assert meta["exit_code_by_key"] == {key: 1}
        scheduled = json.loads((obs / "scheduled-observation.json").read_bytes())
        assert scheduled["selector"] == key and scheduled["process_returncode"] == 0
        assert scheduled["receipt"]["outcome"] == "returned"
        assert scheduled["receipt"]["value"] == 8
        assert scheduled["receipt"]["native_mode_checks"] == [
            {"function_name": "subject.x_canonical", "observed_mode": key, "body_index": 0}
        ]
        assert scheduled["receipt"]["body_entries"] == [
            {
                "function_name": "subject.x_canonical",
                "source_relative_path": "subject.py",
                "source_sha256": hashlib.sha256((obs / "preserved/subject.py").read_bytes()).hexdigest(),
                "first_line": 10,
                "role": "mutant",
            }
        ]
        stats_completion = json.loads((obs / "stats-observation.json").read_bytes())["completion"]
        assert stats_completion["native_mode_checks"] == [
            {"function_name": "subject.x_canonical", "observed_mode": "stats", "body_index": 0}
        ]
        assert stats_completion["body_entries"][0]["role"] == "original"
        assert stats_completion["recorder_calls"] == 1
        clean = json.loads((obs / "clean-observation.json").read_bytes())
        assert (clean["outcome"], clean["value"], clean["returncode"], clean["recorder_calls"]) == (
            "returned",
            7,
            0,
            0,
        )
        assert clean["native_mode_checks"] == [
            {"function_name": "subject.x_canonical", "observed_mode": "", "body_index": 0}
        ]
        assert clean["body_entries"] == stats_completion["body_entries"]
        forced = json.loads((obs / "fail-observation.json").read_bytes())
        assert (forced["outcome"], forced["exception_type"], forced["returncode"]) == (
            "forced-fail",
            "MutmutProgrammaticFailException",
            1,
        )
        assert forced["value"] is None and forced["body_entries"] == forced["hits"] == []
        assert forced["native_mode_checks"] == [
            {"function_name": "subject.x_canonical", "observed_mode": "fail", "body_index": None}
        ]
        assert forced["recorder_calls"] == 0
        call = json.loads((obs / "scheduled-call-phase.json").read_bytes())
        assert (call["nodeid"], call["when"], call["selector"]) == (node, "call", key)
        assert call["exception_type"] == "AssertionError" and call["longrepr"] == "assert 8 == 7"
        recovered = subprocess.run(
            [str(native), "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", node],
            env=env,
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        (tmp_path / "recovery.log").write_text(recovered.stdout + recovered.stderr)
        assert "1 passed" in recovered.stdout

        # Same target, node, and engine, with one benign failure at call time.
        template = tmp_path / "missing-data-template"
        shutil.copytree(assets / "project", template, ignore=shutil.ignore_patterns("__pycache__"))
        test_file = template / "tests/test_exec_child.py"
        test_text = test_file.read_text()
        anchor = '    value = receipt["value"]\n    try:'
        assert test_text.count(anchor) == 1
        test_file.write_text(
            test_text.replace(
                anchor,
                '    value = receipt["value"]\n'
                '    Path("fixture-input-not-present.txt").read_text()\n    try:',
            )
        )
        assert (template / "subject.py").read_bytes() == (root / "subject.py").read_bytes()
        missing = tmp_path / "missing-data"
        missing_result = tmp_path / "missing-result.json"
        subprocess.run(
            [
                sys.executable,
                "-B",
                str(assets / "driver.py"),
                "--native-python",
                str(native),
                "--template",
                str(template),
                "--run-root",
                str(missing),
                "--result",
                str(missing_result),
            ],
            check=True,
            cwd=tmp_path,
            env=env,
        )
        missing_report = json.loads(missing_result.read_bytes())
        assert missing_report["status"] == "RETURNED"
        assert missing_report["source_digests"] == report["source_digests"]

        def read_evidence(project, name):
            (record,) = (project.parent / "retained").glob("forge-native-evidence-*/receipts/" + name)
            return json.loads(record.read_bytes())

        missing_project = missing / "project"
        refusal = read_evidence(missing_project, "event-outer-000000.json")
        assert refusal["payload"]["accepted"] is False
        assert refusal["payload"]["reason_code"] == "native-incomplete"
        owner_ref = refusal["payload"]["owner_cleanup_ref"]
        assert owner_ref is not None, "legacy owner cleanup was discarded before results launch"
        (owner_path,) = (missing_project.parent / "retained").glob(
            "forge-native-evidence-*/receipts/" + owner_ref["name"]
        )
        owner_raw = owner_path.read_bytes()
        assert (len(owner_raw), hashlib.sha256(owner_raw).hexdigest()) == (
            owner_ref["bytes"],
            owner_ref["sha256"],
        )
        owner = json.loads(owner_raw)
        assert owner["run_id"] == refusal["run_id"]
        assert owner["launcher"] == "legacy-direct"
        assert owner["stats_ref"] is refusal["payload"]["stats_ref"] is None
        assert refusal["payload"]["terminal_meta_ref"] is None
        assert [(row["phase"], row["slot"], row["exit_code"]) for row in owner["commands"]] == [
            ("baseline", 0, 0),
            ("baseline", 1, 0),
            ("baseline", 2, 0),
            ("native", None, 0),
        ]
        assert all(
            row["cleanup_complete"]
            and not row["timed_out"]
            and not row["cancelled"]
            and row["remaining"] == 0
            for row in owner["commands"]
        )
        missing_stats = json.loads(
            (missing_project / "observations/preserved/mutmut-stats.json").read_bytes()
        )
        assert missing_stats["tests_by_mangled_function_name"] == {"subject.x_canonical": [node]}
        assert not (missing_project / "observations/scheduled-call-phase.json").exists()
        for project, exception, kind in (
            (root, "AssertionError", "assertion"),
            (missing_project, "FileNotFoundError", "unknown"),
        ):
            native_result = read_evidence(project, "native-result-child-000000.json")
            assert (native_result["mutant_name"], native_result["exit_code"]) == (
                key,
                1,
            )
            issued = [
                read_evidence(project, f"issued-pytest-{slot:02d}-child-000000.json")
                for slot in range(3)
            ]
            assert [row["slot"] for row in issued] == [0, 1, 2]
            assert len({row["run_id"] for row in issued}) == 1
            for slot in range(3):
                verified = read_evidence(project, f"baseline-verified-{slot:02d}-child-000000.json")
                receipt = read_evidence(project, verified["receipt_ref"]["name"])
                assert verified["invocation_slot"] == receipt["invocation_slot"] == slot
                assert verified["waited_child_pid"] == receipt["producer_pid"]
                assert receipt["value"] == 7 and receipt["hits"] == []
                assert receipt["phase_kind"] == "baseline"
                assert receipt["native_mode_checks"] == []
                assert receipt["observed_native_mode_pre_import"] is None
                assert receipt["effective_config_digest"] is None
                assert receipt["requested_settings_digest"] == (
                    "c9160140a0e1dc22378b82f57a5ab501b54f21a21937870201993a27c03e65a3"
                )
                assert receipt["body_entries"][0]["role"] == "original"
            submit = read_evidence(project, "native-submit-child-000000.json")
            lease = read_evidence(project, submit["pytest_producer_lease_ref"]["name"])
            assert lease["run_id"] == issued[0]["run_id"] and lease["slot"] not in (0, 1, 2)
            native_call = read_evidence(project, f"native-call-child-{lease['slot']:06d}.json")
            assert native_call["teardown_failed"] is False
            (row,) = native_call["reports"]
            assert (row["nodeid"], row["exc_type"], row["kind"]) == (
                node,
                exception,
                kind,
            )
        (evidence_root,) = (root.parent / "retained").glob("forge-native-evidence-*/receipts")
        _assert_native_child_provenance(evidence_root, "legacy-direct", tamper_root=tmp_path)

        assert not list(
            (missing / "retained").glob("*/receipts/child-departure-reconciled-child-000000.json")
        )
        assert not missing_report["evidence"]["completed_measurement"]
        assert missing_report["evidence"]["inventory"] == {}
        assert any("mutation kill is not verified" in err for err in missing_report["infra_errors"])

    def test_lx(self, tmp_path):
        native, env, assets = _route_inputs()
        for arm in ("declared", "absent"):
            root = tmp_path / arm
            result_path = tmp_path / f"{arm}.json"
            _run_route(
                assets / "routes/lx.py",
                env,
                tmp_path,
                arm,
                "--template",
                assets / "forge85_ld/project",
                "--arm",
                arm,
                "--run-root",
                root,
                "--result",
                result_path,
                "--native-python",
                native,
            )
            result = _read(result_path)
            assert result["status"] == "done"
            assert result["baseline_passed"] and result["completed_measurement"]
            assert not result["infra_errors"]
            assert result["inventory"] == {_KEY: "killed"}
            assert not _read(root / "LX-exit-observation.json")["identity_remaining"]
            launch = _read(root / "LX-launch-observation.json")
            assert launch["ambient_value_at_subprocess_launch"] == "{this is not a declaration"
            observed = launch["expected_hashes"]
            if arm == "absent":
                assert observed and all(value is None for value in observed.values())
                assert not list((root / "retained").iterdir())
                continue
            raw = (root / "declaration.json").read_bytes().removesuffix(b"\n")
            assert observed["native_exec_expected_raw_sha256"] == hashlib.sha256(raw).hexdigest()
            project = root / "project"
            (descriptor_path,) = (root / "retained").glob(
                "forge-native-evidence-*/receipts/descriptor-native-legacy-detached.json"
            )
            descriptor = _read(descriptor_path)
            assert descriptor["launcher"] == "legacy-detached"
            _assert_native_child_provenance(descriptor_path.parent, "legacy-detached")
            _assert_value_failure(_read(project / "observations/scheduled-call-phase.json"))

    def test_ra(self, tmp_path):
        native, env, assets = _route_inputs()
        fixture = assets / "forge85_ld/project"
        alternate = tmp_path / "alternate-fixture"
        shutil.copytree(fixture, alternate)
        subject = alternate / "subject.py"
        subject.write_text(subject.read_text().replace("return 7", "return 17"))
        test = alternate / "tests/test_exec_child.py"
        test.write_text(test.read_text().replace("== 7", "== 17").replace('== "7"', '== "17"'))
        for arm, script, case, original in (
            ("value", "ra.py", fixture, 7),
            ("different-value", "ra.py", alternate, 17),
            ("missing-file", "ra_missing.py", fixture, 7),
        ):
            root = tmp_path / arm
            root.mkdir()
            _run_route(assets / "routes" / script, env, tmp_path, arm, root, case, native)
            result = _read(root / "result.json")
            assert result["baseline"]["state"] == "passed"
            assert result["baseline"]["test_count"] == 1
            assert result["cleanup"]["owned_group_empty"] and result["cleanup"]["owned_mounts_removed"]
            assert not result["cleanup"]["errors"]
            [mutant] = result["outcomes"]
            assert mutant["mutant_id"] == _KEY and mutant["native_status"] == "killed"
            observed = root / "preserved"
            stats = _read(observed / "mutmut-stats.json")
            assert stats["tests_by_mangled_function_name"] == {"subject.x_canonical": [_NODE]}
            assert _read(observed / "subject.py.meta")["exit_code_by_key"] == {_KEY: 1}
            child = _read(observed / "scheduled-observation.json")
            assert child["selector"] == _KEY and child["process_returncode"] == 0
            assert child["receipt"]["value"] == original + 1
            evidence_root = root / "state/runs/ra-arithmetic/native-evidence"
            if arm != "missing-file":
                [start] = list(evidence_root.glob("controlled-input-start-child-*.json"))
                [finish] = list(evidence_root.glob("controlled-input-finish-child-*.json"))
                prefix = _read(finish)["observed_pycache_prefix"]
                assert prefix == _read(start)["cache"]["path"]
                assert prefix.startswith("/cache/call-")
                _assert_native_child_provenance(evidence_root, "registered")
            if arm == "missing-file":
                assert (result["run_state"], result["reason_code"]) == (
                    "incomplete",
                    "native-evidence-incomplete",
                )
                assert mutant["normalized_status"] == "unknown"
                event = _read(
                    root / "state/runs/ra-arithmetic/native-evidence/native-call-child-000004.json"
                )
                assert event["reports"] == [
                    {
                        "nodeid": _NODE,
                        "exc_type": "FileNotFoundError",
                        "kind": "unknown",
                        "outcome": "failed",
                    }
                ]
                assert not (observed / "scheduled-call-phase.json").exists()
                continue
            assert result["run_state"] == "complete" and mutant["normalized_status"] == "killed"
            assert not result["infrastructure_errors"]
            _assert_value_failure(_read(observed / "scheduled-call-phase.json"), original=original)
            assert (root / "fixture/subject.py").read_bytes() == (case / "subject.py").read_bytes()
            recovered = subprocess.run(
                [
                    str(native),
                    "-B",
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    _NODE,
                ],
                cwd=root / "fixture",
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            (tmp_path / "recovery.log").write_text(recovered.stdout + recovered.stderr)
            assert recovered.returncode == 0 and "1 passed" in recovered.stdout


_NODE = "tests/test_exec_child.py::test_exec_child"
_KEY = "subject.x_canonical__mutmut_1"


def _read(path):
    return json.loads(path.read_bytes())


def _assert_value_failure(call, *, original=7):
    assert (call["nodeid"], call["when"], call["selector"]) == (_NODE, "call", _KEY)
    assert (call["exception_type"], call["longrepr"]) == (
        "AssertionError",
        f"assert {original + 1} == {original}",
    )


def _route_inputs():
    if os.environ.get("FORGE85_ROUTE_DIAGNOSTIC_OPT_IN") != "1":
        pytest.skip("LX/RA paired diagnostics are opt-in and not formal qualification")
    base = Path(__file__).resolve().parents[2]
    source = base / "src"
    native = Path(os.environ["FORGE_NATIVE_PYTHON"])
    assert native.is_absolute() and native.is_file()
    assert sys.version_info[:2] == (3, 14)
    assert native.resolve() != Path(sys.executable).resolve()
    for name, path in (("NATIVE", native), ("OUTER", Path(sys.executable))):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == os.environ[f"FORGE85_LD_{name}_SHA256"]
    env = dict(os.environ)
    for name in (
        "MUTANT_UNDER_TEST",
        "FORGE_MUTMUT_NATIVE_EXEC",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "VIRTUAL_ENV",
    ):
        env.pop(name, None)
    env.update(PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE="1")
    return native, env, Path(__file__).resolve().parent / "fixtures"


def _run_route(script, env, directory, label, *args):
    run = subprocess.run(
        [sys.executable, "-B", str(script), *map(str, args)],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    log = directory / f"{label}.log"
    log.write_text(run.stdout + run.stderr)
    assert run.returncode == 0, log.read_text()


def test_ld_caught_recorder_failure_rejects_measurement(tmp_path):
    native, env, assets = _route_inputs()
    template = tmp_path / "template"
    shutil.copytree(assets / "forge85_ld/project", template)
    fixture = template / "tests/test_exec_child.py"
    source = fixture.read_text()
    switch = "INJECT_RECORDER_FAILURE = False"
    assert source.count(switch) == 1
    fixture.write_text(source.replace(switch, "INJECT_RECORDER_FAILURE = True"))
    run = tmp_path / "run"
    report_path = tmp_path / "result.json"
    _run_route(
        assets / "forge85_ld/driver.py",
        env,
        tmp_path,
        "recorder-failure",
        "--native-python",
        native,
        "--template",
        template,
        "--run-root",
        run,
        "--result",
        report_path,
    )

    # The fixture caught this exact exception after calling the real recorder.
    observation = _read(run / "project/observations/caught-recorder-failure.json")
    assert observation == {"attempts": ["subject.x_canonical"], "recorded": True}

    # The production host must not turn the partial runtime hit into credit.
    result = _read(report_path)
    assert result["status"] == "RETURNED"
    assert result["evidence"]["completed_measurement"] is False, result["evidence"]["inventory"]
    assert result["evidence"]["inventory"] == {}
    assert any("incomplete: native hit recorder failed" in error for error in result["infra_errors"])

    (receipts,) = (run / "retained").glob("forge-native-evidence-*/receipts")
    (verdict,) = [_read(path)["payload"] for path in receipts.glob("event-outer-*.json")]
    assert (verdict["accepted"], verdict["reason_code"]) == (False, "native-incomplete")
    assert verdict["stats_ref"] is None and verdict["terminal_meta_ref"] is None
    native_events = [_read(path) for path in receipts.glob("event-native-*.json")]
    (stats,) = [
        row["payload"]
        for row in native_events
        if row["kind"] == "native-operation-start" and row["payload"]["operation"] == "stats"
    ]
    lease = _read(receipts / stats["pytest_producer_lease_ref"]["name"])
    events = [_read(path) for path in receipts.glob(f"event-{lease['producer_id']}-*.json")]
    (call,) = [
        row["payload"]
        for row in events
        if row["kind"] == "test-phase-report"
        and row["nodeid"] == _NODE
        and row["payload"]["when"] == "call"
    ]
    (finish,) = [row["payload"] for row in events if row["kind"] == "pytest-finish"]
    (returned,) = [row["payload"] for row in events if row["kind"] == "pytest-return"]
    assert call["outcome"] == "passed" and finish["session_exitstatus"] == 0
    assert returned["error_type"] == "ValueError" and returned["return_code"] is None


@pytest.mark.parametrize(
    "arm, target_first",
    [
        ("target-first", True),
        ("sibling-first", False),
        ("missing-file", False),
        ("unconsumed", True),
        ("single", True),
    ],
)
def test_registered_node_attribution(tmp_path, arm, target_first):
    native, env, assets = _route_inputs()
    root = tmp_path / arm
    root.mkdir()
    fixture = assets / "forge85_ld/project"
    _run_route(assets / "routes/ra_nodes.py", env, tmp_path, arm, root, fixture, native, arm)
    result = _read(root / "result.json")
    assert result["baseline"]["state"] == "passed", result
    assert result["baseline"]["test_count"] == (1 if arm == "single" else 2)
    assert result["cleanup"]["owned_group_empty"]
    assert result["cleanup"]["owned_mounts_removed"]
    assert not result["cleanup"]["errors"]

    sibling = "tests/test_exec_child.py::test_no_target"
    nodes = [_NODE] if arm == "single" else ([_NODE, sibling] if target_first else [sibling, _NODE])
    evidence = root / "state/runs/ra-arithmetic/native-evidence"
    outer = _read(evidence / "event-outer-000000.json")["payload"]
    if arm in {"missing-file", "unconsumed"}:
        assert outer["accepted"] is False
        assert outer["stats_ref"] is outer["terminal_meta_ref"] is None
        assert outer["owner_cleanup_ref"] is not None, "returned sandbox owner evidence was discarded"
        _assert_registered_refusal_cleanup(evidence, outer, result)
    else:
        assert outer["accepted"] is True and outer["owner_cleanup_ref"] is not None
        assert outer["stats_ref"] is not None and outer["terminal_meta_ref"] is not None
    baseline_invocation = _read(evidence / "baseline-invocation-00-child-000000.json")
    assert baseline_invocation["collected"] == nodes
    assert [(row["nodeid"], row["receipt_ref"] is not None) for row in baseline_invocation["calls"]] == [
        (node, node == _NODE) for node in nodes
    ]
    assert [(row["nodeid"], row["when"], row["outcome"]) for row in baseline_invocation["reports"]] == [
        (node, when, "passed") for node in nodes for when in ("setup", "call", "teardown")
    ]
    stats_invocation = _read(evidence / "native-invocation-child-000001.json")
    assert stats_invocation["phase"] == "stats" and stats_invocation["collected"] == nodes
    raw_selection = [" ".join(nodes)]
    for name in ("config-selected", "config-effective"):
        config = _read(evidence / f"{name}-child-000000.json")
        assert config["fields"]["pytest_add_cli_args_test_selection"] == raw_selection
    start = _read(evidence / "event-pytest-01-000000.json")
    argv = start["payload"]["argv"]
    assert [arg for arg in argv if arg.startswith("/input/")] == ["/input/" + node for node in nodes]
    assert "--rootdir=/input" in argv
    assert "-p code_forge.mutation_engines.pytest_report_plugin" in argv
    assert [row["nodeid"] for row in stats_invocation["calls"]] == nodes
    assert [row["nodeid"] for row in stats_invocation["calls"] if row["receipt_ref"] is not None] == (
        [] if arm == "unconsumed" else [_NODE]
    )
    reports = _read(evidence / "native-call-child-000001.json")["reports"]
    assert [(row["nodeid"], row["outcome"]) for row in reports] == [(node, "passed") for node in nodes]
    observed = root / "preserved"
    if arm != "single":
        assert _read(observed / "sibling-observation.json") == {"ran": True}
    meta = _read(observed / "subject.py.meta")["exit_code_by_key"]
    stats = observed / "mutmut-stats.json"
    if arm == "unconsumed":
        assert _read(observed / "unconsumed-observation.json") == {
            "child_returncode": 0,
            "receipt_exists": True,
        }
        baseline = _read(evidence / "baseline-verified-00-child-000000.json")
        assert baseline["invocation_slot"] == 0
        assert _read(evidence / baseline["receipt_ref"]["name"])["phase_kind"] == "baseline"
        receipt_path = evidence / "child-complete-child-01-child-000000.json"
        receipt = _read(receipt_path)
        assert (receipt["nodeid"], receipt["observed_selector"]) == (_NODE, "stats")
        assert receipt["hits"] == ["subject.x_canonical"]
        assert not stats.exists()
        assert meta == {_KEY: None}
        assert not list(evidence.glob("native-submit-*.json"))
        assert result["outcomes"] == []
        assert (result["run_state"], result["reason_code"]) == (
            "incomplete",
            "missing-completion",
        )
        return

    assert _read(stats)["tests_by_mangled_function_name"] == {"subject.x_canonical": [_NODE]}
    assert meta == {_KEY: 1}
    submit = _read(evidence / "native-submit-child-000000.json")
    assert (submit["mutant_name"], submit["tests"]) == (_KEY, [_NODE])
    native_result = _read(evidence / "native-result-child-000000.json")
    assert (native_result["mutant_name"], native_result["exit_code"]) == (_KEY, 1)
    (mutant,) = result["outcomes"]
    assert mutant["mutant_id"] == _KEY and mutant["native_status"] == "killed"
    if arm == "missing-file":
        (report,) = _read(evidence / "native-call-child-000004.json")["reports"]
        assert (report["nodeid"], report["kind"], report["exc_type"]) == (
            _NODE,
            "unknown",
            "FileNotFoundError",
        )
        assert not (observed / "scheduled-call-phase.json").exists()
        assert mutant["normalized_status"] == "unknown"
        assert result["reason_code"] == "native-evidence-incomplete"
    else:
        _assert_value_failure(_read(observed / "scheduled-call-phase.json"))
        assert mutant["normalized_status"] == "killed"
        assert result["run_state"] == "complete"


@pytest.mark.parametrize(
    "arm,reason",
    [
        ("rejected-receipt", "native-incomplete"),
        ("early-launch", "unsupported"),
        ("cleanup-error", "cleanup-incomplete"),
    ],
)
def test_registered_failure_verdict(tmp_path, arm, reason):
    native, env, assets = _route_inputs()
    root = tmp_path / arm
    root.mkdir()
    fixture = assets / "forge85_ld/project"
    _run_route(assets / "routes/ra_nodes.py", env, tmp_path, arm, root, fixture, native, arm)
    result = _read(root / "result.json")
    assert result["run_state"] == "incomplete", result
    evidence = root / "state/runs/ra-arithmetic/native-evidence"
    outer = _read(evidence / "event-outer-000000.json")
    assert outer["payload"]["accepted"] is False
    assert outer["payload"]["reason_code"] == reason
    if arm == "rejected-receipt":
        _assert_registered_refusal_cleanup(evidence, outer["payload"], result)
    else:
        assert outer["payload"]["owner_cleanup_ref"] is None
    assert outer["payload"]["terminal_meta_ref"] is None
    assert not (evidence / "child-departure-reconciled-child-000000.json").exists()
    baseline = _read(evidence / "descriptor-baseline-00-child-000000.json")
    assert outer["run_id"] == baseline["run_id"]
    assert outer["original_input_sha256"] == baseline["original_input_sha256"]
    if arm == "early-launch":
        assert not (evidence / "descriptor-native-registered.json").exists()
    if arm == "cleanup-error":
        assert not result["cleanup"]["owned_group_empty"]
    if arm != "rejected-receipt":
        return
    stats_events = [_read(path) for path in sorted(evidence.glob("event-pytest-01-*.json"))]
    [rejected] = [event for event in stats_events if event["kind"] == "request-consumed"]
    assert rejected["payload"]["state"] == "rejected"
    assert rejected["payload"]["completion_ref"] is None
    assert rejected["payload"]["merged_hits"] == []
    assert rejected["payload"]["wait_returncode"] == 0
    assert rejected["payload"]["waited_child_pid"] > 0
    assert rejected["payload"]["wait_owner_pid"] == rejected["producer_pid"]
    [child] = [_read(path) for path in evidence.glob("event-child-01-*.json")]
    assert rejected["payload"]["waited_child_pid"] == child["producer_pid"]
    [closed] = [
        event for event in stats_events if event["kind"] == "call-closed" and event["nodeid"] == _NODE
    ]
    assert closed["payload"]["accepted"] is False
    assert len(closed["payload"]["consumed_refs"]) == 1
    assert not (root / "preserved/mutmut-stats.json").exists()
    assert not list(evidence.glob("native-submit-*.json"))


def _assert_registered_refusal_cleanup(evidence, outer, result):
    ref = outer["owner_cleanup_ref"]
    assert ref is not None
    raw = (evidence / ref["name"]).read_bytes()
    assert (len(raw), hashlib.sha256(raw).hexdigest()) == (ref["bytes"], ref["sha256"])
    cleanup = json.loads(raw)
    assert cleanup["launcher"] == "registered"
    assert cleanup["stats_ref"] is None
    assert not (evidence / "owner-native-stats-child-000000.json").exists()
    baseline, native = cleanup["commands"]
    assert (baseline["phase"], baseline["slot"], baseline["exit_code"]) == ("baseline", 0, 0)
    assert (native["phase"], native["slot"]) == ("native", None)
    assert native["exit_code"] == result["command_receipts"][-1]["exit_code"]
    assert native["exit_code"] == (0 if result["reason_code"] == "native-evidence-incomplete" else 1)
    assert all(
        row["placement_verified"]
        and row["cgroup_removed"]
        and row["owner_thread_joined"]
        and not row["timed_out"]
        for row in cleanup["commands"]
    )


def test_native_cached_collect_only_receipt(tmp_path):
    native, env, _ = _route_inputs()
    (tmp_path / "subject.py").write_text("def canonical(): return 7\n")
    (tmp_path / "setup.cfg").write_text(
        "[mutmut]\nsource_paths = subject.py\ntrack_dependencies = false\n"
        "pytest_add_cli_args =\n    -k\n    test_keep\n"
    )
    script = r"""
import json
from pathlib import Path
import pytest
from mutmut.__main__ import collect_or_load_stats
from mutmut.runners.harness import ListAllTestsResult, PytestRunner
from mutmut.stats import save_stats, state
from mutmut.workers.isolation import ForkRunner
from code_forge._mutation_native_compat import (
    _NativeCourseEvents, _config_event_body, _config_event_lease, _file_ref, _json_bytes,
    _list_all_records, _publish_course_event, issue_baseline, observe_native_runner,
)

root = Path("evidence").resolve()
mutants = Path("mutants")
mutants.mkdir()
(mutants / "test_discovery.py").write_text(
    "def test_keep():\n    raise RuntimeError('collect-only executed a body')\n"
    "def test_hide():\n    raise RuntimeError('collect-only executed a body')\n"
)
selected = "test_discovery.py::test_keep"
excluded = "test_discovery.py::test_hide"
state().duration_by_test[selected] = 1.0
save_stats()
assert (mutants / "mutmut-stats.json").is_file()
issued = issue_baseline(root, slot=0)
run = json.loads(issued["descriptor"])
run.update(
    original_input_sha256="1" * 64,
    declaration_sha256="2" * 64,
    requested_settings_digest="3" * 64,
    declaration={"tests": []},
)
# This controls only the vendor cache/runner seam, not full config admission.
admission = {
    "run_descriptor_ref": None,
    "selected_ref": {"sha256": "4" * 64},
    "effective_ref": {"sha256": "5" * 64},
    "selector": "setup-default",
}
import os
admission_path = root / "fixture-config.json"
admission_path.write_bytes(_json_bytes(admission) + b"\n")
admission_ref = _file_ref(admission_path.name, admission_path.read_bytes())
_publish_course_event(
    root, lease_ref=_config_event_lease(root, run),
    event=_config_event_body(run, admission, os.getpid(), os.getppid()),
)
events = _NativeCourseEvents(root, run, admission_ref)
seen = []
new = "test_discovery.py::test_keep_new"
with (mutants / "test_discovery.py").open("a") as file:
    file.write(
        "def test_keep_new():\n"
        "    from pathlib import Path\n"
        "    from mutmut.stats import record_trampoline_hit\n"
        "    Path('incremental-ran').write_text('ran')\n"
        "    record_trampoline_hit('subject.x_canonical')\n"
    )

class ObservedRealRunner(ForkRunner):
    def list_all_tests(self):
        assert (root / "event-native-000001.json").is_file()
        assert not (root / "event-native-000002.json").exists()
        result = super().list_all_tests()
        seen.append(result)
        return result

    def collect_stats(self, tests):
        start = json.loads((root / "event-native-000003.json").read_bytes())
        assert start["payload"]["tests"] == list(tests) == [new]
        assert not (root / "event-native-000004.json").exists()
        return super().collect_stats(tests)

runner = observe_native_runner(
    ObservedRealRunner(max_workers=1, test_runner=PytestRunner()),
    binding={"run_descriptor": run, "native_course_events": events},
    evidence=root,
)
original = pytest.main
collect_or_load_stats(runner)
assert pytest.main is original
assert len(seen) == 1 and type(seen[0]) is ListAllTestsResult
assert seen[0].ids == {selected, new}
assert len(runner.observations) == 2 and runner.observations[0][1] is seen[0]
assert runner.observations[1][0] == "stats" and runner.observations[1][2] == 0
assert state().tests_by_mangled_function_name["subject.x_canonical"] == {new}
assert (mutants / "incremental-ran").read_text() == "ran"
refs = _list_all_records(root, run)
assert len(refs) == 3
start, end, invocation = [json.loads((root / ref["name"]).read_bytes()) for ref in refs]
assert start["invocation_slot"] == invocation["invocation_slot"] == 1
assert end["result"] == {"kind": "list-all", "ids": sorted([selected, new])}
assert invocation["collect_only"] is True
assert invocation["collected"] == [selected, new] and invocation["deselected"] == [excluded]
for slot, sequence, expected in (
    (1, 1, end["result"]),
    (2, 3, {"kind": "exit-code", "return_code": 0}),
):
    path = root / f"event-native-{sequence:06d}.json"
    op = json.loads(path.read_bytes())
    op_end = json.loads((root / f"event-native-{sequence + 1:06d}.json").read_bytes())
    pytest_receipt = json.loads((root / f"native-invocation-child-{slot:06d}.json").read_bytes())
    assert op["payload"]["pytest_producer_lease_ref"] == pytest_receipt["pytest_lease_ref"]
    ref = _file_ref(path.name, path.read_bytes())
    assert pytest_receipt["native_start_ref"] == ref
    assert op_end["payload"] == {"start_ref": ref, "result": expected}

assert invocation["calls"] == invocation["reports"] == []
assert [event["kind"] for event in invocation["events"]] == [
    "pytest-start", "plugin-admitted", "collection-complete",
    "invocation-closed", "pytest-finish", "pytest-return",
]
assert not list(root.glob("request-*.json"))
assert not list(root.glob("child-complete-*.json"))

end_path = root / refs[1]["name"]
end_raw = end_path.read_bytes()
end_path.unlink()
with pytest.raises(FileNotFoundError):
    _list_all_records(root, run)
end_path.write_bytes(end_raw)
wrong = {**end, "result": {"kind": "list-all", "ids": [excluded]}}
end_path.write_bytes(_json_bytes(wrong) + b"\n")
with pytest.raises(ValueError, match="list result differs"):
    _list_all_records(root, run)
end_path.write_bytes(end_raw)
invocation_path = root / refs[2]["name"]
invocation_raw = invocation_path.read_bytes()
changed = dict(invocation, calls=[{"nodeid": selected, "receipt_ref": None}])
data = _json_bytes(changed) + b"\n"
invocation_path.write_bytes(data)
rewired = dict(end, invocation_ref=_file_ref(invocation_path.name, data))
end_path.write_bytes(_json_bytes(rewired) + b"\n")
with pytest.raises(ValueError, match="list result differs"):
    _list_all_records(root, run)
end_path.write_bytes(end_raw)
invocation_path.write_bytes(invocation_raw)
assert _list_all_records(root, run) == refs

# A delegated exception keeps its type and object. Capture only its class,
# not its private text, and keep explicit None separate from an empty list.
inner = ObservedRealRunner(max_workers=1, test_runner=PytestRunner())
error = RuntimeError("not part of the receipt")
def refuses(tests):
    assert tests is None
    assert (root / "event-native-000005.json").is_file()
    raise error
inner.collect_stats = refuses
failure = observe_native_runner(
    inner, binding={"run_descriptor": run, "native_course_events": events}, evidence=root,
)
with pytest.raises(RuntimeError) as raised:
    failure.collect_stats(None)
assert raised.value is error and pytest.main is original
start_path = root / "event-native-000005.json"
failed_start = json.loads(start_path.read_bytes())
failed_end = json.loads((root / "event-native-000006.json").read_bytes())
assert failed_start["payload"]["tests"] is None
assert failed_end["payload"] == {
    "start_ref": _file_ref(start_path.name, start_path.read_bytes()),
    "result": {"kind": "exception", "error_type": "RuntimeError"},
}

sentinel = object()
def unusual():
    return sentinel
inner.list_all_tests = unusual
assert failure.list_all_tests() is sentinel
assert not (root / "event-native-000008.json").exists()
"""
    result = subprocess.run(
        [str(native), "-B", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    (tmp_path / "cached-collect.log").write_text(result.stdout + result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
