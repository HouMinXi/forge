# Forge #574: offline request preflight

Source: Forge 11e181cc2c71e9bf2599b1c9fa26a3b270f5a6c1. Requires Forge's Python dependencies.
From a Forge checkout that has this commit object and the Python dependencies, run:

```sh
(
  set -e
  archive=docs/eval/forge574-ab-preflight
  out=$(mktemp -d)
  PYTHON=.venv/bin/python bash "$archive/replay.sh" "$out"
  for file in manifest.json inputs/catalog/review.json inputs/catalog/context.json \
      inputs/catalog/reader.py preflight-result.json; do
    cmp "$archive/$file" "$out/$file"
  done
)
```
The replay exports the pinned Git source locally before loading Forge. It refuses a missing commit before creating an output and does not import the current working copy. A modified temperature is rejected by the offline attempt ledger before reservation; this is not an end-to-end live sender test.

The output directory must not contain the fixture yet. All four regenerated inputs and the report must match this archive byte for byte. The report records body receipts (length and SHA-256), not raw provider responses.
Run the bundled project's baseline checks with `PYTHONPATH=src python -m pytest -q docs/eval/review-followup`.

Catalog is a fresh synthetic wiring control; it is disclosed and excluded from quality evaluation.

For a formal blinded trial, register disjoint, unseen lineages of benign changes and clean controls, and put answer keys outside the review inputs. Freeze revision, diff, group, lens order, concrete model/route, request settings, arm order and attempt cap before sending. Only the optional context block may change.

Keep failures and unstarted slots, and retain the pre-filter and post-verification outputs separately. Lock independent classifications before revealing arms. Count confirmed findings once per root per case; separately report absent initial findings, verification drops, false blockers, uncertain, and run completion. A narrow run can report no measured improvement; it cannot claim general equivalence. Live authorization and fixed concrete route are outside this preflight. No production CLI routing or scoring was exercised by the new fixture.
