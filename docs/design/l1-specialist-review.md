# L1 specialist review roadmap

Proposed, not shipped. [Issue #652](https://github.com/HouMinXi/forge/issues/652) defines the first slice. The [design discussion](https://github.com/HouMinXi/forge/issues/652#issuecomment-7538238781) contains the full 12-category, 48-check candidate catalog and upstream references. The catalog is not a quota or coverage claim.

## Execution contract

Categories group responsibilities and do not call models. A leaf check owns one guarantee and runs independently for each assigned review unit. The legacy `qodo`, `expert`, and `adversarial` passes are comparison baselines, not a required count. Verification runs separately per disputed claim.

Freeze base, candidate, diff, source snapshot, rules, and plan. Each task gets one check card, the relevant diff, and only the necessary contracts, callers, and readers. Budget context by task; report `context_incomplete` rather than silently truncating required evidence. Distinguish evidence provided, cited, and checked by the host.

Bound global and backend concurrency, token reservations, and deadlines. Persist raw results before grouping. Bind each experimental receipt to the run, snapshot, check version, task, evidence packet, invocation settings, and attempts. Separate completed-empty, inapplicable, and incomplete outcomes. Retries do not create multiple logical results. Preserve production receipts, verdicts, defaults, and gates.

Group only the same causal defect requiring the same corrective change. Preserve source observations and affected callers; a common line or symptom is insufficient. Leave uncertain groups separate; use human adjudication in the first slice.

## Borrow mechanisms, not mandatory passes

Thermos informs parallel separation; blast-radius informs shared read-only tracing; verify-this informs claim verification; Sashiko informs discovery followed by per-defect verification. OpenCodeReview informs related-file bundles and deterministic selection; CodeRabbit informs scoped rules; Qodo informs evidence presentation and focused re-review; Semgrep informs fixed-baseline attribution. Copilot and Bugbot inform rule scope and explicit exceptions. Freeze trusted rules for official review; preview candidate rules separately. Pin provenance and review licenses before copying code or prompts. Workflow and presentation skills do not count as leaf checks.

## Delivery

Start with result contract, failure semantics, work count, and cleanup, offline only. The first slice ships a documented, repeatable offline command, the frozen task plan, raw results, experimental receipts, and an externally readable terminal report. See the [closing criteria](../eval/l1-specialist-review.md#closing-criteria-for-652) for acceptance details.

Scoped rules, richer evidence packaging and reporting, and invalidation when an evidence dependency changes can follow. Run the [controlled evaluation](../eval/l1-specialist-review.md#blind-comparison) before expanding; it does not block #652 closure. Shadow mode and production gate changes require separate review.
