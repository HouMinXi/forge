# Evidence-preserving replay (offline fixture profile)

From a clean, isolated Forge checkout, with its test environment installed.
Run the fixture as a standalone command in a fresh Python process. Its
launcher refuses already-imported producer modules and redirects cache reads
to a new empty directory before importing Forge, with bytecode writes disabled.
It does not clear or modify the checkout's caches. The fixture verifies the
launcher, collector, fixture helper and loaded Forge modules
against that checkout's committed bytes before and after capture, and writes
completion metadata only after rechecking the same HEAD. This binds ordinary
local captures; it is not a signature or protection against a compromised interpreter.

```sh
export PYTHONPATH="$PWD/src:$PWD" PYTHONDONTWRITEBYTECODE=1
scratch=$(mktemp -d)
python docs/eval/evidence-replay/capture_fixture.py "$scratch/fixture"
python -m code_forge.evidence_replay "$scratch/fixture/run-1" "$scratch/fixture/source"
python -m pytest -q tests/test_evidence_replay.py
```

The replay command returns **3** for a processed sidecar (including
`not_applicable`) and **2** for rejected/unavailable. Neither is a Forge review
verdict. It prints the sidecar to stdout, creates no receipt, and does not
write to the source repository or input bundle. Save its stdout to a separate
location, never to an input path. No production CLI hooks or model work are
enabled.

The fixture launches real L1, native invocation audit and the physical receipt
writer, with a fake nonstreaming OpenAI transport, stub falsification, and
empty test gate configuration. It requires exactly one initial Qodo attempt,
checks its exact retained wire and the original rejected content beside the
pass diagnostic, and writes a private host binding. Correction traffic is not
combined with the original. The replay accepts this registered fixture adapter
only. The format detects mismatched files, not coordinated rewrites; it doesn't
qualify legacy attempted/ artifacts, other transports, or untrusted producers.

This first profile uses SHA-1 commits, one explicit literal regular UTF-8 file,
a fixed Git diff and the ordinary annotation renderer without lens selection.
Only candidate quotes starting at their exact added anchor are supported.
The source split is LF-only; CR, BOM and tabs are not normalized, and context
lines can follow the anchor. An explicit final LF must exist in the source;
it terminates the last quoted line without adding a coordinate. A real blank
line has its own terminator. The excerpt may omit its last line terminator. IDs use the host capture identity and original
zero-based candidate index. The fixture's synthetic finding is not a real
defect claim or recall result. The broader capture and source shapes in the
spec are not silently accepted.

Both accepted and rejected entries have an ID derived from the bound physical
attempt and original index. Accepted entries include the head blob OID and the
inclusive quote end line. Timeout, truncation, and unknown diagnostic reasons
produce no candidates. Replay bounds Git stdout by operation (4 KiB metadata,
128 KiB per blob, 2 MiB patch), discards at most 16 KiB of stderr, and terminates
and reaps a child on overflow or timeout.

Default-path control: run the existing L1 and Outlet C prompt-identity tests,
CLI phase-1 and Outlet C CLI tests, MCP server tests, and the round and T34
round-gate tests on both revisions. These exercise the existing contracts, not
a production integration of this replay command.
