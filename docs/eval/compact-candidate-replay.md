# Experimental compact candidate replay

`candidate-replay` is an opt-in, offline intake for compact JSON model replies.
It does not invoke a model, run `review`, modify coverage receipts, or grant
current-run credit. Use the existing review command for decisions that require
coverage or a pass.

Supply the exact reviewed unified diff and its SHA-256 recorded at request
time. Each `--reply` is one raw model content JSON file, not a provider
wrapper. For example:

```sh
code-forge candidate-replay --diff frozen.diff --diff-sha256 "$reviewed_digest" \
    --reply first.json --reply second.json
```

Ask the reviewer for a single JSON object with only a `findings` array. Each
entry has `file`, `line` (a new-side added-line number), `severity` (P0-P3),
`trigger`, `consequence`, and `excerpt` (the exact one-line source text
without the diff marker or line ending, preserving trailing spaces). For
a nonblank line, leading spaces or tabs may be omitted (not changed or
added). The report emits the original source line; the reply hash still
covers the untouched reply bytes. Empty and whitespace-only lines require
an exact excerpt. Use
`{"findings":[]}` if no candidate can be supported, including for patches
without added lines. Files must be UTF-8; diffs are limited to 2 MiB and reply
files to 24 KiB. The limits are 1,100 characters per text field, four
candidates per reply, and 16 replies per run.

A rejected reply cannot publish a candidate, and does not discard valid
candidates from the other replies. A source-bound quote is not a finding
verdict: a human or an independent verifier still has to check the trigger and
consequence. The supplied diff digest identifies bytes, not whether the model
actually reviewed them. Coverage is always `unmeasured`. The program emits
its JSON report and returns 3 (pending), including for no candidates or
rejected replies. Invalid invocation or unverified diff, including overlapping or out-of-order
target hunk ranges, returns 2. This
command never returns 0 for a review pass.
