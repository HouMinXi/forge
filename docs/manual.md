# code-forge Manual (English / 中文)

A task-oriented walkthrough: install, configure a backend, trust it, run a
review, and read the result. For the exhaustive field-by-field reference, see
[configuration.md](configuration.md); this manual shows the path end to end.

面向操作的手册:安装、配置 backend、信任它、跑一次 review、读懂结果。逐字段的
详尽参考见 [configuration.md](configuration.md);本手册讲的是从头到尾的完整路径。

---

## 1. What forge does / forge 是做什么的

forge runs a code change through repeated review cycles until zero defects
remain, then gates the commit. A green verdict is either earned (three
consecutive clean cycles) or it honestly declares what it did not verify.

forge 把一段代码改动反复过 review 直到无缺陷,再卡住 commit。绿灯要么是挣来的
(连续三轮干净),要么诚实声明哪些没验证。

**The single most important fact:** where the review actually runs depends on
the *outlet* (see section 6). An armed external backend (subprocess outlet)
produces real, un-fakeable receipts. The inline outlet runs inside your AI
session and returns `DELEGATED` -- it is honest narration, not an enforced gate.

**最重要的一点:** review 究竟在哪跑,取决于 *outlet*(见第 6 节)。武装了外部
backend(subprocess outlet)才会产出真实、不可伪造的 receipt。inline outlet 在你
的 AI 会话里跑、返回 `DELEGATED`,那是诚实自述,不是被强制的门。

---

## 2. Quickstart / 快速上手

```bash
pip install code-review-forge          # PyPI package name (CLI stays code-forge)
cd /path/to/your/repo
code-forge init                        # writes .code-forge/gate.yaml + gate.schema.json
# edit .code-forge/gate.yaml: add a backend (section 3)
export ANTHROPIC_API_KEY=sk-ant-...    # or the key your backend names
code-forge trust                       # trust this repo's gate.yaml (section 4)
git worktree add .worktrees/work -b my-feature   # forge refuses to run in the main tree (section 5)
cd .worktrees/work
# ... make your change ...
code-forge review                      # review uncommitted changes (section 6-7)
```

The PyPI package is `code-review-forge`; the command is `code-forge`.

PyPI 包名是 `code-review-forge`;命令行是 `code-forge`。

---

## 3. Configure a backend / 配置 backend

`code-forge init` creates `.code-forge/gate.yaml`. Add a `backends:` block (a
dict keyed by name). `type: api` calls an HTTP endpoint; `type: cli` shells out
to the `claude` binary. Mark one entry `default: true`.

`code-forge init` 会建 `.code-forge/gate.yaml`。加一个 `backends:` 块(按名字索引
的字典)。`type: api` 走 HTTP;`type: cli` 调本机 `claude`。给一个条目标
`default: true`。

**Never put a key in gate.yaml.** Use `api_key_env` to name an env var and
export the key in your shell. forge rejects any entry containing `api_key`.

**绝不要把 key 写进 gate.yaml。** 用 `api_key_env` 指定环境变量名,在 shell 里
export。带 `api_key` 字段的条目会被 forge 拒绝。

### Anthropic API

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

### CN models (cross-Pacific; chosen for price) / 国产模型(跨太平洋,按价格选)

```yaml
backends:
  mimo-pro:
    type: api
    format: anthropic
    base_url: https://token-plan-cn.xiaomimimo.com/anthropic
    api_key_env: MIMO_PRO_API_KEY
    model: mimo-v2.5-pro
    max_tokens: 16384      # mimo-pro truncates its text block at lower caps; keep 16384
    default: true

  deepseek:
    type: api
    format: openai
    base_url: https://api.deepseek.com/v1
    api_key_env: DEEPSEEK_API_KEY
    model: deepseek-v4-flash
```

Export the key the backend names before running forge:

跑 forge 前先 export 对应的 key:

```bash
export MIMO_PRO_API_KEY=$(pass show api/mimo-pro)
export DEEPSEEK_API_KEY=$(pass show api/deepseek)
```

A practical note on CN backends: deepseek is fast and finds real bugs in the
first one or two rounds, but on a small, already-clean diff it tends not to
converge -- it keeps producing false positives. Run a round or two, then stop;
do not chase a clean verdict from it on a tiny change. mimo-pro is higher
precision. Both are cross-Pacific, so keep timeouts generous (section 8).

国产 backend 的实战经验:deepseek 快、前一两轮能找到真 bug,但在小而干净的 diff
上往往不收敛——会一直刷假阳。跑一两轮就停,别在小改动上追它的干净绿灯。mimo-pro
精度更高。两者都跨太平洋,超时要给宽(见第 8 节)。

Full field reference (vertex, cli, max_tokens, all formats): see
[configuration.md](configuration.md#gateyaml-backends-block).

完整字段参考(vertex、cli、max_tokens、所有 format):见
[configuration.md](configuration.md#gateyaml-backends-block)。

---

## 4. Trust the config / 信任配置

A `gate.yaml` that ships inside a repo is **untrusted by default** -- a hostile
repo could point `base_url` at an attacker endpoint and name a real env var in
`api_key_env` to exfiltrate your key. So forge will not use repo-supplied
backends until you trust the repo.

仓库里自带的 `gate.yaml` **默认不被信任**——恶意仓库可能把 `base_url` 指向攻击者
端点、用 `api_key_env` 点名一个真实环境变量来窃取你的 key。所以在你信任该仓库
之前,forge 不会用仓库提供的 backend。

```bash
code-forge trust            # list the dangerous fields, then trust THIS repo
code-forge trust --status   # read-only: is this repo trusted?
code-forge trust --revoke   # undo
```

Trust is recorded per worktree path. Review the listed dangerous fields
(`api_key_env`, `base_url`) before you confirm.

信任按 worktree 路径记录。确认前先看清列出的危险字段(`api_key_env`、`base_url`)。

---

## 5. The worktree requirement / worktree 要求

`code-forge review` refuses to run in a repository's main working tree. Create a
linked worktree and run from there. This keeps review (and any fix commits) off
your primary checkout.

`code-forge review` 拒绝在仓库主工作树里运行。建一个 linked worktree、在里面跑。
这样 review(以及任何修复 commit)都不会落在你的主 checkout 上。

```bash
git worktree add .worktrees/work -b my-feature
cd .worktrees/work
```

If you see `must run inside a linked git worktree`, this is why.

看到 `must run inside a linked git worktree` 就是这个原因。

---

## 6. How forge picks the outlet / forge 怎么选 outlet

The *outlet* decides where review runs. Resolution order (first match wins):

*outlet* 决定 review 在哪跑。解析顺序(先命中先用):

1. `--outlet` CLI flag
2. `FORGE_OUTLET` env var
3. `outlet:` field in gate.yaml
4. **zero-config guard:** if no backend is configured at all, forge errors out
   (it will not silently fall back to a fake gate)
5. **reachability probe:** backend reachable -> `subprocess`; unreachable ->
   error (FAIL CLOSED, never a silent fallback to inline)

| Outlet | Where review runs | Receipts? |
|---|---|---|
| `subprocess` | a fresh `claude` subprocess per pass (real StateMachine) | yes, real |
| `subagent` | a fresh Agent per pass, inside the session | yes |
| `inline` | the merged skill, inside your current AI session | no -- returns `DELEGATED` |

`inline` and `subagent` are reached **only** by explicit override (flag / env /
gate.yaml). The default path, when a backend is armed and reachable, is
`subprocess` -- the one that produces un-fakeable receipts.

`inline` 和 `subagent` **只能**通过显式 override(flag / env / gate.yaml)选到。
默认路径——当 backend 已武装且可达——是 `subprocess`,也就是产出不可伪造 receipt
的那个。

**Why this matters:** if you only configure an LLM in your editor and let the
skill narrate the review (inline), forge returns `DELEGATED`, not an enforced
PASS. To get a real gate, arm an external backend so review resolves to
`subprocess`.

**为什么重要:** 如果你只在编辑器里配了个 LLM、让 skill 自述 review(inline),
forge 返回的是 `DELEGATED`,不是被强制的 PASS。要拿到真门,就武装一个外部
backend,让 review 解析到 `subprocess`。

---

## 7. Run a review / 跑一次 review

```bash
code-forge review                 # review uncommitted changes (staged + unstaged)
code-forge review --committed     # review the last commit only (HEAD~1..HEAD)
code-forge review --whole-file PATH   # review an entire file (no diff needed)
```

forge runs the three-cycle static review (qodo / expert / adversarial passes),
then the dynamic gates (R1 tests, R2 mutation, R3 e2e) where applicable, and
prints a verdict.

forge 跑三轮静态 review(qodo / expert / adversarial 三道 pass),再跑动态门
(R1 测试、R2 变异、R3 e2e,适用时),然后打印 verdict。

### Partial private invocation recording / 部分调用的私有记录

For a normal, ungrouped diff review using the subprocess outlet and an OpenAI
API backend, raw response recording is on by default for L1 passes and their
RealFalsifier calls. Streaming responses retain their received reasoning fields
as well as answer text. Recording uses the existing bounded private local
store. Recording failures warn and continue; truncation or incomplete storage
is not reported as complete. Repeated rounds and HOLD resumes share the same
captured diff and recording lifecycle.

This is **not whole-review coverage**. Contract summaries, runtime/daemon
advisories, assertion review, grouped/files-only/cross-repository/subagent paths,
CLI backends and other API formats remain outside this ordinary integration.
Their review behavior is unchanged. Ordinary `--audit-strict` is still rejected;
that option currently supports only the inline canary OpenAI path. Existing
rejected-response receipt artifacts are not moved into this new store.

普通 subprocess 入口使用 OpenAI API、审查未分组的 diff 时，L1 三道 pass 及其
RealFalsifier 调用默认记录收到的原始响应，流式响应中的 reasoning 字段也会保留。
记录使用有界的本地私有存储，失败会警告并继续审查；截断或不完整记录不会被标为完整。
多轮及 HOLD 恢复共用同一份已取得的 diff 和记录生命周期。

这**不是整个 review 的完整记录**。合同摘要、runtime/daemon 建议、断言审查、
分组、仅文件、跨仓库、subagent、CLI backend 和其他 API 格式尚未接入这条普通路径，
原有审查功能保持不变。普通入口仍拒绝 `--audit-strict`；目前该选项只支持 inline
canary 的 OpenAI 路径。已有的拒绝响应 receipt 产物不会迁移到新存储。

---

## 8. Read the result / 读懂结果

**Verdict and exit code / verdict 与退出码:**

| Verdict | Exit | Meaning |
|---|---|---|
| `PASS` | 0 | earned a clean gate |
| `FAIL` | non-zero | findings remain; see the grouped output |
| `DELEGATED` | 5 | inline outlet -- review was narrated in-session, not enforced |

**Receipts / 凭据:** a `subprocess` run writes machine-readable artifacts under
`.code-forge/` (and `.forge/findings.json`): per-pass findings, per-round state,
and a SARIF report. These are the proof that the passes actually ran. An inline
run emits no real receipt and no real verdict -- that is by design (it is
honest about being un-enforced).

**Receipts:** `subprocess` 跑完会在 `.code-forge/`(以及 `.forge/findings.json`)
写机器可读的产物:逐 pass 的 findings、逐轮 state、一份 SARIF 报告。这些是 pass
真跑过的证据。inline 跑不产出真 receipt、不产出真 verdict——这是有意的(它对"未被
强制"这件事诚实)。

**Finding evidence (classification v1):** the existing
`runs[0].properties.report_classification` projected record fields retain `severity`,
`excerpt`, and `falsify_reasoning` from the review state. UTF-8 strings are copied
without trimming or translation, including empty strings. Absent, non-string
or unencodable values become `null` without changing record classification.
These fields preserve the recorded judgment, not proof of independent
reproduction. They can include reviewed source and model-generated text;
check the report before sharing it outside the review's audience. The existing
report size limit still applies; oversized classification output is marked
unavailable rather than truncated.
Verdicts and existing result entries are unchanged. Within that limit,
classification counts and the legacy summary are also unchanged.
Old report files are not rewritten, and this does not add change analysis.
If an opted-in v2 report falls back to v1, the fallback retains these v1
evidence fields. Native v2 fields remain unchanged.

**Report classification v2 (opt-in, CI):** Request it with
`code-forge review --report-version v2 --mode ci` (CI mode must be selected
separately) or `forge_review(report_version="v2")` for MCP inline/job calls.
The request does not guarantee selection: check
`runs[0].properties.report_classification.schema` for
`forge-report-classification/v2`, or MCP `report_reader.selected_version`
(`structuredContent.report_reader` inline,
`structuredContent.result.report_reader` after polling). A successful CLI v2
emission adds `code-forge: report-v2 execution-diagnostics=...` to stderr.
Refusal or fallback restores the original v1 streams and adds
`code-forge: report-v2 unavailable; using unchanged v1 report [<reason>]` only
when it fits the stderr budget; otherwise stderr stays unchanged. MCP job
version is fixed at creation and selects from original stdout bytes; timeout
or lost stdout is unavailable. v1 remains the default for historical
compatibility; default and explicit v1 omit `report_reader`, and legacy
`report_classification` keeps v1 semantics. LOCAL, canary, whole-file,
cross-repository, kernel-context, gate-check, historical readers and other
surfaces are deferred and reject v2; `forge_gate_check` accepts only v1.
Presentation limits (legacy 1,048,576 characters; reader 8 MiB, depth 64,
50,000 records; owned admission 1,000,000 nodes, 8 Mi characters, 50,000
findings; candidate stderr 1 MiB) never drop products or truncate JSON. See
[production-opt-in.md](gsd/future-direction/400-report-classification-v2/production-opt-in.md)
for the compatibility rationale and full decision record.

**Live host attribution (default CI SARIF v1):** when a review has live
attribution, its SARIF may include `runs[0].properties.hostAttribution`.
Version `1` contains `attributedInterruptCount` (uniquely matched no-JSON
responses, plain timeouts, or trusted HTTP 401/429/503 failures), `attributedReceiptBlockCount` (uniquely matched
receipt blocks attributable only to such interruptions), and
`remainingProductPathCount` (records still on the legacy product path after
separating those records, including ambiguous or otherwise unclassified
failures). These are record counts, not distinct incident counts. The counts
are bound to the exact state bytes written by the live review, and are omitted
if the snapshot no longer matches or the extension would make stdout exceed
the SARIF reader's limit. A missing property means unavailable, not zero. Even when available, zero means no
matching records, not proof that there were no interruptions.

The legacy summary, SARIF results and classification, verdict, exit value,
state and receipts are unchanged. Historical reports and state-only exports
are not backfilled. The opt-in v2 report is unchanged.
For a standard CI v1 review, stderr adds a `host-attribution` line beside the
legacy summary. `remaining-product-path` includes unclassified records; it is
not a count of confirmed code defects. If the SARIF companion is not available,
the line says `host-attribution unavailable` rather than reporting zero.
`--host-attributed` still selects the existing explicit view instead of adding
a second line (and continues to work for LOCAL reviews).

For scripts running an ordinary single-repository LOCAL subprocess review, use
`code-forge review --mode local --local-attribution-json`. After the review reaches
the report step, stderr contains one line prefixed with
`code-forge: host-attribution-json `. Strip the prefix and parse the JSON object:
its `hostAttribution` field has the same version and counts as the CI v1 property,
or is `null` if no live attribution is available (including typical healthy runs).
Treat a missing or duplicate line as unavailable. This option does not emit JSON
for CI, delegated, or early-exit reviews and does not change stdout or the legacy
human view. Continue to use the process exit code for gating.

**Actual Forge installation (opt-in):** run `code-forge --runtime-identity`
for one JSON object from the installed console entry. This loads the CLI with
the current directory's normal source selection without starting a review.
`--version` retains its original text. The object identifies the package
version, package directory, installation layout, source selection and
`source_binding_sha256`. That SHA-256 is the launcher's binding fingerprint,
not a Git commit or a hash of the original wheel archive. Even the same
wheel can have different fingerprints when installed in different environments.
On unusual paths,
`package_path_escaped` indicates that the displayed path contains escapes.

For a particular review, call `forge_review(include_runtime_identity=true)`.
The newest server returns `structuredContent.runtime_identity` inline or
`structuredContent.result.runtime_identity` after polling. Its `server` and
`review_child` entries are independent launch observations. An entry is
`null` when unobserved, for example if the subprocess uses an older Forge.
MCP child capture is supported only on POSIX, and requires a private capture
directory that supports hard links. On Windows, `review_child` is always
`null`, including for a current launcher; the standalone CLI flag can still
report its own identity.
A child observation identifies the launcher that loaded the CLI for this
call; it is not proof that the review ran to completion. Do not use
`forge_server_status` or a separate CLI probe as a substitute for the child
observation. The opt-in exposes local install paths. It does not change
dispatch, review reports, default output, verdicts, or exit codes.

To replay the installed acceptance check on POSIX, build and install two
different Forge wheels that support these diagnostics but declare the same
version, each in its own virtual environment with the supported MCP SDK.
For a local fixture, adding a comment to `src/code_forge/__init__.py` in the
second build is enough to change the binding. Run
`python scripts/check_review_runtime_identity.py VENV_A VENV_B` with that SDK
available to Python. This checks a clean Git fixture through the real console
and MCP stdio, including background polling, without a model call.

**Versioned LOCAL JSON file (opt-in):**
`code-forge review --mode local --report-version local-v1 --json-report-file /path/to/new.json`.
Use a fresh filename in a caller-owned directory on a filesystem that supports hard links.
This writes a separate JSON object after an ordinary single-repository LOCAL
subprocess review settles. It contains `reportVersion: "local-v1"`,
`mode: "local"`, the review `verdict`, and `hostAttribution` (the same counts
described above, or `null` when unavailable). The remaining product-path count
is not a confirmed-defect count. No report is published for rejected, early-exit
(including no-diff), or unresolved HOLD runs. An existing destination is never
overwritten, and the workspace review lock path is reserved. Failure to write
the optional report produces a diagnostic, not a
different review exit code; callers should check for a fresh file as well as
the actual process exit code. This selector does not switch execution mode or
change the old streams, state, receipts, gates, or explicit v1/v2 behavior.

**MCP opt-in:** call `forge_review(report_version="local-v1")` for an ordinary
single-repository subprocess review. This explicitly selects LOCAL execution.
A usable report appears as `structuredContent.local_report` inline or
`structuredContent.result.local_report` after polling. A present report may
have `hostAttribution: null`; no usable report omits `local_report` entirely.
No client-supplied output path is needed. Polling an already completed job
returns the same report. This does not change legacy counts, verdict, or exit
code. On failure a report-publication diagnostic can appear in both the text
content and structured output. The omitted selector and explicit v1/v2
keep their existing behavior; `forge_gate_check` is unchanged.

**Versioned CI JSON file (opt-in):**
`code-forge review --mode ci --report-version ci-v1 --json-report-file /path/to/new.json`.
This separate file contains `reportVersion: "ci-v1"`, `mode: "ci"`, the
existing verdict, and the same live `hostAttribution` view (or `null`).
CI uses the same state read as the existing v1 SARIF and stderr summary;
requesting the file does not change execution mode or select SARIF v2.
Only an ordinary single-repository CI subprocess review can publish it.
A missing state snapshot or a mode/verdict mismatch with the settled
review yields no file. As for LOCAL, a destination must be fresh, and
publication happens after audit finalization. If publication fails, CI
keeps its verdict and exit code and reports the optional write failure on
stderr. This does not change either published SARIF version or add a CI
file selector to MCP. It is not a confirmed code-finding count.

**LOCAL structured review summary (opt-in):** Call
`forge_review(report_version="local-summary-v1")` for ordinary single-repository
LOCAL subprocess review. Read `structuredContent.local_report.summary` in
an immediate response, or `structuredContent.result.local_report.summary`
after polling `forge_job_status`. The summary carries the same confirmed-code
counts and recorded interruption fields as the CI summary below. A missing
report, or `summary: null`, is not proof that a review completed. Use the
returned verdict and exit code for gating. Default MCP and `local-v1` are
unchanged. This version is also available from direct CLI:
`code-forge review --mode local --report-version local-summary-v1 --json-report-file /path/to/new.json`.

**CI review summary:** Ordinary single-repository CI subprocess reviews with
no `--report-version` add a summary line to stderr without writing a report file.
Use `--report-version v1` to keep the legacy text. To also save a JSON summary, run
`code-forge review --mode ci --report-version ci-summary-v1 --json-report-file /path/to/new.json`.
The existing SARIF and stderr lines are preserved. The added stderr line and
the JSON file's `summary` separate confirmed code-finding records, live attributed
review interruptions, independent evidence blockers, interruption-only receipts,
and unclassified active records. These are counts of records, not deduplicated
defects or a new gate. Only confirmed, source-located L0/L1/rulepack findings
without an evidence downgrade are counted as code; other active records may
remain unclassified; the known counts are not exhaustive when records remain
unclassified. Stale or unavailable live attribution is `null` in JSON
and `unknown` in the human summary. If the saved state records a host-typed
L1 truncation or an interruption is attributed to this run, the text adds
`review-incomplete` and the JSON summary adds
`recordedReviewCompletion: "incomplete"`. `truncatedL1Passes` lists distinct
pass names from typed truncation records in that state (also printed as
`truncated-passes=` when nonempty). A truncation is not a code finding and
does not by itself identify the cause. For a truncated pass, the CLI
`truncation-recovery=` hint and the JSON `truncationRecovery` map use the
same actions (also available in the MCP `local-summary-v1` summary):

- `check-output-budget`: the provider explicitly reported a max-token stop
  (Anthropic or Vertex), or returned an OpenAI-compatible `length` stop
  with completion usage equal to the requested positive output cap. Check
  the configured output budget and reasoning settings before deciding what
  to change.
- `cause-unknown`: the reply was cut short, but the host cannot establish
  that the configured output budget was reached. Inspect the provider
  response before changing a limit. A cut JSON object or a breaker trip
  alone is not proof of a token limit.

These are operator hints, not retry instructions. They do not send another
request. Absence of these fields is not proof of a complete review. The existing counters retain their meanings. One receipt can carry independent evidence
failure as well as an interruption; it remains an evidence blocker and the
separately attributed interruption still counts. The file follows the same
publication rules as `ci-v1`. This only changes the text default for ordinary
CI CLI reviews, not LOCAL, MCP, verdicts, exit codes, or review gates.
For ordinary MCP reviews, omitting the version or explicitly choosing `v1`
selects legacy presentation even when the CLI child runs in CI mode.

**LOCAL review summary:** ordinary single-repository LOCAL subprocess reviews
with no report selector add the same record breakdown to stderr, before the
final command marker. Use `--report-version v1` for legacy text. The summary
requires the state saved by the same review to match its final verdict; it is
absent on no-diff and unresolved HOLD runs. It does not change stdout, write a
report file, or affect verdict and exit code. The existing `local-v1` schema and default MCP output remain unchanged.

**Read-only L1 rerun checklist:** An unsuccessful ordinary review can add
`l1RerunChecklist` to `local-summary-v1` (including MCP direct and polled
results) or `ci-summary-v1`. The ordinary CLI summary prints the same pass
breakdown. The checklist describes receipts observed at publication for the
terminal cycle only, when the saved state still matches the invocation and
the batch identifies that cycle and its source:

- `retainedPasses`: completed receipts with a recorded response digest.
  This is not retention of raw replies, successful falsification, or coverage.
- `missingPasses`: passes without a completed result as recorded by the writer,
  mapped to the recorded outcome (`timeout`, `error`, `schema_fail`, or `incomplete`).
- `unknownPasses`: the remaining passes without positive retained-result evidence.

The checklist is informational. `selectiveRerun: "not-authorized"` means this
report cannot prove a reusable source/configuration/task identity; it never
starts a partial rerun or grants credit. A missing checklist is not permission
to reuse results. The legacy reports, SARIF, receipts, verdicts, and exit codes
are unchanged.

In the default LOCAL text, the checklist also explains the next step. If no
supplement was authorized, start a fresh review for a new verdict. If you
explicitly prepared the original run and an origin was printed, replace
`--prepare-l1-supplement` with `--supplement-l1 ORIGIN`, using the printed
origin and keeping the other review options. This fetches only an
unadjudicated candidate; it does not resume the original adjudication.
Neither preparation nor sending is enabled by this advice. Reports without
a checklist add no recovery advice.
To compare installed builds locally, run
`python scripts/check_local_recovery_hint.py /path/to/base/bin /path/to/candidate/bin`
with MCP installed in both environments. It uses only a local HTTP recorder.

**LOCAL assertion advice:** ordinary single-repository LOCAL subprocess reviews
write `local-assertion-report.json` beside the state file (normally
`.code-forge/local-assertion-report.json`) and a `code-forge: test_assertion=...`
stderr line. The JSON contains only `testAssertion` execution metadata; an
unreported outcome writes `{}` and no status line. This is advisory metadata,
not full review-completion evidence, and does not change the primary verdict,
exit code, state, receipts, or stdout; it is valid even for LOCAL `PENDING`.

The previous sidecar is cleared when that execution acquires the review lock,
then atomically replaced after assertion advice. Preflight errors, no-change
early returns, subagent/inline paths, busy locks, and CI do not touch it: it is
**not every invocation's result**. A clear failure warns that the old report is
not this run's result; a write failure warns without changing the verdict.

**LOCAL 断言建议:** 普通单仓库 LOCAL subprocess 在 state 文件旁写入
`local-assertion-report.json`, 并向 stderr 输出 `test_assertion` 状态。
它只有建议执行元数据,不是完整 review 完成证明,不会改变主 verdict、退出码或
state/receipt。取得 review 锁时才清除旧报告,建议结束后原子替换；前置错误、
无变更提前返回、subagent/inline、锁忙与 CI 不碰该文件,不能把它当作每次调用的结果。
未上报 outcome 时写 `{}` 且无状态行；清除或写入失败只输出固定警告。

**Interrupted assertion advice:** a `KeyboardInterrupt`, cancellation or
`MemoryError` during the assertion phase emits the best-effort fixed stderr line
`code-forge: test_assertion=interrupted stage=reporting kind=interrupted`, then
propagates the original exception. The reporting stage names this notification
boundary, not a diagnosed provider failure. No finding count or completed-review
claim is made. This human-only line replaces the phase-end progress line on
these fatal paths; a broken stderr may prevent it. It is not an
`AssertionOutcome` metadata tuple, trusted evidence or durable status: no state,
receipt, LOCAL sidecar, SARIF or MCP structured result is created on this path.
Structured interruption transport and complete-review claim enforcement remain
separate requirements. Normal summaries and exit behavior are unchanged.

**Unsupported assertion advice:** after outlet resolution, inline and enabled
kernel-context on a non-subprocess outlet emit
`test_assertion=skipped stage=eligibility kind=unsupported_outlet` on stderr
before dispatch or rejection. This only records that assertion advice cannot
run on that path; it is not a completed review or an interruption outcome.
Existing verdicts and configuration errors are unchanged. No SARIF, LOCAL
sidecar, or MCP structured outcome is created by this summary. Earlier
configuration/trust errors do not claim an outlet status. Sampling is rejected
before this reporting point and remains without an advisory status; this change
does not re-enable it. Do not parse stderr as trusted evidence.

**Subagent assertion advice:** after a normal subagent review return, stderr
includes the same fixed `test_assertion` summary. A review with no git diff
reports `skipped` with `stage=eligibility kind=no_git_diff` without invoking
assertion advice. An unavailable outcome emits no status line. This summary
changes neither the primary verdict nor stdout, exit codes, state, or receipts.
It does not create or clear the LOCAL sidecar, create SARIF, or add an MCP
projected field. Stderr can also contain untrusted finding text: do not parse it
as structured evidence or treat the summary as full review-completion proof.
Interrupted reviews are not covered by this reporting path.

**Subagent 断言建议:** subagent review 正常返回后,向 stderr 输出同样的固定状态摘要。
没有 git diff 时不调用建议阶段,而是报告 `skipped / eligibility / no_git_diff`；
outcome 不可用时不输出状态行。摘要不改变主 verdict、stdout、退出码或 state/receipt,
不创建或清除 LOCAL sidecar,不创建 SARIF,也不新增 MCP 投影字段。
stderr 还可能包含不可信 finding 文本,不可解析成结构化证据或完整 review 完成证明；
此报告路径不覆盖中断的 review。

A `subprocess` FAIL with confirmed findings (rather than a self-narrated inline
PASS) is forge working as intended: an independent process caught what the
in-session narration would have rubber-stamped.

`subprocess` 报 FAIL + 确认的 findings(而不是会话内自述的 PASS),恰恰是 forge
在正常工作:一个独立进程抓到了会话内自述会橡皮图章放过的东西。

---

## 9. Key environment knobs / 关键环境变量

Quick reference; full descriptions in [configuration.md](configuration.md).

快查;完整说明见 [configuration.md](configuration.md)。

| Variable | Default | What it does |
|---|---|---|
| `FORGE_BACKEND` | gate.yaml `default:` | pick a named backend |
| `FORGE_OUTLET` | reachability probe | force `subprocess` / `inline` / `subagent` |
| `FORGE_LLM_MODEL` | `claude-sonnet-4-6` | model for `cli` backends only |
| `FORGE_AUTH_TIMEOUT` | `20` (max 120) | reachability-probe timeout, seconds |
| `FORGE_LLM_TIMEOUT_S` | `120` | per-call LLM-invocation timeout, seconds |
| `FORGE_L1_SERIAL` | unset (parallel) | run the L1 passes one at a time |

**`FORGE_LLM_TIMEOUT_S`** is the one to raise for slow, cross-region backends
(CN models, reasoning models). The default 120s aborts a healthy-but-slow call
mid-flight; an unset, malformed, or non-positive value falls back to 120s.

```bash
export FORGE_LLM_TIMEOUT_S=300   # give a cross-Pacific reasoning backend room
```

**`FORGE_LLM_TIMEOUT_S`** 是给慢的跨区 backend(国产模型、推理模型)调高的那个。
默认 120s 会把"健康但慢"的调用拦腰打断;未设、非法、或非正值都回退到 120s。

---

## 10. Troubleshooting / 排错

| Symptom | Cause / fix |
|---|---|
| `must run inside a linked git worktree` | you are in the main tree -- `git worktree add` and run from there (section 5) |
| error about no backend / zero-config | no backend armed -- add one to gate.yaml + trust (sections 3-4) |
| `... backend timed out after 120s` | raise `FORGE_LLM_TIMEOUT_S` (section 9) |
| repo-supplied backend not used | not trusted -- run `code-forge trust` (section 4) |
| review returns `DELEGATED`, no receipts | you are on the inline outlet -- arm a backend for `subprocess` (section 6) |
| CN backend never converges on a tiny diff | deepseek spins false positives on small clean diffs -- run 1-2 rounds, then stop (section 3) |

---

## 11. Canary on the inline outlet / inline outlet 的 canary 检查

The canary is an opt-in objective laziness check for the inline review
outlet. It answers: did the reviewer actually read the diff, or did it
rubber-stamp an empty findings list?

canary 是 inline review outlet 的可选懒检查。它回答:reviewer 到底有没有读
diff,还是橡皮图章式地交了个空 findings?

**How to opt in / 如何启用:**

- CLI flag: `code-forge review --canary`
- gate.yaml: add a `canary:` block (see
  [configuration.md](configuration.md#canary-inline-outlet) for full field
  reference)

With no opt-in, the inline outlet is unchanged -- it returns `DELEGATED`
(exit 5) exactly as before.

**What happens / 工作流程:**

1. forge generates N (3..5) semantic defects and injects them into an
   isolated copy of the diff. The real working tree is never mutated and
   git history is never touched.
2. A fresh-context review (no author narrative, anti-anchoring) evaluates
   the modified diff.
3. forge gates on the catch rate: the reviewer must flag at least
   `ceil(0.6 * N)` of the planted defects.

**Exit codes / 退出码:**

| Exit | Verdict | Meaning |
|---|---|---|
| 5 | `DELEGATED` | default (no canary opt-in), unchanged |
| 7 | `UNRELIABLE` | canary miss -- reviewer did not catch enough planted defects |

**Key guarantees / 关键保证:**

- Canary findings never appear in user-facing output. The planted defects
  are stripped before findings are reported.
- The working tree is never mutated. Planted defects exist only in the
  isolated review copy.
- The canary result never alters outlet or model selection.

**Graceful degradation / 优雅降级:**

- If fewer than 2 verified canaries can be generated, the check is skipped
  with a notice (not a hard failure).
- If the canary dispatch fails (LLM timeout, network error), the check
  degrades to `DELEGATED`.
- Non-Python diffs skip the canary with a notice (Python only for now).

For the gate.yaml `canary:` field reference (types, ranges, defaults), see
[configuration.md](configuration.md#canary-inline-outlet).

gate.yaml `canary:` 块的字段参考(类型、范围、默认值)见
[configuration.md](configuration.md#canary-inline-outlet)。

---

## Related / 相关文档

- [configuration.md](configuration.md) -- exhaustive env var + gate.yaml field reference
- [outlet-alignment.md](outlet-alignment.md) -- how the A / B / C outlets share one flow contract
- [setup-vscode.md](setup-vscode.md) / [setup-cursor.md](setup-cursor.md) / [setup-pycharm.md](setup-pycharm.md) -- editor env setup
- [../README.md](../README.md) -- project overview

### Opt-in one-pass L1 supplement (POSIX, local)

This does not resume the review's adjudication. It retrieves an
**unadjudicated** candidate reply from one missing L1 pass, without a
falsifier, another clean round, or a change to the original verdict.

Use a working-tree review with local context, one ungrouped repository
and a named OpenAI-compatible backend using an environment credential.
The backend must set `openai_post_attempt_limit` to 1, 2, or 3 so the
original review and the supplement both prohibit redirects. If the
original lane returns a redirect response, Forge does not issue an origin.
Opt in on the original review, then repeat the same selection explicitly:

```sh
code-forge review --mode local --outlet subprocess --backend review-default --prepare-l1-supplement
code-forge review --mode local --outlet subprocess --backend review-default --supplement-l1 ORIGIN
```

With the MCP `local-summary-v1` selector, a terminal checklist can include `l1NextAction`
(inline or in the polled MCP result). `fresh-review-for-new-verdict` means no
supplement origin was issued; a fresh review is needed for a new verdict.
`manual-supplement-candidate-only` means an explicit preparation issued an origin
in the existing output; only a manual supplement can retrieve a candidate.
This hint is not a grant, does not resume the old verdict, and triggers no requests.
Older reports may omit it.

Use the `L1 supplement origin` from stderr, if issued. Forge only issues it
for a terminal failed/escalated round with two retained, one missing, no
unverified passes, and the original hosted send observations. The old
checklist alone is not a grant. In MCP, set `prepare_l1_supplement=true` on
`forge_review` with a named backend, then call `forge_supplement_l1` with
that origin, workspace and backend. Do not use custom contract/focus
arguments on the MCP preparation route. Pass the same baseline/head if
originally specified; the ordinary `--allow-main` rule still applies.

The supplement refuses changes to the original state, receipt batch, exact
diff, or prepared request, including locally observable route and header
changes. It does not prove which upstream served a gateway alias. The
private registry lives in the normal Forge user state directory, outside
the checkout. Do not copy it between workspaces or delete claims to retry.
Review artifacts should be excluded from the worktree diff as usual.

After valid CLI setup, the command returns its own JSON result (including
when the working-tree diff has been fully reverted): `received` (exit 0, unadjudicated),
`refused` (exit 2), or `outcome-unknown` (exit 1, including a spent origin).
Invalid invocation or setup (for example, a malformed origin or a missing
tools registry) can instead return an ordinary CLI error with exit 2 and
no JSON. MCP then has no `supplement` field; inspect `output`. Do not infer
a structured refusal from the exit code alone.
An exit 0 here is **not** a Forge review PASS. The first authorized attempt
consumes the claim before entering HTTP. If delivery or reply is ambiguous,
repeat calls do not resend; no retry, continuation or redirect is performed.
This is an at-most-one local attempt within the authoritative store, not a
power-loss or multi-host guarantee. Fresh ordinary reviews remain available.

Replay with an installed wheel including MCP support:
`python scripts/check_l1_supplement.py /path/to/venv/bin`. It uses only a
local HTTP recorder and compares original state and receipt bytes.
