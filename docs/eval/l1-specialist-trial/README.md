# Reproduce the #652 offline specialist trial

From a checkout of this revision, run with Python 3.12 or later. The output
directory must not exist.

```sh
python3 -I -B docs/eval/l1-specialist-trial/replay.py --output ./specialist-trial-output
```

This is an explicit standalone entry point. It sends no network requests,
uses no API keys, does not execute candidate code, and does not change normal
`code-forge` behavior. The provider is a subprocess returning frozen answers,
not a model. The results qualify the trial plumbing, not review quality.

Inspect these files in the output directory:

| Artifact | What to inspect |
| --- | --- |
| `plan.json` | All four tasks, their independently serialized responsibility and evidence, and the frozen snapshot. |
| `*.request.json` | Actual inputs delivered to the fake provider, separate from its scripted answers. |
| `*.raw.json` | Original replies observed before each task's deadline, retained even if rejected by validation. |
| `*.receipt.json` | Accepted envelope identity (including the frozen plan ID, which covers invocation settings) and original response digest. A task without an accepted reply has no completion receipt. |
| `report.json` | Atomic terminal report, exactly one row per planned task, with manually assigned defect groups and every source observation. |

The regression fixture finishes all four checks, with two groups: two callers
expose the same wrong status and a separate finding exposes a leaked handle
on that same line. An optional `--fixture clean` control finishes all checks
with no findings. `complete` is execution accounting, not a code-review pass.
An incomplete run exits 2 while preserving accepted findings. A worker that
could not launch is reported as `not_started` with `reason: launch_failed`;
it emits no request capture or completion receipt and does not stop its
siblings. A successfully exited worker with no valid reply is `missing`;
a nonzero worker exit is `failed`. An applicable check with a valid empty
reply is `no_findings`. An explicit `not_applicable` reply must give a reason;
it completes the task without claiming a clean result. An explicit
`insufficient_evidence` reply must also give a reason, but leaves the run
incomplete. If required source or contract context is absent, or caller
context for a behavior check is absent, the host records
`insufficient_evidence` with `reason: context_incomplete` before starting that
worker and lists the missing inputs. It does not invent a request or receipt.

On Ctrl-C, running tasks without a terminal outcome become `cancelled`;
tasks still waiting are `not_started`. The command publishes the terminal
report, preserves already accepted findings, reaps its own workers, and
exits 2. A reply may already be on disk when cancellation is observed, but it
does not get a completion receipt unless it was accepted first. This is
cooperative interruption, not crash or power-loss recovery. The POSIX
process-group test also sends SIGINT to the coordinator and its workers,
as a foreground terminal would.

The task deadline is measured by the coordinator's monotonic clock, from
launch to the final admission check after reading and validating the reply.
At or after the deadline the reply cannot earn a receipt, even if the worker
already exited; already-read bytes remain available for inspection. At
terminal settlement, an already-observed cancellation takes precedence
over timeout, failure, or a missing reply. Already-settled tasks are not
reclassified.

Each invocation has a fresh run ID; compare reports after dropping that ID
only.

Run the acceptance tests without a provider or third-party package:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
  -s docs/eval/l1-specialist-trial -p test_replay.py -v
```

The tests cover a two-worker rendezvous, opposite response orders,
snapshot/receipt mismatch, an otherwise identical reply from a different
settings plan, plan-based accounting with a missing task or launch failure,
terminal publication before a blocked worker returns, a valid late reply
that cannot change the report, and bounded command exit and process
reclamation when the worker is never released. They also cover explicit
abstentions, missing required caller context, worker failure and cancellation
while a sibling has already completed. Independent repair controls
show that fixing the status leaves the handle leak and vice versa. The two
fixtures are already known and cannot be used for a blind comparison.

## Fair-input check before an equal-call comparison

With Forge's Python dependencies installed, from the checkout root:

```sh
out=$(mktemp -d)
PYTHONPATH=src python -B docs/eval/l1-specialist-trial/wire_parity.py --output "$out/parity"
PYTHONPATH=src python -B -m unittest discover -s docs/eval/l1-specialist-trial -p test_wire_parity.py -v
```

This follow-on uses the same disclosed source fixture and four task slots, with one call per slot per arm and one in flight at a time. It sends through Forge's Chat Completions serializer to a loopback receiver using a dummy key, never an external service. The plan is written before sending. The fake receiver saves the actual request bodies (not auth headers); the report fingerprints them and reconciles every slot against the plan. The prompt contains only the frozen evidence and the assigned responsibility; the answer key is not sent.

The command passes only if role-only differences are accepted and both the missing-caller and changed-temperature controls are rejected for the expected reason. The receiver writes each complete request body before replying. On a handled interruption the command stops sending, keeps prior captures, and publishes an incomplete report (exit 2) with the interrupted control and the controls not started. An interrupted batch is not eligible for attribution, even if all eight requests of the interrupted control arrived before the failure. This assumes the output directory can still accept a report; it does not promise a terminal report after a process kill or loss of the output filesystem.

This proves only the local sender and comparator controls, not model quality, deployment, or formal blind-run readiness. A genuine blind run must independently reconcile its own actual sends.

For a read-only check of a saved run, see
[Verify saved wire parity evidence](wire-parity-verification.md).

For a new GLM trial, see [GLM reply preflight](glm-output-contract.md).
