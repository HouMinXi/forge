# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi1990@gmail.com>
"""Tests for the grouped-review wiring in the cli review path."""

from code_forge.cli import (
    _estimate_l1_prompt_tokens,
    _split_context_for_group,
)


class TestEstimateL1PromptTokens:
    def test_counts_every_block(self):
        base = _estimate_l1_prompt_tokens("x" * 400, "", "", "", "", "", "")
        with_post = _estimate_l1_prompt_tokens(
            "x" * 400,
            "y" * 400,
            "",
            "",
            "",
            "",
            "",
        )
        assert with_post - base == 100

    def test_empty_everything_is_contract_only(self):
        from code_forge.reviewer_json import REVIEW_JSON_CONTRACT

        assert (
            _estimate_l1_prompt_tokens(
                "",
                "",
                "",
                "",
                "",
                "",
                "",
            )
            == len(REVIEW_JSON_CONTRACT) // 4
        )


class TestSplitContextForGroup:
    EDGES = [
        {
            "from": "src/cli.py",
            "from_group": "integration",
            "to": "src/rulepack.py",
            "to_group": "engine:rulepack.py",
            "symbols": ["RulepackRunner"],
        },
        {
            "from": "src/machine.py",
            "from_group": "covered:machine.py",
            "to": "src/state.py",
            "to_group": "integration",
            "symbols": ["State", "Verdict"],
        },
    ]

    def test_group_sees_only_its_own_edges(self):
        out = _split_context_for_group("integration", self.EDGES)
        assert "RulepackRunner" in out
        assert "State, Verdict" in out

    def test_unrelated_group_gets_empty(self):
        assert _split_context_for_group("engine:rulepack.py", []) == ""
        only_far = [dict(self.EDGES[1])]
        only_far[0]["from_group"] = "covered:machine.py"
        only_far[0]["to_group"] = "integration"
        assert _split_context_for_group("engine:rulepack.py", only_far) == ""

    def test_edge_visible_from_both_sides(self):
        a = _split_context_for_group("integration", self.EDGES)
        b = _split_context_for_group("covered:machine.py", self.EDGES)
        assert "State, Verdict" in a
        assert "State, Verdict" in b


class TestGroupedConventionsDigestReuse:
    @staticmethod
    def _file_diff(filename: str, line: str) -> str:
        return (
            f"diff --git a/{filename} b/{filename}\n"
            f"new file mode 100644\n"
            f"--- /dev/null\n"
            f"+++ b/{filename}\n"
            f"@@ -0,0 +1 @@\n"
            f"+{line}\n"
        )

    @classmethod
    def _multi_group_workspace(cls, tmp_path, *, digest_kind: str):
        from types import SimpleNamespace

        import yaml

        from code_forge import trust

        root = tmp_path / f"ws-{digest_kind}"
        root.mkdir()
        gate = root / ".code-forge" / "gate.yaml"
        gate.parent.mkdir()
        gate_cfg = {"siblings": []}
        gate.write_text(yaml.safe_dump(gate_cfg), encoding="utf-8")
        trust.record_trust(gate, gate_cfg)

        if digest_kind == "non-empty":
            files = [
                ("alpha.py", "def alpha_entry(): return 1"),
                ("beta.py", "class BetaHandler: pass"),
                ("gamma.py", "def gamma_worker(): return 3"),
            ]
        else:
            files = [
                ("alpha.c", "int alpha_entry(void) { return 1; }"),
                ("beta.c", "int beta_handler(void) { return 2; }"),
                ("gamma.c", "int gamma_worker(void) { return 3; }"),
            ]

        diff_parts = []
        for name, line in files:
            (root / name).write_text(line + "\n", encoding="utf-8")
            diff_parts.append(cls._file_diff(name, line))

        full_diff = "".join(diff_parts)
        names = [name for name, _ in files]
        groups = [
            SimpleNamespace(name="grp-alpha", passes=3, members=[names[0]]),
            SimpleNamespace(name="grp-beta", passes=3, members=[names[1]]),
            SimpleNamespace(name="grp-gamma", passes=3, members=[names[2]]),
        ]
        edges = [
            {
                "from": names[0],
                "from_group": "grp-alpha",
                "to": names[1],
                "to_group": "grp-beta",
                "symbols": ["SharedContract"],
            }
        ]
        return root, names, full_diff, groups, edges

    @staticmethod
    def _run_grouped_cli(
        root,
        monkeypatch,
        source_names,
        full_diff: str,
        groups,
        edges,
        *,
        on_before_group_assembly=None,
    ):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from code_forge import cli, conventions, factories
        from code_forge.backend import BackendConfig
        from code_forge.baseline import ResolvedReview
        from code_forge.context_sources import GraphTriageSource, RemovedSymbolReaders
        from code_forge.graph_triage import SemAcquisition
        from code_forge.state import Verdict

        monkeypatch.chdir(root)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(root.parent.resolve()))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "user-config"))
        monkeypatch.setenv("FORGE_PROJECT_DIR", str(root))

        args = cli._build_parser().parse_args(["review", "--allow-main", "--backend", "test"])
        backend = BackendConfig(
            name="test",
            type="api",
            format="openai",
            base_url="https://example.invalid",
            model="test",
            max_tokens=4096,
        )
        resolved = ResolvedReview(
            source_files=[root / name for name in source_names],
            baseline_content=None,
            git_diff=full_diff,
            mode_hint="git",
        )
        monkeypatch.setattr("code_forge.outlet_resolver.resolve_outlet", lambda *_a, **_kw: "subprocess")
        monkeypatch.setattr("code_forge.backend.resolve_backend", lambda *_a, **_kw: backend)
        monkeypatch.setattr(cli, "_merge_user_into", lambda configs, _data: configs)
        monkeypatch.setattr(cli, "_check_backend_credentials", lambda *_a, **_kw: None)
        monkeypatch.setattr(cli, "load_registry", lambda *_a: {"ruff": {"type": "linter"}})
        monkeypatch.setattr(cli, "resolve_baseline", lambda *_a: resolved)
        monkeypatch.setattr(GraphTriageSource, "facts", lambda *_a: [])
        monkeypatch.setattr(GraphTriageSource, "snapshot_sha", lambda *_a: None)
        monkeypatch.setattr(RemovedSymbolReaders, "facts", lambda *_a: [])
        monkeypatch.setattr("code_forge.user_config.load_user_retry", dict)
        monkeypatch.setattr(
            "code_forge.diff_grouping.max_prompt_tokens_from_gate_config", lambda _data: 1
        )
        monkeypatch.setattr(
            "code_forge.graph_triage._run_sem", lambda *_a: SemAcquisition("completed_empty")
        )

        def fake_group_diff(*_a, **_kw):
            if on_before_group_assembly is not None:
                on_before_group_assembly()
            return SimpleNamespace(groups=groups, cross_group_edges=edges)

        monkeypatch.setattr("code_forge.diff_grouping.group_diff", fake_group_diff)

        captured_calls = []

        def capture_grouped_provider(engine_choice, group_specs, **kwargs):
            captured_calls.append((engine_choice, group_specs, kwargs))
            return Mock()

        monkeypatch.setattr(factories, "build_grouped_l1_provider", capture_grouped_provider)
        monkeypatch.setattr(
            cli,
            "build_l1_provider",
            Mock(side_effect=AssertionError("expected grouped review path")),
        )
        monkeypatch.setattr(cli, "build_falsifier", Mock())
        monkeypatch.setattr(cli, "_run_hold_loop", lambda *_a, **_kw: Verdict.PASS)

        digest_spy = Mock(wraps=conventions.get_digest)
        assemble_spy = Mock(wraps=cli._assemble_post_image)
        monkeypatch.setattr(conventions, "get_digest", digest_spy)
        monkeypatch.setattr(cli, "_assemble_post_image", assemble_spy)

        verdict = cli._run(args, {"FORGE_PROJECT_DIR": str(root)}, root)
        assert verdict is Verdict.PASS
        assert len(captured_calls) == 1
        return resolved, captured_calls[0][1], digest_spy, assemble_spy

    @staticmethod
    def _legacy_expected_specs(root, resolved, full_diff: str, groups, edges):
        import dataclasses
        from pathlib import Path

        from code_forge.cli import _assemble_post_image
        from code_forge.conventions import get_digest
        from code_forge.diff import split_diff_for_files

        expected_digest = get_digest(root)
        expected_specs = []
        for group in groups:
            gdiff = split_diff_for_files(full_diff, group.members)
            post_image, conv_digest = _assemble_post_image(root, gdiff)
            assert conv_digest == expected_digest
            expected_specs.append(
                {
                    "name": group.name,
                    "resolved": dataclasses.replace(
                        resolved,
                        git_diff=gdiff,
                        source_files=[Path(member) for member in group.members],
                    ),
                    "post_image": post_image,
                    "conventions_digest": conv_digest,
                    "split_context": _split_context_for_group(group.name, edges),
                }
            )
        return expected_digest, expected_specs

    def test_grouped_run_scans_conventions_once_and_preserves_group_specs_non_empty(
        self, tmp_path, monkeypatch
    ):
        from code_forge.baseline import ResolvedReview

        root, names, full_diff, groups, edges = self._multi_group_workspace(
            tmp_path, digest_kind="non-empty"
        )
        template_resolved = ResolvedReview(
            source_files=[root / name for name in names],
            baseline_content=None,
            git_diff=full_diff,
            mode_hint="git",
        )
        expected_digest, expected_specs = self._legacy_expected_specs(
            root, template_resolved, full_diff, groups, edges
        )
        assert "## Same-repo naming conventions\n" in expected_digest
        assert "alpha_entry" in expected_digest
        assert "BetaHandler" in expected_digest
        assert "gamma_worker" in expected_digest

        _resolved, specs, digest_spy, assemble_spy = self._run_grouped_cli(
            root, monkeypatch, names, full_diff, groups, edges
        )
        assert digest_spy.call_count == 1
        assert assemble_spy.call_count == 4
        assert len({spec["resolved"].git_diff for spec in specs}) == 3
        assert len({spec["post_image"] for spec in specs}) == 3
        assert specs == expected_specs

    def test_grouped_run_scans_conventions_once_and_preserves_group_specs_empty(
        self, tmp_path, monkeypatch
    ):
        from code_forge.baseline import ResolvedReview

        root, names, full_diff, groups, edges = self._multi_group_workspace(
            tmp_path, digest_kind="empty"
        )
        template_resolved = ResolvedReview(
            source_files=[root / name for name in names],
            baseline_content=None,
            git_diff=full_diff,
            mode_hint="git",
        )
        expected_digest, expected_specs = self._legacy_expected_specs(
            root, template_resolved, full_diff, groups, edges
        )
        assert expected_digest == ""

        _resolved, specs, digest_spy, assemble_spy = self._run_grouped_cli(
            root, monkeypatch, names, full_diff, groups, edges
        )
        assert digest_spy.call_count == 1
        assert assemble_spy.call_count == 4
        assert len({spec["resolved"].git_diff for spec in specs}) == 3
        assert len({spec["post_image"] for spec in specs}) == 3
        assert all(spec["conventions_digest"] == "" for spec in specs)
        assert specs == expected_specs

    def test_grouped_run_shares_initial_snapshot_without_cross_run_cache(self, tmp_path, monkeypatch):
        root, names, full_diff, groups, edges = self._multi_group_workspace(
            tmp_path, digest_kind="non-empty"
        )

        def mutate_tree_mid_run():
            (root / "late_added.py").write_text("def late_mid_run_symbol(): pass\n", encoding="utf-8")

        _resolved1, specs1, digest_spy1, _assemble_spy1 = self._run_grouped_cli(
            root,
            monkeypatch,
            names,
            full_diff,
            groups,
            edges,
            on_before_group_assembly=mutate_tree_mid_run,
        )
        assert digest_spy1.call_count == 1
        for spec in specs1:
            assert "alpha_entry" in spec["conventions_digest"]
            assert "late_mid_run_symbol" not in spec["conventions_digest"]

        _resolved2, specs2, digest_spy2, _assemble_spy2 = self._run_grouped_cli(
            root, monkeypatch, names, full_diff, groups, edges
        )
        assert digest_spy2.call_count == 1
        for spec in specs2:
            assert "alpha_entry" in spec["conventions_digest"]
            assert "late_mid_run_symbol" in spec["conventions_digest"]

    def test_assemble_post_image_reuses_provided_digest_including_empty(self, tmp_path, monkeypatch):
        from unittest.mock import Mock

        from code_forge import conventions
        from code_forge.cli import _assemble_post_image

        (tmp_path / "mod.py").write_text("def local_symbol(): return 1\n", encoding="utf-8")
        diff_text = self._file_diff("mod.py", "def local_symbol(): return 1")

        digest_spy = Mock(wraps=conventions.get_digest)
        monkeypatch.setattr(conventions, "get_digest", digest_spy)

        expected_post, computed_digest = _assemble_post_image(tmp_path, diff_text)
        assert digest_spy.call_count == 1
        assert "local_symbol" in computed_digest

        post_empty, reused_empty = _assemble_post_image(tmp_path, diff_text, conventions_digest="")
        assert digest_spy.call_count == 1
        assert post_empty == expected_post
        assert reused_empty == ""

        post_non_empty, reused_non_empty = _assemble_post_image(
            tmp_path, diff_text, conventions_digest=computed_digest
        )
        assert digest_spy.call_count == 1
        assert post_non_empty == expected_post
        assert reused_non_empty == computed_digest
