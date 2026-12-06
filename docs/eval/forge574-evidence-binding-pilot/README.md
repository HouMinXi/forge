# Offline evidence binding pilot

This pilot uses the fixed synthetic half-open-interval examples from PR #642.
It checks provenance separately from whether an observation answers the finding.
It does not contact a model or change Forge's reports, verdicts or gates.

## Replay

Use a separate trusted, clean Forge checkout at the PR #642 merge commit
`8ee686a17db4d01ae87bc395e9837c0bc0b4aeae`. From the directory containing this
README, run:

```sh
sha256sum -c SHA256SUMS
python3 -I -B replay_binding.py /path/to/pinned/forge > replayed.json
cmp RESULTS.json replayed.json
```

Python 3.10 or newer and Git are sufficient. The actual replay uses no network
or installed Forge distribution. To keep the per-call bytes and host records,
pass `--evidence-dir /path/to/new-directory`; that directory must not exist and
must be outside the Forge checkout. Rejected samples in that directory are not
valid evidence. The command exits nonzero on an unexpected outcome.

| Control | Candidate result | Result |
| --- | --- | --- |
| K43, touching intervals | `true` (oracle: `false`) | Host provenance passes; the observation supports the finding. |
| K43, overlapping intervals | `true` (oracle: `true`) | Host provenance passes; the observation does not answer the touching-boundary claim. |
| W28, same overlapping intervals | `true` (oracle: `true`) | The same input, result, session and call index under another synthetic revision are rejected by Forge. |
| W28 bytes under K43's original call ID | `true` | The pilot adapter rejects the byte mismatch before host validation. |

The replay applies each archived patch to its pinned baseline, checks the
result against the pinned candidate, and runs the functions on the stated
inputs. Its call identifier is a digest of runner-produced bytes, not a
signature or a sandbox for untrusted checkouts. The relevance check is specific
to the fixture and is separate from the host result. This is not production
Step 3.5 acceptance.
