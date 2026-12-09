# L1 specialist review blind evaluation protocol

Follow-on to the [evaluation plan](l1-specialist-review.md#blind-comparison). This protocol does not block [Issue #652](https://github.com/HouMinXi/forge/issues/652) closure. Passing it does not authorize production rollout.

## Verify what was actually sent

The fake-provider positive and missing-caller negative controls qualify the comparator, not the formal blind run. Use the same serialization path in the formal run. Retain auditable records at the outbound boundary for each planned task and attempt, keyed by frozen plan, task, and arm. Record effective model settings and the model-visible common contract and ordered evidence, or retain an auditable representation that can be checked against the actual outbound payload. Do not retain credentials. Keep retry attempts distinct from logical task requests; reconcile them under the frozen retry policy.

For equal-call attribution, pair the actual requests using the frozen plan. Only designated responsibility instructions may differ in model-visible input. If any expected pair is missing or duplicated, or common evidence or effective settings differ, exclude the affected batch from specialization attribution. Report exclusions and their causes; do not score only the matched subset as if the batch were valid. Keep targeted evidence enrichment separate.

## Blind grouping and scoring

Use opaque arm labels and remove model, role, and routing identifiers from adjudication materials without removing causal evidence. Keep the arm mapping separate from the people grouping and scoring findings. Freeze adjudication before revealing arm identities. Count independently validated causal defects, not HOLD decisions, stylistic suggestions, or raw report counts. Missing, skipped, and timed-out work is not a clean result.

## Freeze the decision rule before running

Register the corpus, pairing and exclusion rules, minimum number of valid pairs, false-positive ceiling (including its denominator), minimum gain in independent true defects, critical-miss definition and whether a critical miss vetoes promotion, and the maximum allowable incomplete fraction (including its denominator). Record the numeric thresholds and the rule for comparisons before seeing any results; this document does not supply unapproved thresholds.

- Promote only when the evidence is sufficient, the required gain is met, and every pre-registered guardrail passes.
- Do not promote when sufficient valid evidence shows the gain or a guardrail failed.
- Report insufficient evidence when invalid pairing, too few valid pairs, or excessive incompleteness prevents the registered decision. Do not interpret that outcome as evidence of no benefit.

Lock the protocol and decision rule before the run. Do not revise them after seeing results; any revised protocol requires a new run.
