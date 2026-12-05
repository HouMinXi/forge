# Root cause, example, and scope calibration

Related: [#574](https://github.com/HouMinXi/forge/issues/574).

A verifier may confirm a real defect while correcting, or overlooking, part
of the original finding. In the observed pagination example, 6 items produce
1 page rather than 2. That is a regression. At 10 items both versions return
2: the original statement that **all** inputs were affected is false. The
verifier's reasoning narrowed the scope, but the finding kept its original
description. A separate reviewer example claiming that 6 produces 0 was
also wrong, even though the underlying defect was real.

Run this from the repository root:

```sh
python docs/eval/finding-evidence-split/calibrate.py
python -m pytest -q docs/eval/finding-evidence-split/test_calibrate.py
```

The script executes only its prewritten, synthetic fixtures; no model,
network, arbitrary code, or production report settings are needed. The
eight cases cover a correct example, a wrong example attached to a real
defect, a correct example with false universal scope, and the same original
claim against a clean implementation, across a suffix and a paging family.
The `forge_verdict` column is the saved outcome of the original live
`RealFalsifier` calibration (GLM 5.3 Flash configured; Forge
`14852d2b3f608def1ec1cd36f6ba1ab6ffd5f248`). Running this script does not
rerun or authenticate those historical model responses.

The other columns come from the local fixtures. `not_demonstrated` is not a
proof of absence. A matching example is not automatically a regression
witness. A counterexample defeats a universal claim; finitely many matching
examples do not certify it. An incorrect or unexecuted example does not
appear in `verified_example`. None of these fields rewrites the Forge
verdict. This is an offline calibration, not a change to the verifier,
receipt classifier, default reports, exits, or merge gates.
