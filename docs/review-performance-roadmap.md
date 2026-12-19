# Review performance roadmap and handoff

This is the repository entry point for review performance work. It records what
shipped, what the experiments actually established, and what remains open. It
does not replace historical plans, enable a feature, or grant permission to run
a live or held-out evaluation.

## Shipped and closed work

| Track | Status | What the evidence supports |
| --- | --- | --- |
| A1: convention scan pruning | [#682](https://github.com/HouMinXi/forge/pull/682), merged; explicit opt-in | Reviewers may exclude known irrelevant directories. This changes the scan scope; it is not an equivalent whole-tree scan. |
| A2: per-invocation convention reuse | [#683](https://github.com/HouMinXi/forge/pull/683), merged | Grouped review reuses the convention digest within one invocation. Each group's diff and post-image remain separate. Local assembly savings are not end-to-end review savings. |
| B1: omit root-level excerpt copies | Development experiment, complete | Twenty complete pairs and one excluded pair. Visible output shrank, but stable end-to-end speedup was not established. No production review credit and no scoring changes. |
| C1: bounded group concurrency | [#685](https://github.com/HouMinXi/forge/pull/685), merged | The grouped API can overlap independent passes while preserving request attribution. Loopback timing shows scheduling savings, not a live-model speedup. |
| C2-1: skip dirty-round L2 | Rejected; no production change | Skipping L2 missed newly surviving mutants in a counterexample and changed the verdict. Proven savings: zero rounds and 0 ms. |
| C2-2: reuse clean-round mutation snapshots | [#689](https://github.com/HouMinXi/forge/pull/689), merged; default off | Within one invocation, eligible isolated results may be reused only when the bound inputs match. The ledger is reapplied on every hit. Fixture gains do not justify enabling reuse by default. |
| Post-review assertion timing | [#688](https://github.com/HouMinXi/forge/pull/688), merged; default off | Advisory timing is separate from review verdicts and mutation measurements. A skipped phase is not a zero-duration sample. |

## Active work and dependency gates

| Work | Exit evidence and dependency |
| --- | --- |
| C2-3: timeout isolation | [#690](https://github.com/HouMinXi/forge/pull/690) covers only opt-in shared and idle falsification timeouts. Verify supported routing, unchanged disabled behavior, and honest usage accounting. Shared timeout is rejected for Vertex before dispatch. Engineering validation can proceed independently, but timed-out runs stay in later quality and resource reports. |
| R0: score the frozen baseline | Freeze an independent scoring card before reading candidate outcomes; score the sealed returns offline. Four development cases cover two draft/fix lineages, not four independent defects. No reruns to fill historical gaps. |
| R1.1a: reconcile retained evidence | Use a format-appropriate offline reader, report attributable records and missing fields. The retained `t02` package has wire captures and post-run receipts but no native invocation journal. Its 137 verified files establish integrity, not native mapper acceptance. Never rebuild an initial envelope from a post-run receipt. Mark irrecoverable fields as such; missing historical fields do not block new collection wiring and do not establish quality. |
| R1.1b: qualify new collection | Four-case offline prompt preflight and a single-case collector self-test have passed; four-case collector qualification is still required. Verify case, group, role, logical invocation, and every physical send, plus a broken-link control that stays unattributable. This gates comparisons that depend on the collector; it does not authorize online requests. |
| R1.1c: root-excerpt A/B | Requires R1.1b, the R0 scoring card and baseline score, a frozen protocol, and separate authorization for live requests. Vary only root-level excerpt copying; keep model, budget, grouping, scheduling and finding-owned evidence validation fixed. Deliver paired quality, completion and resource results. Use sealed R0 for calibration and retrospective scoring. New online quality and resource comparisons need a contemporaneous control, or must be labeled non-contemporaneous and exploratory. Record a new experiment; never resend to fill historical evidence. No automatic default change or clean-round credit. |
| R1.2, R2, R3 and C2-3 reasoning | Test context, candidate retention, evidence selection, and reduced reasoning separately. For reasoning, distinguish existing behavior, reduced reasoning, and reduced reasoning with one bounded escalation. Offline loopback proves protocol behavior, not model quality. Run combination regressions only after individual effects are measured. |
| Installation and adoption | In a clean environment, exercise a regular wheel install outside the source checkout and a credential-free diagnostic. Check supported platforms, optional capability detection and safe fallback, upgrade and rollback of existing configuration, ledger and state, and actual usability and operating cost. For C2-2, distinguish disabled, ineligible, eligible miss, and verified hit. |
| Release/default changes | Require independent review, representative end-to-end quality and resource results, and a tested rollback. Passing fixtures or merging implementation is not approval. |

R1.1a and R1.1b can proceed independently. For other engineering work, keep
A3/A4 (scan reuse and frozen-tree semantics), B2 (excerpt gate compatibility),
and C3/M1 (development evidence) separate. Track D remains deferred pending
its prerequisites. See the [review evidence roadmap (Chinese)](review-pipeline-roadmap.zh-CN.md).

## Freeze acceptance before comparing results

- **Quality.** Count recall by distinct pre-registered root defect, de-duplicated
  across roles, slices, retries and rounds. Publish the number of eligible roots,
  assessed roots, and incomplete or unattributable cases alongside the score.
  Count distinct false findings on
  repaired controls; report target-region and whole-case counts separately,
  along with the number of control cases assessed. Report first-send and
  post-repair results separately. Record every planned run in the completion
  denominator. Timeouts and truncations are incomplete, not invented hits or
  misses. Report unattributable counts and their denominator separately; no
  comparison if the pre-set limit is exceeded. Freeze the scoring card and
  adjudication rules before scoring blinded, shuffled outputs. Specify tolerated
  regressions, zero-tolerance severity classes, and minimum evidence in advance.
  Repaired controls must not gain target false positives. When evidence is
  insufficient, report that rather than passing. Development cases cannot
  establish rollout quality.
- **Resources.** Report per attempt and per completed run together with quality
  and completion. Include whole-command and phase time, peak memory, queueing,
  retries, backoff, continuation, correction, verification, fallback, and
  warmup. Report timeouts and truncations, observed tokens and cost, usage
  completeness, and requests with unknown usage. Unknown is not zero; an
  early failure is not a speedup.
- **Caching.** Measure eligible workload share and fallback when unchanged
  inputs cannot be bound. Compare cold misses, warm hits, and invalidation
  reruns end to end, including preparation and maintenance of trusted runtime,
  verification and replay. Verify input binding on hits and reapply the ledger;
  never reuse a verdict. Keep cold-start and warm-cache claims separate.
- **Candidate retention.** Verify whether rejection affects valid siblings;
  count invalid candidates with reasons and track duplicates and L2 budget
  consumption. Specify historical ledger compatibility or invalidation when
  fingerprint semantics change. Keep explicit empty root excerpts separate
  from omitted roots that trigger repair or native hoist. Count initial
  envelopes, physical sends and pre-send blocks separately.

## Experiment and release record

Use one record per comparison: **owner | baseline and candidate SHAs | frozen
inputs, commands and configuration | evidence format version and artifact
location | quality and resource limits | stop conditions | rollback and its
verification | outcome**. Stop on a failed guard, binding mismatch, or breached
quality/resource limit; keep partial evidence but do not promote. Before changing
defaults, check combinations of concurrency, cache reuse, reasoning changes and
context for request attribution, input binding and usage accounting. Put
reproducible commands and non-sensitive summaries here, not raw requests,
responses, credentials, machine-specific evidence or held-out material. Update
the roadmaps rather than editing sealed receipts.
