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
exit 2 means that successful wire verification was not established. Neither
exit is review PASS. The consumer must check the receipt, not just exit 3:
`wire_status` is `verified` or `not_verified`; `graph_qualification` is one of
`real_sem_blocks_verified` (the pinned real-sem graph was acquired and at
least one verified source block was actually sent), `fixture_blocks_verified`
(the fixture graph supplied verified wire blocks, not real sem), or
`not_qualified` (no verified graph blocks, including rejection, budget or
visibility loss, and incomplete wire verification). `visible_graph_block_count`
counts the graph blocks in the verified receiver body, zero when wire is
not verified. A diff-only successful POST remains exit 3/PENDING even when
explicit real sem was requested and rejected. Consumers claiming real-sem
wire qualification must require `real_sem_blocks_verified`, not acquisition
alone or a successful wire exit. None of these statuses attest semantic
edge correctness, complete graph coverage, or review credit.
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
unsupported. Pure-deletion hunks have no added post-image lines, so this
G1 nomination rule does not nominate an otherwise retained function solely
because lines were removed. A verified real graph may therefore yield
only the base diff and `not_qualified`. No deleted-entity mapping or
coverage of all modified entities is claimed. Required pairs are frozen
before budget trimming. Their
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

## Second explicit lane: real frozen sem graph

On Linux within a loopback-only network namespace, an alternative input is
`--r7-local-sem /absolute/path/to/sem --r7-sem-sha256 FULL_OPERATOR_VERIFIED_SHA256`.
Do not combine it with the SQLite lane. The experiment admits only explicitly
pinned sem 0.30.1 and a small, ordinary-file, Python-only UTF-8 Git tree
(up to 48 files / 64 KiB each / 512 KiB total). It reads exact objects and
writes original modes/bytes into a private temporary repository, not a live
checkout or git archive. It checks the entire copy before and after acquisition,
pins the opened binary by digest, limits graph process output and deadlines,
and maps actual sem structured entity identities and explicit `refType=calls`
edges to verified frozen file blobs. Unsupported/partial graph evidence does
not enter the menu; the frozen diff remains. No auto-detection or production
graph provider integration, no ordinary review result, and no model request.

## Controlled native role and group assembly successor

On the explicit pinned-sem lane, add `--r7-local-role-groups single` or
`grouped`. This exercise shares ordinary L1 role prompt assembly and
group diff/post-image/split-context assembly. Grouped mode executes a
second real pinned sem subprocess (`diff --patch --format json`) using
the same verified frozen post-image and exact diff; graph entities alone
are not semantic change rows. Incomplete coverage, duplicate group
identity, inconsistent group slice or source scope is refused rather than
fabricating groups. The default review path is unchanged.

Each group retains the native three role labels and own full prompt as
the first content block. Only evidenced calls touching the group's
changed lines nominate supplemental context; callee outside the group is
supplemental, never extra reviewed scope or a finding. Every role/group
has distinct request namespace, frozen tree, group diff digest, prompt
digest and final payload digest. Complete co-read closure precedes
admission, with final serializer and independent receiver verification.
All requests must be staged before the first POST; per-request budget,
24-request and 2 MiB cumulative body limits bound the local fixture.

`role_group_acquisition_accepted` and `role_group_wire_complete` are
separate. The #707 receipt's `wire_status` and `graph_qualification`
also apply: only a completely verified role/group run with at least
one visible graph block is `real_sem_blocks_verified`. The aggregate
`visible_graph_block_count` counts visible blocks across requests,
including the same source shown to distinct roles, not unique spans.
A completely clipped run can have verified wire but no qualified
graph blocks. Graph/group refusal is exit 2 and zero POST, while valid
locally observed requests exit 3 (PENDING) without review credit.
Budget clipping may remove legitimate supplemental co-read groups; base
prompt or cumulative budget refusal sends nothing. No response enters
normal parsing, audit, DAG, falsification, or settlement. The existing
added-line-based graph nomination does not establish nominations for
pure deletion changes; handle that separately. G1 production role/group
provider integration and G2+ remain unqualified.


The grouped lane revalidates the copied frozen inventory immediately after
the semantic diff subprocess and before source assembly, as well as after
assembly. Native post-image and cross-group def-use context are assembled
from the already verified Git blob bytes, not from paths in the mutable
sem copy; a transient change restored before the final check cannot alter
these source reads. Ordinary native review keeps its existing worktree
reader. Complete group/role staging, including the cumulative 2 MiB limit,
precedes any POST; a partial receiver transcript on transport failure does
not establish complete wire verification or graph qualification.
