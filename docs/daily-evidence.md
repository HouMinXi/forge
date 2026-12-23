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
`base_url`, `model` and `api_key_env`. Only `stream` (boolean), `timeout_s`
and `max_tokens` (positive integers) are optional. Pass only the credential
name in the config. No project configuration or backend fallback is used.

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

Version 2 additionally requires `parts`, described below. Either version may
include an optional `links` list, described below. No other fields are accepted.

Use `daily-request-v2` for groups containing special changes, including a
file with both additions and a deletion hunk with zero target lines. Keep
the original patch bytes in `diff`. Supply one part per file in Git order.
Only the first part may continue a previous group. Only the last part may
leave bytes for the next group. A single part can do both. Each part binds the
Git inventory index, operation, both paths, modes and object names, the
complete file patch length and digest, a half-open byte interval in the
repository patch, and a byte offset and line number in the file patch.
The two source line cursors refer to the start of a continuation. The initial
piece starts with zero cursors. At a hunk boundary the cursors must match
the `@@` header. The first slice of a split patch must include a hunk and
at least one body line. Each hunk header must be followed by a context,
addition or deletion line. Continuations may start mid-hunk and may include
Git's marker for a missing final newline. A signed
source line that resembles a file header remains a source line. The caller
checks mid-hunk positions against the preceding Git records and reconstructs
the entire set from the frozen endpoints before replay. A single invocation
cannot prove completeness.
Binary changes, mode changes, symbolic links and submodules remain unsupported.

Each reviewer returns an ordered `operations` list of special indices and
quotes the literal patch documents `daily-patch/<index>.patch`. These names
refer to the request, not checkout files. The coordinates in excerpts and
findings on those documents are **patch lines**, not source lines. The
outer wrapper carries only original patch records. Preserve the inner signs
and quote all operation headers, plus additions and removals wherever present
in each fragment. Ordinary files retain source coordinates and checks.

When the caller identifies cross-group references, both requests include
the same `links` entries. Each entry has a `symbol`, `side` (`base` or
`target`), and `left` and `right` endpoints. Each endpoint lists its group,
path, source line number and text. These are candidate relationships, not
proof of a call. Every reviewer must return the one-based indices of all
links in request order. The caller rebuilds the list from both Git images
when replaying. References do not count as excerpts.

Daily reviewer calls run in sequence. A transport failure, truncation or invalid
raw JSON object stops the remaining calls. All three replies must be present
before falsification. A Markdown
fence or repaired JSON cannot count as the original evidence. Exact repeated
claims within a role fold into one finding. Distinct claims at one location
and independent claims by different roles retain separate identities.

Exit 2 means invalid input or destination. Exit 7 means evidence collection
failed. Exit 0 means **only** that one evidence round completed. Read the
new private `report.json` only after that exit. Record its digest, the raw
request, the process result, and the original output streams privately.
The private `daily-evidence-v2` report includes the reviewer responses and a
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
