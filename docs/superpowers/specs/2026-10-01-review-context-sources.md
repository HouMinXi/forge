# Review context from git history and the knowledge base

Status: draft
Date: 2026-10-01
Base: `18685e84c5104f77d03431e4516bd1c1b5cde300`

## Problem

A review sees the current diff and two context sources: the code graph
and the readers of removed symbols. It does not see why the surrounding
code looks the way it does, and it does not see the documents that
describe the hardware or the protocol the diff touches.

Two inputs cover that, and they are different kinds of data.

- The changelog is git history. `git log` for the files in the diff
  returns the commit subjects that last changed them. The patch is the
  diff the review is already holding. Neither needs a vector store.
- The documents live in the knowledge base behind the query service.
  That service answers a short question with a passage and a source
  path. It does not answer from git.

## What the literature says

Retrieval-augmented code review has one measured implementation.
"When More Retrieval Hurts" (arXiv:2511.05302, v2, 2026-03-24) retrieves
historical review comments and places them in the prompt as examples.
It does not retrieve changelogs or patches. Table IV, BLEU-4:

| retrieved | CodeReviewer | Tufano |
| --- | --- | --- |
| random 1 | 11.29 | 10.88 |
| top 1 | 12.32 | 12.96 |
| top 3 | 11.76 | 11.74 |
| top 5 | 10.81 | 10.80 |

Section V-D: top-1 performs best, top-3 and top-5 degrade. The drop is
monotonic. Those scores measure overlap with a human reviewer's wording
on 7B-8B models. They are not a prediction of how many defects forge
will catch. They are the reason the document source returns one row.

Three retrievers in that paper differ by under 0.2 BLEU-4, and only one
needs training. This design does not train an encoder and does not run
its own vector store.

No published tool wires a changelog and a vector query into a review.
The code-review-agent topic on GitHub tops out at 15 stars. Copilot
reads `AGENTS.md` from the repository root instead.

## Design

Both sources implement `ContextSource` in `context_sources.py`.
`gather` already isolates each source: an exception becomes an entry in
`GatherResult.errors` and the other sources still return rows. A source
whose `snapshot_sha` returns `None` runs on every review, which is what
both of these do, because neither has an index tied to a commit.

`render_context_sources` already prints every source it does not
explicitly skip. The new rows appear in the Context Sources table
without a renderer change.

### Git history

`GitHistorySource`, name `git-history`.

`facts` runs one `git log` with the changed files as pathspecs:

```
git log -n 5 --format=%h %s -- <files>
```

Five subjects, not five patches. The patch is the diff already in the
prompt, and a second copy of it crowds out the review. The renderer
prints source, entity, file, line and the note, and it does not print
`downstream`. So the short hash goes in the note, which is the
`dependents` field: `entity` is the subject, `file` is empty because a
subject spans files, `downstream` is empty, `dependents` is the short
hash, `source` is `git-history`.

The command has a 10 second timeout. git on a local repository returns
in well under a second; 10 seconds is the bound for a packed repository
on a slow disk. On timeout or nonzero exit, `facts` raises and `gather`
records it. The review continues.

`get_changed_files` returns only files that gained a line, so a diff
that purely deletes produces an empty list. An empty pathspec makes
`git log` print the history of the whole repository, which is not
context for this change. `facts` returns no rows and does not run git
when the file list is empty.

No network. `git log` reads the local object store only.

### Knowledge base

`KnowledgeSource`, name `knowledge`.

`facts` builds one query from the changed file names and up to ten
identifiers taken from added lines in the diff. It does not send the
diff, the commit subjects, or file contents. An identifier that is all
digits, or longer than 40 characters, is dropped before the query is
built: those are the shapes of a secret or a hash, and the service is a
separate process. A diff is long and the service answers a question,
not a patch.

The call goes through the query service the operator already runs, with
`top_k` 1 and a 60 second timeout. Two timed calls of the same question
took 25.0 and 24.0 seconds, so 60 seconds is about 2.4 times the
measured cost and covers a slow answer. The service returned two
sources when asked for one, so the caller keeps the first and drops the
rest.

The kept source becomes one `FactRow`. The renderer drops `downstream`,
so the chunk id has to ride in the note with the passage: `entity` is
the document title, `file` is the source path, `downstream` is empty,
`dependents` is the chunk id, a space, then the passage trimmed to 400
characters, `source` is `knowledge`.

A timeout, a connection failure, or a response that is not the expected
shape raises, and `gather` records it. A response that parsed and
contains no source returns no row and raises nothing: the index had no
match, which is not a failure. A review with the service down is the
same review it is today.

The source is off unless `gate.yaml` sets `knowledge.enabled: true`.
The git source is on. git is local and fast; the service is not, and a
repository that has no documents should not pay 25 seconds a review.

## What this does not do

- No vector store inside forge. No embedding model. No training.
- No second copy of the diff in the prompt.
- No retry of the knowledge call. One attempt, then the error is
  recorded. A retry would spend another 25 seconds on a service that
  already failed.
- The BLEU numbers are not a target. Nothing in the tests asserts a
  score.

## Tests

`tests/test_context_sources.py` gains these cases. Each one that claims
a failure names the exception type and a substring of the message, so a
raised `AttributeError` does not pass a test that expects `TimeoutExpired`.

1. `GitHistorySource` on a repository of three commits touching two
   files returns only the subjects for the files named in the diff, and
   the short hash of each is in the note, which is the field the
   renderer prints.
2. A `git log` that exits nonzero makes `gather` record an error whose
   text names `git-history` and the exit status, and the other source's
   rows are still returned.
3. The git timeout is injected by passing a timeout of a few
   milliseconds to a stub that blocks, not by waiting the real 10
   seconds. `gather` records `TimeoutExpired`. The suite stays under a
   second.
4. An empty changed-file list returns no rows and never invokes git.
   This is the pure-deletion diff, where `get_changed_files` is empty
   while the diff text is not.
5. With no `knowledge` section in the gate config, no knowledge row is
   produced and the query client is never called. With
   `knowledge.enabled: true`, it is called.
6. The query text contains the changed file names and at most ten
   identifiers. An all-digit token and a token longer than 40
   characters are absent from it. The diff body is absent from it.
7. A stub client returning two sources yields one row, the first. Its
   note starts with the chunk id and holds at most 400 characters of
   the passage.
8. A stub client that blocks is called with a timeout of a few
   milliseconds. `gather` records the timeout and returns no knowledge
   row. The test does not sleep for 60 seconds.
9. A stub client returning a parsed response with an empty source list
   yields no row and no error.
10. One test calls the real service and skips only when the connection
   is refused or times out. An HTTP error or a response that fails to
   parse fails the test. It never skips on those.

The stub stands in for the network. The real-service test is the only
one that leaves the machine, and it skips only on the two conditions
above, so the suite stays green where the service is absent and red
where the service is present but wrong.

## Open

Whether the query retrieves the right document is a property of the
index, not of this change. The tests pin what is sent and what comes
back. They do not pin that the passage is about the diff.

## Review notes

Two reviews of the first draft returned changes. The points adopted are
in the text above. Three were not.

- git does not start a pager when its output is a pipe, which is how
  `facts` runs it. Adding `--no-pager` changes nothing observable.
- An argument list long enough to overflow belongs to a diff of
  hundreds of files. The failure surfaces as `OSError` from the kernel
  rather than a git exit code, and `gather` records either. No separate
  guard.
- The empty-pathspec claim from the first draft was wrong.
  `get_changed_files` ignores files that only lost lines, so a
  pure-deletion diff has an empty file list while the diff text is not
  empty. `facts` now returns no rows and skips git in that case, and a
  test pins it.
