# code-forge

English | [简体中文](README.zh-CN.md)

[![PyPI version](https://img.shields.io/pypi/v/code-review-forge.svg?cacheSeconds=300)](https://pypi.org/project/code-review-forge/)
[![Python](https://img.shields.io/pypi/pyversions/code-review-forge.svg?cacheSeconds=300)](https://pypi.org/project/code-review-forge/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/HouMinXi/forge/blob/main/LICENSE)

A 5-step code review pipeline for AI coding assistants. Treats review as a
state machine: three independent passes per cycle, three consecutive clean
cycles required, any finding resets the counter. The minimum path to a
commit is 9 static review passes plus a runtime smoke test.

## Why

AI coding assistants ship code that compiles, runs, and looks right.
Single-pass review (Copilot, Cursor, CodeRabbit, etc.) catches the obvious
defects but misses two failure modes:

- **Author and reviewer collapse.** When the same model writes and reviews
  the change, it inherits its own blind spots. code-forge runs three
  independent review perspectives (qodo, expert, adversarial) and treats
  their findings as untrusted claims that must be reproduced before any fix.
- **Self-claimed completion.** Hooks that gate on "I finished" markers are
  bypassable by any agent that can write a string. code-forge gates on
  actual state: a real `pre-commit` hook running the test suite, a mutation
  runner proving the tests catch regressions, and a coverage heuristic
  detecting drift across components.

## Quick start

```bash
pip install code-review-forge
code-forge install-skill
```

For MCP server support (IDE integration):

```bash
pip install code-review-forge[mcp]
```

The first command installs the CLI (Python >=3.12). The second copies the
6 review skills into `~/.claude/skills/`. Then in Claude Code, run the
full pipeline:

```
/code-forge
```

Or invoke individual passes:

```
/qodo-review          # change-aware pre-review (Pass 1)
/code-review-expert   # SOLID, architecture, security (Pass 2)
/adversarial-qe       # red-team QE, 12 attack dimensions (Pass 3)
/kernel-fp-verify     # false-positive verification (Step 3.5)
/smoke-test           # runtime verification (Step 4)
```

Other agent targets:

```bash
code-forge install-skill --target vscode      # <cwd>/.claude/skills/
code-forge install-skill --target universal   # <cwd>/.agents/skills/
code-forge install-skill --dest /path/to/dir  # explicit location
code-forge install-skill --skill code-forge   # one skill only
code-forge install-skill --force              # overwrite existing
```

## Getting Started

A complete walkthrough from install to your first gated commit.

### 1. Install and initialize

```bash
pip install code-review-forge
cd your-repo
code-forge init
```

`init` creates `.code-forge/gate.yaml` with commented examples. It does **not**
configure a backend or a test runner -- both are your responsibility.

### 2. Configure a backend

Open `.code-forge/gate.yaml` and uncomment one backend block. For the Anthropic
API:

```yaml
backends:
  claude-api:
    type: api
    format: anthropic
    base_url: https://api.anthropic.com
    api_key_env: ANTHROPIC_API_KEY
    default: true
```

`api_key_env` is the **name** of an environment variable, not the key itself.
Set the variable in your shell:

```bash
export ANTHROPIC_API_KEY=sk-ant-...
```

Then trust the configuration (required once per gate.yaml change):

```bash
code-forge trust
```

Review **refuses to run** until at least one backend is configured and trusted.

### 3. Run your first review

code-forge requires a git worktree for review isolation. Create one and make a
change:

```bash
git worktree add .worktrees/work -b my-feature
cd .worktrees/work
# edit some code, then stage it
git add -A
code-forge review
```

The review reads the **staged (index) diff** -- you do not need to commit first.

**Simple single-branch repos:** if worktrees are overkill for your workflow,
bypass the check:

```bash
code-forge review --allow-main
# or permanently:
FORGE_ALLOW_MAIN=1 code-forge review
```

### 4. Install the commit gate (optional but recommended)

The commit gate runs `code-forge verify` (receipt tamper check) and
`code-forge gate-check` (test suite) on every code commit. It requires a
`test` section in gate.yaml:

```yaml
test:
  command: [pytest, -q]
  timeout_seconds: 900
```

Then install:

```bash
code-forge install-hooks
```

**What this means for your workflow:**

- **Code commits** (`.py`, `.go`, `.rs`, etc.) require a passing review first.
  The hook runs `code-forge verify` which checks that a full review has been
  recorded for the staged diff. Without a prior review, the commit is blocked.
- **Doc/config commits** (`.md`, `.yaml`, `.toml`, `LICENSE`, etc.) skip the
  gate automatically -- no review or `--no-verify` needed.

**Bootstrapping a new repo:** if you install hooks before running your first
review, code commits will be blocked. Either run a successful `code-forge review`
first, or set `FORGE_ALLOW_NO_BACKEND=1` temporarily to bypass the receipt gate
while you get your backend working.

### 5. Commit with the gate active

```bash
# 1. Stage your changes
git add -A
# 2. Run a review (must pass before committing code)
code-forge review
# 3. Commit -- the pre-commit hook verifies the review receipt
git commit -m "your message"
```

If the review found issues, fix them and re-run `code-forge review` until it
passes. The commit gate checks that the staged diff has a clean review receipt.

### 6. Diagnostics

```bash
code-forge doctor    # check backend reachability, config health
code-forge verify    # check review receipt status
```

For offline experiments, [compact candidate replay](docs/eval/compact-candidate-replay.md) accepts short replies without granting review or coverage credit.

## Backend configuration

Backends can also be set once for all projects in
`~/.config/code-forge/config.yaml` (override the location with
`FORGE_CONFIG_DIR`); a backend with the same name in a project's
`gate.yaml` wins. `code-forge doctor` prints the resolved user-level
config path every run.

By default, code-forge uses the `claude` CLI in your PATH with the session
model (no model pin). Three environment variables control the backend:

| Variable | Purpose | Default |
|---|---|---|
| `FORGE_BACKEND` | Select a named backend from `gate.yaml` | session-default |
| `FORGE_OUTLET` | Force outlet: `subprocess` \| `inline` \| `subagent` | auto-detected |
| `FORGE_LLM_MODEL` | Override model for CLI backends | `claude-sonnet-4-6` |

**Quick examples:**

```bash
# Use the default (claude CLI, session model)
code-forge review

# Pin a specific model for this run
FORGE_LLM_MODEL=claude-opus-4-5 code-forge review

# Use a named API backend from gate.yaml
FORGE_BACKEND=claude-api code-forge review

# Force inline outlet (no subprocess)
FORGE_OUTLET=inline code-forge review
```

**Named backends** (optional) are defined in the `backends:` key of
`.code-forge/gate.yaml` (created by `code-forge init`):

```yaml
backends:
  claude-api:
    type: api
    format: anthropic
    base_url: https://api.anthropic.com
    api_key_env: ANTHROPIC_API_KEY
    default: true
  openai-compatible:
    type: api
    format: openai
    base_url: https://api.openai.com/v1
    api_key_env: OPENAI_API_KEY
  local-claude:
    type: cli
    model: claude-opus-4-5
    command: claude
```

Full reference: [docs/configuration.md](docs/configuration.md).
Retry on 429/5xx:
[Retry](docs/configuration.md#retry).

Editor setup guides:
- Claude Code: [docs/setup-claude-code.md](docs/setup-claude-code.md)
- VS Code: [docs/setup-vscode.md](docs/setup-vscode.md)
- Cursor: [docs/setup-cursor.md](docs/setup-cursor.md)
- PyCharm: [docs/setup-pycharm.md](docs/setup-pycharm.md)

## MCP server (IDE integration)

`code-forge-mcp` is a local stdio MCP server that exposes forge as tools
callable from any MCP-capable editor (Claude Code, VS Code Copilot, Cursor,
PyCharm AI Assistant). Reviews route to the configured CN backend -- the
calling model never reviews its own code.

| Tool | Purpose |
|------|---------|
| `forge_review` | Review the current git diff (inline if fast, job_id if slow) |
| `forge_gate_check` | Pre-commit gate on staged changes |
| `forge_resolve_outlet` | Show which backend forge will use (read-only) |
| `forge_job_status` | Poll a long-running review by job_id |
| `forge_init` | Create `.code-forge/` in the workspace |
| `forge_trust` | Trust the gate.yaml backends |

**Prerequisite:** a configured backend with its API key in the server
environment. Without it, `forge_review` fails closed (same as the CLI).
One server instance serves one project -- for multi-project setups, use
per-project `FORGE_PROJECT_DIR` entries (see [docs/setup-mcp.md](docs/setup-mcp.md)).

**Claude Code:**

```bash
claude mcp add forge -- code-forge-mcp
```

Launch `claude` from the repo root so the server finds `.code-forge/gate.yaml`.

**VS Code** (1.102+, `.vscode/mcp.json`):

```json
{
  "servers": {
    "forge": {
      "type": "stdio",
      "command": "code-forge-mcp",
      "cwd": "${workspaceFolder}"
    }
  }
}
```

**Gotcha:** GUI editors do not inherit your shell environment. Either wrap
`code-forge-mcp` in a script that exports the API key, or set `env` in the
server config. See [docs/setup-mcp.md](docs/setup-mcp.md) for a `pass`-based
wrapper example and the per-editor MCP configs.

**Verify:** call `forge_resolve_outlet` -- it should name a backend, not
"key not set". Then call `forge_review` on a real diff.

### Troubleshooting: stale server processes

If old `code-forge-mcp` processes accumulate (visible as high memory or
multiple PIDs), clean them up manually:

```bash
pgrep -af code-forge-mcp          # list survivors
pkill -TERM -f code-forge-mcp     # graceful shutdown
sleep 3
pkill -KILL -f code-forge-mcp     # force-kill any that remain
```

After a server restart, job IDs from the previous instance become invalid.
Completed reviews leave receipts under `.code-forge/` regardless.

## The pipeline

```
Code Change
     |
     v
[Step 0]  Syntax (0a) + Lint (0b) + Non-ASCII (0c)
     |
     v
[Cycle 1] Pass 1: qodo-review
          Pass 2: code-review-expert
          Pass 3: adversarial-qe
     |
     |  zero findings -> counter += 1
     |  any finding   -> fix, counter = 0, restart Cycle 1
     v
[Cycle 2] (same 3 passes)
     |
     v
[Cycle 3] (same 3 passes)
     |  counter = 3
     v
[Step 3.5] kernel-fp-verify (if fixes were applied during cycles)
     |
     v
[Step 4]   smoke-test (runtime verification)
     |
     v
[COMMIT GATE]  # post-review-c3
```

## What ships

| Skill              | Step      | Purpose                                                  |
|--------------------|-----------|----------------------------------------------------------|
| code-forge         | Orchestrator | Runs the full 5-step pipeline                         |
| qodo-review        | Pass 1    | Change-aware pre-review with feature-grouped walkthrough |
| code-review-expert | Pass 2    | SOLID, architecture, security analysis                   |
| adversarial-qe     | Pass 3    | Red-team QE with 12 attack dimensions                    |
| kernel-fp-verify   | Step 3.5  | 10-step false-positive verification protocol             |
| smoke-test         | Step 4    | Runtime verification with bash assertion primitives      |

## What code-forge does that others don't

- **Multi-pass convergence.** Three consecutive clean cycles from three
  independent perspectives. Any finding resets the counter to zero.
  Copilot, CodeRabbit, Cursor, and Devin are single-pass.
- **Anti-hallucination gates.** code-forge treats LLM review output as
  untrusted claims. Parser-deterministic findings auto-confirm; LLM
  findings require falsification before disposition; Step 4 runs the
  actual code. Prompt-only mitigations cap at 15% hallucination
  reduction; tool grounding reaches 65-80% (CodeAnt and Suprmind data,
  2026).
- **Real commit gate (R1).** A real `.git/hooks/pre-commit` that runs the
  test suite and blocks on NEW failures vs a baseline. Gates on diff
  content and test results, not a self-claimed marker. Closes the
  terminal-and-IDE bypass that PreToolUse hooks cannot reach.
- **Mutation-gated review (R2).** Diff-scoped mutation runs after static
  review and before the verdict. Each mutant introduced into the changed
  code is run against the test suite; a surviving mutant flags tests that
  cannot catch the change. Toothless tests block the same cycle that
  finds the defect.
- **Cross-component coverage heuristic (R3).** Detects diffs that span
  multiple source areas with a changed function signature. An opt-in
  components mapping raises an uncertain finding when a hub and a
  dependent both change in the same diff and no integration test under
  the dependent's paths matches the configured test patterns.
- **Execution before the verdict.** The reviewed diff is run, not just
  read. A declared environment is verified against its lockfile by
  sha256; the run happens in a disposable directory so the reviewed tree
  stays read-only; a timeout kills the whole descendant process group.
  The evidence is asymmetric on purpose -- a test failing before the fix
  is a verdict input, a test passing after it is recorded but cannot
  confirm a finding. When the environment cannot be grounded, the report
  says so instead of reasoning against a version the build never used.
- **Large diffs do not silently review as clean.** Past a token budget a
  diff is split along def-use lines and each group reviewed separately,
  with the shared prompt prefix placed ahead of the per-pass role
  sentence so the backend can cache it. Measured on a 14-file diff that
  previously lost all three passes to truncation and returned zero
  findings: 15/15 passes completed, 16-22 findings per cycle, billed
  input per pass down from 65,748 to 21,987 tokens. Under-budget diffs
  keep the byte-identical single-pass path. A reply truncated inside its
  own reasoning is salvaged only where the verdict is already complete,
  never into a clean round.

## Measured quality

Measured on 150 entries built from SWE-bench Verified (75 real defect diffs
and 75 clean controls from 11 repositories), one run per entry, backend
`mimo-v2.5-pro`. At the default three clean rounds, entry-level: recall
0.800, precision 0.588, F1 0.678. Finding-level at the same depth:
precision 40.1%, recall 49.3%, F1 0.442. Going from one clean round to
three raised recall (52 to 60 of 75 defects caught) and left precision
where it was. Turning the falsification gate off makes every one of the
150 entries exit HOLD, including all 75 clean controls. A later depth-1 arm on the same
corpus used `agnes-cn`, another used local `qwen-27b-dflash`
(Qwen3.8-27B UD-IQ4_XS with a DFlash2 draft; thinking off, then a later
arm with thinking on), and a later set of four
arms ran the international Agnes effort ladder (`agnes-intl` none /
xhigh / max) plus `onmi-gemini3.6`; those tables are in
[docs/EVALUATION.md](docs/EVALUATION.md).

These numbers are point estimates with no error bar, and they are not
comparable to published figures from other tools because the ground truth
differs. The full tables, the corpus construction, and the caveats are in
[docs/EVALUATION.md](docs/EVALUATION.md).

## Honest limitations

- **Cross-repo impact stops at one direct call.** When a sibling
  repository is registered with code-review-graph and has its own
  graph, code-forge reports that sibling's direct callers of a changed
  symbol. The finding is advisory and never blocks. It follows the call
  one hop and stops, so a caller of that caller is invisible. When the primary
  cross-repo runner resolves no named changed symbols, it emits an immediate
  stdout advisory attributed to the primary repository: direct-caller impact
  was not evaluated. This message is not a finding and does not change the
  gate. The cross-repo host can also retain an execution-bound diagnostic
  under the primary repository's `.code-forge/advisory-diagnostics`, with a
  strict reader supplying the existing CLI/MCP presentation. This bounded
  Linux-only storage path captures inputs at their actual consumption stages,
  not as an atomic configuration or graph snapshot. Unsupported storage or
  consumed relative graph-root bindings leave analysis and the immediate
  warning intact, with a separate persistence-unavailable warning. See the
  [v1 contract and support limits](docs/cross-repo-diagnostics-v1.md). An empty
  findings list does not establish global absence of impact. After named targets
  resolve, a separate [immediate query summary](docs/cross-repo-query-summary.md)
  reports completed, attempted and unavailable registered sibling entries, or
  an empty/unavailable registry scope. Entries may repeat repositories. Cache
  reuse emits no new summary; these counts are not persisted v1 diagnostics.
  Unregistered repositories are not queried, so their impact is unknown.
  Missing or unreadable registered graphs and an empty sibling registry are
  reported separately in infrastructure diagnostics; an empty findings list
  alone does not establish that analysis ran successfully. These static graph
  results do not prove execution impact. Cross-repo commit dependencies such
  as Chromium's `Cq-Depend` are outside what it models.
- **No feedback learning.** code-forge does not adapt to dismissed
  findings or developer preferences. Each review is independent.
  `code-forge trust` only records a hash of `gate.yaml`; it says
  nothing about which findings were rejected.
- **No long-term maintainability scoring.** code-forge does not assess
  technical debt accumulation. SonarQube's tech-debt tracking is the
  closest automated approximation, and its number is that tool's own
  estimate, not a measurable property of the code. One narrow signal does
  exist outside the review pipeline: `scripts/noqa_suppressions.py` reports
  which explicit `# noqa` suppressions were added, removed or re-pointed
  between two commits ([details](docs/maintainability-noqa-tracking.md)). It
  counts comments, not diagnostics Ruff actually suppressed, and no CI job
  reads it.
- **No performance regression suite.** No benchmark harness equivalent to
  Rust's `perf.rust-lang.org`. One narrow check does exist outside the review
  pipeline: `scripts/perf_regression.py` times `parse_diff_files` on a fixed
  diff, runs it seven times, and reports when the median is more than 50% above
  the stored baseline. On the same controlled runner, record a baseline with
  `python scripts/perf_regression.py --runner my-runner --record > baseline.json`
  and compare with
  `python scripts/perf_regression.py --runner my-runner --baseline baseline.json`.
  Use the same runner label only when the host/build and measurement conditions
  are comparable. The script also checks the recorded interpreter implementation,
  interpreter version, OS family, and machine architecture. A different or
  missing signature, old v1 baseline, different workload, or invalid median is
  incomparable (exit 2). The signature cannot verify equivalent hardware, load,
  or interpreter builds. A slower test does not
  count, and the script does not say why a change got slower. The median of
  seven runs is less moved by one slow sample than a single timing would be, but
  one sample can still move it, depending on where it lands among the others.
  Each timed call must return the fixture's exact paths and added line numbers.
  That does not show how the function computed the answer. code-forge
  still cannot tell you a change made a hot path slower.
- **R3 is artifact-presence, not coverage proof.** The cross-component
  check confirms an integration test file exists under the expected path;
  it does not verify that the test exercises the specific code that
  changed. A present-but-stale test passes the gate. A standalone reader,
  `python -m code_forge.e2e_evidence`, can judge a record written by a test run
  that loaded the plugin with pytest's `-p code_forge.e2e_record`, and say
  whether a test in a file reached its call phase in a named run of a named
  commit. It is not wired into the review
  pipeline, it gates nothing, and the paragraph above still holds: nothing in
  code-forge checks that an e2e artifact covers the changed path.

Static review (3-cycle convergence) is one layer. code-forge learned
from its own Phase 2 experience where 9 static passes and 639 mock tests
missed 3 bugs that dynamic verification caught. Verification grounding
(test suite + mutation + e2e coverage check) is the thesis -- not a
passes count.

## Requirements

- Python 3.12 or newer
- `jq` for the bash smoke primitives
- Claude Code or a compatible AI coding assistant for skill invocation
- `mcp` Python package (optional, for `code-forge-mcp`): `pip install code-review-forge[mcp]`

Working on code-forge itself needs the dev extras -- the test runner,
linter, and mutation runner all live there. Semgrep is a separate extra
because PATH, the forge venv, and the declared pin must stay on one series:

```bash
pip install -e '.[dev,mcp,semgrep]'
code-forge doctor
```

Semgrep up to 1.186 is supported on platforms with upstream binaries. Intel macOS
(including x86_64 Python under Rosetta) stays below 1.183 because upstream
stopped shipping Intel Mac binaries. On Apple Silicon, use native arm64 Python.
The platform-specific extra selects the appropriate range automatically.

`doctor` prints a `python-deps` line for each declared dependency, so a
missing or wrong-version package shows up at install time. Without it the
symptom surfaces much later and points the wrong way: mutmut 2.x under a
`>=3.4` requirement aborts every mutation run with a module-path error
that reads like a bug in the review.

The dev extra pins `pytest==9.2.0`. The target test contract is CPython 3.14,
including the interpreter inside mutation sandboxes. CPython 3.12 remains
qualified for backward compatibility in `QUALIFIED_RUNTIMES`
(`src/code_forge/_gate_pytest.py`). Forge itself still installs on Python 3.12
or newer. The Linux CI candidate uses stock Ubuntu 26.04 without relaxing
AppArmor, while installed-wheel controls retain Python 3.12 and add 3.14.
Source binding, prior hosted evidence and the remaining promotion gates are
documented in [the qualification plan](docs/stock-runner-qualification.md).

Python versions in the classifiers that are not qualified for the pinned pytest: 3.13.

## Installation alternatives

### git clone

```bash
git clone https://github.com/HouMinXi/forge.git
cd forge
./install.sh
```

Symlinks each of the 6 skills from `~/.claude/skills/<name>` to this
repo's `skills/<name>`. Hook installation is manual -- see
`hooks/README.md` and `hooks/settings-snippet.json`.

## Enabling the commit gate (R1)

`install-skill` and `./install.sh` install the review **skills** only -- they
do not set up enforcement. The R1 pre-commit gate -- the un-fakeable layer that
runs the test suite on every commit and blocks on new failures, regardless of
what the in-editor review claims -- is a separate, manual step:

For running this gate in CI rather than as a local hook, see
[docs/setup-ci.md](docs/setup-ci.md).

1. Add a `test:` section to `.code-forge/gate.yaml`. Without it, `gate-check`
   exits with `gate.yaml must have a 'test' section`:

   ```yaml
   test:
     command: [python3, -m, pytest, -q]
     timeout_seconds: 900
   ```

   `timeout_seconds` also bounds the mutation baseline run. In CI mode a
   baseline that exceeds it means no mutation evidence, so the review FAILs
   with `CI: mutation not measured: baseline tests timed out after Ns`
   (LOCAL mode records a dismissed skip instead).

   `command[0]` must be a known runner (`python3`, `python`, `pytest`, `cargo`,
   `go`, `make`, `npm`, `npx`, `node`); no shell metacharacters are allowed.

2. Install the hook:

   ```bash
   code-forge install-hooks
   ```

   This writes `.git/hooks/pre-commit` that runs `code-forge verify` (a receipt
   tamper check) and then `code-forge gate-check` (the test gate).

3. If `git config core.hooksPath` is set, `install-hooks` refuses to write to a
   custom hooks path and prints a manual fallback. Add these two lines to your
   existing pre-commit hook by hand:

   ```sh
   code-forge verify --quiet 2>/dev/null || exit 1
   exec code-forge gate-check
   ```

The skills give you the review passes; this gate is what makes a green verdict
mean the tests actually pass. Without it, an in-editor review that never ran can
still reach a commit. Commits that stage only non-code files (docs, config,
metadata such as `.md`, `.yaml`, `.toml`, `LICENSE`, `README`) are detected by
the hook and skip the gate automatically -- no receipts and no `--no-verify`
needed. Any staged file outside that set, including unknown extensions, re-arms
the gate for the whole commit.

Known-failure waivers require complete structured pytest outcomes from one
direct `python -m pytest` or `python3 -m pytest` invocation (also supported
with `-B` before `-m`). The gate inserts a unique first `-p` bootstrap and
preserves the original arguments, selection, `PYTEST_ADDOPTS` and
`PYTEST_PLUGINS`. Runtime qualification currently covers exact pytest 8.4.2
on CPython 3.9, 9.1.0 / 9.2.0 on CPython 3.14 and 9.1.1 / 9.2.0 on CPython 3.12, with optimization disabled and
the default bytecode cache location (or `-B`). The former qualifies only
the standalone reporter, while Forge itself still requires Python 3.12
or later. Node identities that cannot be encoded as UTF-8, including POSIX
filenames containing undecodable bytes, run normally but cannot receive a
known-failure waiver. Other runtime shapes execute normally
but cannot waive exit 1. Plugins imported earlier through environment or
configuration `-p` options, replaced cleanup methods, multiple sessions,
xdist, forked execution and reruns also make a waiver unavailable.
The gate observes complete configure, session-start, collection, test-loop,
keyboard-interrupt, session-finish and internal-error dispatches, including
plugin wrappers, historical configure replay and caught `pytest.exit`
calls. An aborted test loop cannot receive a waiver, even after all phase
reports. Reaching `--maxfail` or `-x` therefore blocks a waiver; a completed
known-failure run below that limit can still waive. Passing exit-0 runs retain
success. Replaced dispatch
boundaries refuse evidence. A nonempty merged `PYTHONPYCACHEPREFIX` declines
capture before allocating a bootstrap; the original command and environment
still run, with exit-0 success preserved and no exit-1 waiver. An empty prefix
retains normal capture. The gate never deletes caller-owned external caches.

Reporter source may be system-owned or hard-linked; its regular-file,
byte-limit, identity and digest checks still apply. Invocation bindings,
bootstrap files and receipts must remain user-owned with a single link.
Cleanup recognizes only this unique bootstrap's ordinary or optimized
`.pyc` and pytest rewrite `.pyc`/`.pyo` filenames, independently of waiver
qualification. Cache tags and pytest versions use bounded ASCII forms
of at most 64 characters, optimization names at most 16 alphanumeric
characters, and at most 16 cache entries are removed. Unknown or unrelated
files are preserved and reported.
Capture descriptor-close errors revoke waiver authority and are reported
without overriding the pytest command's successful exit status.

The invocation binding travels in an owned file capped at 8 MiB, with a
small envelope in the child environment. Both processes check the file's
identity and digest. Reporter file I/O failures make a waiver unavailable
while preserving pytest execution. If adding the bootstrap exceeds the
operating system's argument limit, the gate runs the original command once
without waiver authority. Other process launch errors retain their normal
failure behavior.

A waiver requires at least one failed call, all selected tests to close,
zero collection/setup/teardown/internal errors, and each exact failed node
to have baseline status `failed`. Terminal stdout/stderr never authorize
it. Missing or invalid evidence blocks exit 1, even with
`FORGE_ALLOW_NO_BASELINE=1`; that opt-in applies only to valid evidence when
no baseline exists. Early stopping with `-x` or `--maxfail` can leave selected
tests unobserved and therefore block a known-failure waiver. Evidence is
bounded to 50,000 selected items, 64 KiB per UTF-8 node identity and 8 MiB
per record; overflow refuses instead of truncating identities.

Bare `pytest`, generic wrappers and other runners still execute and retain
exit-0 success, but their exit-1 failures cannot be waived by a baseline.
Use a supported direct invocation to retain known-failure waivers. The
existing exit-2 interrupt and exit-3 warn/allow policies are separate
compatibility debt and are unchanged by structured exit-1 evidence.

## Hooks (reference implementations)

| Hook                          | Trigger               | Purpose                       |
|-------------------------------|-----------------------|-------------------------------|
| `check_worktree.sh`           | PreToolUse Edit/Write | Block edits in main worktree  |
| `check_non_ascii.sh`          | PreToolUse Write/Edit | Non-ASCII character detection |
| `check_read_before_edit.sh`   | PreToolUse Edit       | 1:1 read-before-edit ratio    |
| `check_review_tracker.sh`     | PostToolUse Bash      | Review cycle state machine    |
| `check_git_commit_review.sh`  | PreToolUse Bash       | Block unreviewed commits      |
| `check_git_push_review.sh`    | PreToolUse Bash       | Block unreviewed pushes       |

Some hooks contain environment-specific logic (Kerberos auth, pattern
matching) you will need to adapt. See `hooks/README.md`.

## Bash smoke primitives

`skills/smoke-test/test-library/shell/` ships 19 reusable bash assertion
functions with no dependencies beyond `jq`:

- `run_and_capture`, `run_concurrent`, `concurrent_wait`
- `assert_success`, `assert_failure`, `assert_exit_code`
- `assert_output_contains`, `assert_output_not_contains`
- `assert_stderr_contains`, `assert_stderr_empty`
- `assert_file_exists`, `assert_file_not_exists`, `assert_file_contains`
- `assert_json_valid`
- `assert_no_zombie`, `assert_temp_clean`
- `assert_no_command_exec`, `assert_no_command_exec_json`, `assert_no_path_traversal`

A backward-compatible symlink at `test-library/` points to
`skills/smoke-test/test-library/` for users migrating from
[bash-smoke-primitives](https://github.com/HouMinXi/bash-smoke-primitives).

## Documentation

- [docs/ROADMAP.md](docs/ROADMAP.md) -- shipped milestones, the current one, and what is next
- [docs/EVALUATION.md](docs/EVALUATION.md) -- measured review quality on a SWE-bench Verified corpus
- [docs/REFERENCES.md](docs/REFERENCES.md) -- the papers the design leans on and what each is used for
- [docs/manual.md](docs/manual.md) -- end-to-end walkthrough (English and Chinese)
- [docs/configuration.md](docs/configuration.md) -- field-by-field configuration reference
- `evidence/cross-model-complementarity.md` -- why 3 different review passes
- `evidence/design-iterations.md` -- how the pipeline evolved
- `evidence/ground-truth-verification.md` -- why smoke tests must inject bugs
- `evidence/shell-assertion-footguns.md` -- 5 bash-specific traps
- `evidence/v9-model-coverage-matrix.md` -- 4-model coverage data
- `hooks/README.md` -- hook installation and adaptation guide

## Contributing

Issues and discussion: <https://github.com/HouMinXi/forge/issues>.

Lint is diff-scoped because the baseline is not ruff-clean; see
[CONTRIBUTING.md](CONTRIBUTING.md).

## License

Apache-2.0
