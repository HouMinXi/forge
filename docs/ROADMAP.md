# Roadmap

[中文版](ROADMAP.zh-CN.md)

See the [review performance roadmap](review-performance-roadmap.md) and the [review evidence and evaluation roadmap (Chinese)](review-pipeline-roadmap.zh-CN.md).

What has shipped, what is being measured now, and what comes next. Dates are
the day a milestone closed on `main`. Each line names something you can find
in the tree or in `git log`; nothing here is a plan dressed up as a feature.

## Shipped milestones

| Version | Theme | Closed | What it added |
|---|---|---|---|
| v2.0 | Foundation | 2026-05-20 | The review loop as a state machine: five dispositions (CONFIRMED / UNCERTAIN / DISMISSED / FIXED / PENDING), LOCAL / CI / HOLD modes, a consecutive-clean counter, ten exit codes, and a file lock per workspace. |
| v2.1 | Dynamic gate | 2026-05-27 | A real `pre-commit` hook that runs the test suite and blocks on new failures (`gate-check`, `install-hooks`), diff-scoped mutation testing after static review, a cross-component coverage heuristic, per-pass receipts and `code-forge verify`. |
| v2.2 | Trusted review execution | 2026-06-04 | Pluggable review backends with `FORGE_BACKEND` resolution, outlet selection (subprocess / inline / subagent) that fails closed when the backend is unreachable, Python toolchain auto-detection for the lint layer. |
| v2.3 | Backend wiring | 2026-06-09 | Anthropic, OpenAI-compatible and Vertex API backends wired end to end and dogfooded; reviewer independence so the calling model never grades its own diff; relief mechanisms for stuck reviews. |
| v2.4 | Honest green | 2026-06-15 | Trust gate: a repo-supplied `gate.yaml` cannot point the API key at a foreign endpoint without an explicit `code-forge trust`. Taint rule for config-to-shell flows, fix validation, verdict honesty, code-graph triage, daemon state. |
| v2.5 | Releasable and cross-repo | 2026-06-26 | Self-documenting `gate.yaml` with a JSON schema, joint review of a change spanning two repos, consecutive-timeout circuit breaker (exit 6), truncation false-green guard, reviewer canaries, dead-code false-positive filter. |
| v2.6 | Adoption | 2026-06-29 | Retry and error-code handling for five Chinese API providers, a per-change intent contract (`--contract FILE`), and `code-forge-mcp`, a stdio MCP server for IDE clients. |
| v2.7 | Provider capability | 2026-07-01 | Provider-aware parameter passthrough and SSE streaming, MCP sampling so the client's own model subscription can serve as the review backend, a 55-finding usability sweep. |
| v2.8 | Onboarding and throughput | 2026-08-16 | User-level config at `~/.config/code-forge/config.yaml`, `setup-mcp`, the three review passes run in parallel, honest partial results with `passes=N/M`, a `--focus` parameter, Go / C / C++ / Java / JS / TS lint support, a `doctor` audit of which tools actually ran. |
| v2.9 | Environment grounding | 2026-08-30 | Every finding carries an epistemic basis. Environment manifest tiers (declared / observed / absent). The reviewed diff is executed before the verdict in a disposable directory with the lockfile verified by sha256. Large diffs are split along def-use lines instead of silently truncating; `doctor --live` probes real backends. |

The commit ranges and per-phase evidence behind each row are in the milestone
archive kept with the project's planning files; the rows above are the user
visible summary.

## Current status (2026-12-07)

Verified against [main at `295a7197`](https://github.com/HouMinXi/forge/commit/295a71978748dd13bf8c42383417719147ca6f27).
The original plan continues as **v3.0 measured review quality**. The older
“v3.1 decomposed review” heading was a planning label, not a release or a
separate accepted milestone. See the [historical phase plan](gsd/ROADMAP.md).

| Original plan | What is on main | What is still open |
|---|---|---|
| Phases 56–58: measurement, corpus, depth and ablation | The evaluator, 150 patch-based cases, and the recorded depth and falsification runs are in [EVALUATION.md](EVALUATION.md). | These are historical results on the patch corpus, not Phase 60 full-checkout results. |
| Phase 59: judgment (A1–A4) | Malformed falsifier replies are errors, not uncertainty. The [20-case labeled calibration](../tests/calibration/falsify/README.md) records 8/20 in its first real run; the [planning snapshot](gsd/ROADMAP.md) records a later 13/20. | 13/20 did not meet the original 18/20 target. A fresh matched result is not recorded here. Retain the baseline; do not split the prompt merely to finish a checklist. |
| Phase 59: evidence (B1–B4) | The [context-source contract](../src/code_forge/context_sources.py) and [prompt wiring](../src/code_forge/factories.py) are present (B1/B2). [#574](https://github.com/HouMinXi/forge/issues/574) closed at limited scope. On four synthetic holdouts (24 valid responses), both arms found the same two distinct seeded regressions, neither reported a false blocker on the two clean controls, and the targeted arm’s extra report was a duplicate. One real revision case was accepted, without an independent timed human comparison. | No extra distinct true issue was observed on these samples; retain the baseline. This does not establish equivalence, complete B3/B4, change defaults, or sign off production Step 3.5. |
| Phase 59.1: review lenses | [#284](https://github.com/HouMinXi/forge/pull/284) shipped the separately trusted, default-off option. | The lenses on/off comparison (LENS-03) still depends on freezing the EVAL60-01 corpus. A context-only A/B is not that comparison. |
| Phase 60: full checkouts and comparison | The [preparation record](gsd/phases/60-full-checkout-corpus-and-comparison/preparation-20261010/PREPARATION-PROPOSAL.md) documented 1 of 75 full source pairs, for context only, and 74 not locally admitted at that checkpoint. | No accepted full-checkout manifest or matched Phase 60 result was found on this revision. The historical count is not today's inventory. Source inventory can proceed before Phase 59 acceptance; the formal matched comparison (EVAL60-02) requires both the validated EVAL60-01 corpus and acceptance of [Phase 59's investigation capabilities](gsd/ROADMAP.md#phase-59-judgment-and-evidence): bounded source and caller/callee queries, controlled experiments, and call auditing. |

### Other tracked work

- [#33](https://github.com/HouMinXi/forge/issues/33) closed with limited
  acceptance: `# noqa` tracking, fixed-sample execution evidence, registered
  direct cross-repo callers and a repeat-traversal counter. No general R3,
  elapsed-time performance, multi-hop or feedback-learning claim.
- [#70](https://github.com/HouMinXi/forge/issues/70) and
  [#631](https://github.com/HouMinXi/forge/issues/631) closed at their stated
  scopes. Ordinary single-repository CI CLI subprocess reviews print a
  classified summary to stderr when the report selector is omitted and the
  current run's terminal state matches its verdict. JSON reports are opt-in and ordinary MCP still uses legacy presentation by
  default. The [manual](manual.md) documents the separately delivered LOCAL
  text summary. SARIF counts and gates did not change.
  [#400](https://github.com/HouMinXi/forge/issues/400) is a separate open
  mutation-report proposal.
- [#537](https://github.com/HouMinXi/forge/issues/537) remains a shadow-only
  sparse-matrix proposal; [#572](https://github.com/HouMinXi/forge/issues/572)
  remains separate existing-user service qualification.
  [#85](https://github.com/HouMinXi/forge/issues/85) is active maintainer work;
  native subprocess mutation qualification is not recorded as complete.

### Next: refresh the Phase 60 source inventory

Start with the original 75 pairs, not a new corpus. Check the previously
pinned pair, then try one more original pair under finite bounds. Record base
and derived tree identities, patch direction, source availability, and any
reason for missing evidence in an auditable table with one row per original
pair. Distinguish not checked, checked but unavailable, and qualified for
source admission. Keep unsuccessful and unchecked pairs in the table rather
than replacing them. This inventory can be delivered even if the second pair
is unavailable; it does not freeze EVAL60-01 or authorize EVAL60-02 or LENS-03.

## Deferred or out of scope

Containerised execution before verdict (Phase 53b) still needs a demonstrated
use case. Feedback learning, technical-debt scoring, general performance
benchmarking and cross-repo analysis beyond registered direct callers are not
supported. The [README limitations](../README.md#honest-limitations) remain
the support boundary.
