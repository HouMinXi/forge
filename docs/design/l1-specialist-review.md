# L1 specialist review roadmap

Proposed, not shipped. [Issue #652](https://github.com/HouMinXi/forge/issues/652) defines the first slice. The [design discussion](https://github.com/HouMinXi/forge/issues/652#issuecomment-7538238781) contains the full 12-category, 48-check candidate catalog and upstream references. The catalog is not a quota or coverage claim.

## Execution contract

### First slice: opt-in and offline

Categories do not issue requests. Each of the four leaf checks owns one guarantee and runs independently for each assigned review unit. Keep `qodo`, `expert`, and `adversarial` unchanged as the legacy path and comparison baseline.

Freeze base, candidate, diff, source snapshot, applicable rules, and task plan. Give each task its check card, relevant diff, and necessary contracts, callers, and readers. Budget context by task and report `context_incomplete` rather than silently truncating required evidence. Record what was actually provided so the evidence can be checked against the task and snapshot.

Bound parallelism, context budgets, and deadlines. Persist raw results before grouping. Bind versioned experimental receipts to the run, snapshot, check version, task, evidence packet, invocation settings, and attempts. Reject duplicate or wrong-snapshot receipts; retries do not create multiple logical results. Reconcile one terminal entry per planned task ID, not per receipt. Distinguish never started, missing result, and completed with no findings, and retain known outcomes such as timeout. Preserve completed findings when another task is incomplete.

Group findings manually and only when they share a causal defect and corrective change. Preserve source observations and affected callers; a common line or symptom is insufficient. Leave uncertain groups separate. Opt-out emits no experimental receipts and leaves legacy defaults, retry policy, reports, and verdicts unchanged. The trial does not feed production receipts or CI gates.

### Follow-up capabilities

Automated verification per disputed claim, richer distinctions between cited and host-verified evidence, and incremental evidence invalidation are not first-slice closing criteria. This does not defer the minimum evidence, receipts, or terminal report needed to verify the offline trial.

## Borrow mechanisms, not mandatory passes

Thermos informs parallel separation; blast-radius informs shared read-only tracing; verify-this informs claim verification; Sashiko informs discovery followed by per-defect verification. OpenCodeReview informs related-file bundles and deterministic selection; CodeRabbit informs scoped rules; Qodo informs evidence presentation and focused re-review; Semgrep informs fixed-baseline attribution. Copilot and Bugbot inform rule scope and explicit exceptions. Freeze trusted rules for official review; preview candidate rules separately. Pin provenance and review licenses before copying code or prompts. Workflow and presentation skills do not count as leaf checks.

## Delivery

Start with result contract, failure semantics, work count, and cleanup, offline only. The first slice ships a documented, repeatable offline command, the frozen task plan, raw results, experimental receipts, and an externally readable terminal report. See the [closing criteria](../eval/l1-specialist-review.md#closing-criteria-for-652) for acceptance details.

Scoped rules, richer evidence packaging and reporting, and invalidation when an evidence dependency changes can follow. Run the [controlled evaluation](../eval/l1-specialist-review.md#blind-comparison) before expanding; it does not block #652 closure. Shadow mode and production gate changes require separate review.
