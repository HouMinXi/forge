# LENS-03: 200-slot, no-send startup rehearsal

This verifies metadata, durable reservation and separation of evidence. It does **not** use a live dispatcher, accept any result, qualify a model, or authorize a pilot. No sample source or patch is read, no credentials are loaded, and network operations are blocked in the subprocess tests. Nothing is written to the repository or to a live ledger.

- The schedule must exactly match the frozen SHA-256; all 200 ordered slot digests are checked. The plan's recorded Forge base is `1aa99ed4`; the rehearsal separately pins audit WIP `2c2e564` and the previously verified wheel SHA-256. The WIP checkout is checked separately, not discovered or verified by the launcher.
- Twelve competing CLI processes reserve the same slot: one succeeds, eleven fail. A later process cannot reserve that slot or reuse its run ID for another slot. Killing a process before its SQLite commit does not leave a reservation.
- First-time initialization commits in a private directory on the same filesystem, then publishes without overwriting an existing ledger. A process exit before commit or publication does not block retry; it can leave an unused staging directory. Concurrent initializers publish only one ledger.
- All 200 slots, including reserved ones, report unknown (machine representation: `missing` with a null count). A and C each report 100 of 100 missing and `not_computable`. This JSON is not a scoring input.
- The prior benign fixture DB cannot substitute for the rehearsal DB. An actual receipt from that fixture and a copy relabeled to match the new slot/run are both refused without reading them. The rehearsal has no receipt intake and produces no score input. This is not verification of a future live intake.
- Python 3.12.12 and 3.14.10: ten tests passed each. Ruff passed.

## Reproduce

The frozen schedule stays in the review bundle; it is not checked into Git. Use the pinned wheel from the previous installed-wheel acceptance pack without installing it; the script only hashes it. For the receipt negative controls provide a synthetic fixture SQLite ledger with a non-null witness, from that pack's clean-recovery run. Do not use production receipts or secrets. Without the synthetic ledger, only its two checks skip. Unset schedule or wheel variables skip checks that need them, not test collection.

```bash
export LENS_SCHEDULE=/absolute/path/to/frozen-schedule.json
export LENS_WHEEL=/absolute/path/to/code_review_forge-2.9.0-py3-none-any.whl
export LENS_FIXTURE_DB=/absolute/path/to/benign-fixture/pilot.sqlite
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -B -m pytest -q -c /dev/null --noconftest -p no:cacheprovider docs/eval/lens03-no-send-preflight/test_preflight.py
```

The tests create their own disposable directories. For a direct rehearsal, create a new empty directory and use `python -I -B docs/eval/lens03-no-send-preflight/preflight.py --schedule "$LENS_SCHEDULE" --wheel "$LENS_WHEEL" --directory /absolute/path/to/empty-dir init`; replace `init` with `status` to inspect it.
