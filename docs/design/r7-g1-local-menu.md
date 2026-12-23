# R7 G1 local menu wire experiment

This is an **explicit, local-only experimental review-command lane**, not a
production review, model invocation, graph rollout or clean-round verdict.
A normal `code-forge review` never runs this lane. The probe creates its own
ephemeral HTTP receiver at 127.0.0.1, sends through the existing native
OpenAI-compatible fixture serializer/transport, and records the receiver's
actual bytes and the verified register. There is no destination option, proxy,
redirect, backend lookup, real credential or external model request. The
synthetic receiver returns a fixed text response; no parser, falsifier or
normal state machine grants credit. Use only self-owned toy repositories and
run tests within an isolated network namespace.

## Usage

From the self-owned fixture repository root, with two exact commit object IDs:

```sh
code-forge review --baseline FULL_BASE_COMMIT --head FULL_HEAD_COMMIT \
  --r7-local-menu /path/to/local-fixture.db --r7-menu-scope owned-toy \
  --r7-menu-bytes 18000
```

The three R7 options are required together. Ordinary review options
(including backend selection and mode) are rejected on this lane. Exit 3
(PENDING) means the exact verified bytes were observed at the owned receiver;
exit 2 means the probe was incomplete/refused. Neither exit is review PASS.
The JSON record always says `current_run_credit: false`. It includes any
captured request bytes; use only non-sensitive fixture data.

## Typed fixture graph

The explicitly supplied SQLite file is read into memory under a size bound
(no WAL or journaling dependency, no remote query). The following strict
extended fixture fields are required:

* `metadata(key,value)`: unique `git_head_sha`, `git_tree_oid`, `repo_scope`.
* `nodes(qualified_name,file_path,blob_oid,line_start,line_end)`: a qualified
  identity, exact repository-relative path, full immutable blob object ID and
  positive inclusive range. Duplicate qualified identities are ambiguous.
* `edges(kind,source_qualified,target_qualified)`: direction is explicit.
  `CALLS` pairs an actual changed post-image node and its typed callee/caller
  as a required pair under a conservative **fixture** policy. `NEIGHBOR`
  nominates an independent target from a changed source. Unknown directions
  and unproven endpoints do not become evidence.

The producer selects from graph rows touching added post-image hunk lines,
materializes only ordinary frozen Git entries matching their blob, and
preserves the base diff when graph context is missing, stale, ambiguous or
unsupported. Required pairs are frozen before budget trimming. Their
canonical overlap/alias closure is removed as a unit on missing or
over-budget context. Budget is the actual UTF-8 byte count of the native
JSON body; independent neighbors are admitted after required components.
One final visibility-loss closure re-render is allowed; an untrusted
envelope, failed re-render, or altered final native body refuses the POST.

This does **not** authenticate the graph's semantic edge claims; the graph is
nominative. The test suite's self-owned fixture producer independently derives
typed direct-import call edges from committed Python ASTs. Real sem and
standard graph.db adapters do not supply this proven frozen graph format.
Production graph acquisition, ordinary role/group pipeline integration,
response attribution/retries/numbered binding, conclusions/recovery/resource
limits for that pipeline and independent quality evaluation are not qualified.
