"""Draft LD paired diagnostic. This node is not an authorization or full qualification."""

import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys

import pytest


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
        assert (
            hashlib.sha256(native.read_bytes()).hexdigest()
            == os.environ["FORGE85_LD_NATIVE_SHA256"]
        )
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
        root = run / "project"
        obs = root / "observations"
        stats = json.loads((obs / "preserved/mutmut-stats.json").read_bytes())
        assert stats["tests_by_mangled_function_name"] == {
            "subject.x_canonical": [node]
        }
        meta = json.loads((obs / "preserved/subject.py.meta").read_bytes())
        assert meta["exit_code_by_key"] == {key: 1}
        scheduled = json.loads((obs / "scheduled-observation.json").read_bytes())
        assert scheduled["selector"] == key and scheduled["process_returncode"] == 0
        assert scheduled["receipt"]["outcome"] == "returned"
        assert scheduled["receipt"]["value"] == 8
        call = json.loads((obs / "scheduled-call-phase.json").read_bytes())
        assert (call["nodeid"], call["when"], call["selector"]) == (node, "call", key)
        assert (
            call["exception_type"] == "AssertionError"
            and call["longrepr"] == "assert 8 == 7"
        )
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
        shutil.copytree(
            assets / "project", template, ignore=shutil.ignore_patterns("__pycache__")
        )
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
        assert (template / "subject.py").read_bytes() == (
            root / "subject.py"
        ).read_bytes()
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
            (record,) = project.glob(".forge-native-evidence-*/" + name)
            return json.loads(record.read_bytes())

        missing_project = missing / "project"
        missing_stats = json.loads(
            (missing_project / "observations/preserved/mutmut-stats.json").read_bytes()
        )
        assert missing_stats["tests_by_mangled_function_name"] == {
            "subject.x_canonical": [node]
        }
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
            native_call = read_evidence(project, "native-call-child-000001.json")
            assert native_call["teardown_failed"] is False
            (row,) = native_call["reports"]
            assert (row["nodeid"], row["exc_type"], row["kind"]) == (
                node,
                exception,
                kind,
            )
        assert not missing_report["evidence"]["completed_measurement"]
        assert missing_report["evidence"]["inventory"] == {}
        assert any(
            "mutation kill is not verified" in err
            for err in missing_report["infra_errors"]
        )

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
            assert (
                launch["ambient_value_at_subprocess_launch"]
                == "{this is not a declaration"
            )
            observed = launch["expected_hashes"]
            if arm == "absent":
                assert observed and all(value is None for value in observed.values())
                assert not list((root / "project").rglob("descriptor-*.json"))
                continue
            raw = (root / "declaration.json").read_bytes().removesuffix(b"\n")
            assert (
                observed["native_exec_expected_raw_sha256"]
                == hashlib.sha256(raw).hexdigest()
            )
            project = root / "project"
            (descriptor_path,) = project.glob(".forge-native-evidence-*/descriptor-native-legacy-detached.json")
            descriptor = _read(descriptor_path)
            assert descriptor["launcher"] == "legacy-detached"
            _assert_value_failure(
                _read(project / "observations/scheduled-call-phase.json")
            )

    def test_ra(self, tmp_path):
        native, env, assets = _route_inputs()
        fixture = assets / "forge85_ld/project"
        for arm, script in (("value", "ra.py"), ("missing-file", "ra_missing.py")):
            root = tmp_path / arm
            root.mkdir()
            _run_route(
                assets / "routes" / script, env, tmp_path, arm, root, fixture, native
            )
            result = _read(root / "result.json")
            assert result["baseline"]["state"] == "passed"
            assert result["baseline"]["test_count"] == 1
            assert (
                result["cleanup"]["owned_group_empty"]
                and result["cleanup"]["owned_mounts_removed"]
            )
            assert not result["cleanup"]["errors"]
            [mutant] = result["outcomes"]
            assert mutant["mutant_id"] == _KEY and mutant["native_status"] == "killed"
            observed = root / "preserved"
            stats = _read(observed / "mutmut-stats.json")
            assert stats["tests_by_mangled_function_name"] == {
                "subject.x_canonical": [_NODE]
            }
            assert _read(observed / "subject.py.meta")["exit_code_by_key"] == {_KEY: 1}
            child = _read(observed / "scheduled-observation.json")
            assert child["selector"] == _KEY and child["process_returncode"] == 0
            assert child["receipt"]["value"] == 8
            if arm == "missing-file":
                assert (result["run_state"], result["reason_code"]) == (
                    "incomplete",
                    "native-evidence-incomplete",
                )
                assert mutant["normalized_status"] == "unknown"
                event = _read(
                    root
                    / "state/runs/ra-arithmetic/native-evidence/native-call-child-000001.json"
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
            assert (
                result["run_state"] == "complete"
                and mutant["normalized_status"] == "killed"
            )
            assert not result["infrastructure_errors"]
            _assert_value_failure(_read(observed / "scheduled-call-phase.json"))
            assert (root / "fixture/subject.py").read_bytes() == (
                fixture / "subject.py"
            ).read_bytes()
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


def _assert_value_failure(call):
    assert (call["nodeid"], call["when"], call["selector"]) == (_NODE, "call", _KEY)
    assert (call["exception_type"], call["longrepr"]) == (
        "AssertionError",
        "assert 8 == 7",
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
        assert (
            hashlib.sha256(path.read_bytes()).hexdigest()
            == os.environ[f"FORGE85_LD_{name}_SHA256"]
        )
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
    _run_route(
        assets / "routes/ra_nodes.py", env, tmp_path, arm, root, fixture, native, arm
    )
    result = _read(root / "result.json")
    assert result["baseline"]["state"] == "passed", result
    assert result["baseline"]["test_count"] == (1 if arm == "single" else 2)
    assert result["cleanup"]["owned_group_empty"]
    assert result["cleanup"]["owned_mounts_removed"]
    assert not result["cleanup"]["errors"]

    sibling = "tests/test_exec_child.py::test_no_target"
    nodes = (
        [_NODE]
        if arm == "single"
        else ([_NODE, sibling] if target_first else [sibling, _NODE])
    )
    evidence = root / "state/runs/ra-arithmetic/native-evidence"
    reports = _read(evidence / "native-call-child-000000.json")["reports"]
    assert [(row["nodeid"], row["outcome"]) for row in reports] == [
        (node, "passed") for node in nodes
    ]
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
        (receipt_path,) = evidence.glob("child-complete-*.json")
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

    assert _read(stats)["tests_by_mangled_function_name"] == {
        "subject.x_canonical": [_NODE]
    }
    assert meta == {_KEY: 1}
    submit = _read(evidence / "native-submit-child-000000.json")
    assert (submit["mutant_name"], submit["tests"]) == (_KEY, [_NODE])
    native_result = _read(evidence / "native-result-child-000000.json")
    assert (native_result["mutant_name"], native_result["exit_code"]) == (_KEY, 1)
    (mutant,) = result["outcomes"]
    assert mutant["mutant_id"] == _KEY and mutant["native_status"] == "killed"
    if arm == "missing-file":
        (report,) = _read(evidence / "native-call-child-000001.json")["reports"]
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
