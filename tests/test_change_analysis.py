"""Exercise the version-bound producer with real Git objects and an offline backend."""

from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from code_forge import change_analysis as ca, cli
from code_forge.disposition import Disposition
from code_forge.state import Mode, State, StateFinding, Verdict, save_state
from tests.test_change_analysis_export import git, repository, semantic_response


@pytest.mark.parametrize("status", ["complete", "partial"])
def test_published_examples_match_the_packaged_contract(status):
    docs = Path(__file__).resolve().parents[1] / "docs"
    example = json.loads((docs / "examples" / f"change-analysis-{status}.json").read_text())
    validator = ca.schema_validator()
    validator.check_schema(validator.schema)
    assert validator.schema == json.loads((docs / "forge-change-analysis.schema.json").read_text())
    errors = [error.message for error in validator.iter_errors(example)]
    assert not errors, errors[:5]
    assert example["status"] == status
    assert bool(example["coverage"]["gaps"]) == (status == "partial")
    assert {row["revision"] for row in example["evidence"]} == {
        example["repository"]["baseline"],
        example["repository"]["head"],
    }
    invalid = deepcopy(example)
    del invalid["changes"][0]["impact_zh"]
    assert not validator.is_valid(invalid)


@pytest.mark.parametrize(
    "message", ["", "serve now returns n + 9\n\nDetails in the second paragraph", "fix timeout"]
)
def test_declarations_and_dirty_files_cannot_replace_committed_source(tmp_path, message):
    repo, base, _ = repository(tmp_path)
    git(repo, "-c", "commit.gpgsign=false", "commit", "--amend", "--allow-empty-message", "-qm", message)
    head = git(repo, "rev-parse", "HEAD")
    (repo / "svc.py").write_text("raise Exception('not the reviewed file')\n")
    packet = ca.collect_packet(repo, base, head, repository="fixture/repo")
    assert packet["repository"] == {"name": "fixture/repo", "baseline": base, "head": head}
    assert [e["excerpt"] for e in packet["evidence"] if e["kind"] == "declaration"] == (
        [message] if message else []
    )
    sources = {e["revision"]: e for e in packet["evidence"] if e["kind"] == "source"}
    assert set(sources) == {base, head}
    for rev, expression in [(base, "n + 1"), (head, "n + 2")]:
        row = sources[rev]
        assert row["path"] == "svc.py"
        assert (row["start_line"], row["end_line"]) == (1, 2)
        assert row["excerpt"] == f"def serve(n):\n    return {expression}"


@pytest.mark.parametrize("graph_error", [None, "index missing"])
def test_source_search_reaches_callers_even_after_graph_failure(tmp_path, graph_error):
    repo, base, _ = repository(tmp_path)
    (repo / "web.py").write_text("import svc\n\ndef route():\n    return svc.serve(5)\n")
    git(repo, "add", "web.py")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "caller")
    head = git(repo, "rev-parse", "HEAD")
    packet = ca.collect_packet(
        repo, base, head, repository="fixture/repo", paths=["svc.py"], graph_error=graph_error
    )
    assert packet["excluded_paths"] == ["web.py"]
    assert packet["scope_paths"] == ["svc.py"]
    callers = [e for e in packet["evidence"] if e["path"] == "web.py"]
    assert any(e["revision"] == head and "svc.serve(5)" in e["excerpt"] for e in callers)
    if graph_error:
        assert any(graph_error in g["reason_zh"] and g["paths"] == ["svc.py"] for g in packet["gaps"])
    else:
        assert not packet["gaps"]


@pytest.mark.parametrize("selection", [[], ["not-changed"], ["../svc.py"], ["/svc.py"], ["*.py"]])
def test_out_of_scope_selection_fails_before_model(tmp_path, monkeypatch, selection):
    monkeypatch.setattr(ca, "llm_invoke", lambda *a, **k: pytest.fail("unexpected request"))
    with pytest.raises(ca.AnalysisError, match="selection|relative"):
        ca.analyse_changes(*repository(tmp_path), repository="sample", paths=selection, backend=object())


@pytest.mark.parametrize(
    "limits",
    [
        ca.Limits(file_bytes=20),
        ca.Limits(source_bytes=30),
        ca.Limits(search_hits=0),
        ca.Limits(search_bytes=16),
    ],
)
def test_bounds_remain_visible_in_final_report(tmp_path, monkeypatch, limits):
    session = start(tmp_path, monkeypatch, limits=limits)
    final = session.finalize(State(mode=Mode.CI, findings=[]))
    assert final["status"] == "partial"
    assert any(g["paths"] == ["svc.py"] and g["reason_zh"] for g in final["coverage"]["gaps"])


def finding(key="current", disposition=Disposition.UNCERTAIN, severity=None):
    return StateFinding(
        id="l1-" + key,
        fingerprint=key,
        source="L1",
        file="svc.py",
        line_range=[2, 2],
        description="increment contract",
        disposition=disposition,
        severity=severity,
    )


def start(tmp_path, monkeypatch, alter=None, **options):
    def invoke(prompt, **kwargs):
        data = json.loads(prompt.split("\nINPUT_JSON\n", 1)[1])
        response = semantic_response(data["packet"], data["native_findings"])
        if data["prior_analysis"] is not None and alter is not None:
            alter(response)
        return SimpleNamespace(content=response, duration_s=0.1, is_truncated=False)

    monkeypatch.setattr(ca, "llm_invoke", invoke)
    return ca.analyse_changes(
        *repository(tmp_path), repository="fixture/repo", backend=object(), **options
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_ids", ["previous-run"]),
        ("change_ids", ["absent"]),
        ("severity", "P0"),
        ("disposition", "confirmed"),
        ("evidence_mode", "runtime"),
        ("evidence_ids", ["bad-id"]),
        ("uncertainty_zh", ""),
        ("attribution", "introduced"),
        ("id", "C1"),
    ],
)
def test_invalid_judgments_never_replace_native_records(tmp_path, monkeypatch, field, value):
    session = start(tmp_path, monkeypatch, lambda v: v["issues"][0].update({field: value}))
    state = State(mode=Mode.CI, findings=[finding()])
    original = deepcopy(state.findings)
    with pytest.raises(ca.AnalysisError):
        session.finalize(state)
    assert state.findings == original


@pytest.mark.parametrize("attribution", ["introduced", "exposed", "preexisting_unrelated"])
@pytest.mark.parametrize("reverse", [False, True])
def test_non_unknown_attribution_requires_both_versions(tmp_path, monkeypatch, attribution, reverse):
    def attribute(value):
        issue = value["issues"][0]
        before, after = issue["evidence_ids"]
        if reverse:
            before, after = after, before
        issue.update(
            attribution=attribution,
            attribution_basis={
                "reason_zh": "Compare the caller contract with the two return expressions",
                "before_evidence_ids": [before],
                "after_evidence_ids": [after],
            },
        )

    session = start(tmp_path, monkeypatch, attribute)
    state = State(mode=Mode.CI, findings=[finding()])
    if reverse:
        with pytest.raises(ca.AnalysisError, match="source version"):
            session.finalize(state)
    else:
        report = session.finalize(state)
        issue = report["issues"][0]
        assert issue["attribution"] == attribution
        assert issue["severity"] is None
        assert issue["disposition"] == "uncertain"
        assert {e["revision"] for e in report["evidence"]} == {
            report["repository"]["baseline"],
            report["repository"]["head"],
        }


@pytest.mark.parametrize("merge", [False, True], ids=["separate", "merged"])
def test_same_judgment_findings_require_separate_analysis_issues(tmp_path, monkeypatch, capsys, merge):
    zero = finding("zero-input", severity="P2")
    zero.description = "A zero input returns a nonzero count"
    negative = finding("negative-input", severity="P2")
    negative.description = "A negative input bypasses input validation"

    def respond(value):
        for issue, subject, trigger in zip(
            value["issues"],
            (zero, negative),
            ("Call serve(0)", "Call serve(-1)"),
            strict=True,
        ):
            issue["trigger_zh"] = trigger
            issue["consequence_zh"] = subject.description
            issue["verification"]["scenario_zh"] = trigger
        if merge:
            value["issues"][0]["source_ids"].extend(value["issues"].pop()["source_ids"])

    session = start(tmp_path, monkeypatch, respond)
    path = tmp_path / "state.json"
    state = State(mode=Mode.CI, verdict=Verdict.PENDING, findings=[zero, negative])
    digest = save_state(state, path, capture_sha256=True)
    cli._emit_ci_output(path, {})
    ordinary = capsys.readouterr()
    cli._emit_ci_output(path, {}, change_analysis_session=session, summary_state_sha256=digest)
    emitted = capsys.readouterr()
    run = json.loads(emitted.out)["runs"][0]
    analysis = run.get("properties", {}).get("change_analysis")
    assert {row["ruleId"] for row in run["results"]} == {"zero-input", "negative-input"}
    assert run["results"] == json.loads(ordinary.out)["runs"][0]["results"]
    if merge:
        assert analysis is None
        assert "change-analysis unavailable" in emitted.err
        assert "exactly one native finding" in emitted.err
        assert emitted.out == ordinary.out
    else:
        assert [(row["source_ids"], row["trigger_zh"]) for row in analysis["issues"]] == [
            (["zero-input"], "Call serve(0)"),
            (["negative-input"], "Call serve(-1)"),
        ]
        assert "change-analysis unavailable" not in emitted.err


@pytest.mark.parametrize("fingerprints", [[""], [" "], ["same", "same"]])
def test_missing_or_ambiguous_native_identity_is_not_silently_lost(tmp_path, monkeypatch, fingerprints):
    session = start(tmp_path, monkeypatch)
    with pytest.raises(ca.AnalysisError, match="ID missing or ambiguous"):
        session.finalize(State(mode=Mode.CI, findings=[finding(x) for x in fingerprints]))


@pytest.mark.parametrize(
    "invalid",
    [
        "missing",
        "gaps",
        "basis",
        "question",
        "scope",
        "catalogue",
        "coverage",
        "unicode",
        "foreign",
        "budget",
    ],
)
def test_invalid_final_preserves_native_export_byte_for_byte(tmp_path, monkeypatch, capsys, invalid):
    def alter(value):
        if invalid == "missing":
            value["issues"].clear()
        elif invalid == "gaps":
            value["gaps"] = None
        elif invalid == "basis":
            value["issues"][0]["attribution_basis"] = {"before_evidence_ids": ["not-supplied"]}
        elif invalid == "question":
            value["questions"] = [
                {
                    "id": "Q1",
                    "issue_ids": ["I1"],
                    "missing_fact_zh": "contract",
                    "question_zh": "Is the increment intentional?",
                    "answers": [{"answer_zh": answer, "effect_zh": "same"} for answer in ("yes", "no")],
                }
            ]
        elif invalid == "unicode":
            value["summary"]["impact_zh"] = "lone surrogate: \ud800"
        elif invalid == "foreign":
            value["changes"][0]["evidence"] = [{"kind": "runtime", "excerpt": "not from Git"}]
        elif invalid == "budget":
            value["summary"]["impact_zh"] = "x" * (1024 * 1024)
        elif invalid == "scope":
            value["analysed_paths"] = ["outside.py"]
        elif invalid == "catalogue":
            value["evidence"] = []
        else:
            value["analysed_paths"] = []

    session = start(tmp_path, monkeypatch, alter)
    state = State(mode=Mode.CI, verdict=Verdict.PENDING, findings=[finding()])
    path = tmp_path / "state.json"
    digest = save_state(state, path, capture_sha256=True)
    cli._emit_ci_output(path, {})
    ordinary = capsys.readouterr()
    assert len(session.calls) == 1
    cli._emit_ci_output(path, {}, change_analysis_session=session, summary_state_sha256=digest)
    failed = capsys.readouterr()
    assert len(session.calls) == 2
    assert "change-analysis unavailable" in failed.err
    assert failed.out == ordinary.out
    run = json.loads(failed.out)["runs"][0]
    assert "change_analysis" not in run.get("properties", {})
    assert [r["ruleId"] for r in run["results"]] == ["current"]


def test_missing_optional_dependency_fails_before_any_request(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "jsonschema", None)
    monkeypatch.setattr(ca, "llm_invoke", lambda *a, **k: pytest.fail("unexpected request"))
    args = cli._build_parser().parse_args(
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
    with pytest.raises(cli.CliError, match=r"forge\[dev\]"):
        cli._run(args, {}, tmp_path)


def test_selection_prioritizes_changed_code_over_generic_methods(tmp_path):
    repo, base, _ = repository(tmp_path)
    (repo / "svc.py").write_text("# padding\n" * 600 + "def serve(n):\n    return n.strip().lower()\n")
    (repo / "user.py").write_text("def main():\n    return serve('A')\n")
    (repo / "other.py").write_text("a = b.strip()\n" * 180)
    git(repo, "add", ".")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "consumer")
    before = git(repo, "rev-parse", "HEAD")
    (repo / "svc.py").write_text("# padding\n" * 600 + "def serve(n):\n    return n.strip().upper()\n")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qam", "upper")
    head = git(repo, "rev-parse", "HEAD")
    packet = ca.collect_packet(
        repo, before, head, repository="sample", limits=ca.Limits(source_bytes=4096)
    )
    rows = packet["evidence"]
    assert any(
        e["revision"] == before and e["end_line"] == 602 and ".lower()" in e["excerpt"] for e in rows
    )
    assert any(
        e["revision"] == head and e["end_line"] == 602 and ".upper()" in e["excerpt"] for e in rows
    )
    assert any(e["path"] == "user.py" and "serve('A')" in e["excerpt"] for e in rows)
    assert not any(e["path"] == "other.py" for e in rows)
    assert base != before


def test_changed_range_retains_prior_declarations_as_leads(tmp_path):
    repo, base, first = repository(tmp_path)
    git(repo, "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "later")
    packet = ca.collect_packet(repo, base, git(repo, "rev-parse", "HEAD"), repository="sample")
    assert {"revision": first, "message": "change"} in packet["prior_declarations"]
    assert [e["excerpt"] for e in packet["evidence"] if e["kind"] == "declaration"] == ["later"]


def run_cli_change_analysis(tmp_path, monkeypatch, capsys, option, graph, paths=()):
    from code_forge import backend, context_sources
    from code_forge.backend import BackendConfig

    repo, base, head = repository(tmp_path)
    registry = tmp_path / "registry.yaml"
    registry.write_text("tools: {}\n")
    flags = ["--change-analysis", "fixture/repo"] if option else []
    args = cli._build_parser().parse_args(
        [
            "review",
            "--mode",
            "ci",
            "--report-version",
            "v1",
            "--outlet",
            "subprocess",
            "--allow-main",
            "--backend",
            "test",
            "--registry",
            str(registry),
            "--baseline",
            base,
            "--head",
            head,
            *flags,
            *paths,
        ]
    )
    requests = []

    def invoke(prompt, **kwargs):
        data = json.loads(prompt.split("\nINPUT_JSON\n", 1)[1])
        requests.append(data)
        response = semantic_response(data["packet"], data["native_findings"])
        return SimpleNamespace(content=response, duration_s=0.1, is_truncated=False)

    def graph_facts(*a, **kw):
        if graph == "fail":
            raise RuntimeError("unavailable")
        return []

    drafts = []

    def provider(*a, **kwargs):
        drafts.append(kwargs.get("change_analysis_text", ""))
        return lambda: None

    def review(machine):
        assert len(requests) == int(option)
        path = machine.cwd / ".code-forge" / "state.json"
        if graph != "unbound":
            machine._state = State(mode=Mode.CI, verdict=Verdict.PENDING, findings=[finding()])
            machine._persist_state()
        if graph in ("replaced", "unbound"):
            save_state(State(mode=Mode.CI, verdict=Verdict.PENDING, findings=[finding("old")]), path)
        return Verdict.PENDING

    test_backend = BackendConfig(
        name="test", type="api", format="openai", base_url="https://example.invalid", model="fixture"
    )
    monkeypatch.setenv("FORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(backend, "resolve_backend", lambda *a, **kw: test_backend)
    monkeypatch.setattr(cli, "_check_backend_credentials", lambda *a, **kw: None)
    monkeypatch.setattr(
        context_sources.GraphTriageSource,
        "snapshot_sha",
        lambda self: base if graph == "stale" else None,
    )
    monkeypatch.setattr(context_sources.GraphTriageSource, "facts", graph_facts)
    monkeypatch.setattr(ca, "llm_invoke", invoke)
    monkeypatch.setattr(cli, "build_l1_provider", provider)
    monkeypatch.setattr(cli.StateMachine, "run", review)
    monkeypatch.setattr(cli, "_run_test_assertion_review", lambda *a, **kw: [])
    cli._run(args, {"FORGE_PROJECT_DIR": str(repo)}, repo)
    captured = capsys.readouterr()
    run = json.loads(captured.out)["runs"][0]
    result = (args, requests, drafts, captured, run, repo)
    if graph in ("replaced", "unbound"):
        assert len(requests) == 1
        assert "change_analysis" not in run.get("properties", {})
        assert "change-analysis unavailable" in captured.err
        return result
    assert [r["ruleId"] for r in run["results"]] == ["current"]
    if not option:
        assert requests == [] and drafts == [""]
        assert "change_analysis" not in run.get("properties", {})
        return result
    assert len(requests) == 2
    assert requests[0]["packet"] == requests[1]["packet"]
    assert "Returns n + 2" in drafts[0]
    analysis = run["properties"]["change_analysis"]
    assert analysis["issues"][0]["source_ids"] == ["current"]
    assert analysis["status"] == ("complete" if graph == "ok" else "partial")
    if graph != "ok":
        assert any("graph" in g["reason_zh"].lower() for g in analysis["coverage"]["gaps"])
    return result


@pytest.mark.parametrize(
    "option,graph",
    [
        (False, "fail"),
        (True, "fail"),
        (True, "stale"),
        (True, "ok"),
        (True, "replaced"),
        (True, "unbound"),
    ],
)
def test_cli_connects_context_review_and_same_run_export(tmp_path, monkeypatch, capsys, option, graph):
    run_cli_change_analysis(tmp_path, monkeypatch, capsys, option, graph)


@pytest.mark.parametrize(
    "typed,cwd_rel",
    [
        ("pkg/a.py/", "."),
        ("./pkg/a.py/", "."),
        ("pkg/./a.py/", "."),
        ("pkg/foo/../a.py/", "."),
        ("a.py/", "pkg"),
        ("./a.py/", "pkg"),
        ("../pkg/a.py/", "other"),
    ],
)
def test_cli_keeps_a_trailing_slash_that_path_stripped(tmp_path, monkeypatch, typed, cwd_rel):
    repo, base, head = directory_repository(tmp_path)
    (repo / "pkg" / "a.py").unlink()
    (repo / "pkg" / "a.py").mkdir()
    (repo / "pkg" / "a.py" / "child.py").write_text("def child():\n    return 2\n")
    git(repo, "add", "-A")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "replace file with directory")
    head = git(repo, "rev-parse", "HEAD")
    seen = {}

    def collect(repo, base, head, **kwargs):
        seen["paths"] = kwargs.get("paths")
        raise ca.AnalysisError("stop after path spelling")

    monkeypatch.setattr(ca, "analyse_changes", collect)
    args = cli._build_parser().parse_args(
        ["review", "--baseline", base, "--head", head, "--change-analysis", "fixture/repo", typed]
    )
    from code_forge.baseline import GitRefBaseline, resolve_baseline

    start = repo / cwd_rel
    start.mkdir(exist_ok=True)
    monkeypatch.chdir(start)
    resolved = resolve_baseline(
        GitRefBaseline(args.baseline), GitRefBaseline(args.head), cli._paths(args, start), start
    )
    cli._start_change_analysis(args, resolved, None, "", None, start)
    assert seen["paths"] == ["pkg/a.py/"]


def test_cli_change_analysis_accepts_root_directory_path(tmp_path, monkeypatch, capsys):
    from code_forge.baseline import GitRefBaseline, resolve_baseline

    args, requests, _, captured, run, repo = run_cli_change_analysis(
        tmp_path, monkeypatch, capsys, True, "ok", paths=["."]
    )
    paths = cli._paths(args, repo)
    assert paths == [Path(".")]
    resolved = resolve_baseline(
        GitRefBaseline(args.baseline), GitRefBaseline(args.head), paths, repo
    )
    assert resolved.source_files == [Path(".")]
    assert "change-analysis unavailable" not in captured.err
    assert requests[0]["packet"]["scope_paths"] == ["svc.py"]
    assert run["properties"]["change_analysis"]["issues"][0]["source_ids"] == ["current"]


def directory_repository(tmp_path):
    repo = tmp_path / "subject"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    files = {
        "pkg/a.py": "def alpha():\n    return 1\n",
        "pkg/nested/b.py": "def beta():\n    return 1\n",
        "pkg/unchanged.py": "def keep():\n    return 1\n",
        "pkg2/c.py": "def gamma():\n    return 1\n",
        "pkg_extra.py": "def extra():\n    return 1\n",
        "unchanged_dir/note.py": "def note():\n    return 1\n",
    }
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", ".")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    changed = {
        "pkg/a.py": "def alpha():\n    return 2\n",
        "pkg/nested/b.py": "def beta():\n    return 2\n",
        "pkg2/c.py": "def gamma():\n    return 2\n",
        "pkg_extra.py": "def extra():\n    return 2\n",
    }
    for name, text in changed.items():
        (repo / name).write_text(text)
    git(repo, "add", ".")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "change")
    return repo, base, git(repo, "rev-parse", "HEAD")


def bounds_repository(tmp_path):
    repo = tmp_path / "subject"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    many = [f"many/f{index:02d}.py" for index in range(65)]
    long_names = ["long/" + "x" * 125 + f"{index:02d}.py" for index in range(64)]
    for name in many + long_names:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def value():\n    return 1\n")
    git(repo, "add", ".")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    for name in many + long_names:
        (repo / name).write_text("def value():\n    return 2\n")
    git(repo, "add", ".")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "change")
    return repo, base, git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "selection,scope",
    [
        (["pkg"], ["pkg/a.py", "pkg/nested/b.py"]),
        (["pkg/nested"], ["pkg/nested/b.py"]),
        (["pkg/a.py", "pkg", "pkg/nested"], ["pkg/a.py", "pkg/nested/b.py"]),
        (["pkg/a.py"], ["pkg/a.py"]),
        (["."], ["pkg/a.py", "pkg/nested/b.py", "pkg2/c.py", "pkg_extra.py"]),
        (["pkg/"], ["pkg/a.py", "pkg/nested/b.py"]),
        (["./pkg"], ["pkg/a.py", "pkg/nested/b.py"]),
        (["./"], ["pkg/a.py", "pkg/nested/b.py", "pkg2/c.py", "pkg_extra.py"]),
    ],
)
def test_directory_selection_expands_only_changed_files_under_it(tmp_path, selection, scope):
    repo, base, head = directory_repository(tmp_path)
    changed = ["pkg/a.py", "pkg/nested/b.py", "pkg2/c.py", "pkg_extra.py"]
    packet = ca.collect_packet(repo, base, head, repository="fixture/repo", paths=selection)
    assert packet["scope_paths"] == scope
    assert packet["excluded_paths"] == sorted(set(changed) - set(scope))
    source_paths = {e["path"] for e in packet["evidence"] if e["kind"] == "source"}
    assert set(scope) <= source_paths


def test_file_selection_does_not_expand_a_same_named_directory(tmp_path):
    repo, base, head = directory_repository(tmp_path)
    (repo / "pkg" / "a.py").unlink()
    (repo / "pkg" / "a.py").mkdir()
    (repo / "pkg" / "a.py" / "child.py").write_text("def child():\n    return 2\n")
    git(repo, "add", "-A")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "replace file with directory")
    head = git(repo, "rev-parse", "HEAD")
    packet = ca.collect_packet(repo, base, head, repository="fixture/repo", paths=["pkg/a.py"])
    assert packet["scope_paths"] == ["pkg/a.py"]
    assert "pkg/a.py/child.py" in packet["excluded_paths"]


def test_directory_selection_includes_exact_file_and_children_after_type_change(tmp_path):
    repo = tmp_path / "subject"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "pkg").write_text("def old():\n    return 1\n")
    git(repo, "add", ".")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "pkg").unlink()
    (repo / "pkg").mkdir()
    (repo / "pkg" / "a.py").write_text("def new():\n    return 2\n")
    git(repo, "add", "-A")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "change")
    head = git(repo, "rev-parse", "HEAD")
    packet = ca.collect_packet(repo, base, head, repository="fixture/repo", paths=["pkg/"])
    assert packet["scope_paths"] == ["pkg", "pkg/a.py"]
    assert packet["excluded_paths"] == []


@pytest.mark.parametrize(
    "selection",
    [
        ["pkg/unchanged.py"],
        ["unchanged_dir"],
        ["untracked"],
        ["pkg/../pkg"],
        ["../pkg"],
        ["pkg*"],
        ["pkg", "missing"],
        ["pkg/a.py", "pkg/unchanged.py"],
    ],
)
def test_directory_selection_rejects_unchanged_or_unrepresentable_paths(
    tmp_path, monkeypatch, selection
):
    repo, base, head = directory_repository(tmp_path)
    (repo / "untracked").mkdir()
    (repo / "untracked" / "new.py").write_text("def new():\n    return 1\n")
    monkeypatch.setattr(ca, "llm_invoke", lambda *a, **k: pytest.fail("unexpected request"))
    with pytest.raises(ca.AnalysisError, match="selection|relative"):
        ca.analyse_changes(
            repo, base, head, repository="fixture/repo", paths=selection, backend=object()
        )


def test_non_utf8_selection_is_rejected_before_model(tmp_path, monkeypatch):
    repo, base, head = directory_repository(tmp_path)
    monkeypatch.setattr(ca, "llm_invoke", lambda *a, **k: pytest.fail("unexpected request"))
    with pytest.raises(ca.AnalysisError, match="UTF-8"):
        ca.analyse_changes(
            repo, base, head, repository="fixture/repo", paths=[chr(0xDCFF)], backend=object()
        )


def test_directory_selection_enforces_expanded_bounds(tmp_path):
    repo, base, head = bounds_repository(tmp_path)
    with pytest.raises(ca.AnalysisError, match="64 files"):
        ca.collect_packet(repo, base, head, repository="fixture/repo", paths=["many"])
    with pytest.raises(ca.AnalysisError, match="byte bound"):
        ca.collect_packet(repo, base, head, repository="fixture/repo", paths=["long"])


def test_directory_selection_bounds_selector_inputs(tmp_path):
    repo, base, head = directory_repository(tmp_path)
    with pytest.raises(ca.AnalysisError, match="64 files"):
        ca.collect_packet(repo, base, head, repository="fixture/repo", paths=["pkg"] * 10000)
    with pytest.raises(ca.AnalysisError, match="byte bound"):
        ca.collect_packet(repo, base, head, repository="fixture/repo", paths=["a" * 8193])


def test_style_disposition_is_unavailable_without_second_model_call(tmp_path, monkeypatch):
    session = start(tmp_path, monkeypatch)
    style = finding("style", disposition=Disposition.STYLE)
    uncertain = finding("current", disposition=Disposition.UNCERTAIN)
    state = State(mode=Mode.CI, findings=[style, uncertain])
    original = deepcopy(state.findings)
    with pytest.raises(ca.AnalysisError, match="STYLE.*preserved"):
        session.finalize(state)
    assert len(session.calls) == 1
    assert state.findings == original


def test_style_disposition_keeps_native_export_without_extension(tmp_path, monkeypatch, capsys):
    session = start(tmp_path, monkeypatch)
    style = finding("style", disposition=Disposition.STYLE)
    uncertain = finding("current", disposition=Disposition.UNCERTAIN)
    state = State(mode=Mode.CI, verdict=Verdict.PENDING, findings=[style, uncertain])
    path = tmp_path / "state.json"
    digest = save_state(state, path, capture_sha256=True)
    cli._emit_ci_output(path, {})
    ordinary = capsys.readouterr()
    assert len(session.calls) == 1
    cli._emit_ci_output(path, {}, change_analysis_session=session, summary_state_sha256=digest)
    failed = capsys.readouterr()
    assert len(session.calls) == 1
    assert "change-analysis unavailable" in failed.err
    assert "STYLE" in failed.err
    assert "preserved" in failed.err
    assert failed.out == ordinary.out
    run = json.loads(failed.out)["runs"][0]
    assert "change_analysis" not in run.get("properties", {})
    assert {r["ruleId"] for r in run["results"]} == {"style", "current"}


def test_model_cannot_reclassify_ordinary_finding_as_style(tmp_path, monkeypatch):
    session = start(tmp_path, monkeypatch, lambda v: v["issues"][0].update(disposition="style"))
    state = State(mode=Mode.CI, findings=[finding()])
    original = deepcopy(state.findings)
    with pytest.raises(ca.AnalysisError, match="schema violation"):
        session.finalize(state)
    assert state.findings == original
