# L1 specialist review evaluation plan

Proposed; no quality result is claimed. See the [design roadmap](../design/l1-specialist-review.md) and [issue #652](https://github.com/HouMinXi/forge/issues/652).

## Offline acceptance

- Use a fake provider and barrier to prove overlap. Force one check to time out while its sibling completes and is persisted. Reverse completion order and compare normalized reports.
- Reject duplicate or wrong-snapshot receipts. Distinguish a missing result from a completed empty result. Opt out to the legacy path without experimental receipts.
- Rehearse manual grouping with two callers exposing one defect, independent defects on one line or under one guarantee, and a clean control. Keep rehearsal cases out of the blind set.

## Blind comparison

Freeze unseen changes, defect labels, clean controls, and scoring criteria. Include caller and cross-boundary cases. Compare the legacy three-pass baseline with specialists for product impact. Separately compare equal numbers of generalist and specialist calls with the same model, settings, scheduler, and evidence. Evaluate routing and context selection separately.

Pair results by change. Independently validate causal defects and score grounded findings, high-impact misses, false blockers, duplicates, incorrect merges, and incomplete runs. Separate planning, context, worker, and grouping misses. Track attempts, tokens, latency, and triage effort as supporting metrics. Pre-register promotion criteria. External tools can provide separate comparisons, not ground truth. Offline acceptance is not evidence of quality gain or authorization for production changes.
