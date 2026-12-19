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

## Active work, in order

1. **C2-3, timeout isolation.** [#690](https://github.com/HouMinXi/forge/pull/690)
   covers shared and idle falsification timeouts only, both opt-in. It does not
   change continuation policy, reasoning settings, or token caps. The shared
   timeout is rejected for Vertex API calls before dispatch; with it off, Vertex
   keeps its existing behavior. At handoff, the PR was still a draft and the
   five workflow groups passed for the tested head. Use the PR for live status.
2. **R1.1, reconcile evidence by format.** The offline native mapper is tested,
   but it requires an invocation journal. The retained `t02` package has
   wire captures and post-run receipts, not a native journal. Its manifest
   verified 137 files; that verifies the package, not mapping acceptance.
   Use a format-appropriate offline reader or obtain a genuine journal. Do not
   reconstruct an initial envelope from a post-run receipt, count missing data
   as zero, or mistake structural reconciliation for a quality score.
3. **C2-3, adaptive reasoning.** Keep the three-arm prototype separate from
   timeouts: existing behavior, reduced reasoning, and reduced reasoning with
   one bounded escalation. Offline loopback results cover request limits and
   escalation behavior, not model quality or live savings. Before a live
   evaluation, freeze the development set and the pass/fail and accounting rules;
   keep held-out samples separate. This roadmap does not authorize live requests.
4. **Later work.** Keep A3/A4 (scan reuse and frozen-tree semantics) separate from
   default changes; measure B2 (excerpt gate compatibility) separately. C3/M1
   remains development evidence. Track D stays deferred until its prerequisites
   are met.

## How to review a new result

- Record the base and candidate revision, input scope, commands and configuration,
  execution outcome, and which artifacts were verified.
- Separate fixture measurements, phase timings, and whole-command results. For
  cache work, include miss, verification and replay costs. Report both hits and
  invalidation controls; a clean Git status does not establish byte equality.
- Keep explicit empty root excerpts separate from omitted roots that receive a
  repair or native hoist. Count initial envelopes, physical sends, and local
  pre-send events separately. A receipt-coverage result is not review credit.
- Put reproducible commands and non-sensitive summaries here. Keep raw requests,
  responses, credentials, machine-specific evidence, and held-out material out
  of the repository. Update this page instead of editing sealed receipts.
