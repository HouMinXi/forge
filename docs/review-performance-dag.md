# Protected L1-priority review pipeline (experimental host interface)

The normal CLI and configuration continue to use the existing full-L1 barrier.
For trusted in-process callers only, the ordered grouped API review provider
can overlap raw falsification with unfinished L1 groups. The final
StateMachine remains the sole publisher of findings, evidence, and convergence
state. This is not a request to lower a review's coverage obligations.

## Explicit per-round budget

Use a new admission scope for **one** L1 generation. A protected scope cannot
be reused for another round. For a four-group loopback fixture (twelve initial
reviewer sends, each capped at 128 output tokens), an example is:

```python
from code_forge.review_send_admission import (
    ReviewProtection,
    ReviewSendLimits,
    review_send_admission,
)

limits = ReviewSendLimits(
    max_inflight=6,
    max_sends=20,
    max_output_tokens=20 * 128,
    max_request_bytes=1_000_000,
    deadline_s=20,
    review_protection=ReviewProtection(
        sends=12,
        output_tokens=12 * 128,
        request_bytes=800_000,
    ),
    max_speculative_sends=6,
    speculative_pipeline=True,
)
with review_send_admission(limits) as admission:
    findings, excerpts = machine._run_l1_phase()
    receipt = admission.snapshot()
```

The example is a synthetic fixture, **not** a recommended live-model budget.
For real inputs, the host must size the review partition for the actual group
count, encoded bodies, output caps, and allowed recovery. At least three initial
sends per group must fit. The protected review partition is a hard L1 ceiling
whether or not early execution actually happens; an underfunded partition
fails closed. Unused protected capacity becomes available after L1 finishes.
These counters are reservations of physically admitted sends, encoded request
bytes and *declared* output capacity, not actual input tokens or price.

For an isolation control, retain the same review protection and total limits
but set `max_speculative_sends=0, speculative_pipeline=False`.

## Scheduling and evidence boundaries

* Only ordered, prefix-committed, native grouped OpenAI API providers and an
  exact OpenAI API RealFalsifier without an observer are eligible. Ordinary
  audit mode, unsupported or serial acquisition, and non-native providers
  retain the barrier. The controller itself supports OpenAI API POST only.
  The grouped capability is read through `_L1Call`'s public
  `ordered_group_backend` and `ordered_group_plain_prefix_body` properties;
  the legacy `_ordered_group_*` attributes remain the underlying storage.
* Each unfinished group reserves capacity for all three of its logical review
  passes (`L1_PASSES_PER_GROUP`, derived from `state._PASS_NAMES`), including
  future retry/continuation. Early jobs fill only the spare physical slots and
  non-protected quotas in all three budget dimensions. Completion replenishes
  the spare raw-falsification slots within the explicit speculative count. L1
  queued sends have priority; already-entered sends are not preempted.
* A speculative falsification call must carry a `SpeculativeTask`; task-less
  falsify traffic before the L1 barrier is refused. The task carries the
  deferral lifetime and lets the controller enforce the L1 inflight
  reservation floor.
* Early tasks consume the same generation's exact admitted/deduplicated
  candidates; they work on frozen copies. Their native raw verdict and
  falsification reasoning are applied to the original object only after full
  L1, via the existing adjudication/host evidence checks. Identity or backend
  input changes fail closed rather than reusing mismatched evidence. The
  configuration binding includes a normalized snapshot of the backend's
  `params` and `headers` (which are excluded from `BackendConfig` equality),
  and `fold_group`/`prepare` recheck both the falsifier snapshot and the exact
  provider body identity. `RealFalsifier` exposes a named `configuration()`
  snapshot and an isolated `clone()`; the pipeline uses those public methods
  instead of private fields. Direct ``SpeculativePipeline`` construction keeps
  a private-field fallback for older falsifier objects; ``make_pipeline``
  accepts only ``RealFalsifier``.
* A task blocked before any reservation may be deferred and submitted once
  through the ordinary barrier. The first such deferral closes new initial
  speculative reservations for that generation; an untouched early job may
  not obtain its first reservation after the barrier opens. A trusted local
  send deadline expiring before the first reservation is also a deferral, even
  before the transport reaches reservation. It may start its sole ordinary
  invocation with a new task deadline only if the round remains live and
  uncancelled at the barrier; expired round deadlines, cancellation and fatal
  fences never authorize a replay. Otherwise the original failure remains.
  Deferred and never-started jobs enter the same final-candidate-order queue. With one
  worker, the earlier eligible candidate receives the remaining budget first;
  concurrent workers and already-admitted early work do not promise identical
  request admission order under resource exhaustion.
* After any reservation a logical invocation is never replayed. Recovery that
  cannot consume speculative allowance waits for the full barrier within its
  original deadline. An early invocation can time out while waiting even when
  the same invocation starting after L1 would succeed; it remains an incomplete
  falsification (the normal timeout diagnostic), not a clean result. No deadline
  is restarted or extended for an already-reserved task.
* A fatal group observation immediately stops speculative admission. On escape
  or SIGINT, the controller cancels pending work and fences new physical
  entries, while previously entered work has to settle. A fatal exception in
  an early falsification worker (including `MemoryError` and non-`Exception`
  `BaseException`s) also aborts speculation and stops replenishment. No partial
  verdict is committed. Early requests issued **before** a fatal observation
  may have consumed remote resources. This is why the feature is explicit
  opt-in.
* The controller's final request-identity check and `grant.enter()` precede
  the host audit `ENTERED` callback, so a reservation rejected before transport
  entry does not publish an audit entry. For a controlled send, the audit
  observer still runs before that final admission check, so a mutated encoded
  request fails closed before either boundary is recorded.
* This interface does not claim semantic equivalence between different live
  model responses, nor forcibly interrupt synchronous DNS or already-entered
  operations. A validated fixture and equal encoded requests are engineering
  evidence, not real-model recall or deployment authorization.

The opt-in is an internal trusted host API in this candidate; no environment
variable or CLI flag silently enables speculative egress.

## Evidence-aware provider handoff

A provider whose final host settlement can mark required-context gaps must not
advertise the native ordinary-prefix capability unless it can prove candidate
eligibility before the first reservation. The current capability is bound to the
exact native grouped body, not merely its backend. Replacing that body or
using an explicit local evidence context on the falsifier retains the ordinary
barrier; a changed context invalidates a frozen speculative binding.
The shared adjudicator accepts the host-validated set of context-blocked IDs
and skips them before allocating a falsifier audit scope or making a call.
`SpeculativePipeline.prepare(..., context_blocked_ids=...)` and
`fold_group(..., context_blocked_ids=...)` apply the same set: a blocked
candidate is never submitted or replayed, an already-deferred attempt is not
resent, and a blocked candidate that already holds a reserved speculative send
fails closed because that send cannot be replayed. An evidence-aware producer
integrating this interface must supply the validated set after its gap
checkpoint. If that producer has a direct local fixture transport, use the
existing physical send scope rather than bypassing it; local evidence
verification and local-only proxy/redirect restrictions remain mandatory.
The L1 supplement's one-shot transport has its own opener and therefore refuses
(`status="refused"`) while a shared admission controller is active instead of
bypassing the reservation boundary. These are integration boundaries, not an
implicit new context mode.
