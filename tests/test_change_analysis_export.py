"""The opt-in producer exports the same invocation's judgments, not a sidecar."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

from jsonschema import Draft202012Validator

from code_forge import change_analysis, cli
from code_forge.disposition import Disposition
from code_forge.state import Mode, State, StateFinding, Verdict, save_state


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    ).stdout.strip()


def repository(tmp_path):
    repo = tmp_path / "subject"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "svc.py").write_text("def serve(n):\n    return n + 1\n")
    git(repo, "add", ".")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "svc.py").write_text("def serve(n):\n    return n + 2\n")
    git(repo, "add", ".")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "change")
    return repo, base, git(repo, "rev-parse", "HEAD")


def semantic_response(packet, native=()):
    source = [e for e in packet["evidence"] if e["kind"] == "source"]
    refs = [e["id"] for e in source]
    change = {
        "id": "C1",
        "title_zh": "Increment changed",
        "before_zh": "Returns n + 1",
        "after_zh": "Returns n + 2",
        "impact_zh": "Callers receive one more",
        "evidence_ids": refs,
        "intent": {
            "kind": "unknown",
            "text_zh": "No supported intent",
            "evidence_ids": [],
            "counterevidence_ids": [],
        },
    }
    issues = []
    for i, finding in enumerate(native):
        issues.append(
            {
                "id": f"I{i + 1}",
                "source_ids": [finding["id"]],
                "change_ids": ["C1"],
                "title_zh": "Increment",
                "trigger_zh": "Call serve(2)",
                "consequence_zh": "Returns 4 instead of 3",
                "reasoning_zh": "Compare return expressions",
                "severity": finding["severity"],
                "disposition": finding["disposition"],
                "evidence_mode": "static",
                "attribution": "unknown",
                "evidence_ids": refs,
                "counterevidence_ids": [],
                "uncertainty_zh": "Intent unverified",
                "verification": {
                    "scenario_zh": "serve(2)",
                    "action_zh": "Suggested only: compare results",
                    "expected_zh": "3 before, 4 after",
                    "basis_evidence_ids": refs,
                },
            }
        )
    return {
        "summary": {"changes_zh": "Increment changed", "impact_zh": "One greater"},
        "changes": [change],
        "issues": issues,
        "questions": [],
        "analysed_paths": ["svc.py"],
        "gaps": [],
    }


def test_public_export_finalizes_from_the_same_loaded_state(tmp_path, monkeypatch, capsys):
    repo, base, head = repository(tmp_path)
    calls = []

    def invoke(prompt, **kwargs):
        data = json.loads(prompt.split("\nINPUT_JSON\n", 1)[1])
        calls.append(deepcopy(data))
        return SimpleNamespace(
            content=semantic_response(data["packet"], data.get("native_findings", [])),
            duration_s=0.01,
            is_truncated=False,
        )

    monkeypatch.setattr(change_analysis, "llm_invoke", invoke, raising=False)
    session = change_analysis.analyse_changes(
        repo,
        base,
        head,
        repository="fixture/repo",
        backend=object(),
        paths=["svc.py"],
    )
    finding = StateFinding(
        id="l1-current",
        fingerprint="same-invocation",
        source="L1",
        disposition=Disposition.UNCERTAIN,
        file="svc.py",
        line_range=[2, 2],
        description="increment needs confirmation",
        severity=None,
    )
    state = State(mode=Mode.CI, verdict=Verdict.PENDING, findings=[finding])
    state_path = tmp_path / "state.json"
    digest = save_state(state, state_path, capture_sha256=True)
    loaded = []
    original = cli._load_report_state

    def load(path, attribution):
        result = original(path, attribution)
        loaded.append(result[0])
        return result

    monkeypatch.setattr(cli, "_load_report_state", load)
    cli._emit_ci_output(state_path, {}, change_analysis_session=session, summary_state_sha256=digest)
    emitted = json.loads(capsys.readouterr().out)
    analysis = emitted["runs"][0]["properties"]["change_analysis"]
    schema = json.loads(
        (Path(change_analysis.__file__).parent / "change-analysis.schema.json").read_text()
    )
    Draft202012Validator(schema).validate(analysis)
    assert len(loaded) == 1
    assert len(calls) == 2
    assert not calls[0].get("native_findings")
    assert calls[1]["native_findings"][0]["id"] == "same-invocation"
    assert analysis["repository"] == {"name": "fixture/repo", "baseline": base, "head": head}
    issue = analysis["issues"][0]
    assert issue["source_ids"] == ["same-invocation"]
    assert issue["disposition"] == "uncertain"
    assert issue["severity"] is None
    assert emitted["runs"][0]["results"][0]["ruleId"] == "same-invocation"
    assert state.findings[0] == finding


def test_unsupported_analysis_routes_fail_before_any_request(tmp_path, monkeypatch):
    import pytest

    def unexpected_backend(*args, **kwargs):
        pytest.fail("unsupported analysis route reached backend configuration")

    monkeypatch.setattr(cli, "_load_gate_backends", unexpected_backend)
    variants = [
        {"report_version": None},
        {"mode": "local"},
        {"outlet": "subagent"},
        {"whole_file": True},
        {"canary": True},
        {"scope_ticket_dir": tmp_path},
    ]
    for changed in variants:
        fields = vars(
            cli._build_parser().parse_args(
                [
                    "review",
                    "--change-analysis",
                    "fixture/repo",
                    "--report-version",
                    "v1",
                    "--mode",
                    "ci",
                    "--outlet",
                    "subprocess",
                    "--allow-main",
                ]
            )
        )
        fields.update(changed)
        with pytest.raises(cli.CliError, match="change-analysis"):
            cli._run(SimpleNamespace(**fields), {}, tmp_path)


def test_change_analysis_rides_the_same_sarif_run():
    from code_forge.sarif import build_sarif_log

    analysis = {"schema_version": "1.0", "status": "complete", "issues": []}
    log = build_sarif_log(
        State(mode=Mode.CI, verdict=Verdict.PASS), {}, "test", change_analysis=analysis
    )
    assert log["runs"][0]["properties"]["change_analysis"] is analysis
