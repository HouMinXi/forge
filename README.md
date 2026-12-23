# code-forge

English · [简体中文](README.zh-CN.md)

[![PyPI version](https://img.shields.io/pypi/v/code-review-forge.svg?cacheSeconds=300)](https://pypi.org/project/code-review-forge/)
[![Python](https://img.shields.io/pypi/pyversions/code-review-forge.svg?cacheSeconds=300)](https://pypi.org/project/code-review-forge/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/HouMinXi/forge/blob/main/LICENSE)

A 5-step code review pipeline for AI (Artificial Intelligence) coding assistants. Treats review as a
state machine: three independent passes per cycle, three consecutive clean
cycles required, any finding resets the counter. The minimum path to a
commit is 9 static review passes plus a runtime smoke test.

## Why

AI coding assistants ship code that compiles, runs, and looks right.
Single-pass review, such as Copilot, Cursor, or CodeRabbit, catches the obvious
defects but misses two failure modes:

- **Code authorship and review in one context.** When the same model writes and reviews
  the change, it inherits its own blind spots. code-forge runs three
  independent review perspectives (qodo, expert, adversarial) and treats
  their findings as untrusted claims that must be reproduced before any fix.
- **Self-claimed completion.** Hooks that gate on "I finished" markers are
  bypassable by any agent that can write a string. code-forge gates on
  actual state. A real `pre-commit` hook runs the test suite.
  A mutation runner proves that the tests catch regressions.
  A coverage heuristic detects drift across components.

## Quick start

```bash
pip install code-review-forge
code-forge install-skill
```

For MCP (Model Context Protocol) server support in an IDE (Integrated Development Environment):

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

The commit hook verifies review receipts for the staged changes, runs mutation
checks for eligible staged Python files, and runs the configured test suite.
Set the `test` section in `.code-forge/gate.yaml`:

```yaml
test:
  command: [pytest, -q]
  timeout_seconds: 900
```

For a first install, run this at the repository root. For upgrades or custom
hooks, read the [installation notes](#enabling-the-commit-gate-r1) first:

```bash
code-forge install-hooks
```

**What this means for your workflow:**

- **Code commits** (`.py`, `.go`, `.rs`, etc.) require a passing review first.
  By default, `code-forge verify --head INDEX` blocks a commit without valid
  Forge receipts. A repository can also accept [six independent reports](docs/configuration.md#commit-review-policy).
- **Doc/config commits** (`.md`, `.yaml`, `.toml`, `LICENSE`, etc.) skip the
  gate automatically -- no review or `--no-verify` needed.

**New repositories:** Commit the test policy before you stage Python changes
that require mutation testing. Alternatively, set `FORGE_TEST_CONFIG_ROOT`
to a trusted configuration directory outside the repository.

### 5. Commit with the gate active

For the default `forge` policy:

```bash
# 1. Stage your changes
git add -A
# 2. Review exactly what you staged.
FORGE_INDEX_NON_NATIVE_L2=1 code-forge review --mode local --baseline HEAD --head INDEX
code-forge verify --head INDEX
# 3. Commit only if both commands succeed.
git commit -m "your message"
```

Use `--mode local` even in a script. A single `ci` run can pass without enough
receipts for the commit. The hook runs mutation tests separately. After a fix,
stage the changes and repeat the review and verification.

### 6. Diagnostics

```bash
code-forge doctor    # check backend reachability, config health
code-forge verify --head INDEX    # check review receipts for the staged changes
```

For offline experiments, [compact candidate replay](docs/eval/compact-candidate-replay.md) accepts short replies without granting review or coverage credit.

For isolated scheduled reviews, [daily evidence](docs/daily-evidence.md) collects one group without granting commit credit.

## Optional change analysis

For a single repository, set `REPOSITORY` to the name your report reader expects.
Set `BASE` and `HEAD_SHA` to two Git commit IDs. Use a backend authorized to read
source excerpts, including related code outside the selected diff. This option
requires `jsonschema>=4.18`, included in the `dev` extra.

```bash
code-forge review --mode ci --outlet subprocess --report-version v1 \
  --change-analysis "$REPOSITORY" --baseline "$BASE" --head "$HEAD_SHA"
```

Forge requests a draft before review and links the explanation to the native
findings afterward. Read `runs[0].properties.change_analysis` in the v1 report.
The analysis is static. For `partial`, check `coverage.gaps` before drawing
conclusions. If analysis fails or exceeds the report size limit, Forge keeps
the native report and writes `change-analysis unavailable` to standard error.
A missing analysis does not mean there were no findings.

The analysis links native L1 findings only. Other native results remain in the
same report and are not included in the analysis coverage status. The shared
schema permits additional fields. Forge adds two producer-specific fields;
they do not change the shared 1.0 contract:

- `issues[].attribution_basis` is required for attribution other than `unknown`.
  It contains `reason_zh` and nonempty `before_evidence_ids` and
  `after_evidence_ids` arrays. These IDs must reference source evidence from
  the baseline and target commits, respectively. If present with `unknown`,
  the same checks apply.
- `analysis_calls` lists successful backend returns with `phase`
  (`before-review` or `final`) and `duration_s` from the backend invocation.
  These durations are separate from defect-review passes; they are not the
  total review time or evidence that analysis validation succeeded.

[Report schema](docs/forge-change-analysis.schema.json) · [Partial example](docs/examples/change-analysis-partial.json)

## Review performance options

| Option | Default and when to change it |
| --- | --- |
| `FORGE_SEM_SERIAL_FIRST` | Off (`0`): the first batch starts together. Set `1` to complete the first lookup before starting the others when you know the cache is cold. |
| `FORGE_SEM_PARALLEL_IMPACT` | `1`: at most four concurrent lookups per review. Set `0` to run every lookup serially; this overrides serial-first. |
| `FORGE_L1_GROUP_CONCURRENCY` | `1`: grouped API reviews may run up to two groups concurrently. Set `0` to disable group overlap; `FORGE_L1_SERIAL=1` forces serial L1 passes and takes precedence. Does not change CLI grouping. |
| `--l2-clean-round-snapshot-reuse` | Off unless passed to `code-forge review`. Reuses eligible mutation evidence within the same run and reapplies the current ledger. Use only with controlled test inputs; omit the flag to run without reuse. |
| `--falsify-timeout-s`, `--falsify-idle-timeout-s` | Off (`0`). Optional limits for real falsification, not L1. The corresponding environment variables are `FORGE_FALSIFY_TIMEOUT_S` and `FORGE_FALSIFY_IDLE_TIMEOUT_S`. CLI values, including `0`, override the environment. A shared timeout is unsupported on Vertex and does not bound synchronous DNS. |
| `FORGE_TEST_ASSERTION_METRICS` | Off. Set `1` for post-review assertion timing on stderr; it does not change the verdict or make review faster. |

Copy the [sample shell profile](docs/examples/forge-performance.env) into
your own config directory if you want explicit values. Source it before
launching Forge (or before starting the MCP server to pass on the environment).
Forge does not automatically load this file or treat these settings as backend YAML.

```sh
. ~/.config/code-forge/performance.env
code-forge review
FORGE_SEM_SERIAL_FIRST=1 code-forge review       # known cold cache: first lookup first
FORGE_SEM_SERIAL_FIRST=0 code-forge review       # immediate fanout (default)
FORGE_SEM_PARALLEL_IMPACT=0 code-forge review   # all lookups serial
```

Serial-first is a trade-off, not a cache probe. In a matched offline fixture it
cut cold builds from four to one but made warm CLI runs about 0.45 s slower.
The concurrency limit is per review, not shared across processes. A failed
lookup still withholds the impact table; Forge stops submitting queries when
it observes the failure and drains only those already started.

## Backend configuration

Configure backends for all projects in `~/.config/code-forge/config.yaml`.
Use `FORGE_CONFIG_DIR` to override this location.
A backend with the same name in a project's `gate.yaml` wins. `code-forge doctor` prints the resolved user-level
config path every run.

By default, code-forge uses the `claude` CLI in your `PATH` with the session
model (no model pin). Three environment variables control the backend:

- `FORGE_BACKEND`: select a named backend from `gate.yaml`. Default: session-default.
- `FORGE_OUTLET`: force `subprocess`, `inline`, or `subagent`. Default: auto-detected.
- `FORGE_LLM_MODEL`: override the model for CLI backends. Default: `claude-sonnet-4-6`.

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
- Visual Studio Code: [docs/setup-vscode.md](docs/setup-vscode.md)
- Cursor: [docs/setup-cursor.md](docs/setup-cursor.md)
- PyCharm: [docs/setup-pycharm.md](docs/setup-pycharm.md)

## MCP server (IDE integration)

`code-forge-mcp` is a local stdio MCP server that exposes forge tools to MCP-capable editors.
These include Claude Code, Visual Studio Code Copilot, Cursor, and PyCharm AI Assistant.
Reviews route to the configured China-based backend. The calling model never reviews its own code.

### Server tools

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

**Visual Studio Code** (1.102+, `.vscode/mcp.json`):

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

Editors with a GUI (Graphical User Interface) do not inherit your shell environment.
Wrap `code-forge-mcp` in a script that exports the API key.
Alternatively, set `env` in the server config. See [docs/setup-mcp.md](docs/setup-mcp.md) for a `pass`-based
wrapper example and the per-editor MCP configs.

**Verify:** call `forge_resolve_outlet`. The response names a backend, not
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

- `code-forge`: orchestrates the full 5-step pipeline.
- `qodo-review`: Pass 1, change-aware pre-review with a feature-grouped walkthrough.
- `code-review-expert`: Pass 2, architecture, security, and object-oriented design analysis.
  The design principles are single responsibility, open-closed, Liskov substitution, interface segregation, and dependency inversion.
- `adversarial-qe`: Pass 3, red-team quality engineering with 12 attack dimensions.
- `kernel-fp-verify`: Step 3.5, a 10-step false-positive verification protocol.
- `smoke-test`: Step 4, runtime verification with bash assertion primitives.

## What code-forge adds

- **Multi-pass convergence.** Three consecutive clean cycles from three
  independent perspectives. Any finding resets the counter to zero.
  Copilot, CodeRabbit, Cursor, and Devin are single-pass.
- **Anti-hallucination gates.** code-forge treats LLM (Large Language Model) review output as
  untrusted claims. Parser-deterministic findings auto-confirm; LLM
  findings require falsification before disposition; Step 4 runs the
  actual code. Prompt-only mitigations cap at 15% hallucination
  reduction; tool grounding reaches 65-80% (CodeAnt and Suprmind data,
  2026).
- **Real commit gate (R1).** A real `.git/hooks/pre-commit` that runs the
  test suite and blocks on new failures against a baseline. Gates on diff
  content and test results, not a self-claimed marker. Closes the
  terminal-and-IDE bypass that PreToolUse hooks cannot reach.
- **Mutation-gated review (R2).** Diff-scoped mutation runs after static
  review and before the verdict. Each mutant introduced into the changed
  code is run against the test suite; a surviving mutant flags tests that
  cannot catch the change. Toothless tests block the same cycle that
  finds the defect.
- **Cross-component coverage heuristic (R3).** Detects diffs that span
  multiple source areas with a changed function signature. An opt-in
  components mapping raises an uncertain finding when both conditions hold.
  The hub and a dependent both change in the same diff. No integration test
  under the dependent's paths matches the configured test patterns.
- **Execution before the verdict.** The reviewed diff is run, not just
  read. Forge checks a declared environment against its lockfile by sha256.
  The run uses a disposable directory, so the reviewed tree stays read-only.
  A timeout kills the whole descendant process group.
  A test failing before the fix is a verdict input. Forge records a test
  passing after the fix, but that result cannot confirm a finding. When the environment cannot be grounded, the report
  says so instead of reasoning against a version the build never used.
- **Large diffs do not silently review as clean.** Past a token budget a
  diff splits along def-use lines for separate review of each group.
  The shared prompt prefix precedes the per-pass role sentence so the
  backend can cache it. On one 14-file diff, all three passes previously truncated and returned
  zero findings. After splitting, 15/15 passes completed, with 16-22
  findings per cycle. Billed input per pass fell from 65,748 to 21,987 tokens. Under-budget diffs
  keep the byte-identical single-pass path. A reply truncated inside its
  own reasoning is salvaged only where the verdict is already complete,
  never into a clean round.

## Measured quality

Measured on 150 entries built from `SWE-bench Verified` (75 real defect diffs
and 75 clean controls from 11 repositories), one run per entry, backend
`mimo-v2.5-pro`. At the default three clean rounds, entry-level: recall
0.800, precision 0.588, F1 0.678. Finding-level at the same depth:
precision 40.1%, recall 49.3%, F1 0.442. Going from one clean round to
three raised recall (52 to 60 of 75 defects caught) and left precision
where it was. Turning the falsification gate off makes every one of the
150 entries exit HOLD, including all 75 clean controls. A later depth-1 arm on the same
corpus used `agnes-cn`. Another used local `qwen-27b-dflash`
(`Qwen3.8-27B UD-IQ4_XS` with a DFlash2 draft), first with thinking off
and later with thinking on. Four later arms used the international Agnes
effort ladder (`agnes-intl` none / xhigh / max) plus `onmi-gemini3.6`.
Their tables are in [evaluation results](docs/EVALUATION.md).

These numbers are point estimates with no error bar, and they are not
comparable to published figures from other tools because the ground truth
differs. The full tables, the corpus construction, and the caveats are in
[evaluation results](docs/EVALUATION.md).

## Honest limitations

- **Cross-repo impact stops at one direct call.** When a sibling
  repository is registered with code-review-graph and has its own
  graph, code-forge reports that sibling's direct callers of a changed
  symbol. The finding is advisory and never blocks. It follows the call
  one hop and stops, so a caller of that caller is invisible. When the primary cross-repo runner resolves no named changed symbols,
  it emits an immediate stdout advisory for the primary repository.
  The advisory states that it did not evaluate direct-caller impact. This message is not a finding and does not change the
  gate.

  The cross-repo host can also retain an execution-bound diagnostic
  under the primary repository's `.code-forge/advisory-diagnostics`, with a
  strict reader supplying the existing CLI/MCP presentation. This bounded
  Linux-only storage path captures inputs at their actual consumption stages,
  not as an atomic configuration or graph snapshot. Unsupported storage or
  consumed relative graph-root bindings leave analysis and the immediate
  warning intact, with a separate persistence-unavailable warning. See the
  [v1 contract and support limits](docs/cross-repo-diagnostics-v1.md).

  An empty
  findings list does not establish global absence of impact. After named targets
  resolve, a separate [immediate query summary](docs/cross-repo-query-summary.md)
  reports completed, attempted and unavailable registered sibling entries, or
  an empty/unavailable registry scope. Entries can repeat repositories. Cache
  reuse emits no new summary; these counts are not persisted v1 diagnostics.
  Unregistered repositories are not queried, so their impact is unknown.
  Infrastructure diagnostics separately report missing or unreadable
  registered graphs and an empty sibling registry. An empty findings list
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
  counts comments, not diagnostics Ruff actually suppressed, and no CI (Continuous Integration) job
  reads it.
- **No performance regression suite.** No benchmark harness equivalent to
  Rust's `perf.rust-lang.org`. One narrow check exists outside the review
  pipeline. `scripts/perf_regression.py` times `parse_diff_files` on a fixed
  diff seven times. It reports when the median exceeds the stored baseline
  by more than 50%. On the same controlled runner, record a baseline with
  `python scripts/perf_regression.py --runner my-runner --record > baseline.json`
  and compare with
  `python scripts/perf_regression.py --runner my-runner --baseline baseline.json`.

  Use the same runner label only when the host/build and measurement conditions
  are comparable. The script also checks the recorded interpreter implementation,
  interpreter version, operating system family, and machine architecture. A different or
  missing signature, old v1 baseline, different workload, or invalid median is
  incomparable (exit 2). The signature cannot verify equivalent hardware, load,
  or interpreter builds. A slower test does not
  count, and the script does not say why a change got slower. The median of
  seven runs is less sensitive to one slow sample than a single timing.
  One sample can still move the median, depending on its position.
  Each timed call must return the fixture's exact paths and added line numbers.
  That does not show how the function computed the answer. code-forge
  still cannot tell you a change made a hot path slower.
- **R3 is artifact-presence, not coverage proof.** The cross-component
  check confirms an integration test file exists under the expected path;
  it does not verify that the test exercises the specific code that
  changed. A present-but-stale test passes the gate. The standalone reader `python -m code_forge.e2e_evidence` judges records
  from test runs that load pytest's `-p code_forge.e2e_record` plugin.
  It reports whether a test in a file reached its call phase in a named
  run of a named commit. The reader is separate from the review pipeline and gates nothing.
  code-forge does not check that an e2e artifact covers the changed path.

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
because `PATH`, the forge venv, and the declared pin must stay on one series:

```bash
pip install -e '.[dev,mcp,semgrep]'
code-forge doctor
```

Semgrep up to 1.186 is supported on platforms with upstream binaries. Intel macOS
(including x86_64 Python under Rosetta) stays below 1.183 because upstream
stopped shipping Intel Mac binaries. On Apple Silicon, use native arm64 Python.
The platform-specific extra selects the appropriate range automatically.

`doctor` prints a `python-deps` line for each declared dependency, so a
missing or wrong-version package shows up at install time. Without this check, the symptom appears much later. For example, mutmut
2.x under a `>=3.4` requirement aborts every mutation run with a module-path
error. That error looks like a bug in the review.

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

`install-skill` and `./install.sh` install the review skills only. Install
the Git hooks separately to enforce checks at commit time. The R1 pre-commit
gate runs the test suite on every commit and blocks on new failures,
regardless of the in-editor review claims.

For running this gate in CI rather than as a local hook, see
[docs/setup-ci.md](docs/setup-ci.md).

1. Add a `test:` section to `.code-forge/gate.yaml`. Without it, `gate-check`
   exits with `gate.yaml must have a 'test' section`:

   ```yaml
   test:
     command: [python3, -m, pytest, -q]
     timeout_seconds: 900
   ```

   By default, `timeout_seconds` also bounds each mutation baseline attempt;
   set `mutation_baseline_timeout_seconds` to give mutation its own limit. In
   CI mode a baseline that exceeds its limit means no mutation evidence, so the
   review FAILs with `CI: mutation not measured: baseline tests timed out after Ns`
   (`LOCAL` mode records a dismissed skip instead).

   For `gate-check`, `command[0]` must be a known runner (`python3`, `python`,
   `pytest`, `cargo`, `go`, `make`, `npm`, `npx`, `node`); no shell
   metacharacters are allowed. Other consumers preserve the existing command
   behavior.

   `mutation_command` is optional and defaults to `command`. It selects the
   tests used for mutation baseline and execution across `mutation-check`,
   staged INDEX checks, LOCAL L2 and CI review (inline and detached), so a
   large repository can keep the full `command` for `gate-check` while
   measuring only the tests that cover the staged change. An explicit
   `mutation_command` uses the runner whitelist and shell-metacharacter rules;
   it is validated when `gate.yaml` is loaded, before any mutation entry point
   runs. `command` list shape is checked at load time, and its runner whitelist
   and shell metacharacters when `gate-check` executes it. Fallback keeps the
   existing `command` runner behavior; as a config-file guard, values written
   into the temporary mutmut `setup.cfg` (including fallback `command` arguments
   and `also_copy`) are rejected when that file is written if they contain CR or
   LF characters. Explicit `mutation_command` arguments with CR or LF are
   rejected earlier when `gate.yaml` is loaded.
   `mutation_baseline_timeout_seconds` defaults to `timeout_seconds` and bounds
   each mutation baseline attempt; `mutation_timeout_seconds` defaults to 600
   and bounds the mutation run itself.

   By default, code commits require Forge review receipts. To accept an
   independent six-lens review instead, set the top-level `review_policy`
   to `six-lens` (only these reports) or `either` (try these reports first,
   then Forge). A valid set of six reports replaces both the receipt check
   and the automatic model review, not the tests. Read the
   [unsigned evidence format and trust limits](docs/configuration.md#commit-review-policy)
   before enabling it.

2. Install the hook:

   ```bash
   code-forge install-hooks
   ```

   The hook checks the selected evidence against the staged changes. For staged Python
   changes covered by the mutation policy, it runs `mutmut` on a temporary copy
   of the Git index. It stops the commit if a mutant survives without an accepted
   disposition or if the measurement cannot finish. The later `gate-check`
   still runs the configured tests from the working tree. Use compatible test
   tools. For example, `pytest` 9.2.0 works with `mutmut` 3.8.1.

   Upgrading the tool does not update installed hooks. Rerun
   `code-forge install-hooks` to update them. Reinstall preserves existing
   `pre-commit` and `commit-msg` backup calls when it recognizes the Forge
   chain. On first install, an existing custom hook must be executable before
   it can be moved and chained. If either chain is ambiguous or an existing
   custom hook or its backup is not executable, the installer leaves both hooks
   and backups untouched. Inspect them before retrying. Check the result with
   `code-forge doctor`.

3. If you set `git config core.hooksPath`, the installer refuses to write there.
   With `code-forge` on the command search path, put these checks last in the
   code branch of your pre-commit hook. Replace any older checks:

   ```sh
   code-forge verify --head INDEX || exit 1
   code-forge mutation-check --head INDEX || exit 1
   exec code-forge gate-check
   ```

   This example uses Forge receipts, not the generated hook's `review_policy`.
   It runs only these three commands. Nothing runs after `exec`.
   Keep `HEAD` and the index unchanged throughout. The generated hook also
   checks for changes to the commit candidate during the run.

The skills give you the review passes; this gate is what makes a green verdict
mean the tests actually pass. Without it, an in-editor review that never ran can
still reach a commit. The generated hook skips these checks for commits that
contain only exempt files, such as `.md`, `.yaml`, `.toml`, `LICENSE`, and
`README`. These commits need neither receipts nor `--no-verify`. Any staged file
outside that set, including unknown extensions, re-arms the gate for the whole
commit.

Known-failure waivers require complete structured pytest outcomes from one
direct `python -m pytest` or `python3 -m pytest` invocation (also supported
with `-B` before `-m`). The gate inserts a unique first `-p` bootstrap and
preserves the original arguments, selection, `PYTEST_ADDOPTS` and
`PYTEST_PLUGINS`. Runtime qualification currently covers these exact versions, with
optimization disabled and the default bytecode cache location (or `-B`):

- pytest 8.4.2 on CPython 3.9.
- pytest 9.1.0 / 9.2.0 on CPython 3.14.
- pytest 9.1.1 / 9.2.0 on CPython 3.12.

The first combination qualifies only
the standalone reporter, while Forge itself still requires Python 3.12
or later. Node identities that cannot be encoded as UTF-8 run normally but
cannot receive a known-failure waiver. This limit includes filenames with
undecodable bytes on POSIX (Portable Operating System Interface) systems. Other runtime shapes execute normally
but cannot waive exit 1. Plugins imported earlier through environment or
configuration `-p` options, replaced cleanup methods, multiple sessions,
xdist, forked execution and reruns also make a waiver unavailable.
The gate observes complete configure, session-start, collection, test-loop,
keyboard-interrupt, session-finish and internal-error dispatches, including
plugin wrappers, historical configure replay and caught `pytest.exit`
calls. An aborted test loop cannot receive a waiver, even after all phase
reports. Reaching `--maxfail` or `-x` therefore blocks a waiver; a completed
known-failure run below that limit can still waive. Passing exit-0 runs retain
success.

Replaced dispatch
boundaries refuse evidence. A nonempty merged `PYTHONPYCACHEPREFIX` declines
capture before allocating a bootstrap; the original command and environment
still run, with exit-0 success preserved and no exit-1 waiver. An empty prefix
retains normal capture. The gate never deletes caller-owned external caches.

Reporter source can be system-owned or hard-linked; its regular-file,
byte-limit, identity and digest checks still apply. Invocation bindings,
bootstrap files and receipts must remain user-owned with a single link.
Cleanup recognizes only this unique bootstrap's ordinary or optimized
`.pyc` and pytest rewrite `.pyc`/`.pyo` filenames, independently of waiver
qualification. Cache tags and pytest versions use bounded American Standard Code for Information
Interchange forms of at most 64 characters. Optimization names allow at most
16 alphanumeric characters. Cleanup removes at most 16 cache entries. Unknown or unrelated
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

A waiver requires at least one failed call and all selected tests to close.
It requires zero collection/setup/teardown/internal errors. Each exact
failed node must have baseline status `failed`. Terminal stdout/stderr never authorize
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

- `check_worktree.sh`: PreToolUse Edit/Write; blocks edits in the main worktree.
- `check_non_ascii.sh`: PreToolUse Write/Edit; detects characters outside the American Standard Code for Information Interchange.
- `check_read_before_edit.sh`: PreToolUse Edit; enforces a 1:1 read-before-edit ratio.
- `check_review_tracker.sh`: PostToolUse Bash; tracks the review cycle state machine.
- `check_git_commit_review.sh`: PreToolUse Bash; blocks unreviewed commits.
- `check_git_push_review.sh`: PreToolUse Bash; blocks unreviewed pushes.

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

- [Roadmap](docs/ROADMAP.md) -- shipped milestones, the current one, and what is next
- [evaluation results](docs/EVALUATION.md) -- measured review quality on a `SWE-bench Verified` corpus
- [Design references](docs/REFERENCES.md) -- the papers the design leans on and what each is used for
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
[the contribution guide](CONTRIBUTING.md).

## License

Apache-2.0
