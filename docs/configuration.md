# Configuration Reference

code-forge is configured through environment variables, user-level defaults,
and an optional repository-level `gate.yaml` file. Most users need only
environment variables.

## Configuration Scope & Inheritance

Configuration resolves across two tiers (ADR-0009):

1. **User-level configuration** (`~/.config/code-forge/config.yaml`):
   Global defaults, machine-local API keys, and default backend selections.
   Inherited automatically by all projects on the host via `_merge_user_into`.
2. **Project-level configuration** (`.code-forge/gate.yaml`):
   Repository-specific quality gates, rulepacks, and project backend overrides.
   Overrides user-level settings on key collision.

```
Resolution Precedence:
  CLI Flags (--backend, --mode)
    > Environment Variables (FORGE_BACKEND, FORGE_OUTLET)
      > Project gate.yaml (.code-forge/gate.yaml)
        > User config.yaml (~/.config/code-forge/config.yaml)
          > Built-in defaults
```

### Trust and repository backends

A repository can name any endpoint and any credential environment variable,
so a `gate.yaml` arriving over `git pull` could otherwise redirect a review to
a host of its author's choosing. code-forge therefore hashes the
credential-bearing fields of the `backends` block and stores the hash keyed by
the file's real path. A block whose hash has moved is dropped, with one line
on stderr:

```
code-forge: trust invalidated: credential-related fields changed in
gate.yaml. Run 'code-forge trust' to re-authorize.
```

The review still runs -- it falls back to whatever else resolves, which on
most hosts means the user-level config. That is the failure worth knowing
about: editing `base_url` or `api_key_env` and not re-authorizing leaves a
review that looks fine and used a different backend than the one you edited.
Re-authorize after every such edit:

```bash
code-forge trust                 # in the repository
scripts/forge-provider.py trust  # audit every gate.yaml on the host
```

`scripts/forge-provider.py` re-seals automatically after any change it makes.

---

### Python mutation test discovery

For an ordinary pytest baseline, Forge reconstructs and rechecks supported
root configuration layouts using the project runner version. This does not
independently observe the baseline's effective `config.inipath` or `rootpath`.
An explicit `-c` or `--config-file` must name a regular file in the project root. Pytest 9 discovery checks `pytest.toml`, `.pytest.toml`,
`pytest.ini`, `.pytest.ini`, `pyproject.toml`, `tox.ini`, then `setup.cfg`.
Pytest 8 runners ignore implicit standalone TOML configs and native
`[tool.pytest]` settings. When those discovery contracts differ, Forge freezes
both candidates and checks the project runner's version before and after the
successful baseline (including a stripped-virtualenv retry). Version-sensitive
discovery supports pytest 8 and 9; unavailable, unsupported or changed versions
refuse measurement rather than guessing a mirror config. The same check
protects implicit `.pytest.ini` discovery, which changed in older releases.
Ordinary shared INI-style configurations need no version probe.
For an explicit arbitrary TOML filename, pytest 9.0/9.1 use only the
pyproject-style tables; pytest 9.2 also accepts standalone `[pytest]`
([pytest #14705](https://github.com/pytest-dev/pytest/issues/14705)).
Forge freezes one copy of the explicit file and selects the matching
interpretation with the same before/after launcher probe if these
interpretations differ. For that minor-sensitive case, unsupported newer
minors, prerelease and vendor-specific 9.x versions are refused rather than
rounded to a tested contract. Dedicated `pytest.toml`/`.pytest.toml` and
`pyproject.toml` keep their name-specific semantics, and explicit INI is
unchanged.
Config selectors in inherited `PYTEST_ADDOPTS` are refused; put `-c` on the
trusted test command instead so it cannot override the generated mirror INI.
The Forge interpreter needs `iniconfig` (included with pytest) to read `.ini`
and `.cfg` files, even if the test interpreter is separate.

The generated `pytest.ini` carries discovery paths and patterns, registered
markers, the long parameter name policy, and asyncio mode and loop scopes.
Use relative paths inside the mirror. Project `addopts` are not forwarded;
unsupported options, including selection flags, stop measurement. Put the
selection in the trusted test command. The effective root configuration,
including its absence, precedence choice, and explicit `-c` target, is frozen
before the baseline runs. If the baseline changes its source or bytes,
mutation stops instead of building the mirror from changed settings. Nested
directory configurations are ignored unless positional test arguments would
select one, in which case mutation stops. Only existing path arguments are
inspected; each path's ancestors are checked independently and directory
symlinks are not followed. Option values are not parsed, so an option value
naming an existing file is also checked conservatively. This does not change
the separate controlled execution path or make project settings trusted gate
commands.

### Trusted `test.*` configuration (review time)

During `code-forge review`, the following review-time `test.*` keys are read
by the rule below, so a change cannot apply its own `test.*` edits in its own
review: `command`, `mutation_command`, `timeout_seconds`,
`mutation_baseline_timeout_seconds`, `also_copy`, `mutation_timeout_seconds`,
`mutation_max_children`, `mutation_memory_limit_mb`,
`mutation_skip_globs`/`mutation_include_globs`. This covers L2 mutation
(inline and the CI detached launch), FIXVAL and INDEX/COMMIT admission.
`gate-check` reads the workspace `test.*` keys it executes (`command`,
`timeout_seconds`, `env`, `cwd`, `source_patterns`) and checks command safety
when it runs the command. Top-level `kernel_context` is validated by
`gate-check` and the review kernel-context setup when they read it, not by
`load_gate_config`. `env`, `cwd` and `source_patterns` are simply not listed
among the review-time keys above. `load_gate_config` validates hook-only keys
(`review_policy`, `non_ascii`, `presubmit`) and mutation keys for the
consumers that need them; `gate-check` skips both hook-only and mutation-only
validation, and review-time `test.*` loading skips hook-only validation.
Review-time raw gate loading (`load_trusted_gate_data`)
reads only the requested review keys and does not validate `review_policy`.
`trust` records hash only the `backends` block, so they do not cover `test.*`.

| Situation | gate.yaml used |
|---|---|
| Config root outside the reviewed tree (`--test-config-root DIR` / `FORGE_TEST_CONFIG_ROOT`, must be outside the checkout) | that config root's `.code-forge/gate.yaml`; refused if it is a symlink, has more than one hard link, or the root (or a parent, or its `.code-forge`) is the checkout under another path, such as a bind mount. A bind mount of some other checkout subdirectory onto the root is not detected (that needs mount control) |
| gate.yaml exists at the review baseline commit | the **baseline** copy (`git show <base>:.code-forge/gate.yaml`) |
| `.code-forge` or `.code-forge/gate.yaml` is a symlink or submodule (index, baseline tree or checkout), or its real path is elsewhere | none; refused as an untrusted config |
| gate.yaml tracked but absent at the baseline (first-ever gate.yaml added by the change) | none; refused as a missing config, so nothing from the change runs |
| gate.yaml not tracked by git (gitignored, never added) or no git checkout, **LOCAL** | the checked-out file: your own setup, not part of the diff (an agent editing it in a WORKING review is tracked in #143) |
| same, **CI** | none; refused. CI must track gate.yaml or pass an outside config root, since anything in a CI checkout may come from the change |

**A PR's edit to `test.*` takes effect only once it is on the baseline.**
The PR that changes `test.command` is reviewed with the old command; after it
merges, later reviews use the new one. An invalid baseline gate.yaml is
reported as an invalid config. It never falls back to the reviewed copy.
`mutation_command` defaults to `command` and selects only the tests used for
mutation baseline and execution; `mutation_baseline_timeout_seconds` defaults
to `timeout_seconds` and limits each mutation baseline attempt (FIXVAL keeps
using `timeout_seconds`). `mutation_timeout_seconds` defaults to 600 and
limits the mutation run itself. An explicit `mutation_command` uses the runner
whitelist and shell-metacharacter rules; it is validated when `gate.yaml` is
loaded, before any mutation entry point runs. `test.command` list shape is
checked when `gate.yaml` is loaded, and its runner whitelist and shell
metacharacters are checked when `gate-check` executes it. When the key is
absent, the existing `test.command` runner behavior is kept, with one
config-file guard: values written into the temporary mutmut `setup.cfg`
(including fallback `test.command` arguments and `also_copy`) are rejected
when that file is written if they contain CR or LF. Explicit `mutation_command`
arguments containing CR/LF are rejected earlier when `gate.yaml` is loaded.
These checks are not a sandbox: Python `-c` and test code can execute arbitrary
code, so the configuration must be trusted.

A change that touches `.code-forge/gate.yaml` or `.code-forge` (including a
first-ever gate or a symlink/submodule swap) gets a `GATE_YAML_EDIT_NOT_APPLIED`
advisory: "test.* and mutation globs from this change's gate.yaml were not
applied; other keys: see #141". It is not emitted when the config root is outside the tree.
`mutation-check --head WORKING` still reads the working file.
`mutation-check --head INDEX` uses the `HEAD` copy of the test policy,
or the policy in `FORGE_TEST_CONFIG_ROOT` if configured. It does not accept
an untracked `gate.yaml` from the checkout. It runs the mutation check against
the staged files, including staged tests, in a temporary directory. Submodule
paths are empty directories in this snapshot; their checkout contents are not
copied or fetched. Tests that need those contents must still pass the baseline
check before a commit can proceed.

### Git repository-selection environment

The shared Git helpers in `code_forge.git` ignore inherited
repository-selection environment variables (`GIT_DIR`, `GIT_WORK_TREE`,
`GIT_COMMON_DIR`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`,
`GIT_NAMESPACE`, `GIT_SHALLOW_FILE`) and `GIT_EXTERNAL_DIFF`, while keeping
Git configuration variables (including `GIT_CONFIG_GLOBAL`,
`GIT_CONFIG_NOSYSTEM` and `GIT_CONFIG_COUNT`/`KEY_*`/`VALUE_*`) by contract.
This applies to `write_tree`, `git_output`, `run_git_diff`, `is_git_repo`,
`resolve_git_ref`, `tree_of`, `read_diff_blob`, `git_diff`, `cached_diff`,
`working_tree_diff`, `git_blame` and `repository_root`, so a caller always
acts on the directory it names instead of an external repository selected by
the environment. Direct Git subprocesses across the package (CLI repository
and diff queries, context sources, conventions resolver, e2e evidence/record,
eval helpers, factories restore, fixval, install hooks, L2 snapshot reuse,
ledger, MCP server, mutation guards, staged mutation, and gate-check) use the
same environment; a few modules use a stricter custom environment (for example
`install_hooks` also drops `GIT_CONFIG_COUNT`/`GIT_CONFIG_PARAMETERS`/
`GIT_CONFIG_KEY_*`/`GIT_CONFIG_VALUE_*` injection while keeping
`GIT_CONFIG_GLOBAL`/`GIT_CONFIG_NOSYSTEM`, and some read-only helpers strip all
`GIT_*` variables). `run_git_diff` and the gate-check staged diff pass
`--no-ext-diff --no-textconv` so preserved Git configuration cannot invoke an
external diff driver. Diff and index reads preserve `GIT_INDEX_FILE` for
partial commits; `write_tree` copies the caller's index to a private temporary
file and replaces `GIT_INDEX_FILE` only for the private `write-tree` call.

## Commit review policy

Set `review_policy` at the top level of `.code-forge/gate.yaml`, alongside
the existing `test` section. Omit it to keep the current Forge checks.

```yaml
review_policy: either
test:
  command: [python3, -m, pytest, -q]
```

| Policy | What the generated pre-commit hook does for code changes |
| --- | --- |
| `forge` (default) | Verify Forge receipts and run the usual model review. |
| `six-lens` | Require a valid local record of six independent reviews. Do not call the model. |
| `either` | Try the six-lens record first. If the check fails, require the full `forge` path. |

Inspect the configuration before running `code-forge install-hooks`. The
installer writes the policy into the hook. Editing the YAML alone does not
change an installed hook. Reinstall after a change and run `code-forge doctor`
to check for drift. Linked worktrees normally share hooks, but each needs its
own evidence. To restore the default, remove the setting and reinstall.

The policy does not change the review performed by `code-forge review`, ordinary
`code-forge verify`, or the `review_lenses` prompt option. An invalid policy
still fails full gate configuration loading (`load_gate_config`, used by
`install-hooks` and `doctor`). Review-time `test.*` loading and raw review gate
loading do not consume `review_policy`, so they ignore an invalid value there.
Existing exemptions, text checks,
presubmit commands, staged mutation checks, chained hooks, the test gate and
commit signing settings are unchanged. A failed test does not trigger a
second review route.

### Supply six independent reports

Use this option only where you trust the local review process and the people
who can write to the Git directory. **The record is unsigned.** The checks
detect stale input and inconsistent reports. They cannot authenticate authors,
prove that the reviews were independent, or prevent someone with write access
from replacing both a report and its digest. The review coordinator must
check independence and the actual findings before recording a pass.

1. Freeze the candidate **before** review. Record the full commit ID from
   `git rev-parse HEAD` as `base` and the staged tree ID from `git write-tree`
   as `tree`. Give all six reviewers the same pair. Do not substitute a new
   ID after review. Before the repository has any `HEAD` commit, this route
   cannot be used.
2. Have separate reviewers or independent contexts check correctness (L1),
   structure (L2), safety (L3), impact (L4), redundancy (L5) and tests (L6).
   Resolve findings and retain each final report.
3. Save a UTF-8 JSON file named `code-forge-six-lens.json` directly in the
   directory printed by `git rev-parse --absolute-git-dir`. Use a regular
   file with a single hard link, not a symlink. The complete file must fit
   within 8 MiB. Keep the reports out of the checkout. Do not commit them.
4. Run `code-forge verify --six-lens --head INDEX`. This checks only the local
   record, without contacting a model. `WORKING` and `--required-cycles` are
   not supported here. If `HEAD` or the staged tree changes, review the new
   candidate before submitting another record. Git commands use the candidate
   directory explicitly and ignore `GIT_DIR`, `GIT_WORK_TREE`, `GIT_COMMON_DIR`,
   and other repository-selection environment variables, so an external
   repository cannot be substituted through the environment. For partial
   commits, `GIT_INDEX_FILE` is preserved when locating the caller's index and
   replaced only inside the private temporary index used for `write-tree`.

The top-level JSON object has four fields: `version` (integer `1`), `base`,
`tree` and `lenses`. The `lenses` object must contain exactly `L1` through
`L6`. Each entry contains the following fields:

| Field | Required value |
| --- | --- |
| `reviewer` | Nonempty identifier unique to that review context. |
| `verdict` | The string `pass`. |
| `open` | `{"P0":0,"P1":0,"P2":0,"P3":0}`. Counts are integers, not booleans. |
| `report` | The nonempty, distinct text of the final report, including its original line endings. |
| `sha256` | Lowercase SHA-256 hex digest of the UTF-8 bytes of `report` after JSON decoding. |

Forge compares reviewer IDs and report texts case-sensitively after trimming
leading and trailing whitespace, but computes the digest on the original text. It rejects
duplicate JSON keys and extra fields. For example, a coordinator can build
one entry from an existing report as follows. Supply the actual verdict and
unresolved counts from that review, not a default pass.

```python
import hashlib
from pathlib import Path


def lens_entry(path, reviewer, verdict, open_counts):
    raw = Path(path).read_bytes()
    return {
        "reviewer": reviewer,
        "verdict": verdict,
        "open": open_counts,
        "report": raw.decode("utf-8"),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
```

## Environment Variables

### FORGE_BACKEND

Selects a named backend defined in the `backends:` key of `.code-forge/gate.yaml`.

- **Default**: `session-default` (uses the `claude` CLI with the active
  session model -- no model pin)
- **Precedence**: `--backend` CLI flag > `FORGE_BACKEND` env > `default: true`
  entry in `gate.yaml` > session-default

```bash
export FORGE_BACKEND=claude-api    # use a named API backend
export FORGE_BACKEND=local-claude  # use a named CLI backend
```

If the named backend does not exist in `gate.yaml`, code-forge exits
with an error listing the configured backend names.

Setting `FORGE_BACKEND` to an empty string (`""`) falls through to the
config-file default or session default -- it does not cause an error.

---

### FORGE_L1_GROUP_CONCURRENCY

Grouped API reviews run up to two groups at once by default, with up to
three L1 passes per group. Results are collected in declared group order.
Set `FORGE_L1_GROUP_CONCURRENCY=0` to run groups serially without changing
parallel dispatch of passes within each group. An explicit value enables
group concurrency only if it is `1`, `true`, `yes`, or `on` (case-insensitive).

`FORGE_L1_SERIAL=1` takes precedence and serializes both groups and passes.
CLI backends and single-group reviews do not use cross-group concurrency.
With parallel groups, an already admitted request cannot be recalled if an
earlier group trips a breaker; contending groups may also spend their shared
excerpt-correction allowance in a different order.

### FORGE_L2_SYSTEM_RUNTIME_ROOT

Local `review --l2-clean-round-snapshot-reuse` is off by default. To reuse
native Python mutation evidence across eligible clean rounds in one run, set
`FORGE_L2_SYSTEM_RUNTIME_ROOT` in the invoking host environment to an
operator-prepared, absolute runtime directory outside the reviewed checkout.
It must contain `usr/` and whichever of `bin/`, `sbin/`, `lib/`, and
`lib64/` the selected Python, baseline test command, and tools use. For
example, provision the loader and shared libraries used by the test tools
and the `git` executable if tests invoke Git. Keep this directory stable for
the duration of the review.

The isolated runner mounts only those directories from the prepared root,
plus the bound Python runtimes and reviewed worktree. It does not mount the
live system `/usr`. Forge hashes the admitted runtime file contents and
checks them before reuse. It also re-reads the materialized worktree before
launch and refuses to measure it if its files do not match the bound manifest.
If the root is unset, is unreadable, or cannot be
bound completely, Forge runs normal L2 without writing or using a reuse
entry. A change to the root, a test dependency, or the admitted worktree
invalidates an earlier entry. A cached native measurement is still subject
to the current ledger dispositions on every replay.

The isolated sandbox has an outer wall limit derived from the trusted gate
budget: three baseline runs, the configured mutation timeout (default 600 s),
the default 1800 s idle-host wait, and bounded probe, results, and process
cleanup slack. This only bounds the outer wait; it does not change the inner
baseline, mutation, idle, or results budgets.

### FORGE_L1_SERIAL

Runs the L1 review passes one at a time instead of in parallel. Only `1`,
`true`, `yes` or `on` switch it on, so an unset or unrecognised value changes
nothing; CLI backends are always serial with or without it.

The passes share the invocation audit owner, whose lock wait is bounded, and losing
that lock refuses the whole session's audit rather than the one pass that lost it.
This switch removes that contention and nothing else: the falsify loop is a second
fan-out over the same recorder, and an attempt whose deadline has already passed
still refuses. Serial runs report the sum of the pass durations rather than the
parallel wall clock, and `retry.l1_pass_stagger_s` has no effect on them.

The variable is read from the process environment, so a review launched by a
long-lived parent inherits it: exporting it in a shell that starts the MCP server
serialises every review child that server launches.

```bash
export FORGE_L1_SERIAL=1
```

---

### FORGE_SEM_PARALLEL_IMPACT

Runs up to four `sem impact` queries at once while graph triage ranks changed
entities. When unset, parallel impact queries are on. Set
`FORGE_SEM_PARALLEL_IMPACT=0` to look entities up one at a time. Only `1`,
`true`, `yes` or `on` (case-insensitive, surrounding whitespace ignored) keep
it on; an empty string or an unknown value turns it off.

A failed lookup withholds the whole impact table. In parallel mode Forge stops
submitting queries once it observes a failure and waits for the queries already
started; serial mode stops at the first failed lookup.

```bash
export FORGE_SEM_PARALLEL_IMPACT=0
```

---

### FORGE_SEM_SERIAL_FIRST

Runs the first `sem impact` lookup alone before the remaining queries fan out.
It is off by default and only the literal value `1` enables it. It takes effect
only when parallel impact queries are on and there is more than one target
entity; otherwise the lookup stays on the normal serial path.

```bash
export FORGE_SEM_SERIAL_FIRST=1
```

---

### FORGE_SCOPED_FAULT_DOMAIN

Refines the single audit-unavailable warning into three capture codes:
`capture_not_executed`, `capture_write_uncertain` and
`audit_io_unresolved_process`. Only `1`, `true`, `yes` or `on` switch it on;
unset or unrecognised leaves the vocabulary off, and the default output stays the
one generic line it has always been, byte for byte.

Off is the shipped state, so the switch is the only way to reach the refinement.
While on, the first specific code for a capture is followed by later ones at most
once each, and anything outside the fixed set collapses back to the generic line.

The same switch governs the audit recorder's own release failure. With it on, a
release the process cannot confirm reaches the caller as `cleanup_unresolved` and
stops further audit work on that directory until the process exits: new runs on it
are refused, and so are the capture calls of a recorder that was already running —
its settlement calls can still attempt to end the run and say why, subject to the
trusted-reference and failure conditions below. The stop
belongs to the directory, not to the path string. A verified directory descriptor
is retained after the failed release, keeping that directory's identity alive;
a directory rebuilt at the same path cannot reuse that pinned identity. With the
switch off, the same failure stays `persistence_error`,
keeps its old code and latches nothing, which is what the shipped default does.

The process reserves at most 64 root-reference slots, counting in-progress
reservations and retained failed roots. Aliases of a pinned directory share a
slot. Capacity exhaustion refuses work needing a new slot with `quota_refused`;
it does not evict an old stop or stop a different already-admitted healthy root.
An alias whose slot is still initializing or closing is also refused with
`quota_refused` rather than waiting. Successful temporary references are released. This limit does not bound all
file descriptors or memory used by the process, and OS descriptor allocation
can fail before the slot limit is reached.

If release handling loses its last trustworthy directory reference, new audit
allocation stops across the process until it exits. Settlement is only attempted
with a trustworthy retained reference and still may fail; this is not a promise
that a stopped run can finalize successfully. A forked child refuses new audit
allocation before accessing an inherited registry lock; the parent's state is
unchanged. Inherited pin references are left untouched in the child until exit.
Close-on-exec references do not make fork an independently supported
audit lifecycle. Work already admitted before a stop is not retroactively cancelled.

The run's journal carries `cleanup_unresolved` when the failure lands on a phase
that can still write, and a run records one fault marker, so a run that already
wrote another code keeps that one. Nothing is appended after the terminal event: a
record placed there falls outside the sequence a reader folds. The process that hit
the failure reads the run as incomplete with that record missing, while a fresh
process replaying the durable run still reads `completed`, because the terminal
event was committed and verified before the release failed. A failure while the
root lock is held by another process leaves no record either; the caller still gets
the code.

```bash
export FORGE_SCOPED_FAULT_DOMAIN=1
```

---

### FORGE_OUTLET

Forces the review outlet. Three outlets are available:

- `subprocess` -- spawns a fresh `claude` subprocess for each review pass.
  Requires the `claude` binary in PATH and an authenticated session
  (or a `command` override in gate.yaml -- see "Third-Party API Proxies"
  below).
- `inline` -- Outlet B: runs the merged review skill inside the current
  AI session. No subprocess, no reachability probe.
- `subagent` -- spawns a fresh Agent per pass; works inside the current
  session without a subprocess.

- **Default**: auto-detected based on backend reachability probe.
  Reachable -> `subprocess`. Unreachable -> error (FAIL CLOSED, no silent
  fallback to inline).
- **Precedence**: `--outlet` CLI flag > `FORGE_OUTLET` env > `outlet` field
  in `gate.yaml` > reachability probe.

```bash
export FORGE_OUTLET=subprocess   # always use CLI subprocess
export FORGE_OUTLET=inline       # always use inline (no subprocess)
export FORGE_OUTLET=subagent     # always use subagent
```

When `FORGE_OUTLET=inline`, code-forge never runs the reachability probe.
This is useful when you know the backend is available and want to skip
the probe latency.

> **"Implicit claude -p is disabled" warning**: This warning fires only
> when no backend is explicitly configured and code-forge would fall back
> to the implicit `claude` CLI default. The implicit fallback is disabled
> because it nests a subprocess and bills the main Anthropic account.
> Setting `command: claude` (or a proxy binary path) in a gate.yaml
> `backends` entry is an explicit configuration and does NOT trigger the
> warning. If you see this warning, either add a `backends` section to
> gate.yaml, or set `FORGE_OUTLET=inline` to run review inside the
> current session.

---

### FORGE_LLM_MODEL

Overrides the model used by CLI backends. Has no effect on API backends
(which use the model configured in `gate.yaml` or the API default).

- **Default**: `claude-sonnet-4-6`
- **Applies to**: `type: cli` backends only

```bash
export FORGE_LLM_MODEL=claude-opus-4-5    # use Opus for reviews
export FORGE_LLM_MODEL=claude-sonnet-4-6  # back to default
```

Useful when you want to run reviews with a more capable model without
creating a full `gate.yaml` backends entry.

---

### FORGE_AUTH_TIMEOUT

Sets the timeout (in seconds) for the backend reachability probe.

- **Default**: `20` seconds
- **Maximum**: `120` seconds
- **Precedence**: `FORGE_AUTH_TIMEOUT` env > default (20s)

```bash
export FORGE_AUTH_TIMEOUT=45   # increase for slow networks
export FORGE_AUTH_TIMEOUT=5    # decrease for fast local setups
```

The probe runs `claude auth status --json` (not an inference call -- zero
token cost). Successful results are cached for 5 minutes, so the probe
overhead is incurred at most once per 5-minute window.

Values less than 1 or greater than 120 are rejected with a clear error.

---

### FORGE_LLM_TIMEOUT_S

Sets the timeout (in seconds) for each LLM invocation during review.

- **Precedence**: positive backend `timeout_s` > positive caller-supplied LLM
  timeout > positive `FORGE_LLM_TIMEOUT_S` env > fallback
- **Fallback**: `1800` seconds, capped at `300` seconds for CLI backends or
  `600` seconds for API backends when neither an explicit backend nor caller
  timeout is set
- **Resolved per call** (not frozen at import), so an environment override
  takes effect even when the env var is set after the process starts.

```bash
export FORGE_LLM_TIMEOUT_S=300   # cross-region or reasoning backends
```

An unset, malformed, or non-positive value uses the fallback and backend-type
cap above. Positive `timeout_s` values configured on the backend take priority
over this environment variable and are not limited by the implicit backend-type
cap. This applies to `type: cli` backends too: before #106 a cli backend's
`timeout_s` was silently dropped, so cli calls stayed capped at 300s.
`timeout_s` must be an integer from 0 to 86400 (one day) on every backend
type; `0` or null means not configured. Behavior change: a non-integer value (for example `30.0`,
`"600"` or `true`), which api backends used to accept silently, is now a
config error naming the backend.
This setting bounds each model invocation, not the total MCP CLI run.
For the MCP tools' per-call total-run deadline, see [Review and gate-check
timeout](setup-mcp.md#review-and-gate-check-timeout). `FORGE_AUTH_TIMEOUT`
bounds the separate zero-cost reachability probe.

---

## gate.yaml backends block

The `backends:` key in `.code-forge/gate.yaml` defines named backends.
The file is created by `code-forge init` in the project root under
`.code-forge/gate.yaml`. If the file does not exist, code-forge uses the
session-default backend (the `claude` CLI with the active session model).

Backends are a **dict** keyed by name -- not a list. The key is the backend
name used with `FORGE_BACKEND`.

### File Format

```yaml
backends:
  <backend-name>:
    type: api | cli
    # ... type-specific fields
```

The first entry with `default: true` is used when `FORGE_BACKEND` is not set
and no other override applies. If no entry has `default: true`, the
session-default backend is used.

### API Backend Fields

| Field | Required | Description |
|---|---|---|
| `type` | yes | Must be `"api"` |
| `format` | yes | API format: `"anthropic"`, `"openai"`, or `"vertex"` |
| `base_url` | yes (anthropic/openai) | API base URL (see format-specific notes below) |
| `api_key_env` | yes (anthropic/openai) | Name of the env var that holds the API key |
| `project_id` | yes (vertex) | GCP project ID |
| `region` | no (vertex) | GCP region (default: global) |
| `credentials_path` | no (vertex) | Path to service account JSON key file |
| `model` | no | Model ID (leave empty to use API default) |
| `max_tokens` | no | Output token cap (default: 16384) |
| `max_completion_tokens` | no | Output token cap that takes precedence over `max_tokens` (default: 0, use `max_tokens`) |
| `output_ceiling` | no | Fixed override of the selected output cap (default: 0, no override) |
| `output_token_limit` | no | Known maximum output budget, including retries (default: 0, unknown) |
| `default` | no | If `true`, use this backend when no override is set |

Initial requests keep the selected output cap. When a response hits that cap
(`finish_reason=length`), forge tries to recover in two steps:

1. **Continuation**: send the truncated tail back and ask the model to resume.
   This uses the same cap and has a small retry budget.
2. **Wider retry**: if continuation fails, re-ask for the whole answer with
   twice the cap, up to `output_token_limit`.

The wider retry only happens when `output_token_limit` is set and is larger
than the initial cap. With the default (0, meaning unknown), forge skips the
wider retry entirely -- it will not guess how far a model can go. Set
`output_token_limit` to the model's documented maximum if you want automatic
recovery from truncation.

A positive `output_ceiling` overrides the cap for every request and disables
wider retries, since doubling would just resend the same fixed budget.

Example: a model documented at 128K output tokens, with reviews that sometimes
need more than 64K:

```yaml
backends:
  my-backend:
    type: api
    format: openai
    base_url: "https://api.example.com/v1"
    api_key_env: MY_API_KEY
    model: my-model
    max_tokens: 65536
    output_token_limit: 131072
```

If a review hits 65536, continuation tries to resume at the same cap.
If that fails and `output_token_limit` is set, forge retries once at 131072.
Without `output_token_limit`, continuation still runs, but if it fails the
truncation stands -- there is no wider retry.

**Security note**: Never put an API key directly in `gate.yaml`. Use
`api_key_env` to specify the name of an environment variable, and set
the actual key in your shell or secrets manager. code-forge rejects any
backend entry that contains an `api_key` field.

**base_url format differences**: The `format` field determines how
code-forge constructs the request URL from `base_url`:

- `format: anthropic` -- code-forge appends `/v1/messages` to the
  configured `base_url`. For example, if `base_url` is
  `https://proxy.example.com/anthropic`, the actual request goes to
  `https://proxy.example.com/anthropic/v1/messages`. Do NOT include
  `/v1/messages` in `base_url` for anthropic-format backends.
- `format: openai` -- code-forge appends `/chat/completions` to
  `base_url`. Include the version path but NOT the endpoint
  (e.g. `https://api.openai.com/v1`, not
  `https://api.openai.com/v1/chat/completions`).
- `format: vertex` -- `base_url` is not used; the URL is constructed
  from `project_id` and `region`.

#### Limit physical OpenAI POSTs (opt-in)

Set `openai_post_attempt_limit` to an integer from 1 to 3 on an
`api` backend with `format: openai` to cap physical POST attempts per
model invocation, not per review or across independent invocations.
Omit it or set it to 0 to retain the existing behavior.

The bounded path does not follow redirects. It can retry only an HTTP
503, only with the same URL and request body, and only if attempts remain.
- **With host audit:** The attempt reservation must be recorded before the
  POST. An unreadable or unrecorded 503 response does not authorize another
  POST. A capture failure does not count as a successful audited reply.
- **Without host audit:** The 503 status makes the request eligible for
  retry; Forge reads a bounded diagnostic excerpt but does not require a
  complete body. A short read can still be followed by a retry. If the
  diagnostic read raises an exception, the call does not retry.

This option does not enable host audit or change review policy by itself.

An upgrade does not refresh a repository's existing
`.code-forge/gate.schema.json`. If your editor uses that copy, update only the
schema from the matching Forge package. Do not run `code-forge init --force` for
a schema refresh: it can overwrite your existing `gate.yaml`.

### CLI Backend Fields

| Field | Required | Description |
|---|---|---|
| `type` | yes | Must be `"cli"` |
| `model` | no | Model to pass to the CLI (empty = session default) |
| `command` | no | CLI binary name or path (default: `"claude"`) |
| `max_tokens` | no | Output token cap (default: 16384) |
| `default` | no | If `true`, use this backend when no override is set |

### Third-Party API Proxies

code-forge supports third-party LLM providers and proxy services through
two patterns:

**CLI outlet with a proxy binary** (`type: cli`): Replace the default
`claude` binary with a proxy that accepts the same stdin/stdout contract.
Set `command` to the path of your proxy binary:

```yaml
backends:
  my-proxy:
    type: cli
    command: /usr/local/bin/my-llm-proxy
```

The proxy binary must accept the same arguments and produce the same
output format as `claude -p`. No API key is needed in gate.yaml -- the
proxy handles its own authentication.

**CLI prompt contract.** code-forge runs one of two command shapes:

- `<command> -p <prompt> [--model M] --output-format json` (prompt as an argument)
- `<command> -p [--model M] --output-format json` with the whole prompt
  written to **stdin** and no prompt argument (for the default `claude`
  binary, `--input-format text` is added; the claude CLI reference lists it
  as the print-mode input format option)

One command-line argument is limited by the OS: 131072 bytes on Linux
(`MAX_ARG_STRLEN`; it fails with `Argument list too long`), and the whole
command line is limited to 32767 characters on Windows. A review prompt
embeds the post-image of each changed file, so one large changed file is
enough to cross the limit (#108). code-forge passes prompts as an argument
up to 65536 bytes (16384 on Windows). Choose the behavior above that with
`prompt_via`:

```yaml
backends:
  my-proxy:
    type: cli
    command: /usr/local/bin/my-llm-proxy
    prompt_via: stdin   # auto (default) | argv | stdin
```

- `auto` (default): small prompts go as an argument. Larger prompts go on
  stdin **only for the `claude` binary**. For any other `command`, a larger
  prompt fails with an error asking you to set `prompt_via: stdin`.
  code-forge never launches a custom proxy without the prompt.
- `stdin`: always send the prompt on stdin. Use this for a proxy that reads
  the prompt from stdin when `-p` has no prompt argument.
- `argv`: always pass the prompt as an argument. Large prompts then fail at
  the OS limit.

`prompt_via` is only valid on `type: cli` backends.

Notes:

- Auto-stdin recognizes the binary names `claude`, `claude.exe` and
  `claude.cmd`. A wrapper such as `npx claude`, or a renamed script, is not
  recognized; set `prompt_via: stdin` for it.
- On Windows a `.cmd`/`.bat` command runs through `cmd.exe`, whose command
  line limit is 8191 characters, so the argument threshold there is 4096 bytes.
- Known limitation (Windows): argument quoting can grow a prompt full of
  quotes or backslashes up to about 2x. In rare cases a prompt under the
  threshold can still exceed the command-line limit. Use `prompt_via: stdin`
  if you hit it.
- `prompt_via: null` means the default (`auto`), like other optional
  backend fields.

**Behavior note (#108).** Before this change, every prompt under 1 MB was
passed as an argument, and anything over ~128 KB failed on Linux. Custom
`type: cli` proxies now get a clear error for prompts over the threshold
until they opt in with `prompt_via: stdin`. Smaller prompts are unchanged.

**API outlet with a proxy URL** (`type: api`): Point `base_url` at a
proxy server that implements the OpenAI or Anthropic API format:

```yaml
backends:
  proxy-api:
    type: api
    format: openai
    base_url: https://my-proxy.example.com/v1
    api_key_env: MY_PROXY_API_KEY
```

A gateway that caches temperature-0 responses (OmniRoute's semantic
cache is on by default) will replay every LOCAL round after the first.
Forge's OpenAI-format invoker sends `temperature: 0`, which is exactly
the cache gate. Disable it per request:

```yaml
backends:
  omniroute:
    type: api
    format: openai
    base_url: https://192.168.100.10:20128/v1
    api_key_env: OMNIROUTE_API_KEY
    model: your-combo-name
    headers:
      x-omniroute-no-cache: "true"
      x-omniroute-no-memory: "1"
      x-omniroute-compression: "off"
```

`max_tokens: 65536` belongs on the same backend. Omni's thinking
models spend the first part of the budget on hidden reasoning; a
smaller cap returns an empty or truncated JSON envelope and forge
parses zero findings.

Without `x-omniroute-no-cache: "true"`, identical L1 and falsify
prompts come back as cache hits. LOCAL cannot converge or HOLD; it
walks toward `max_total_rounds`. The other two headers keep the
gateway from compressing the review prompt or injecting memory
into it. Startup warns when the resolved backend URL looks like
OmniRoute and the no-cache header is missing.

The proxy must return responses in the format specified by `format`.
Authentication is handled via `api_key_env` -- the env var holds whatever
token or key your proxy expects.

This covers hosted routers such as OpenRouter, Together, or a self-hosted
LiteLLM / one-api gateway: point `base_url` at the router, set `format` to
the API it speaks (`openai` for OpenRouter), and put the router's key in
`api_key_env`. See the OpenRouter example below.

> **Note**: The "authenticated session" mentioned in the `subprocess`
> outlet description refers to the default `claude` CLI using the user's
> own Anthropic account. Third-party proxies use their own authentication
> via `api_key_env` (for API outlets) or internal credentials (for CLI
> proxy binaries).

### Example: Anthropic API

```yaml
backends:
  claude-api:
    type: api
    format: anthropic
    base_url: https://api.anthropic.com
    api_key_env: ANTHROPIC_API_KEY
    model: claude-opus-4-5
    default: true
```

Set the key in your shell before running code-forge:

```bash
export ANTHROPIC_API_KEY=sk-ant-api03-XXXXXXXXXXXXXXXXXXXXXXXXXXXX
```

### Example: OpenAI-Compatible API

```yaml
backends:
  openai-compatible:
    type: api
    format: openai
    base_url: https://api.openai.com/v1
    api_key_env: OPENAI_API_KEY
```

```bash
export OPENAI_API_KEY=sk-XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX
```

### Example: OpenRouter (or any OpenAI-compatible router)

OpenRouter speaks the OpenAI API, so it is a plain `format: openai` backend
with the router's URL and a prefixed model id. The same shape works for
Together, DeepInfra, or a self-hosted LiteLLM / one-api gateway -- only the
`base_url`, `model`, and `api_key_env` change.

```yaml
backends:
  openrouter:
    type: api
    format: openai
    base_url: https://openrouter.ai/api/v1
    api_key_env: OPENROUTER_API_KEY
    model: anthropic/claude-sonnet-4.6
    default: true
```

```bash
export OPENROUTER_API_KEY=YOUR_API_KEY_HERE
```

code-forge sends only `Authorization: Bearer <key>` and `Content-Type`; it
does not send OpenRouter's optional `HTTP-Referer` / `X-Title` ranking
headers, which are not required for reviews.

### Example: Local Claude CLI (pinned model)

```yaml
backends:
  local-claude:
    type: cli
    model: claude-opus-4-5
    command: claude
```

No API key needed -- this uses your existing `claude auth` session, so it is
also the simplest way to review with an account-authenticated model (a
subscription / Pro login rather than an API key).

If you normally drive `claude` through a shell wrapper that scrubs the
environment to pin a specific account (for example a function that `unset`s
`ANTHROPIC_BASE_URL` / `ANTHROPIC_API_KEY` / `CLAUDE_CODE_USE_VERTEX` before
exec), two things matter: point `command` at the `claude` **binary** (a shell
function or alias is not resolvable by `which`), and start the code-forge / MCP
process with the same scrubbed environment -- the spawned `claude` inherits
code-forge's environment, so a stray `ANTHROPIC_BASE_URL` would send it to the
wrong endpoint.

### Example: Account-authenticated tools via a local bridge

Some assistants log in with OAuth / a subscription session rather than an API
key, and their CLIs do not speak code-forge's CLI contract
(`-p <prompt> --output-format json`, or the prompt on stdin with `prompt_via: stdin`), so they cannot be a `type: cli` backend
directly. The portable way to review with them is a local bridge: run a small
proxy that holds the tool's authenticated session and exposes an OpenAI- or
Anthropic-compatible endpoint on `localhost`. code-forge then consumes it as an
ordinary API backend -- the same shape as the OpenRouter example, just pointed
at the bridge:

```yaml
backends:
  via-bridge:
    type: api
    format: openai           # or anthropic -- whichever the bridge speaks
    base_url: http://localhost:8080/v1
    api_key_env: BRIDGE_KEY   # most bridges ignore the key; set any value
    model: <the model id the bridge exposes>
```

```bash
export BRIDGE_KEY=unused
```

You provide and run the bridge process; code-forge does not ship one. From
code-forge's side it is a plain HTTP backend, so no special support is needed --
if the bridge speaks the OpenAI or Anthropic API, it works.

### Example: Multi-Backend Setup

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

With this config:
- Default: `claude-api` (API call with Anthropic key)
- `FORGE_BACKEND=openai-compatible`: use OpenAI API
- `FORGE_BACKEND=local-claude`: use local claude CLI with Opus

### gate.schema.json

`code-forge init` writes `gate.schema.json` alongside `gate.yaml` in the
`.code-forge/` directory. The schema file enables IDE tooling that reads
yaml-language-server directives. VS Code and Cursor honor the `$schema`
directive automatically; PyCharm ignores it and requires manual schema
registration via Settings -> Languages -> JSON Schema Mappings.

---

## Kernel observations

`kernel_context` adds bounded observations from changed patch lines and one
explicitly named configuration file. It is off by default. It does not run
Kconfig, merge fragments, preprocess device trees, or infer effective build
configuration.

```yaml
kernel_context:
  enabled: true
  defconfig: arch/arm64/configs/defconfig
  max_rows: 40
  max_chars: 4000
```

Only single-repository CLI subprocess review supports this source. Enabled
requests reject non-empty `siblings` and inline/subagent outlets.
MCP subprocess delegates to the CLI. Disabled requests keep existing dispatch.

Run `code-forge trust` after enabling the source or changing its path. File-read
authorization is independent of backend trust and binds the enabled flag,
normalized relative path, and real workspace root. Another workspace cannot
reuse it through a shared `gate.yaml` symlink. Budget changes do not require
renewed authorization. `trust --revoke` removes the whole authorization entry.
A repository containing only a valid `kernel_context` section can be approved;
user-level backends do not need to be copied into the repository.

Review uses trust-filtered repository configuration: an untrusted section is
inactive. `gate-check` validates the raw file instead, so it reports malformed
sections even before trust is granted. A valid but unapproved enabled section
produces an authorization warning in `gate-check`; it does not read the file.

Paths must stay below the workspace root and contain no `..` component. Only
regular files are read. Symlinks and unsupported safe-open platforms produce an
unknown diagnostic, not a fallback read. Files must be UTF-8 and at most 1 MiB.
No configuration candidate means no file read. `max_rows` accepts integers
1..200; `max_chars` accepts integers 512..32000. Booleans are not valid budgets,
and unknown keys are errors.

Values are declarations, never effective configuration. Duplicate or malformed
declarations are unknown. Changed guards, device-tree lines, and binding
fragments retain old/new positions. One cached source instance supplies grouped
review. Diagnostic rows take priority when budgets run out; warnings report
omissions. No additional review pass is added.

The source footer identifies its own read bytes by SHA-256. It does **not**
authenticate the existing diff, post-image, or complete prompt. Those older
channels can contain neighboring declarations or content from another read
time. Check both the old channels and this fragment against the selected
backend's data policy before authorizing a request.

## Retry

API backends retry transient failures. Omit the block
to keep the built-in defaults (5 attempts, 2 s initial delay, socket
timeouts not retried).

The same `retry:` mapping is valid in both files:

- `~/.config/code-forge/config.yaml` (host default)
- `.code-forge/gate.yaml` (project override)

On a key collision the project value wins; the user file fills keys the
project does not set. A malformed `retry` block is ignored and the
review still runs with defaults -- a bad config must not take a review
down.

```yaml
retry:
  max_attempts: 5
  initial_delay_s: 2.0
  retry_timeout: false
```

### Fields

| Field | Type | Range | Default | Meaning |
|---|---|---|---|---|
| `max_attempts` | int | 1..10 | 5 | Attempts per call, including the first. |
| `initial_delay_s` | number | 0.1..30 | 2 | Delay before the first retry. Each later wait doubles, capped at 60 s, plus 0-0.5 s jitter. A `Retry-After` header, if present, is the floor. |
| `retry_timeout` | bool | -- | `false` | When `true`, a socket `TimeoutError` is retried like 429/503. Leave `false` unless the backend flakes by hanging: a hung call at `timeout_s` (often 1800-2400) times five stalls a review. |

Unknown keys are kept (forward-compatible) but ignored.

### What is retried

HTTP API (`type: api`): status 429, 500, 502, 503, 504; a 200 body that
is not JSON; an SSE stream where a JSON body was expected; empty or
non-JSON model content. Vendor body codes that the gateway maps as
retryable (rate-limit / overload) also retry.

Not retried: HTTP 4xx other than 429; missing credentials; truncated
output (`stopReason=maxTokens`); Copilot CLI stub models
(`copilotcli/...`); `type: cli` backends (they are not HTTP). Socket
timeouts stay unretriable unless `retry_timeout: true`.

### Malformed model JSON

API backends can request one fresh
answer after a model JSON syntax error. The original decoder and extraction
rules run first. Correction is eligible only when the stripped body starts
with `{` or `[`, is at most 1,048,576 Python characters, and the existing
end-of-input check does not classify it as truncated. Prose, empty bodies,
and broken transport envelopes do not enter this correction path.

Correction consumes the next remaining `max_attempts` slot. With
`max_attempts: 1`, or after the final attempt, there is no correction request.
The backend, timeout, and output limit stay unchanged. The new prompt contains
the original task and error coordinates, not the malformed response. Forge
does not repair quotes, escapes, or source excerpts locally.

A correction failure ends the current invocation, including an empty reply,
network error, timeout, or truncation. It cannot start another correction,
continuation, or output-budget expansion. Initial truncation recovery and
caller-level backend fallback keep their existing behavior. On success, the
API result includes the known usage from both responses. A valid correction still needs the usual schema and evidence checks.
Command-line (`type: cli`) backends do not launch a second process for this
correction.

### Logs

Each retry writes one flushed line to stderr so MCP `forge_job_status`
and CI logs see it while the wait is still in progress:

```
[forge] t+12.3s retrying review-default (2/5, waiting 2.1s) after <cause>
[forge] t+45.0s retry failed review-default after 5 attempts: <cause>
```

The name is the backend name.
`<cause>` is the exception text, collapsed to one line and capped at
400 characters. The delay is printed *before* the sleep: the gap
between two lines is the sleep plus the next attempt, not the duration
of the failed call.

---

## Authentication

### CLI Backends (type: cli)

Authentication is handled by the `claude` CLI. Two options:

**Option 1: claude auth login** (recommended for interactive use)

```bash
claude auth login
```

code-forge verifies authentication by running `claude auth status --json`.
This is not an inference call -- it has zero token cost.

**Option 2: ANTHROPIC_API_KEY env var**

If `ANTHROPIC_API_KEY` is set, the `claude` CLI uses it automatically.
No `claude auth login` needed.

```bash
export ANTHROPIC_API_KEY=sk-ant-api03-XXXXXXXXXXXXXXXXXXXXXXXXXXXX
```

### API Backends (type: api)

Set the env var named by `api_key_env` in your shell:

```bash
# For a backend with api_key_env: ANTHROPIC_API_KEY
export ANTHROPIC_API_KEY=sk-ant-api03-XXXXXXXXXXXXXXXXXXXXXXXXXXXX

# For a backend with api_key_env: OPENAI_API_KEY
export OPENAI_API_KEY=sk-XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX
```

The reachability probe for API backends checks only that the env var is
set (non-empty). It does not make a network request or validate the key.
A set but invalid key will fail at review time, not at probe time.

### Increasing Probe Timeout

If the reachability probe times out (especially on slow networks or when
the `claude` binary is slow to start):

```bash
export FORGE_AUTH_TIMEOUT=60   # wait up to 60 seconds
```

---

## Model Selection

code-forge's review pipeline sends multiple LLM prompts per review run.
Each of the 3 review passes (qodo, expert, adversarial) sends the full
diff plus review context to the backend, and the pipeline runs multiple
rounds until convergence. A typical review run produces 9 or more LLM
calls, each containing the full diff.

Reasoning models (claude-opus-4-5, claude-sonnet-4-6 with extended
thinking, mimo-pro, deepseek-reasoner) add substantial thinking overhead
per call. Multiplied across 9+ passes, this overhead dominates total
review time and cost.

**Recommendation**: Use a fast non-reasoning model as the primary review
backend. Reserve reasoning models for single-pass deep analysis or
targeted falsification of specific findings.

| Category | Models | Multi-pass review | Single-pass analysis |
|---|---|---|---|
| Fast (recommended for review) | haiku, mimo, deepseek-chat, glm-4 | Good | Adequate |
| Balanced | claude-sonnet-4-6, gpt-4o | Acceptable | Good |
| Reasoning (use sparingly) | claude-opus-4-5, mimo-pro, deepseek-reasoner | Slow and expensive | Best depth |

For cross-region backends (e.g. CN-hosted APIs accessed from outside
China), also raise `FORGE_LLM_TIMEOUT_S` to account for network latency
(300-600 seconds is typical).

---

## Mutation scope: `test.mutation_skip_globs` / `test.mutation_include_globs`

These globs decide which changed files are *not* mutated (skip) and which are
mutated despite a skip match (include wins).

**Where they are read from (#134, #140).** The globs follow exactly the same
rule as every other `test.*` key; see "Trusted `test.*` configuration" above:

- When the gate config root is outside the reviewed tree
  (`--test-config-root` / `FORGE_TEST_CONFIG_ROOT`), that config's globs are used.
- Otherwise (the normal CLI case: you run `code-forge review` in the reviewed
  worktree), the globs come from the **review baseline revision**, i.e.
  `git show <baseline>:.code-forge/gate.yaml`.
- A gate.yaml that git does not track at all (gitignored) is used as-is in
  LOCAL mode, the same file that supplies `test.command`; CI refuses it
  (defaults plus an infra note).
- No trusted gate.yaml (none anywhere, or a first-ever one added by the change
  itself): the built-in defaults below.
- A trusted gate.yaml that is unreadable or invalid: the built-in defaults,
  plus an `L2: mutation globs: ...` infra note so the fallback is visible.

So **a change to these globs takes effect only in reviews whose baseline
already contains it.** A PR that adds its own files to `mutation_skip_globs`
still has those files mutated in its own review.

**Defaults (#135).** Test code is identified by directory, not file name:

```yaml
- "tests/**"
- "**/tests/**"
- "**/conftest.py"
```

Behaviour change: root-level `test_*.py` / `*_test.py` files, in-package
modules such as `pkg/test_helpers.py`, and anything under a singular `test/`
directory are now treated as production code. They are mutated, and a diff
made only of them is not "tests-only". To opt out, list them in
`mutation_skip_globs` and land that on the baseline first, e.g.:

```yaml
test:
  mutation_skip_globs: ["tests/**", "**/tests/**", "**/conftest.py", "test/**", "test_*.py"]
```

## Backend Troubleshooting

Common backend errors and their solutions:

| Symptom | Likely Cause | Fix |
|---|---|---|
| L1 pass always times out | Backend too slow or unreachable | Raise `FORGE_LLM_TIMEOUT_S` (e.g. 300 for cross-region) or switch to a faster model |
| "unexpected response structure" | Backend returned non-JSON or truncated response | Check `max_tokens` setting in gate.yaml -- ensure it is at least 16384. Reasoning models need higher limits |
| "Implicit \`claude -p\` is disabled" | No backend configured; implicit fallback refused | Add a `backends` section to gate.yaml, or set `FORGE_OUTLET=inline` |
| "LLM subprocess failed" | CLI binary not found or crashed | Verify the `command` path exists and is executable (`which claude` or `which <proxy>`) |
| "schema validation failed" | Backend returned valid JSON but wrong structure | Verify the backend supports the API format specified by `format` in gate.yaml |
| Exit 6 with "stopped: mutation workspace needs manual recovery … orphan mutation container has no completed ownership record: `<path>`" | A `.code-forge/mutation-empty-config` or `mutation-empty-mirror` folder was left behind with no ownership record (e.g. a run's `mutation-owner.lock` was removed). This is not an LLM timeout | Make sure no code-forge run is active on this worktree, then move the named folder aside (with its stale `mutation-owner.lock`, if any) and retry. forge never deletes it automatically |
| "lock busy" | Another code-forge process is running on this project | Wait for it to finish, or check for stuck processes (`ps aux \| grep code-forge`) |
| Exit code 6 (TIMEOUT) | 5 consecutive L1 timeouts tripped the circuit breaker | The backend cannot keep up. Reduce diff size, raise `FORGE_LLM_TIMEOUT_S`, or switch to a faster (non-reasoning) backend |

Exit code 6 is distinct from exit code 1 (review found unfixed issues).
The circuit breaker trips after 5 consecutive L1 timeouts to prevent
the review from running indefinitely on an unreachable or overloaded
backend. The counter resets on any successful L1 call, so transient
single-request timeouts do not trip the breaker.

---

## Canary (inline outlet)

An opt-in objective laziness check for the inline review outlet. When
enabled, forge plants semantic defects into an isolated copy of the diff
and gates on how many the reviewer catches. A rubber-stamp reviewer that
returns empty findings is detected and flagged UNRELIABLE (exit 7).

### gate.yaml canary: block

Add a `canary:` block to `.code-forge/gate.yaml`:

```yaml
canary:
  enabled: true              # bool -- required for opt-in
  n: 5                       # int, 3..5 -- canaries to plant per review
  threshold_ratio: 0.6       # float, >0.0..1.0 -- catch ratio to pass
```

### Field descriptions

| Field | Type | Range | Default | Description |
|---|---|---|---|---|
| `enabled` | bool | -- | -- | Activates the canary check. Equivalent to passing `--canary` on the CLI. Required for opt-in. |
| `n` | int | 3..5 | 5 | Number of canary mutations to plant. |
| `threshold_ratio` | float | >0.0..1.0 | 0.6 | Minimum fraction of canaries the reviewer must catch. The actual threshold is `ceil(threshold_ratio * n)` (e.g. 0.6 * 5 = 3). A value of 0.0 is rejected because it would produce a threshold of 0, which is meaningless. |

### Behavior

- With no opt-in (no `--canary` flag, no `canary:` block, or
  `canary.enabled: false`), the inline outlet is unchanged -- it returns
  `DELEGATED` (exit 5) as before.
- When fewer than 2 verified canaries can be generated, the check is
  skipped with a notice (graceful degradation, not a hard failure).
- If the canary dispatch fails (LLM timeout, network error), the check
  degrades to `DELEGATED` -- it never crashes the review.
- The canary result never alters outlet or model selection (D-16).
- Planted defects are never written to the working tree or git history.
  They exist only in the isolated review copy passed to the fresh-context
  reviewer.
- Currently Python diffs only; non-Python diffs skip the canary with a
  notice.

### CLI alternative

The `--canary` flag on `code-forge review` achieves the same opt-in with
default `n=5` and `threshold_ratio=0.6`, without requiring a gate.yaml
`canary:` block.

---

## Post-review test assertion timing

Set `FORGE_TEST_ASSERTION_METRICS=1` on a normal review to append one
`test-assertion-metrics` JSON event to the stderr progress stream when the
advisory phase completes or is explicitly skipped. It is off by default.

The event carries `schema: 1`, the existing assertion status, count and
optional stage/reason, and monotonic `elapsed_ms` for an entered phase.
If no Git diff or the outlet prevents entering the phase, `elapsed_ms`
is `null`, not a measured zero. A fatal interruption uses the existing
interruption diagnostic and does not emit a completed timing event.
Runs that never reach this decision emit no event; don't count them as skips.

The metric does not change requests, findings, verdicts, stdout, or
receipts. The elapsed time covers the whole advisory phase, not just the
model call.

## Related Documentation

- [VS Code setup](setup-vscode.md) -- setting env vars in VS Code terminal
- [Cursor setup](setup-cursor.md) -- setting env vars in Cursor terminal
- [PyCharm setup](setup-pycharm.md) -- setting env vars in PyCharm
- [README Backend configuration](../README.md#backend-configuration) -- quick reference
- [Retry](#retry) -- HTTP retry block
