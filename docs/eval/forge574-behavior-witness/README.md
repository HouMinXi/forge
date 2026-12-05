# Forge #574 | offline behavior witnesses

Re-run with Python 3.10 or newer; no model, project config, or network is used:

    sha256sum -c SHA256SUMS
    python -I -B replay.py > rerun.json
    cmp results.json rerun.json

For the compatibility and negative control, run the same runner under Python 3.10
(the minimum) and a newer version:

    python3.10 -I -B verify_replay.py
    python3.12 -I -B verify_replay.py

This also replaces K43’s patch with W28’s and updates its digest. The replay
must fail without emitting a report.

These are four frozen synthetic changes already used in the earlier live evaluation.
The manifest pins both source images and the archived change; the replay exercises the
fixed before/after images, not generated mutations. Patch files use JSON lines in
an array so blank context markers survive byte-for-byte. The runner applies each
single hunk to its frozen baseline, checks the result against the pinned candidate
byte-for-byte, and runs that result. The checksums protect accidental
change, not the identity of the producer. The runner independently pins the Python
source images it interprets. Only run a trusted copy of this directory.

- K43 and W28: 100 pairs of nonempty half-open intervals on the stated finite domain.
  The oracle uses set intersection. K43 exhibits the boundary regression; W28 is
  unchanged over the checked domain.
- D24 and Q67: 128 preference-list / supported-size combinations over three sizes.
  The oracle ranks the supported intersection. D24 misses a valid fallback; Q67 is
  unchanged over the checked domain.

The results contain every differing input. They are direct evidence of local behavior
on those inputs, not proof over all possible inputs, proof of external library
behavior, a re-run of first review or falsification, a mutation test, or production
Step 3.5 acceptance. No model claims or verdicts are rewritten or promoted.
