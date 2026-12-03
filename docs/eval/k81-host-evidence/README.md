# K81: offline host evidence for one finding

This is a manual experiment for Forge #574, not a production verifier feature
or a blind review input. The normal CLI, model prompt, and verdict policy
are unchanged. Do not apply the opt-in patch to an active checkout.

The captured verifier reply was `UNCERTAIN`. The experiment uses that same
reply through `RealFalsifier` with the model transport stubbed. Only a matching
fresh host replay can confirm this single finding. The receipt is checked
against a rerun, not trusted as a claim. A missing receipt, a different finding
or revision, unrelated success, and a conflicting model verdict do not confirm.
Model-authored receipts are not used as host evidence.

The Click fixtures use the exact first parent and merge of pallets/click#3126
and its later repair as an adjudication-only control. The accepted output
checks both completion names and descriptions: old and fixed produce two
expected rows, the candidate produces none and reports a split error even
though Fish returns exit code zero. This does not establish generality.

## Manual replay

Use a separate, clean Forge checkout at
`9bed62c556bb9f79174971286bf06ef54f722b64`, and a local Click Git checkout
containing the commits listed in `verify_k81.py`. Use Python 3.12+ with the
Forge test dependencies installed and Git supporting `--no-lazy-fetch`.
Use an executable Fish 4.9.3. The checked-in receipt also pins the Fish
binary digest, so a different binary is not an exact replay.

In the separate Forge checkout, set `EVAL` to the absolute path of this PR's
`docs/eval/k81-host-evidence` directory:

```sh
git apply "$EVAL/verifier-opt-in.patch"
export CLICK_REPO=/absolute/path/to/click
export FISH_BINARY=/absolute/path/to/fish
PYTHONPATH="$PWD/src:$EVAL" python -m pytest -q \
    -c "$PWD/pyproject.toml" --noconftest "$EVAL/test_k81_trial.py"
```

The explicit config and disabled conftest discovery keep pytest from adding
the PR checkout's source tree ahead of the patched verifier. The tests also
check the verifier's import location.

For a different Fish 4.9.3 binary, capture and independently verify a new
receipt without overwriting the published reference:

```sh
python "$EVAL/verify_k81.py" --click-repo "$CLICK_REPO" --fish "$FISH_BINARY" --receipt /tmp/k81-new.json --capture
python "$EVAL/verify_k81.py" --click-repo "$CLICK_REPO" --fish "$FISH_BINARY" --receipt /tmp/k81-new.json
```

This verifies the functional output on that binary, not identity with the
published run. There is no model call or lazy Git fetch.
