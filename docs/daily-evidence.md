# Daily evidence for frozen Git changes

Use `code-forge daily-evidence --request FILE --request-sha256 HEX --output NEWDIR`
only from a trusted scheduler. It sends source to the configured backend. Run
outside any checkout with isolated network access to the approved endpoint,
a clean environment, a fixed read-only runtime, and an outer process timeout.
The caller must protect the directories from concurrent modification. Use
absolute paths, private parent directories (0700), and regular input files
(0600, one link). The output directory must not exist.

`FORGE_CONFIG_DIR/config.yaml` must contain strict JSON. Its only field is
`backends`, a map containing one named backend. Use `type: api`, `format: openai`,
`base_url`, `model` and `api_key_env`. The only optional fields are `stream`,
`timeout_s` and `max_tokens`. Use a boolean for `stream` and positive integers
for the other two. Pass only the credential name in the config. The command
ignores project settings and never selects a fallback backend.

Set `FORGE_DAILY_LANGUAGE=zh-CN` in the child environment to request Simplified
Chinese descriptions from all three review passes. Each prompt asks for six
sections in order: title, trigger, code basis, impact, suggested fix and
verification method. It asks for source identifiers, annotations and exact
quotes, and separates inferred risks from observed behavior. The prompt sets
no length limit. This preference does not translate evidence or change
validation or replay. The default language is English.

The caller supplies the `sha256` digest of the original UTF-8 request bytes separately.
The JSON object contains exactly these fields:

- `kind`: `daily-request-v1` or `daily-request-v2`; `repo_key` and `attempt_id`:
  32 lowercase hex digits.
- `comparison_id`, `policy_sha256`, `group_digest`: 64 lowercase hex digits each.
- `base` and `target`: distinct full Git object names of equal length.
- `number`: positive integer; `backend` and `model`: the configured names.
- `files`: unique repository-relative paths in patch order. `diff`: complete
  Git text patches, at most 64000 UTF-8 bytes. Each file needs added lines.
  Each hunk needs a target line that every role can quote. Version 1 does
  not accept partial files, pure deletions, renames or empty files.
  The caller must recompute group membership and file modes from Git.

Version 2 also requires `parts`. Both versions accept an optional `links`
list. The command rejects all other fields.

Use `daily-request-v2` for groups containing special changes, including a
file with both additions and a deletion hunk with zero target lines. Keep
the original patch bytes in `diff`. Supply one part per file in Git order.
Only the first part can continue a previous group. Only the last part can
leave bytes for the next group. A single part can do both.

Each part identifies the Git inventory index, operation, both paths, modes
and object names. It specifies the length and digest of the complete file patch.

Use a half-open byte interval for the repository patch. Record the byte
offset and line number in the file patch.

The two source line cursors refer to the start of a continuation. The initial
piece starts with zero cursors. At a hunk boundary the cursors must match
the `@@` header. The first slice of a split patch must include a hunk and
at least one body line. Each hunk header must precede a context,
addition or deletion line. Continuations can start mid-hunk and can include
Git's marker for a missing final newline. A signed
source line that resembles a file header remains a source line. The caller
checks mid-hunk positions against the preceding Git records and reconstructs
the entire set from the frozen endpoints before replay. A single invocation
cannot prove completeness.
Binary changes, mode changes, symbolic links and submodules remain unsupported.

Each review pass returns an ordered `operations` list of special indices and
quotes the literal patch documents `daily-patch/<index>.patch`. These names
refer to the request, not checkout files. The coordinates in excerpts and
findings on those documents are **patch lines**, not source lines. The
outer wrapper carries only original patch records. Preserve the inner signs
and quote all operation headers, plus additions and removals wherever present
in each fragment. Ordinary files retain source coordinates and checks.

Use absolute patch lines in findings. The host first checks the quote at
the absolute line, then tries a fragment-relative line if necessary. An
absolute match takes precedence when the same text occurs twice. The host
can remove one synthetic outer `+` from each line to match the literal patch.
It uses the same coordinates for falsification and replay. It preserves the
original replies and rejects quotes that do not match.

When the caller identifies cross-group references, both requests include
the same `links` entries. Each entry has a `symbol`, `side` (`base` or
`target`), and `left` and `right` endpoints. Each endpoint lists its group,
path, source line number and text. These are candidate relationships, not
proof of a call. Each pass must return the one-based indices of all links
in request order. The caller rebuilds the list from both Git images during
replay. References do not count as excerpts.

Daily review calls run in sequence. Before sending the next request, the
host checks the original JSON, links, file and hunk coverage, patch records
and each finding's own excerpt. A failure stops the group. The host does
not request repairs or continuations. A Markdown fence or repaired JSON
cannot count as original evidence.

Falsification starts only after all three replies pass. Exact repeated
claims within a role fold into one finding. Distinct claims at one location
and independent claims by different roles retain separate identities.
An invalid verifier reply stops further calls. A valid dismissal does not.
The final checks still replay the replies and verify the receipts. The 60%
coverage check combines the three passes for files with open findings.
It cannot reject a single pass just because that pass quoted fewer lines.

Exit 2 means invalid input or destination. Exit 7 means evidence collection
failed. On exit 7, stderr appends one fixed reason category:
`cross-group-missing`, `excerpt-operation-incomplete`,
`finding-binding-consistency`, `falsification`, `acquisition`, or
`system-error`. These labels never include provider text or exception
details, and no report or other output file is written. For example, the
final stderr line is:

    code-forge: incomplete daily evidence [reason=excerpt-operation-incomplete]

When the specific cause is known, a separate line immediately before the
category gives a fixed diagnostic, such as `code-forge: daily evidence
[detail=patch-header]`. The category on the last line remains the interface
for existing schedulers. For patch documents, `patch-operations` means the
index list is missing or wrong, `patch-quote` means the literal text does not
match, `patch-header` means a header line is missing and `patch-witness`
means an internal hunk or fragment lacks a required quote. No diagnostic
includes the rejected text.

Exit 0 means **only** that one evidence round completed. Read the new private `report.json` only
after that exit. Record its digest, the raw request, the process result, and
the original output streams privately.
The private `daily-evidence-v2` report includes all three responses and a
`falsifications` map from each finding identifier to its original verifier reply. Both
can contain source code. Do not publish them. Reports without verifier replies
(version 1) cannot prove dispositions. Collect a fresh report instead.

`verify_report(request_bytes, report_bytes)` rechecks the request binding,
the three response texts, excerpt coverage, finding identities and the eight
native checks. It reapplies the host verdict rules to every verifier reply
without contacting the backend. It does not authenticate the backend or prove
that the calls ran. Retain trusted execution records and the digest independently.
The report is not a receipt for `verify`, a mutation measurement, a test
result or permission to update a repository's review position.
