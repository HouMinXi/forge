# L1 specialist review evaluation plan

Proposed; no quality result is claimed. See the [design roadmap](../design/l1-specialist-review.md) and [issue #652](https://github.com/HouMinXi/forge/issues/652).

## Closing criteria for #652

The [offline trial instructions](l1-specialist-trial/README.md) provide the replay command, artifact locations, and acceptance test command.

- [ ] Provide one documented, repeatable offline command for the fixed two-category, four-check trial from frozen inputs. A reviewer can inspect the frozen task plan, raw results, experimental receipts, and externally readable terminal report. These minimum artifacts belong to the first slice; richer evidence packaging and reporting can follow.
- [ ] Use the frozen plan as the roster for the terminal report: include exactly one final entry per planned task ID, even when no valid receipt arrives. Distinguish a task that never started, a task that started but has no valid result or more specific recorded outcome, and a task that completed with no findings. Rejected, duplicate, or wrong-snapshot receipts must not satisfy a planned task or add report entries. For example, if B completes with a finding and planned task C never starts, retain B's finding, show C as not started, and mark the run incomplete.
- [ ] Pass the offline acceptance checks below, including timeout, late replies, bounded command exit, and worker resource reclamation. Verify that opting out leaves the legacy path unchanged and emits no experimental receipts.

Close #652 when these offline deliverables and checks are verified. Replacing the legacy passes, proving a bug-finding gain, expanding the catalog, and enabling production are not closing criteria. Track blind evaluation separately; neither it nor rollout approval blocks this issue.

## Offline acceptance

- Use a fake provider and barrier to prove overlap. Hold A behind a test-controlled event while B completes and is persisted. Keep A blocked past its deadline until an external report reader observes the published final report with A timed out, B completed, and B's finding grouped. Bound the reader's wait. Only then release A with a valid finding that would change grouping if accepted; assert that terminal states, accepted findings, groups, and the published report do not change. Reverse completion order in a separate case and compare normalized reports.
- Separately run the command in a subprocess with A never released by the test. Verify bounded command exit and reclamation of worker resources owned by the run as separate assertions. Test cleanup or a forced kill is not evidence that either passed.
- Reject duplicate or wrong-snapshot receipts. Distinguish a missing result from a completed empty result. Opt out to the legacy path without experimental receipts.
- Rehearse manual grouping with two callers exposing one defect, independent defects on one line or under one guarantee, and a clean control. Keep rehearsal cases out of the blind set.

## Blind comparison

For the formal run, follow the [blind evaluation protocol](l1-specialist-blind-protocol.md) for outbound request reconciliation, blinded adjudication, and pre-registered decision thresholds. The fake-provider controls below qualify the comparator; they do not establish parity for the formal run or block #652 closure.

Freeze unseen changes, defect labels, clean controls, and scoring criteria. Include caller and cross-boundary cases. Compare the legacy three-pass baseline with specialists for product impact. Separately compare equal numbers of generalist and specialist calls with the same model, settings, scheduler, and evidence.

- Capture the actual serialized requests at a fake provider. Pair requests using the frozen plan and compare effective model settings, the common contract, and the ordered evidence actually sent. Only the designated responsibility instructions may differ in model-visible input. A matching source SHA or plan digest does not establish evidence parity.
- Require a positive control with only responsibility instructions changed. As a negative control, remove a caller excerpt from one arm's outbound request without changing its source SHA, plan, or call count. Require the comparator to identify the missing evidence and mark the comparison ineligible for attributing gains to specialization.
- Evaluate routing separately. Measure targeted context enrichment in a separate arm that keeps responsibilities, model, and budget conditions fixed while changing the evidence packet.

Pair results by change. Independently validate causal defects and score grounded findings, high-impact misses, false blockers, duplicates, incorrect merges, and incomplete runs. Separate planning, context, worker, and grouping misses. Track attempts, tokens, latency, and triage effort as supporting metrics. Pre-register promotion criteria. External tools can provide separate comparisons, not ground truth. Offline acceptance is not evidence of quality gain or authorization for production changes.
