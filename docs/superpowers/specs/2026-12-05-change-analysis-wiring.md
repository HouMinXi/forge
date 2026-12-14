# Version-bound change analysis for daily reports

This change makes Forge produce the behavior explanation that a daily-report reader needs. The report consumer validates and formats that explanation; it does not perform another review. The first acceptance case is an existing, fixed three-file deployment change. Scheduled delivery remains a later acceptance point, not proof of this component.

## Existing gap

The inherited candidate copies removed and added lines into behavior records and guesses attribution from changed-line membership. It writes those records before review, without the findings, and does not connect them to the public SARIF output. Those records do not satisfy the agreed change-analysis 1.0 contract.

## Selected approach

Use the existing model invocation, reviewer-context and SARIF extension points. Add one explicit option, `review --change-analysis REPOSITORY`, for an ordinary single-repository CI subprocess review between two immutable Git commits. `REPOSITORY` is the consumer's canonical repository name. Require explicit `--report-version v1` for this opt-in, because that route emits the existing SARIF envelope. Reject incompatible routes before analysis requests. Reviews without the option retain their existing prompts, output and request count.

The producer has two bounded stages within that invocation:

1. Before defect review, collect immutable source evidence and ask the configured Forge backend to describe actual behavior, possible intent and affected paths. Supply this record to the existing reviewers as sourced, revisable analysis, not a specification or proof of correctness.
2. After review, use the same source packet and that invocation's final native findings to finalize the change-analysis extension. This stage explains and links native judgments; it must not invent a finding, promote a disposition, invent severity, claim a runtime reproduction or discard a native L1 finding. It may correct the earlier behavior explanation against the supplied source.

The result is one `runs[0].properties.change_analysis` object in the same SARIF document as the native results. Do not rebuild the result from a previous sidecar or historical state. Do not change the review verdict, native findings, default summary, scheduling or notification policy.

Alternatives considered:

- Keep line-based records: smallest patch, but cannot explain behavior or establish causality; rejected.
- Ask the report consumer to interpret code or translate findings into new judgments: would duplicate Forge's responsibility; rejected.
- Build a new graph service or autonomous repository agent: unnecessary for the fixed case and expands maintenance; not part of this change.
- Leave the gap documented: preserves the old report but does not meet the authorized result.

## Inputs and source evidence

The CLI already resolves `ResolvedReview.base_sha`, `head_sha`, `git_diff`, `source_files`, `diff_paths`, `subject_tree` and `repo_root`. Enable analysis only when the subject is an immutable commit range; INDEX, WORKING, non-Git, whole-file, cross-repository and delegated/inline routes are outside this first implementation. Related repositories supplied through existing, version-bound context remain context, not proof of deployed compatibility.

Read changed-path identity from Git's NUL-delimited output, not filenames inferred from patch text. Use literal pathspecs and reject absolute, parent-traversing or otherwise unrepresentable paths. Resolve commits with `rev-parse --verify --end-of-options` before constructing revision/path expressions. Disable Git replacement objects for both the opt-in review diff and evidence acquisition so their commit IDs continue to name the original content. Never execute source, hooks, build commands or scripts from the reviewed repository.

Collect baseline and target source with line numbers, plus complete commit messages as non-authoritative declarations. Search callers, callees, configuration and consumers using bounded fixed-string Git searches over the frozen target. A graph failure must not disable source search. Search hits are leads, not automatically callers. Include enough surrounding source to let the model distinguish definitions, references and actual calls.

Apply explicit input and search bounds. Record truncated source, truncated search results, unavailable files, unresolved dynamic relationships and unpinned external consumers as coverage gaps. Use the existing graph/context material when available and applicable. Neither a successful search nor zero hits establishes exhaustive impact coverage. The model must mark a path incomplete when the evidence does not close its relevant dependencies. This is a bounded analysis, not a promise to inspect an entire repository.

Host-created evidence records own their IDs, repository, revision, path, line interval and verbatim excerpt. Model output may reference these IDs but may not supply replacement excerpts or runtime evidence. All evidence must remain reconstructible from the fixed input commits. Declarations stay distinct from source evidence. Missing or misleading declarations do not block code-based analysis.

## Output and judgment preservation

The authoritative shape remains the already agreed `urn:forge:change-analysis:1.0` JSON Schema. Package that schema with Forge and verify it against the consumer's frozen schema during integration. Additive fields must not replace required fields.

The host fixes schema version, analysis identity, repository endpoints, evidence catalogue and precise coverage scope. Model-produced fields are the Chinese summary, behavior groups, source-supported intent, issues, decision-sensitive questions and declared analysis gaps. A group can span files; one file can contribute several changes. Every included behavior change needs before/after/impact text and source references, or an explicit coverage gap.

Validate the complete assembled object before export:

- IDs are unique and all references resolve to their declared collection.
- Source excerpts match the host catalogue; revisions match the reviewed repository or a declared exact related revision. Related names are unique and never equal the primary name. Model output cannot replace host evidence. Reject any runtime evidence or runtime evidence mode: this producer creates only source/declaration evidence and static/insufficient issues.
- Coverage uses exact relative paths. `scope_paths` is the selected changed-path set; `excluded_paths` is the remaining changed-path set from the same frozen range, disjoint from scope. Neither can be model-edited. Analysed paths and gap paths belong to scope. Every unanalysed path has a gap; `complete` requires no gaps and all of scope analysed. Complete means complete for this selection, not excluded files or an exhaustive repository audit.
- Every native L1 source ID appears in an issue, including uncertain and dismissed records. An issue cannot reference an ID from another run. Native records with missing or unusable IDs cause an explicit analysis failure rather than disappearing from accounting. Unrelated infrastructure records remain separate, never product defects.
- Preserve native severity and disposition. This producer requires exactly one native finding ID in each issue's `source_ids` array, even when multiple findings have the same severity and disposition. The array shape and the frozen consumer schema remain unchanged. Missing severity stays null, and the original native records remain unchanged.
- Attribution requires an explicit before/after causal basis. A changed line alone cannot establish `introduced`; unchanged defective code alone cannot distinguish `exposed` from `preexisting_unrelated`. Insufficient evidence means `unknown`.
- Static analysis never becomes runtime evidence. No reviewed project is executed by this feature. Suggested verification actions are unexecuted recommendations with independent source-based expectations.
- Questions identify a missing fact and at least two answers that would change validity, severity or impact. Context retrieval failures belong in coverage, not a fabricated suspected defect.

A producer failure or invalid model response is an explicit analysis failure, never zero problems. In this first implementation there is no synthetic fallback analysis: keep the native SARIF unchanged and emit an actionable `change-analysis unavailable` diagnostic on stderr. Do not publish the extension, invent a fallback summary or demote a native judgment to make validation pass. The consumer still accepts the legacy envelope but its replay must flag missing analysis; this failure does not satisfy the report milestone. Confirmed records always need genuine source evidence, never insufficient-evidence mode.

## Integration points

- `change_analysis.py`: collect evidence, invoke the existing backend, validate the bounded analysis and finalize against native results. Remove the inherited changed-line attribution and text-only root merging from the public path.
- `factories.build_l1_provider` and the ordinary subprocess path in `cli.py`: add the pre-review record only for the explicit option. Empty input adds no prompt bytes.
- `cli._emit_ci_output`: finalize against the very `final_state` being serialized, then call `build_sarif_log` with the extension. Do not perform a second state reload to collect findings.
- `sarif.build_sarif_log`: keep its existing optional additive property. With no extension, output remains unchanged.
- The existing consumer `scripts.nightly_review.replay` validates and renders the actual public output without another model call. Consumer source is not changed unless this real integration demonstrates a defect.

No new dependency, backend route, service, database or notification channel is required. Use existing `llm_invoke` and backend configuration. JSON Schema validation uses the already declared `dev` extra; check that `jsonschema` is importable before the opt-in starts and return an actionable CLI error when absent. Reviews without the option must not import it. Record the additional analysis calls and their durations separately from defect-review passes.

## Implementation and acceptance sequence

1. Freeze the inherited candidate and the existing case before editing implementation. Case endpoints: `c8a3aff037f1f8e461c33a77cbfc2e532ad1206c` to `c533cee7b5b0c108b05346b31cbd81b768e47b28`; paths: `server/deploy/config/templates/imx8qxp.toml`, `server/deploy/src/engine.rs`, `server/deploy/src/v1/steps.rs`.
2. Add a failing public-export regression. Prove that it rejects the inherited incomplete shape. Then implement the smallest source-to-export path that satisfies the frozen contract.
3. Add boundary checks for graph failure with successful source search; wrong/empty declarations; source/search limits; identity/reference mismatches; runtime-claim rejection; uncertain/missing-severity preservation; duplicate versus conflicting findings; unsupported CLI routes; and no-option compatibility. Force invalid final model output and assert no extension, actionable stderr diagnostic, and byte-identical native results/verdict versus the no-option export; consumer replay must report missing analysis. Missing dependencies and incompatible routes are preflight errors with zero analysis requests.
4. Withdraw guards at their real implementation sites in an isolated copy. Require assertion failures, restore exact candidate bytes and rerun the same checks. Run syntax/static checks and targeted dependency regressions. Do not run a mutation sweep on the laptop.
5. Exercise the real configured backend on the fixed case, preserve requests/results without credentials, pass the emitted SARIF through the unchanged consumer replay command, and inspect the automatic report against the source-backed oracle fixed before that invocation.
6. Obtain the applicable final independent review on the exact candidate before a delivery commit or publication. A generated draft report can be inspected before code acceptance but is not a deployed feature.

The fixed-case oracle must check the three distinct behaviors: missing burn-script precheck; missing booton-script precheck; and the engine-wide output-text heuristic applied to nominally successful steps. It must expose the effect of the existing post-step forced-success path and preserve uncertainty where actual transport output is unavailable. The oracle must not be generated from the model's answer.

## Literature and existing implementation

Four-route research was retained before this revision. Exa located a source-search fallback and SARIF enrichment example; Tavily located PR-Agent's structured change-description workflow; Firecrawl located the SARIF property-bag specification; Context7 located the existing Python JSON Schema validator. These are interface and implementation references, not evidence that semantic judgments are correct. Repository stars were not independently measured and are not claimed.

- OASIS, SARIF 2.1.0, section 3.8, property bags: <https://docs.oasis-open.org/sarif/sarif/v2.1.0/sarif-v2.1.0.html>.
- Microsoft SARIF tutorials, related locations and code flows: <https://github.com/microsoft/sarif-tutorials/blob/main/docs/3-Beyond-basics.md>.
- Python jsonschema validator API: <https://python-jsonschema.readthedocs.io/en/stable/validate/>. The dependency is already declared by this repository.
- PR-Agent describe/review interfaces: <https://github.com/qodo-ai/pr-agent>. Use as a mature workflow reference; do not import its implementation in this change.
- DiffGate bounded graph/source fallback: <https://github.com/srbsa/diffgate/blob/main/docs/CODE-GRAPH.md>. Its tier-based review scope is not adopted here.

No paper feasibility claim or performance improvement is asserted by this wiring change. The inherited wiring, invoker, final-state export and consumer parser were read directly; no new parallel semantic engine is needed.
