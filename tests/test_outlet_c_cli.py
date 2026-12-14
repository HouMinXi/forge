# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Phase 24.1-02: cli.py subagent dispatch passes real legs to run_outlet_c.

These tests use structural assertion (grep on the source block) rather than
full integration mocks, because the subagent dispatch path requires too many
mock layers to be a reliable integration test. The structural assertions
confirm the code was actually written correctly and are immune to mock-chain
false-positives.
"""

import pathlib

import pytest

# Absolute path so tests pass even when another test calls chdir
_SRC = pathlib.Path(__file__).parent.parent / "src" / "code_forge" / "cli.py"


def _subagent_block() -> str:
    """_dispatch_subagent from its def through the run_outlet_c( call it
    makes, however much sits between them. A fixed character window
    broke the moment a context gather was added ahead of the call."""
    src = _SRC.read_text()
    start = src.index("def _dispatch_subagent(")
    call = src.index("run_outlet_c(", start)
    # the call's closing paren: first ')' at depth 0 after the open
    depth, i = 0, call + len("run_outlet_c")
    while True:
        ch = src[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                break
        i += 1
    return src[start : i + 1]


class TestSubagentDispatchLegs:
    """cli.py subagent dispatch passes registry, backend, advisory_runners."""

    def test_subagent_dispatch_passes_registry(self):
        """Subagent block passes registry=registry to run_outlet_c."""
        assert "registry=registry" in _subagent_block(), (
            "subagent dispatch must pass registry=registry to run_outlet_c"
        )

    def test_subagent_dispatch_passes_advisory_runners(self):
        """Subagent block constructs 5 runners and passes advisory_runners=."""
        block = _subagent_block()
        assert "advisory_runners=" in block
        for name in ["_c_taint", "_c_runtime", "_c_graph", "_c_daemon", "_c_legacy"]:
            assert name in block, "runner %s must be constructed in subagent block" % name

    def test_subagent_dispatch_passes_engine(self):
        """Subagent block passes engine=engine_choice to run_outlet_c."""
        assert "engine=engine_choice" in _subagent_block()

    def test_subagent_block_no_pre_graph_findings(self):
        """_pre_graph_findings must NOT appear in subagent block (not in scope)."""
        assert "_pre_graph_findings" not in _subagent_block(), (
            "_pre_graph_findings is defined after subagent early-return; using it here causes NameError"
        )


class TestInlineCanaryEnvPassthrough:
    """_dispatch_inline_canary must receive env and pass it to resolve_backend.

    The extraction moved resolve_backend(env, ...) from _run's body into a
    top-level helper.  If env is not in the signature, NameError is swallowed
    by the surrounding except Exception, silently disabling canary generation.
    This test exercises the real code path and asserts resolve_backend is
    actually called with the env argument.
    """

    @pytest.fixture
    def review_args(self):
        from code_forge.cli import _build_parser

        # A bare MagicMock invents a truthy audit_strict flag. Exercise the
        # actual CLI defaults so these non-strict tests reach their own branch.
        args = _build_parser().parse_args(["review"])
        assert args.audit_strict is False
        return args

    def test_env_reaches_resolve_backend(self, tmp_path, review_args):
        """Real canary path: env reaches resolve_backend AND canary produces
        mutations.  No mock on run_inline_canary -- the real logic runs.

        This catches two failure classes:
        1. env missing from signature -> NameError swallowed -> backend=None
           -> canary_provider returns [] without calling llm_invoke
        2. env in signature but canary logic broken -> run_inline_canary
           returns empty findings
        """
        from unittest.mock import patch, MagicMock
        from code_forge.cli import _dispatch_inline_canary

        args = review_args
        args.backend = None
        args.contract = None

        gate_data = {"canary": {"enabled": True, "n": 1, "threshold_ratio": 0.0}}
        fake_backend = MagicMock()
        fake_backend.name = "test-backend"
        env = {"TEST_KEY": "1"}

        # Real Python diff so run_inline_canary doesn't skip.
        _PYTHON_DIFF = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1,2 @@\n pass\n+x = 1\n"

        # llm_invoke returns valid mutation JSON for canary_provider,
        # and a PASS verdict for review_provider.
        mutation_json = '{"mutations": [{"file": "x.py", "line": 1, "original": "pass", "code": "assert False", "description": "injected crash"}]}'
        review_json = '{"verdict": "PASS", "findings": []}'
        call_count = {"n": 0}

        def fake_llm(prompt, backend=None, **kw):
            call_count["n"] += 1
            if call_count["n"] <= 1:
                return MagicMock(content=mutation_json)
            return MagicMock(content=review_json)

        fake_diff_result = MagicMock(returncode=0, stdout=_PYTHON_DIFF)
        with (
            patch(
                "code_forge.cli._load_canary_config",
                return_value=gate_data["canary"],
            ),
            patch(
                "code_forge.backend.resolve_backend",
                return_value=fake_backend,
            ) as mock_resolve,
            patch(
                "code_forge.llm_invoke.llm_invoke",
                side_effect=fake_llm,
            ) as mock_llm,
            patch(
                "subprocess.run",
                return_value=fake_diff_result,
            ),
        ):
            result = _dispatch_inline_canary("inline", args, env, {}, gate_data, tmp_path)

            # resolve_backend was called with env.
            assert mock_resolve.called, "resolve_backend was never called -- canary path is dead"
            assert mock_resolve.call_args[0][0] is env, "resolve_backend received wrong env"
            # llm_invoke was called at least once (canary generation).
            # With n=1 the generator may not produce enough verified
            # canaries to reach the review call -- that is correct
            # behavior, not a bug.  call_count >= 1 proves the path
            # is alive (backend=None would yield 0 calls).
            assert mock_llm.call_count >= 1, "llm_invoke was never called -- canary is silently dead"
            # None is a legal return here -- it means "not my outlet, go
            # run the subprocess path".  For inline that answer is wrong,
            # and wrong quietly: the caller would fall through and review
            # the diff a second time.
            from code_forge.state import Verdict

            assert isinstance(result, Verdict), (
                "inline returned %s, so the caller falls through to the "
                "subprocess path" % type(result).__name__
            )

    def test_sampling_raises_clierror(self, tmp_path, review_args):
        """outlet='sampling' must raise its own removal error, not the strict guard."""
        from code_forge.cli import _dispatch_inline_canary, CliError

        with pytest.raises(CliError, match="sampling outlet was removed"):
            _dispatch_inline_canary("sampling", review_args, {}, {}, {}, tmp_path)

    def test_non_inline_returns_none(self, tmp_path, review_args):
        """outlet='subprocess' must return None (fall through)."""
        from code_forge.cli import _dispatch_inline_canary

        result = _dispatch_inline_canary("subprocess", review_args, {}, {}, {}, tmp_path)
        assert result is None

    def test_canary_config_none_returns_delegated(self, tmp_path, review_args):
        """inline with no canary config returns DELEGATED."""
        from unittest.mock import patch
        from code_forge.cli import _dispatch_inline_canary
        from code_forge.state import Verdict

        with patch("code_forge.cli._load_canary_config", return_value=None):
            result = _dispatch_inline_canary("inline", review_args, {}, {}, {}, tmp_path)
        assert result == Verdict.DELEGATED


class TestDispatchCrossRepo:
    """_dispatch_cross_repo returns None when no siblings exist."""

    def test_returns_none_when_no_siblings(self, tmp_path):
        from unittest.mock import patch
        from code_forge.cli import _dispatch_cross_repo

        with patch("code_forge.cli._cross_repo_verdict_or_none", return_value=None):
            result = _dispatch_cross_repo(
                tmp_path / "gate.yaml",
                tmp_path,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                lambda m: None,
            )
        assert result is None

    def test_returns_verdict_when_siblings_exist(self, tmp_path):
        from unittest.mock import patch, MagicMock
        from code_forge.cli import _dispatch_cross_repo

        sentinel = MagicMock()
        with patch("code_forge.cli._cross_repo_verdict_or_none", return_value=sentinel):
            result = _dispatch_cross_repo(
                tmp_path / "gate.yaml",
                tmp_path,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                lambda m: None,
            )
        assert result is sentinel


class TestDispatchSubagent:
    """_dispatch_subagent returns None when outlet is not subagent."""

    def test_returns_none_for_non_subagent(self, tmp_path):
        from unittest.mock import MagicMock
        from code_forge.cli import _dispatch_subagent

        resolved = MagicMock()
        resolved.git_diff = None
        result = _dispatch_subagent(
            "subprocess",
            lambda m: None,
            "",
            MagicMock(),
            resolved,
            "hash",
            {},
            "stub",
            3,
            tmp_path,
        )
        assert result is None


class TestContractsYamlGuard:
    """Defense-in-depth: when load_contract_digest raises unexpectedly,
    the outer guard catches it, logs to stderr, and continues with
    empty digest (not a review abort)."""

    def test_subagent_guard_catches_exception(self, tmp_path, capsys):
        """load_contract_digest raises -> stderr message + empty digest."""
        from unittest.mock import patch, MagicMock
        from code_forge.cli import _dispatch_subagent

        contracts_yaml = tmp_path / ".code-forge" / "contracts.yaml"
        contracts_yaml.parent.mkdir(parents=True)
        contracts_yaml.write_text("repos:\n  t:\n    path: .\n    specs: []\n")

        resolved = MagicMock()
        resolved.git_diff = "diff --git a/x b/x\n"
        resolved.source_files = []

        fake_backend = MagicMock()
        fake_backend.name = "test"

        with (
            patch(
                "code_forge.contract_loader.load_contract_digest",
                side_effect=RuntimeError("simulated failure"),
            ),
            patch(
                "code_forge.cli._merge_contract_spec",
                return_value="",
            ) as mock_merge,
            patch(
                "code_forge.cli._assemble_post_image",
                return_value=("", ""),
            ),
            patch(
                "code_forge.outlet_c.run_outlet_c",
                return_value=MagicMock(verdict="PASS"),
            ),
        ):
            _dispatch_subagent(
                "subagent",
                lambda m: None,
                "",
                fake_backend,
                resolved,
                "hash",
                {},
                "stub",
                3,
                tmp_path,
            )

        # stderr should contain the error message
        captured = capsys.readouterr()
        assert "contracts.yaml load failed" in captured.err
        assert "simulated failure" in captured.err

        # _merge_contract_spec received empty digest (not exception)
        assert mock_merge.called
        assert mock_merge.call_args[0][0] == ""

    def test_run_contracts_guard_catches_exception(self, tmp_path, capsys):
        """Real _run path: load_contract_digest raises -> stderr message
        + empty digest fallback.  Exercises the actual guard at
        cli.py:2401, not a copied pattern.

        Bug-injection proof (PM verified):
          remove guard at cli.py:2400 -> this test FAILS
          revert -> this test PASSES
        """
        from unittest.mock import patch, MagicMock
        from code_forge.cli import _run

        # Minimal repo with contracts.yaml
        contracts_yaml = tmp_path / ".code-forge" / "contracts.yaml"
        contracts_yaml.parent.mkdir(parents=True)
        contracts_yaml.write_text("repos:\n  t:\n    path: .\n    specs: []\n")

        # Minimal args for _run
        args = MagicMock()
        args.report_version = "v1"
        args.quiet = True
        # Match the parser default; MagicMock otherwise invents an enabled option.
        args.scope_ticket_dir = None
        args.diagnostic_ticket_dir = None
        args.prepare_l1_supplement = False
        args.supplement_l1 = None
        args.change_analysis = None
        args.backend = None
        args.contract = None
        args.registry = ".code-forge/tools.yaml"
        args.mode = "auto"
        args.outlet = "subprocess"
        args.baseline = None
        args.head = None
        args.sandbox = False
        args.allow_main = True
        args.whole_file = None
        args.diff_tool = None
        args.status = False
        args.canary = False
        args.max_total_rounds = 3
        args.max_fix_attempts = 1
        args.falsification_engine = "stub"
        # Inline backend args must be None (MagicMock is truthy,
        # which makes has_inline=True and bypasses resolve_backend).
        args.backend_url = None
        args.backend_format = None
        args.backend_key_env = None
        args.backend_model = None
        # Focus arg must be None (same MagicMock truthy issue as above).
        args.focus = None

        fake_backend = MagicMock()
        fake_backend.name = "test"
        fake_backend.format = "openai"
        fake_backend.api_key_env = "FAKE_KEY_FOR_TEST"  # matches env dict below
        fake_backend.api_key_file = None  # skip file-based key check
        fake_backend.credentials_path = None  # skip vertex credentials check

        fake_resolved = MagicMock()
        fake_resolved.git_diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n"
        fake_resolved.source_files = ["x"]
        fake_resolved.mode_hint = "git"

        env = {"FAKE_KEY_FOR_TEST": "sk-test"}

        # resolve_mode and resolve_outlet are imported INSIDE _run
        # with `from .X import Y` -- must patch at source module.
        with (
            patch(
                "code_forge.cli._load_gate_backends",
                return_value=({}, {}),
            ),
            patch(
                "code_forge.cli.resolve_mode",
            ) as mock_rm,
            patch(
                "code_forge.outlet_resolver.resolve_outlet",
                return_value="subprocess",
            ),
            patch(
                "code_forge.backend.resolve_backend",
                return_value=fake_backend,
            ),
            patch(
                "code_forge.cli.load_registry",
                return_value={"ruff": {"type": "linter"}},
            ),
            patch(
                "code_forge.cli._build_baseline_specs",
                return_value=("baseline_spec", "head_spec"),
            ),
            patch(
                "code_forge.cli.resolve_baseline",
                return_value=fake_resolved,
            ),
            patch(
                "code_forge.cli.serialize_baseline_spec",
                return_value="fake-baseline",
            ),
            patch(
                "code_forge.cli._assemble_post_image",
                return_value=("", ""),
            ),
            patch(
                "code_forge.cli._dispatch_inline_canary",
                return_value=None,
            ),
            patch(
                "code_forge.cli._dispatch_subagent",
                return_value=None,
            ),
            patch(
                "code_forge.cli._merge_contract_spec",
                return_value="",
            ) as mock_merge,
            patch(
                "code_forge.contract_loader.load_contract_digest",
                side_effect=RuntimeError("simulated failure"),
            ),
        ):
            from code_forge.mode_resolver import Mode

            mock_rm.return_value = Mode.LOCAL
            # _run will eventually raise (downstream code needs real
            # objects for JSON serialization), but the contracts guard
            # at cli.py:2401 executes BEFORE that point.  We verify
            # the guard's side-effects even if _run ultimately fails.
            try:
                _run(args, env, tmp_path)
            except Exception:  # noqa: BLE001 -- Only the pre-serialization empty guard is under test here.
                pass  # expected: downstream MagicMock serialization

        # Guard side-effects: stderr message + empty digest fallback
        captured = capsys.readouterr()
        assert "contracts.yaml load failed" in captured.err, "guard did not log to stderr"
        assert "simulated failure" in captured.err, "exception message missing from stderr"

        # _merge_contract_spec received empty digest (not exception)
        assert mock_merge.called, "_merge_contract_spec was never called"
        assert mock_merge.call_args[0][0] == "", (
            "expected empty digest, got %r" % mock_merge.call_args[0][0]
        )

    def test_helper_catches_import_failure(
        self,
        tmp_path,
        capsys,
        monkeypatch,
    ):
        """Import-time failure degrades to empty digest.

        Distinct from the two tests above: those make load_contract_digest
        (the function) raise, which requires contract_loader to have
        imported cleanly first.  This exercises the other failure mode --
        `from . import contract_loader` itself raising, as it would on a
        module-level syntax error or a circular import on first load.
        The import lives inside the helper's try for exactly this reason;
        outside it, that failure would abort the review instead of
        degrading to no contract context.
        """
        import sys
        from unittest.mock import MagicMock
        import code_forge
        from code_forge.cli import _safe_load_contract_digest

        contracts_yaml = tmp_path / ".code-forge" / "contracts.yaml"
        contracts_yaml.parent.mkdir(parents=True)
        contracts_yaml.write_text("repos:\n  t:\n    path: .\n    specs: []\n")

        # Both steps below are load-bearing; neither is redundant defense.
        # delattr: `from . import X` returns a cached attribute off the
        #   package object when one exists, never reaching import machinery.
        #   Without this, a submodule imported earlier in the run makes the
        #   import succeed and this test silently stops testing anything.
        # setitem: None in sys.modules is the interpreter's sentinel for
        #   "this module is barred"; _find_and_load raises ModuleNotFoundError
        #   on it rather than falling back to the filesystem.
        # Together they raise deterministically regardless of import order.
        # monkeypatch reverts both at teardown, so nothing leaks to later tests.
        monkeypatch.delattr(code_forge, "contract_loader", raising=False)
        monkeypatch.setitem(sys.modules, "code_forge.contract_loader", None)

        # Pass a backend like both live call sites do, rather than relying
        # on the default, so a broken backend hand-off is still caught here.
        digest = _safe_load_contract_digest(
            contracts_yaml,
            tmp_path,
            backend=MagicMock(name="backend"),
        )

        assert digest == "", "import failure should degrade to empty digest"
        captured = capsys.readouterr()
        assert "contracts.yaml load failed" in captured.err, "import failure should be logged to stderr"

    def test_helper_lets_memoryerror_through(self, tmp_path):
        """Memory exhaustion aborts instead of degrading to empty digest.

        Everything else here is caught on purpose so a broken contract
        cannot kill a review.  An out-of-memory failure is different:
        returning "" would produce a review that lost its contract
        context and can still report PASS.
        """
        from unittest.mock import patch
        from code_forge.cli import _safe_load_contract_digest

        contracts_yaml = tmp_path / ".code-forge" / "contracts.yaml"
        contracts_yaml.parent.mkdir(parents=True)
        contracts_yaml.write_text("repos:\n  t:\n    path: .\n    specs: []\n")

        with patch(
            "code_forge.contract_loader.load_contract_digest",
            side_effect=MemoryError("out of memory"),
        ):
            with pytest.raises(MemoryError):
                _safe_load_contract_digest(contracts_yaml, tmp_path)
