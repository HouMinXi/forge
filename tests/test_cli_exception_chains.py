"""Preserve failure causes when translating errors for command-line callers."""

import io
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from code_forge import cli
from code_forge.backend import BackendConfig
from code_forge.baseline import BaselineResolutionError, ResolvedReview
from code_forge.cli import _run_hold_loop as run_hold_loop
from code_forge.errors import CliError, CoverageConfigError
from code_forge.state import Verdict
from tests.mcp_sdk_helpers import client_timeout, connected_session, wire_field


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """Use real CLI control flow; keep model calls outside these tests."""
    monkeypatch.chdir(tmp_path)
    # A temporary directory may live inside the caller's Git checkout.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent.resolve()))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    monkeypatch.setenv("FORGE_PROJECT_DIR", str(tmp_path))
    args = cli._build_parser().parse_args(
        [
            "review",
            "--allow-main",
            "--backend",
            "test",
            "--registry",
            "custom.yaml",
            "--falsification-engine",
            "stub",
            "a.py",
        ]
    )
    (tmp_path / "custom.yaml").write_text("tools: {}\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    backend = BackendConfig(
        name="test", type="api", format="openai", base_url="https://example.invalid", model="test"
    )
    monkeypatch.setattr("code_forge.outlet_resolver.resolve_outlet", lambda *a, **kw: "subprocess")
    monkeypatch.setattr("code_forge.backend.resolve_backend", lambda *a, **kw: backend)
    monkeypatch.setattr(cli, "_check_backend_credentials", lambda *a, **kw: None)
    monkeypatch.setattr("code_forge.user_config.load_user_retry", dict)
    monkeypatch.setattr(cli, "_run_hold_loop", Mock(return_value=Verdict.PASS))
    args.report_version = "v1"
    return tmp_path, args


def test_missing_registry_preserves_file_error(pipeline):
    root, args = pipeline
    args.registry = "missing-registry.yaml"
    with pytest.raises(CliError, match="registry load failed") as caught:
        cli._run(args, {"FORGE_PROJECT_DIR": str(root)}, root)
    assert isinstance(caught.value.__cause__, FileNotFoundError)


def test_baseline_preserves_resolution_error(pipeline, monkeypatch):
    root, args = pipeline
    error = BaselineResolutionError("missing ref")
    monkeypatch.setattr(cli, "resolve_baseline", Mock(side_effect=error))
    with pytest.raises(CliError, match="baseline resolution failed") as caught:
        cli._run(args, {"FORGE_PROJECT_DIR": str(root)}, root)
    assert caught.value.__cause__ is error


def test_snapshot_preserves_resolution_error(pipeline, monkeypatch):
    root, args = pipeline
    error = BaselineResolutionError("broken snapshot")
    resolved = ResolvedReview(
        source_files=[root / "a.py"], baseline_content=None, git_diff=None, mode_hint="non-git"
    )
    monkeypatch.setattr(cli, "resolve_baseline", Mock(side_effect=[resolved, error]))
    monkeypatch.setattr("code_forge.snapshot.find_existing_snapshot", lambda *a: root / "snapshot")
    with pytest.raises(CliError, match="snapshot baseline resolution failed") as caught:
        cli._run(args, {"FORGE_PROJECT_DIR": str(root)}, root)
    assert caught.value.__cause__ is error


def test_malformed_coverage_preserves_config_error(pipeline):
    root, args = pipeline
    directory = root / ".code-forge"
    directory.mkdir()
    (directory / "coverage.yaml").write_text("[]\n", encoding="utf-8")
    with pytest.raises(CliError, match="coverage.yaml") as caught:
        cli._run(args, {"FORGE_PROJECT_DIR": str(root)}, root)
    assert isinstance(caught.value.__cause__, CoverageConfigError)


def test_missing_contract_preserves_file_error(tmp_path):
    with pytest.raises(CliError, match="not found") as caught:
        cli._load_contract_file(str(tmp_path / "missing.md"))
    assert isinstance(caught.value.__cause__, FileNotFoundError)


def test_invalid_contract_preserves_decode_error(tmp_path):
    path = tmp_path / "contract.md"
    path.write_bytes(b"\xff")
    with pytest.raises(CliError, match="not valid UTF-8") as caught:
        cli._load_contract_file(str(path))
    assert isinstance(caught.value.__cause__, UnicodeDecodeError)


@pytest.mark.parametrize("error", [PermissionError("denied"), OSError("disk failure")])
def test_contract_read_preserves_original_error(tmp_path, monkeypatch, error):
    # Inject only the filesystem failure; the real loader translates it.
    monkeypatch.setattr(cli.Path, "read_text", Mock(side_effect=error))
    with pytest.raises(CliError) as caught:
        cli._load_contract_file(str(tmp_path / "contract.md"))
    assert caught.value.__cause__ is error


def test_closed_contract_stdin_preserves_value_error(monkeypatch):
    stream = io.BytesIO(b"contract")
    stream.close()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stream))
    with pytest.raises(CliError, match="cannot read") as caught:
        cli._load_contract_file("-")
    assert isinstance(caught.value.__cause__, ValueError)


def test_invalid_contract_stdin_preserves_decode_error(monkeypatch):
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"\xff")))
    with pytest.raises(CliError, match="not valid UTF-8") as caught:
        cli._load_contract_file("-")
    assert isinstance(caught.value.__cause__, UnicodeDecodeError)


def test_invalid_focus_preserves_decode_error(tmp_path):
    path = tmp_path / "focus.md"
    path.write_bytes(b"\xff")
    with pytest.raises(CliError, match="not valid UTF-8") as caught:
        cli._load_focus_file(str(path))
    assert isinstance(caught.value.__cause__, UnicodeDecodeError)


def test_malformed_siblings_preserves_yaml_error(tmp_path):
    path = tmp_path / "gate.yaml"
    path.write_text("siblings: [\n", encoding="utf-8")
    with pytest.raises(CliError, match="malformed gate.yaml") as caught:
        cli._load_gate_siblings(path)
    assert isinstance(caught.value.__cause__, yaml.YAMLError)


def test_init_file_collision_preserves_os_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".code-forge").write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["code-forge", "init"])
    with pytest.raises(CliError, match="not a directory") as caught:
        cli.main()
    assert isinstance(caught.value.__cause__, FileExistsError)


def test_escaping_whole_file_path_preserves_value_error(tmp_path):
    args = cli._build_parser().parse_args(["review", "--whole-file", "../outside.py"])
    with pytest.raises(CliError, match="escapes repo root") as caught:
        cli._resolve_whole_file_specs(args, tmp_path)
    assert isinstance(caught.value.__cause__, ValueError)


def test_interrupt_suppresses_traceback_context(monkeypatch, capsys):
    # Replace the review boundary, not main's exception handling.
    monkeypatch.setattr(cli, "_run", Mock(side_effect=KeyboardInterrupt()))
    monkeypatch.setattr(sys, "argv", ["code-forge", "review"])
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 130
    assert caught.value.__suppress_context__ is True
    assert caught.value.__cause__ is None
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 2
    assert lines[0] == "code-forge: interrupted"
    assert lines[1].endswith("command done: exit=130")


def test_ci_publishes_live_attribution_without_opt_in(pipeline, monkeypatch, capsys):
    import json

    from code_forge.state import Mode, save_state
    from tests.test_host_attributed_view import _captured, _interrupt, _state

    root, args = pipeline
    args.mode = "ci"
    interrupt = _interrupt("adversarial", kind="no_json")

    def failed_review(*, l1_provider, state_path, **kwargs):
        assert kwargs["mode"] is Mode.CI
        digest = save_state(_state([interrupt]), state_path, capture_sha256=True)
        l1_provider.last_host_attribution = {
            "state_sha256": digest,
            "captured": [_captured(interrupt, kind="no_json")],
            "booked": [],
        }
        return Verdict.FAIL

    monkeypatch.setattr(cli, "_run_hold_loop", failed_review)
    verdict = cli._run(args, {"FORGE_PROJECT_DIR": str(root)}, root)
    output = capsys.readouterr()
    assert verdict is Verdict.FAIL
    run = json.loads(output.out)["runs"][0]
    assert len(run["results"]) == 1
    assert run["properties"]["hostAttribution"] == {
        "version": 1,
        "remainingProductPathCount": 0,
        "attributedInterruptCount": 1,
        "attributedReceiptBlockCount": 0,
    }
    assert "code-forge: FAIL findings=1 " in output.err
    assert "code-forge: host-attributed " not in output.err


@pytest.mark.parametrize("case", ["normal", "interrupted", "mixed", "stale", "disabled", "ci"])
def test_opt_in_local_host_attribution_json(pipeline, monkeypatch, capsys, case):
    import json

    from code_forge.state import Mode, save_state
    from tests.test_host_attributed_view import (
        _booked,
        _captured,
        _interrupt,
        _product,
        _receipt,
        _state,
    )

    root, args = pipeline
    options = [] if case == "disabled" else ["--local-attribution-json"]
    args.local_attribution_json = (
        cli._build_parser().parse_args(["review", *options]).local_attribution_json
    )
    args.mode = "ci" if case == "ci" else "local"
    mode = Mode.CI if case == "ci" else Mode.LOCAL
    verdict = Verdict.PASS if case == "normal" else Verdict.FAIL
    interrupt = _interrupt("adversarial", kind="no_json")
    receipt = _receipt("pass did not complete: c1p3 status=error")
    findings = [] if case == "normal" else [interrupt, receipt]
    if case == "mixed":
        findings.append(_product())

    def complete_review(*, l1_provider, state_path, **kwargs):
        assert kwargs["mode"] is mode
        state = _state(findings, mode=mode)
        state.verdict = verdict
        digest = save_state(state, state_path, capture_sha256=True)
        if findings:
            l1_provider.last_host_attribution = {
                "state_sha256": "0" * 64 if case == "stale" else digest,
                "captured": [_captured(interrupt, kind="no_json")],
                "booked": [_booked(receipt)],
            }
        return verdict

    monkeypatch.setattr(cli, "_run_hold_loop", complete_review)
    assert cli._run(args, {"FORGE_PROJECT_DIR": str(root)}, root) is verdict
    output = capsys.readouterr()
    prefix = "code-forge: host-attribution-json "
    rows = [line.removeprefix(prefix) for line in output.err.splitlines() if line.startswith(prefix)]
    if case in {"disabled", "ci"}:
        assert rows == []
        if case == "ci":
            assert len(json.loads(output.out)["runs"][0]["results"]) == 2
        return
    assert prefix not in output.out
    (row,) = rows
    expected = None
    if case in {"interrupted", "mixed"}:
        expected = {
            "version": 1,
            "remainingProductPathCount": int(case == "mixed"),
            "attributedInterruptCount": 1,
            "attributedReceiptBlockCount": 1,
        }
    assert json.loads(row) == {"hostAttribution": expected}


@pytest.mark.parametrize("fault", ["denied", "bad-json", "old-schema", "bad-shape", "bad-encoding"])
def test_local_attribution_read_failure_preserves_exit(pipeline, monkeypatch, capsys, fault):
    from pathlib import Path

    from code_forge.state import Mode, State, save_state

    _, _args = pipeline
    read_bytes = Path.read_bytes
    reads = []

    def complete_review(*, l1_provider, state_path, **kwargs):
        assert kwargs["mode"] is Mode.LOCAL
        digest = save_state(
            State(mode=Mode.LOCAL, verdict=Verdict.PASS), state_path, capture_sha256=True
        )

        def read_report_state(path):
            if path != state_path:
                return read_bytes(path)
            reads.append(path)
            if fault == "denied":
                raise PermissionError("fixture: state read denied")
            return {
                "bad-json": b"{",
                "old-schema": b'{"schema_version": -1}',
                "bad-shape": b"[]",
                "bad-encoding": b"\xff",
            }[fault]

        monkeypatch.setattr(Path, "read_bytes", read_report_state)
        l1_provider.last_host_attribution = {"state_sha256": digest}
        return Verdict.PASS

    monkeypatch.setattr(cli, "_run_hold_loop", complete_review)
    argv = [
        "code-forge",
        "review",
        "--mode",
        "local",
        "--allow-main",
        "--backend",
        "test",
        "--registry",
        "custom.yaml",
        "--falsification-engine",
        "stub",
        "a.py",
    ]
    prefix = "code-forge: host-attribution-json "
    monkeypatch.setattr(sys, "argv", argv[:])
    assert cli.main() == 0
    assert reads == []
    assert prefix not in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", [*argv, "--local-attribution-json"])
    exit_code = cli.main()
    stderr = capsys.readouterr().err
    assert len(reads) == 1
    assert exit_code == 0, stderr
    assert "Traceback" not in stderr
    assert [line for line in stderr.splitlines() if line.startswith(prefix)] == [
        prefix + '{"hostAttribution": null}'
    ]


@pytest.mark.parametrize(
    "case",
    [
        "healthy",
        "interrupted",
        "mixed",
        "stale",
        "wrong-verdict",
        "denied",
        "existing",
        "hold",
        "overlap",
        "lock-destination",
    ],
)
def test_versioned_local_report_at_review_exit(pipeline, monkeypatch, capsys, case):
    import json

    from code_forge.state import Mode, save_state
    from tests.test_host_attributed_view import (
        _booked,
        _captured,
        _interrupt,
        _product,
        _receipt,
        _state,
    )

    root, _args = pipeline
    lock_path = root / ".code-forge" / "code-forge.lock"
    report = lock_path if case == "lock-destination" else root / "report.json"
    interrupt = _interrupt("adversarial", kind="no_json")
    receipt = _receipt("pass did not complete: c1p3 status=error")
    verdict = {
        "healthy": Verdict.PASS,
        "existing": Verdict.PASS,
        "hold": Verdict.PENDING,
        "lock-destination": Verdict.PASS,
    }.get(case, Verdict.FAIL)
    findings = [] if verdict is Verdict.PASS else [interrupt, receipt]
    if case == "mixed":
        findings.append(_product())

    def settle(*, l1_provider, state_path, **kwargs):
        assert kwargs["mode"] is Mode.LOCAL
        state = _state(findings, mode=Mode.LOCAL)
        state.verdict = Verdict.PASS if case == "wrong-verdict" else verdict
        digest = save_state(state, state_path, capture_sha256=True)
        if findings:
            l1_provider.last_host_attribution = {
                "state_sha256": "0" * 64 if case == "stale" else digest,
                "captured": [_captured(interrupt, kind="no_json")],
                "booked": [_booked(receipt)],
            }
        return verdict

    monkeypatch.setattr(cli, "_run_hold_loop", settle)
    if case == "denied":
        monkeypatch.setattr(cli, "_load_report_state", Mock(side_effect=PermissionError))
    if case == "existing":
        report.write_bytes(b"keep\n")

    if case == "overlap":
        original_exit = cli.ForgeLock.__exit__

        def replace_after_unlock(lock, *exc):
            result = original_exit(lock, *exc)
            assert not lock_path.exists()
            replacement = _state([_product()], mode=Mode.LOCAL)
            replacement.verdict = Verdict.PASS
            save_state(replacement, root / ".code-forge" / "state.json")
            return result

        monkeypatch.setattr(cli.ForgeLock, "__exit__", replace_after_unlock)

    # Deliberately use the environment so an implicit CI switch fails this test.
    monkeypatch.setenv("FORGE_MODE", "local")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "code-forge",
            "review",
            "--allow-main",
            "--backend",
            "test",
            "--registry",
            "custom.yaml",
            "--falsification-engine",
            "stub",
            "--report-version",
            "local-v1",
            "--json-report-file",
            str(report),
            "a.py",
        ],
    )
    assert cli.main() == {"PASS": 0, "FAIL": 1, "PENDING": 3}[verdict.value]
    output = capsys.readouterr()
    assert "host-attribution-json " not in output.err
    assert '"reportVersion"' not in output.out + output.err
    assert not list(root.glob(".forge-local-report-*"))
    if case == "existing":
        assert report.read_bytes() == b"keep\n"
        assert "LOCAL JSON report not published; review result unchanged" in output.err
    elif case == "hold":
        assert not report.exists()
    elif case == "lock-destination":
        assert not report.exists()
        assert "LOCAL JSON report not published; review result unchanged" in output.err
    else:
        expected = None
        if case in {"interrupted", "mixed", "overlap"}:
            expected = {
                "version": 1,
                "remainingProductPathCount": int(case == "mixed"),
                "attributedInterruptCount": 1,
                "attributedReceiptBlockCount": 1,
            }
        assert json.loads(report.read_bytes()) == {
            "reportVersion": "local-v1",
            "mode": "local",
            "verdict": verdict.value,
            "hostAttribution": expected,
        }


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (["--mode", "ci"], "requires ordinary single-repository LOCAL"),
        (["--canary"], "requires ordinary single-repository LOCAL"),
        (["--whole-file", "a.py"], "requires ordinary single-repository LOCAL"),
        (["--outlet", "inline"], "requires ordinary single-repository LOCAL"),
        (["--scope-ticket-dir", "scope"], "requires ordinary single-repository LOCAL"),
        (["--diagnostic-ticket-dir", "diagnostic"], "requires ordinary single-repository LOCAL"),
    ],
)
def test_versioned_local_report_rejects_other_routes_before_review(
    tmp_path, monkeypatch, options, expected
):
    path = tmp_path / "unused.json"
    args = cli._build_parser().parse_args(
        ["review", "--report-version", "local-v1", "--json-report-file", str(path), *options]
    )
    probe = Mock(side_effect=AssertionError("repository probe reached"))
    monkeypatch.setattr(cli, "is_git_repo", probe)
    with pytest.raises(CliError, match=expected):
        cli._run(args, {"FORGE_MODE": "local"}, tmp_path)
    probe.assert_not_called()
    assert not path.exists()


@pytest.mark.parametrize(
    "options", [["--report-version", "local-v1"], ["--json-report-file", "unused.json"]]
)
def test_versioned_local_report_requires_both_options(tmp_path, options):
    args = cli._build_parser().parse_args(["review", *options])
    with pytest.raises(CliError, match="must be used together"):
        cli._run(args, {"FORGE_MODE": "local"}, tmp_path)


def test_versioned_local_report_does_not_replace_symlink(tmp_path):
    from code_forge.local_review_report import publish_local_review_report

    target = tmp_path / "existing"
    target.write_bytes(b"keep\n")
    link = tmp_path / "report.json"
    try:
        link.symlink_to(target)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks unavailable: {type(exc).__name__}")
    with pytest.raises(FileExistsError):
        publish_local_review_report(link, Verdict.PASS, None)
    assert link.is_symlink()
    assert target.read_bytes() == b"keep\n"
    assert not list(tmp_path.glob(".forge-local-report-*"))


@pytest.mark.parametrize(
    "case",
    [
        "healthy",
        "interruption",
        "oversize-sarif",
        "oversize-sarif-stale",
        "mixed-with-independent-receipt",
        "stale",
        "wrong-mode",
        "wrong-verdict",
        "missing",
        "existing-destination",
        "lock-destination",
        "replaced-after-unlock",
    ],
)
def test_versioned_ci_report_preserves_legacy_streams(pipeline, monkeypatch, capsys, case):
    import json

    from code_forge.state import Mode, save_state
    from tests.test_host_attributed_view import (
        _booked,
        _captured,
        _interrupt,
        _product,
        _receipt,
        _state,
    )

    root, baseline = pipeline
    lock_path = root / ".code-forge" / "code-forge.lock"
    report = lock_path if case == "lock-destination" else root / "report.json"
    if case == "existing-destination":
        report.write_text("keep\n", encoding="utf-8")
    if case.startswith("oversize-sarif"):
        build_sarif_log = cli.build_sarif_log

        def build_oversize(*args, **kwargs):
            log = build_sarif_log(*args, **kwargs)
            log["runs"][0].setdefault("properties", {})["fixturePadding"] = "x" * (1024 * 1024)
            return log

        monkeypatch.setattr(cli, "build_sarif_log", build_oversize)
    interrupt = _interrupt("adversarial", kind="no_json")
    receipt = _receipt("pass did not complete: c1p3 status=error")
    findings = [] if case == "healthy" else [interrupt, receipt]
    if case == "mixed-with-independent-receipt":
        findings += [_product(), _receipt("independent evidence failure")]
    verdict = Verdict.FAIL if findings else Verdict.PASS

    def settle(*, l1_provider, state_path, mode, **kwargs):
        assert mode is Mode.CI
        if case == "missing":
            return verdict
        state = _state(findings, mode=Mode.LOCAL if case == "wrong-mode" else Mode.CI)
        state.verdict = Verdict.PASS if case == "wrong-verdict" else verdict
        digest = save_state(state, state_path, capture_sha256=True)
        if findings:
            l1_provider.last_host_attribution = {
                "state_sha256": "0" * 64 if case.endswith("stale") else digest,
                "captured": [_captured(interrupt, kind="no_json")],
                "booked": [_booked(receipt)],
            }
        return verdict

    monkeypatch.setattr(cli, "_run_hold_loop", settle)
    reload = Mock(wraps=cli._load_report_state)
    monkeypatch.setattr(cli, "_load_report_state", reload)
    env = {"FORGE_MODE": "ci", "FORGE_PROJECT_DIR": str(root)}
    assert cli._run(baseline, env, root) is verdict
    old = capsys.readouterr()
    assert reload.call_count == 1
    reload.reset_mock()

    if case == "replaced-after-unlock":
        original_exit = cli.ForgeLock.__exit__

        def replace_after_unlock(lock, *exc):
            result = original_exit(lock, *exc)
            assert not lock_path.exists()
            save_state(_state([_product()], mode=Mode.CI), root / ".code-forge" / "state.json")
            return result

        monkeypatch.setattr(cli.ForgeLock, "__exit__", replace_after_unlock)
    baseline.report_version = "ci-v1"
    baseline.json_report_file = report
    assert cli._run(baseline, env, root) is verdict
    new = capsys.readouterr()
    assert reload.call_count == 1
    assert old.out == new.out
    if case.startswith("oversize-sarif"):
        assert len(old.out.encode("utf-8")) > 1024 * 1024
        assert "hostAttribution" not in json.loads(new.out)["runs"][0]["properties"]
        assert "code-forge: host-attribution unavailable" in new.err
    diagnostic = "code-forge: CI JSON report not published; review result unchanged\n"
    if case in {"existing-destination", "lock-destination"}:
        assert new.err == old.err + diagnostic
        if case == "existing-destination":
            assert report.read_text(encoding="utf-8") == "keep\n"
        else:
            assert not report.exists()
    else:
        assert old.err == new.err
        if case in {"wrong-mode", "wrong-verdict", "missing"}:
            assert not report.exists()
        else:
            counts = None
            if case != "healthy" and not case.endswith("stale"):
                counts = {
                    "version": 1,
                    "remainingProductPathCount": 2 if case == "mixed-with-independent-receipt" else 0,
                    "attributedInterruptCount": 1,
                    "attributedReceiptBlockCount": 1,
                }
            assert json.loads(report.read_bytes()) == {
                "reportVersion": "ci-v1",
                "mode": "ci",
                "verdict": verdict.value,
                "hostAttribution": counts,
            }


@pytest.mark.parametrize(
    ("mode", "options"),
    [
        ("local", []),
        ("ci", ["--canary"]),
        ("ci", ["--whole-file", "a.py"]),
        ("ci", ["--outlet", "inline"]),
        ("ci", ["--scope-ticket-dir", "scope"]),
        ("ci", ["--diagnostic-ticket-dir", "diagnostic"]),
    ],
)
def test_versioned_ci_report_refuses_unsupported_routes(tmp_path, monkeypatch, mode, options):
    report = tmp_path / "report.json"
    args = cli._build_parser().parse_args(
        ["review", "--report-version", "ci-v1", "--json-report-file", str(report), *options]
    )
    probe = Mock(side_effect=AssertionError("repository probe reached"))
    monkeypatch.setattr(cli, "is_git_repo", probe)
    with pytest.raises(CliError, match="requires ordinary single-repository CI"):
        cli._run(args, {"FORGE_MODE": mode}, tmp_path)
    probe.assert_not_called()
    assert not report.exists()


@pytest.mark.parametrize("case", ["healthy", "independent", "reject-local"])
def test_ci_summary_uses_explicit_selector_without_changing_legacy(pipeline, monkeypatch, capsys, case):
    import json

    from code_forge.state import Mode, save_state
    from tests.test_host_attributed_view import _receipt, _state

    root, args = pipeline
    report = root / "summary.json"
    args.mode = "local" if case == "reject-local" else "ci"

    def settle(*, state_path, **kwargs):
        assert kwargs["mode"] is Mode.CI
        findings = []
        verdict = Verdict.PASS
        if case == "independent":
            finding = _receipt("independent proof failed")
            finding.receipt_subtype = "RECEIPT_EVIDENCE"
            findings.append(finding)
            verdict = Verdict.FAIL
        state = _state(findings, mode=Mode.CI)
        state.verdict = verdict
        save_state(state, state_path)
        return verdict

    machine = Mock(side_effect=settle)
    monkeypatch.setattr(cli, "_run_hold_loop", machine)
    env = {"FORGE_PROJECT_DIR": str(root)}
    if case != "reject-local":
        before = cli._run(args, env, root)
        old = capsys.readouterr()
    new_args = cli._build_parser().parse_args(
        [
            "review",
            "--allow-main",
            "--mode",
            args.mode,
            "--backend",
            "test",
            "--registry",
            "custom.yaml",
            "--falsification-engine",
            "stub",
            "--report-version",
            "ci-summary-v1",
            "--json-report-file",
            str(report),
            "a.py",
        ]
    )
    if case == "reject-local":
        with pytest.raises(CliError, match="ci-summary-v1 requires ordinary single-repository CI"):
            cli._run(new_args, env, root)
        machine.assert_not_called()
        assert not report.exists()
        return
    assert cli._run(new_args, env, root) is before
    new = capsys.readouterr()
    count = int(case == "independent")
    assert new.out == old.out
    assert new.err == old.err + (
        "code-forge: CI review summary confirmed-code=0 interruptions=unknown "
        f"independent-evidence-blockers={count} interruption-only-receipts=0 unclassified=0\n"
    )
    report_bytes = report.read_bytes()
    report.unlink()
    files_before = set(root.rglob("*.json"))
    args.report_version = None
    assert cli._run(args, env, root) is before
    default = capsys.readouterr()
    assert default == new
    assert set(root.rglob("*.json")) == files_before
    assert json.loads(report_bytes) == {
        "reportVersion": "ci-summary-v1",
        "mode": "ci",
        "verdict": before.value,
        "hostAttribution": None,
        "summary": {
            "confirmedCodeFindingRecords": 0,
            "attributedReviewInterruptions": None,
            "independentEvidenceBlockerRecords": count,
            "interruptionOnlyReceiptRecords": 0,
            "unclassifiedRecords": 0,
        },
    }


@pytest.mark.parametrize(
    ("selector", "verdict", "show"),
    [
        pytest.param(None, Verdict.PASS, True, id="default-pass"),
        pytest.param(None, Verdict.FAIL, True, id="default-fail"),
        pytest.param(None, Verdict.PENDING, False, id="hold"),
        pytest.param("v1", Verdict.FAIL, False, id="legacy"),
        pytest.param("json", Verdict.FAIL, False, id="explicit-attribution"),
    ],
)
def test_local_default_summary_only_for_ordinary_terminal_output(
    pipeline, monkeypatch, capsys, selector, verdict, show
):
    root, args = pipeline
    args.mode = "local"
    args.report_version = selector if selector != "json" else None
    args.local_attribution_json = selector == "json"

    def settle(**kwargs):
        assert ("local_summary" in kwargs) is (selector is None)
        if show:
            kwargs["local_summary"].append(
                {
                    "confirmedCodeFindingRecords": 0,
                    "attributedReviewInterruptions": None,
                    "independentEvidenceBlockerRecords": 0,
                    "interruptionOnlyReceiptRecords": 0,
                    "unclassifiedRecords": 0,
                }
            )
        return verdict

    monkeypatch.setattr(cli, "_run_hold_loop", settle)
    assert cli._run(args, {"FORGE_PROJECT_DIR": str(root)}, root) is verdict
    output = capsys.readouterr()
    assert not output.out
    assert ("LOCAL review summary" in output.err) is show
    assert ("host-attribution-json" in output.err) is (selector == "json")
    assert "single-pass supplement" not in output.err
    assert "--supplement-l1" not in output.err


@pytest.mark.parametrize(
    "scenario",
    ["healthy", "mixed", "replaced", "missing", "malformed", "pending", "wrong-mode", "wrong-verdict"],
)
def test_local_summary_requires_this_terminal_state(tmp_path, scenario):
    from code_forge.state import Mode, save_state
    from tests.test_host_attributed_view import (
        _booked,
        _captured,
        _interrupt,
        _product,
        _receipt,
        _state,
    )

    path = tmp_path / "state.json"
    interruption = _interrupt("expert", kind="no_json")
    receipt = _receipt("receipt acceptance: interrupted and evidence missing")
    product = _product()
    product.excerpt = "changed line"
    findings = [] if scenario == "healthy" else [interruption, receipt, product]
    state = _state(findings, mode=Mode.CI if scenario == "wrong-mode" else Mode.LOCAL)
    state.verdict = (
        Verdict.PASS
        if scenario in ("healthy", "wrong-verdict")
        else Verdict.PENDING
        if scenario == "pending"
        else Verdict.FAIL
    )
    digest = save_state(state, path, capture_sha256=True)
    if scenario == "replaced":
        state.round += 1  # Same mode, verdict and findings, different exact bytes.
        save_state(state, path)
    elif scenario == "missing":
        path.unlink()
    elif scenario == "malformed":
        path.write_text("{")
    attribution = (
        {
            "captured": [_captured(interruption, kind="no_json")],
            "booked": [dict(_booked(receipt), pure=True, independent_evidence=True)],
        }
        if scenario == "mixed"
        else None
    )
    verdict = state.verdict if scenario != "wrong-verdict" else Verdict.FAIL
    result = cli._local_terminal_summary(path, verdict, digest, attribution)
    if scenario == "mixed":
        assert result == {
            "confirmedCodeFindingRecords": 1,
            "attributedReviewInterruptions": 1,
            "independentEvidenceBlockerRecords": 1,
            "interruptionOnlyReceiptRecords": 0,
            "unclassifiedRecords": 0,
            "recordedReviewCompletion": "incomplete",
            "truncatedL1Passes": [],
        }
    elif scenario == "healthy":
        assert result is not None and result["attributedReviewInterruptions"] is None
        assert result["confirmedCodeFindingRecords"] == result["unclassifiedRecords"] == 0
    else:
        assert result is None


@pytest.mark.parametrize(("verdict", "exit_code"), [(Verdict.PASS, 0), (Verdict.FAIL, 1)])
def test_local_summary_stderr_error_preserves_cli_result(
    pipeline, monkeypatch, capsys, verdict, exit_code
):
    from code_forge.state import Mode, State, save_state

    def settle(*, state_path, local_summary, **kwargs):
        digest = save_state(State(mode=Mode.LOCAL, verdict=verdict), state_path, capture_sha256=True)
        summary = cli._local_terminal_summary(state_path, verdict, digest, None)
        assert summary is not None
        local_summary.append(summary)
        return verdict

    stderr = sys.stderr
    attempted = []

    class OneWriteFails:
        def write(self, text):
            if text.startswith("code-forge: LOCAL review summary ") and not attempted:
                attempted.append(text)
                raise OSError("optional summary write failed")
            return stderr.write(text)

        def __getattr__(self, name):
            return getattr(stderr, name)

    monkeypatch.setattr(cli, "_run_hold_loop", settle)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "code-forge",
            "review",
            "--mode",
            "local",
            "--allow-main",
            "--backend",
            "test",
            "--registry",
            "custom.yaml",
            "--falsification-engine",
            "stub",
            "a.py",
        ],
    )
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stderr", OneWriteFails())
        result = cli.main()
    assert len(attempted) == 1
    assert result == exit_code
    output = capsys.readouterr()
    assert "LOCAL review summary" not in output.err
    assert "unexpected error" not in output.err
    assert output.err.splitlines()[-1].endswith(
        f"command done: verdict={verdict.value} exit={exit_code}"
    )


@pytest.mark.parametrize("mode", ["ci", "local"])
@pytest.mark.parametrize("case", ["host-truncations", "untyped-lookalikes", "stale"])
def test_cli_review_completion_separates_truncation_from_code(pipeline, monkeypatch, capsys, mode, case):
    import json
    import re

    from code_forge.review_recovery import RecordedL1Receipts
    from code_forge.state import FindingDiagnosticKind, Mode, save_state
    from tests.test_host_attributed_view import _interrupt, _product, _state

    root, _ = pipeline
    argv = [
        "code-forge",
        "review",
        "--mode",
        mode,
        "--allow-main",
        "--backend",
        "test",
        "--registry",
        "custom.yaml",
        "--falsification-engine",
        "stub",
        "a.py",
    ]
    report = root / "summary.json"

    def settle(
        *,
        state_path,
        mode,
        local_summary=None,
        ci_summary_state=None,
        ci_summary_receipts=None,
        **kwargs,
    ):
        product = _product()
        product.excerpt = "changed line"
        qodo = _interrupt("qodo", kind="truncated")
        expert = _interrupt("expert", kind="truncated")
        lookalike = _interrupt("adversarial", kind="truncated")
        for finding in (qodo, expert, lookalike):
            finding.provider_failure["stderr"] = "fixture-private-details"
            if case != "untyped-lookalikes":
                finding.diagnostic_kind = FindingDiagnosticKind.PROVIDER_CAPACITY
        qodo.output_limit_reported = True
        # A misleading diagnostic, even including the provider's vocabulary,
        # cannot manufacture host evidence.
        expert.description = "finish_reason=length; used all output tokens"
        lookalike.output_limit_reported = True
        lookalike.fingerprint = "not-a-host-produced-identity"
        state = _state([product, expert, lookalike, qodo, qodo], mode=mode)
        receipt_snapshot = RecordedL1Receipts(
            state.round + 1, state.source_hash, (("error", False), ("error", False), ("completed", True))
        )
        digest = save_state(state, state_path, capture_sha256=True)
        if case == "stale":
            state.round += 1
            save_state(state, state_path)
        if ci_summary_state is not None:
            ci_summary_state.append(digest)
            ci_summary_receipts.append(receipt_snapshot)
        if local_summary is not None:
            summary = cli._local_terminal_summary(
                state_path, Verdict.FAIL, digest, None, receipt_snapshot
            )
            if summary is not None:
                local_summary.append(summary)
        return Verdict.FAIL

    monkeypatch.setattr(cli, "_run_hold_loop", settle)
    monkeypatch.setattr(sys, "argv", [*argv, "--report-version", "v1"])
    assert cli.main() == 1
    legacy = capsys.readouterr()
    options = (
        ["--report-version", "ci-summary-v1", "--json-report-file", str(report)] if mode == "ci" else []
    )
    monkeypatch.setattr(sys, "argv", [*argv, *options])
    assert cli.main() == 1
    new = capsys.readouterr()
    assert new.out == legacy.out
    prefix = f"code-forge: {Mode(mode.upper()).value} review summary "
    lines = [line for line in new.err.splitlines(keepends=True) if line.startswith(prefix)]

    def without_elapsed(stderr):
        return re.sub(r"(\[forge\] t\+)\d+\.\d+s", r"\g<1>Xs", stderr)

    if mode == "local" and case == "stale":
        assert not lines
        assert without_elapsed(new.err) == without_elapsed(legacy.err)
        return
    assert len(lines) == 1
    assert "confirmed-code=1" in lines[0]
    assert "interruptions=unknown" in lines[0]
    assert "fixture-private-details" not in lines[0]
    assert without_elapsed(new.err.replace(lines[0], "", 1)) == without_elapsed(legacy.err)
    if case == "stale":
        assert "selective-rerun=" not in lines[0]
    else:
        assert "retained-receipts=adversarial missing-results=qodo:error,expert:error" in lines[0]
        assert "selective-rerun=not-authorized" in lines[0]
    advice = (
        "no single-pass supplement was authorized for this run; start a fresh review for a new verdict"
    )
    assert (advice in lines[0]) is (mode == "local" and case != "stale")
    if case == "host-truncations":
        assert " review-incomplete truncated-passes=qodo,expert " in lines[0]
        assert "truncation-recovery=qodo:check-output-budget,expert:cause-unknown" in lines[0]
        assert "reported output limit: check output budget and reasoning settings" in lines[0]
        assert "cause unknown: inspect the provider response before changing limits" in lines[0]
    else:
        assert "review-incomplete" not in lines[0]
        assert "truncation-recovery=" not in lines[0]
    if mode == "ci":
        document = json.loads(report.read_bytes())
        assert document["verdict"] == "FAIL"
        summary = document["summary"]
        assert summary["confirmedCodeFindingRecords"] == 1
        assert summary["attributedReviewInterruptions"] is None
        if case == "host-truncations":
            assert summary["recordedReviewCompletion"] == "incomplete"
            assert summary["truncatedL1Passes"] == ["qodo", "expert"]
            assert summary["truncationRecovery"] == {
                "qodo": "check-output-budget",
                "expert": "cause-unknown",
            }
        else:
            assert "recordedReviewCompletion" not in summary
            assert "truncatedL1Passes" not in summary
            assert "truncationRecovery" not in summary
        assert "fixture-private-details" not in report.read_text()


@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
def test_default_ci_review_keeps_current_receipt_checklist(pipeline, monkeypatch, capsys, stale):
    from code_forge.review_recovery import RecordedL1Receipts
    from code_forge.state import Mode, save_state
    from tests.test_host_attributed_view import _interrupt, _state

    root, args = pipeline
    args.mode = "ci"
    args.report_version = None

    class SettledMachine:
        host_attribution = None

        def __init__(self, *, mode, capture_report_state, **kwargs):
            assert mode is Mode.CI and capture_report_state

        def run(self):
            state = _state([_interrupt("qodo", kind="truncated")])
            state.source_hash = "a" * 64
            self.report_l1_receipts = RecordedL1Receipts(
                state.round + 1,
                state.source_hash,
                (("error", False), ("completed", True), ("completed", True)),
            )
            path = root / ".code-forge" / "state.json"
            self.host_attribution_state_sha256 = save_state(state, path, capture_sha256=True)
            if stale:
                state.round += 1
                save_state(state, path)
            return Verdict.FAIL

    monkeypatch.setattr(cli, "_run_hold_loop", run_hold_loop)
    monkeypatch.setattr(cli, "StateMachine", SettledMachine)
    assert args.change_analysis is None
    assert cli._run(args, {"FORGE_PROJECT_DIR": str(root)}, root) is Verdict.FAIL
    (summary,) = (
        line
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("code-forge: CI review summary ")
    )
    if stale:
        assert "selective-rerun=" not in summary
    else:
        assert "retained-receipts=expert,adversarial missing-results=qodo:error" in summary
        assert "selective-rerun=not-authorized" in summary


@pytest.mark.parametrize("replaced", ["commit", "blob"])
def test_ci_change_analysis_review_and_evidence_ignore_git_replacements(
    pipeline, tmp_path, monkeypatch, capsys, replaced
):
    import json

    from code_forge import change_analysis
    from code_forge.git import git_diff
    from code_forge.state import Mode, State, save_state
    from tests.test_change_analysis_export import git, repository, semantic_response

    root, args = pipeline
    monkeypatch.delenv("GIT_NO_REPLACE_OBJECTS", raising=False)
    monkeypatch.delenv("GIT_REPLACE_REF_BASE", raising=False)
    repo, base, head = repository(tmp_path)
    pristine = git_diff(base, head, [], repo)
    literal_tree = git(repo, "rev-parse", head + "^{tree}")
    (repo / "svc.py").write_text("def serve(n):\n    return n + 9000\n")
    git(repo, "add", "svc.py")
    if replaced == "commit":
        fake = git(
            repo,
            "-c",
            "commit.gpgsign=false",
            "commit-tree",
            git(repo, "write-tree"),
            "-p",
            base,
            "-m",
            "replacement",
        )
        git(repo, "replace", head, fake)
    else:
        git(repo, "replace", git(repo, "rev-parse", head + ":svc.py"), git(repo, "rev-parse", ":svc.py"))
    assert "+    return n + 9000" in git_diff(base, head, [], repo)
    git(repo, "--no-replace-objects", "reset", "--hard", head)

    args.mode = "ci"
    args.paths = ["svc.py"]
    args.registry = str(root / "custom.yaml")
    args.baseline, args.head = base, head
    args.change_analysis = "fixture/repo"
    monkeypatch.chdir(repo)
    calls = []

    def invoke(prompt, **kwargs):
        data = json.loads(prompt.split("\nINPUT_JSON\n", 1)[1])
        calls.append(data)
        return SimpleNamespace(
            content=semantic_response(data["packet"], data.get("native_findings", [])),
            duration_s=0.01,
            is_truncated=False,
        )

    class PendingMachine:
        host_attribution = None

        def __init__(self, *, resolved_review, mode, capture_report_state, **kwargs):
            assert mode is Mode.CI and capture_report_state
            assert resolved_review.head_sha == head
            assert resolved_review.subject_tree == literal_tree
            assert resolved_review.git_diff == pristine

        def run(self):
            self.host_attribution_state_sha256 = save_state(
                State(mode=Mode.CI, verdict=Verdict.PENDING),
                repo / ".code-forge" / "state.json",
                capture_sha256=True,
            )
            return Verdict.PENDING

    monkeypatch.setattr(change_analysis, "llm_invoke", invoke, raising=False)
    monkeypatch.setattr(cli, "_run_hold_loop", run_hold_loop)
    monkeypatch.setattr(cli, "StateMachine", PendingMachine)
    assert cli._run(args, {"FORGE_PROJECT_DIR": str(repo)}, repo) is Verdict.PENDING
    output = capsys.readouterr()
    report = json.loads(output.out)["runs"][0]["properties"]["change_analysis"]
    assert len(calls) == 2
    assert report["repository"]["head"] == head
    source = [
        row["excerpt"]
        for row in report["evidence"]
        if row["kind"] == "source" and row["revision"] == head
    ]
    assert source
    assert any("return n + 2" in excerpt for excerpt in source)
    assert all("9000" not in excerpt for excerpt in source)


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True], ids=["direct", "queued"])
@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
async def test_mcp_local_summary_from_cli_state(pipeline, monkeypatch, queued, stale):
    import asyncio
    from contextlib import redirect_stderr, redirect_stdout
    from pathlib import Path
    from unittest.mock import AsyncMock

    from code_forge import mcp_jobs as jobs
    from code_forge import mcp_server as server
    from code_forge.review_recovery import RecordedL1Receipts
    from code_forge.state import FindingDiagnosticKind, Mode, save_state
    from tests.test_host_attributed_view import _interrupt, _product, _state

    root, _ = pipeline
    (root / "tools.yaml").write_text("tools: {}\n")
    ready = asyncio.Event()
    paths = []

    def settle(*, state_path, mode, local_summary, **kwargs):
        assert mode is Mode.LOCAL
        product = _product()
        product.excerpt = "current code evidence"
        failures = [_interrupt(name, kind="truncated") for name in ("expert", "qodo")]
        for failure in failures:
            failure.diagnostic_kind = FindingDiagnosticKind.PROVIDER_CAPACITY
        failures[1].output_limit_reported = True
        state = _state([product, *failures], mode=mode)
        digest = save_state(state, state_path, capture_sha256=True)
        if stale:
            state.round += 1
            save_state(state, state_path)
        receipt_snapshot = RecordedL1Receipts(
            state.round + 1, state.source_hash, (("error", False), ("error", False), ("completed", True))
        )
        summary = cli._local_terminal_summary(state_path, Verdict.FAIL, digest, None, receipt_snapshot)
        if summary is not None:
            local_summary.append(summary)
        return Verdict.FAIL

    async def invoke(*args, **kwargs):
        assert args[args.index("--mode") + 1] == "local"
        assert args[args.index("--report-version") + 1] == "local-summary-v1"
        path = Path(args[args.index("--json-report-file") + 1])
        paths.append(path)
        stdout, stderr = io.StringIO(), io.StringIO()
        with monkeypatch.context() as patch:
            from code_forge.local_review_report import LOCAL_NEXT_ACTION_CAPTURE_ENV

            assert kwargs["env"][LOCAL_NEXT_ACTION_CAPTURE_ENV] == str(path)
            patch.setenv(LOCAL_NEXT_ACTION_CAPTURE_ENV, str(path))
            patch.setattr(sys, "argv", ["code-forge", *args, "--registry", "custom.yaml", "a.py"])
            with redirect_stdout(stdout), redirect_stderr(stderr):
                exit_code = cli.main()
        assert exit_code == 1, stderr.getvalue()
        if queued:

            async def finish():
                await ready.wait()
                return stdout.getvalue().encode(), stderr.getvalue().encode()

            return asyncio.create_task(finish()), SimpleNamespace(returncode=exit_code), None
        return stdout.getvalue(), exit_code, 0.1, stderr.getvalue()

    monkeypatch.setenv("FORGE_MODE", "ci")
    monkeypatch.setenv("FORGE_OUTLET", "subprocess")
    monkeypatch.setattr(server, "_simple_calls_closing", False)
    monkeypatch.setattr(server, "_mcp_cleanup_task", None)
    monkeypatch.setattr(cli, "_run_hold_loop", settle)
    monkeypatch.setattr(server, "_workspace_for", AsyncMock(return_value=root))
    monkeypatch.setattr(server, "_check_backend", lambda _: None)
    monkeypatch.setattr(server, "_backend_names_for", lambda _: [])
    monkeypatch.setattr(server, "_run_cli_budgeted", invoke)
    async with connected_session(server.mcp, 10) as session:
        response = await session.call_tool(
            "forge_review", {"report_version": "local-summary-v1", "timeout_s": 30, "backend": "test"}
        )
        assert not wire_field(response, "isError"), response.content
        result = wire_field(response, "structuredContent")
        if queued:
            job_id = result["job_id"]
            try:
                pending = await session.call_tool("forge_job_status", {"job_id": job_id})
                assert wire_field(pending, "structuredContent")["result"] is None
                assert paths[0].exists()
                ready.set()
                await asyncio.wait_for(asyncio.shield(jobs.get_job(job_id)["wait_task"]), timeout=5)
                done = await session.call_tool("forge_job_status", {"job_id": job_id})
                result = wire_field(done, "structuredContent")["result"]
                again = await session.call_tool("forge_job_status", {"job_id": job_id})
                assert wire_field(again, "structuredContent")["result"] == result
            finally:
                await jobs.cleanup_all()
        assert (result["verdict"], result["exit_code"]) == ("FAIL", 1)
        assert not paths[0].parent.exists()
        report = result["local_report"]
        assert report["reportVersion"] == "local-summary-v1"
        assert report["mode"] == "local"
        assert report["verdict"] == "FAIL"
        if stale:
            assert report["summary"] is None
        else:
            assert report["summary"]["confirmedCodeFindingRecords"] == 1
            assert report["summary"]["l1NextAction"] == "fresh-review-for-new-verdict"
            assert report["summary"]["l1RerunChecklist"] == {
                "cycle": 4,
                "retainedPasses": ["adversarial"],
                "missingPasses": {"qodo": "error", "expert": "error"},
                "unknownPasses": [],
                "selectiveRerun": "not-authorized",
                "reason": "verified-resume-identity-unavailable",
            }
            assert report["summary"]["recordedReviewCompletion"] == "incomplete"
            assert report["summary"]["truncatedL1Passes"] == ["qodo", "expert"]
            assert report["summary"]["truncationRecovery"] == {
                "qodo": "check-output-budget",
                "expert": "cause-unknown",
            }


@pytest.mark.skipif(sys.platform == "win32", reason="supplement preparation requires POSIX")
@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True], ids=["direct", "queued"])
async def test_mcp_local_summary_with_issued_origin(tmp_path, queued):
    """Exercise the real CLI origin writer and both MCP delivery paths."""
    import asyncio
    import shlex
    import sqlite3
    import threading
    from contextlib import closing
    from http.server import ThreadingHTTPServer
    from pathlib import Path

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from scripts.check_l1_supplement import ORIGIN, Recorder, setup

    source = Path(__file__).parents[1] / "src"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    launcher = bindir / "code-forge"
    launcher.write_text(
        "#!/bin/sh\n"
        f"exec env PYTHONPATH={shlex.quote(str(source))} "
        f'{shlex.quote(sys.executable)} -m code_forge "$@"\n'
    )
    launcher.chmod(0o700)

    recorder = Recorder()
    name = "prepared"
    with ThreadingHTTPServer(("127.0.0.1", 0), recorder.handler()) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            cwd, env = setup(tmp_path, name, bindir, httpd.server_port)
            args = ["-m", "code_forge.mcp_server"]
            if queued:
                # Force the real background dispatch without a long sleep.
                args = [
                    "-c",
                    "from functools import partial;"
                    "from code_forge import mcp_server as s;"
                    "s._run_cli_budgeted = partial(s._run_cli_budgeted, budget=0);"
                    "s.main()",
                ]
            params = StdioServerParameters(
                command=sys.executable, args=args, env={**env, "PYTHONPATH": str(source)}, cwd=str(cwd)
            )
            async with (
                stdio_client(params, errlog=sys.stderr) as (reader, writer),
                ClientSession(reader, writer, read_timeout_seconds=client_timeout(30)) as session,
            ):
                await session.initialize()
                response = await session.call_tool(
                    "forge_review",
                    {
                        "project_dir": str(cwd),
                        "backend": "fixture",
                        "allow_main": True,
                        "report_version": "local-summary-v1",
                        "prepare_l1_supplement": True,
                        "timeout_s": 25,
                    },
                )
                assert not wire_field(response, "isError"), response.content
                result = wire_field(response, "structuredContent")
                if queued:
                    job_id = result["job_id"]
                    async with asyncio.timeout(25):
                        while True:
                            response = await session.call_tool("forge_job_status", {"job_id": job_id})
                            assert not wire_field(response, "isError"), response.content
                            if wire_field(response, "structuredContent")["result"] is not None:
                                result = wire_field(response, "structuredContent")["result"]
                                break
                            await asyncio.sleep(0.05)
                else:
                    assert "job_id" not in result
                assert (result["verdict"], result["exit_code"]) == ("FAIL", 1)
                origins = ORIGIN.findall(result["output"])
                registry = (
                    Path(env["XDG_STATE_HOME"]) / "code-forge" / "l1-supplements-v1" / "local.sqlite3"
                )
                with closing(sqlite3.connect(f"{registry.as_uri()}?mode=ro", uri=True)) as db:
                    grants = db.execute("SELECT id, spent FROM grants").fetchall()
                assert len(grants) == 1
                assert len(origins) == 1 and grants == [(origins[0], 0)]
                summary = result["local_report"]["summary"]
                assert summary.get("l1NextAction") == "manual-supplement-candidate-only"
                assert summary["l1RerunChecklist"]["selectiveRerun"] == "not-authorized"
                with recorder.mutex:
                    requests = sorted(lane for lane, _ in recorder.calls[name])
                # Three L1 calls and the existing test-assertion request; no supplement POST.
                assert requests == ["adversarial", "expert", "qodo", "unexpected"]
        finally:
            httpd.shutdown()
            thread.join(timeout=5)
        assert not thread.is_alive()
