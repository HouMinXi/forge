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
it emits no request capture or completion receipt and does not stop its siblings. Each invocation
has a fresh run ID; compare reports across runs after dropping that ID only.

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
reclamation when the worker is never released. Independent repair controls
show that fixing the status leaves the handle leak and vice versa. The two
fixtures are already known and cannot be used for a blind comparison.
