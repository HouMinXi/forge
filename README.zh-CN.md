# code-forge

[English](README.md) · 简体中文

[![PyPI version](https://img.shields.io/pypi/v/code-review-forge.svg?cacheSeconds=300)](https://pypi.org/project/code-review-forge/)
[![Python](https://img.shields.io/pypi/pyversions/code-review-forge.svg?cacheSeconds=300)](https://pypi.org/project/code-review-forge/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/HouMinXi/forge/blob/main/LICENSE)

给人工智能 (AI, Artificial Intelligence) 编程助手用的五步代码评审流程。把评审当状态机来跑：每轮三个独立
pass，要求连续三轮干净，任何一条发现都把计数器归零。到提交之前的最短路径
是 9 次静态评审 pass 加一次运行时冒烟测试。

## 为什么

AI 编程助手交出来的代码能编译、能跑、看着也对。单次评审（Copilot、Cursor、
CodeRabbit 之类）能抓到明显缺陷，但漏掉两种失败方式：

- **作者和评审者是同一个人。** 同一个模型既写又审，就会继承自己的盲区。
  code-forge 跑三个独立的评审视角（qodo、expert、adversarial），并把它们的
  发现当作不可信的主张，修之前必须先复现。
- **自称完成。** 靠「我做完了」这类标记来放行的钩子，任何会写字符串的 agent
  都能绕过。code-forge 卡的是真实状态：一个真正的 `pre-commit` 钩子跑测试
  套件，一个变异测试运行器证明测试能抓到回归，一个覆盖启发式检测跨组件的
  漂移。

## 快速开始

```bash
pip install code-review-forge
code-forge install-skill
```

需要模型上下文协议 (MCP, Model Context Protocol) 服务器时，可安装以下可选包。
它用于集成开发环境 (IDE, Integrated Development Environment) 集成：

```bash
pip install code-review-forge[mcp]
```

第一条命令装 CLI（Python >=3.12）。第二条把 6 个评审 skill 复制到
`~/.claude/skills/`。然后在 Claude Code 里跑完整评审流程：

```
/code-forge
```

或者单独调用某个 pass：

```
/qodo-review          # change-aware pre-review (Pass 1)
/code-review-expert   # SOLID, architecture, security (Pass 2)
/adversarial-qe       # red-team QE, 12 attack dimensions (Pass 3)
/kernel-fp-verify     # false-positive verification (Step 3.5)
/smoke-test           # runtime verification (Step 4)
```

其他 agent 目标：

```bash
code-forge install-skill --target vscode      # <cwd>/.claude/skills/
code-forge install-skill --target universal   # <cwd>/.agents/skills/
code-forge install-skill --dest /path/to/dir  # explicit location
code-forge install-skill --skill code-forge   # one skill only
code-forge install-skill --force              # overwrite existing
```

## 上手指南

从安装到第一次带门禁的提交，完整走一遍。

### 1. 安装并初始化

```bash
pip install code-review-forge
cd your-repo
code-forge init
```

`init` 会创建 `.code-forge/gate.yaml`，里面带注释掉的示例。它**不会**替你
配置后端或测试运行器，这两样都要你自己来。

### 2. 配置后端

打开 `.code-forge/gate.yaml`，把某个后端块的注释去掉。以 Anthropic API 为例：

```yaml
backends:
  claude-api:
    type: api
    format: anthropic
    base_url: https://api.anthropic.com
    api_key_env: ANTHROPIC_API_KEY
    default: true
```

`api_key_env` 是环境变量的**名字**，不是 key 本身。在 shell 里设置这个变量：

```bash
export ANTHROPIC_API_KEY=sk-ant-...
```

然后信任这份配置（每次改动 gate.yaml 后都要做一次）：

```bash
code-forge trust
```

至少有一个后端配置好并且被信任之前，评审**拒绝运行**。

### 3. 跑第一次评审

code-forge 要求在 git worktree 里跑评审，做隔离。建一个 worktree，改点东西：

```bash
git worktree add .worktrees/work -b my-feature
cd .worktrees/work
# edit some code, then stage it
git add -A
code-forge review
```

评审读的是**暂存区（index）的 diff**，不需要先提交。

**单分支的简单仓库：** 如果 worktree 对你的工作流来说太重，可以绕过这个检查：

```bash
code-forge review --allow-main
# or permanently:
FORGE_ALLOW_MAIN=1 code-forge review
```

### 4. 安装提交门禁（可选，但推荐）

提交钩子核对暂存改动的评审回执。对需要变异测试的 Python 文件，钩子还会
在暂存区的独立副本里运行 `mutmut`。常规测试仍在工作目录里运行。
先在 `.code-forge/gate.yaml` 中配置 `test`：

```yaml
test:
  command: [pytest, -q]
  timeout_seconds: 900
```

首次安装请在仓库根目录运行以下命令。升级或使用自定义钩子时，先看下文的[「启用提交门禁」](#启用提交门禁r1)。

```bash
code-forge install-hooks
```

默认情况下，普通代码提交需要有效的 Forge 评审回执。仓库也可以选择接受[六份独立报告](docs/configuration.md#commit-review-policy)。
如果 `mutmut` 无法完成测量，或有未处置的
存活变异，钩子会拒绝提交。仅暂存文档等豁免文件时，钩子跳过这些检查。

新仓库先单独提交测试配置，再提交需要变异测试的 Python 代码。
也可以用 `FORGE_TEST_CONFIG_ROOT` 指定仓库外的可信配置目录。
暂存区里对测试配置的修改不能改变本次变异测试的规则。

### 5. 在门禁生效的情况下提交

默认 `forge` 策略的提交步骤如下：

```bash
git add -A
FORGE_INDEX_NON_NATIVE_L2=1 code-forge review --mode local --baseline HEAD --head INDEX
code-forge verify --head INDEX
# 两条命令都成功后再提交
git commit -m "your message"
```

脚本中也要指定 `--mode local`。默认的非交互模式只评审一轮，回执可能不足。
评审命令不运行变异测试，提交钩子会单独执行。修改代码后，重新暂存、评审并核对回执。

### 6. 诊断

```bash
code-forge doctor    # check backend reachability, config health
code-forge verify --head INDEX    # 检查暂存区回执
```

[Scheduled daily evidence](docs/daily-evidence.md) collects one group without granting commit credit.
[Offline candidate replay](docs/eval/compact-candidate-replay.md) grants no review or coverage credit.

## 可选的变更分析

单仓评审时，把 `REPOSITORY` 设为报告读取方约定的仓库名，`BASE` 和 `HEAD_SHA` 分别设为基线和目标提交号。
分析会把源码片段发给评审后端，其中可能包含所选差异之外的关联代码。请先确认该后端有权读取这些内容。
此选项需要 `jsonschema>=4.18`，开发依赖 `dev` 已包含它。

```bash
code-forge review --mode ci --outlet subprocess --report-version v1 \
  --change-analysis "$REPOSITORY" --baseline "$BASE" --head "$HEAD_SHA"
```

Forge 在评审前生成初稿，评审后再把解释与本次发现关联。结果在 v1 报告的 `runs[0].properties.change_analysis` 中。
分析依据是源码，不是运行结果。状态为 `partial` 时，先看 `coverage.gaps` 列出的未核实项。
若分析失败或报告装不下分析内容，Forge 保留原报告，并向标准错误输出写入 `change-analysis unavailable`。
缺少分析不等于没有发现问题。

分析只关联原生 L1 发现。其它原生结果仍保留在同一报告中，不计入分析的覆盖状态。
共享的 1.0 格式允许附加字段。Forge 增加以下两个生产端字段，不改变共享契约：

- `issues[].attribution_basis`：归因不是 `unknown` 时必须有。它包含 `reason_zh`，以及非空的
  `before_evidence_ids` 和 `after_evidence_ids` 数组。两组编号必须分别引用基线和目标提交的源码证据。
  归因为 `unknown` 时若提供此字段，也须满足相同检查。
- `analysis_calls`：记录后端成功返回的调用，包含阶段 `phase`（`before-review` 或 `final`）和
  后端调用记录的耗时 `duration_s`。这些耗时与缺陷评审轮次分开，不是整次评审耗时，也不证明分析已通过校验。

[报告格式](docs/forge-change-analysis.schema.json) · [部分覆盖示例](docs/examples/change-analysis-partial.json)

## 评审提速开关

| 开关 | 默认值与使用方式 |
| --- | --- |
| `FORGE_SEM_SERIAL_FIRST` | 默认关闭（`0`），首批直接并发。确定缓存是冷的时，可设 `1`，先完成首查再并发后续查询。 |
| `FORGE_SEM_PARALLEL_IMPACT` | `1`：每次评审最多四路。设 `0` 则全串行，优先于首查串行。 |
| `FORGE_L1_GROUP_CONCURRENCY` | `1`：分组 API 最多并跑两组。设 `0` 关闭跨组并发；`FORGE_L1_SERIAL=1` 优先强制 L1 串行。不改变 CLI 分组。 |
| `--l2-clean-round-snapshot-reuse` | 默认关闭。仅复用同一次运行内符合条件的变异证据，每轮仍重判台账。只在测试输入受控时显式传入；去掉参数即关闭。 |
| `--falsify-timeout-s`、`--falsify-idle-timeout-s` | 默认 `0`，不启用。对应环境变量为 `FORGE_FALSIFY_TIMEOUT_S`、`FORGE_FALSIFY_IDLE_TIMEOUT_S`；CLI 值（包括 `0`）优先。共享超时不支持 Vertex，也不约束同步 DNS。 |
| `FORGE_TEST_ASSERTION_METRICS` | 默认关闭。设 `1` 在 stderr 记录评审后测试断言耗时，不改变 verdict，也不提速。 |

将[示例配置](docs/examples/forge-performance.env)复制到自己的配置目录，
启动 Forge 或 MCP 服务前手动加载。Forge 不会自动读取该文件，也不识别把这些变量写进后端 YAML 的做法。

```sh
. ~/.config/code-forge/performance.env
code-forge review
FORGE_SEM_SERIAL_FIRST=1 code-forge review       # 已知冷缓存：首查串行
FORGE_SEM_SERIAL_FIRST=0 code-forge review       # 首批直接并发（默认）
FORGE_SEM_PARALLEL_IMPACT=0 code-forge review   # 全串行
```

首查串行不探测缓存。在同一离线夹具中，冷缓存建图从四次降到一次，热缓存 CLI 却慢了约 0.45 秒。
这是所测负载的取舍，不代表生产评审普遍提速。失败时仍不发布部分影响表。

## 后端配置

后端也可以在 `~/.config/code-forge/config.yaml` 里一次配好，对所有项目
生效（用 `FORGE_CONFIG_DIR` 改位置）；项目 `gate.yaml` 里同名的后端优先。
`code-forge doctor` 每次运行都会打印解析出来的用户级配置路径。

默认情况下，code-forge 用 `PATH` 里的 `claude` CLI 和会话模型（不固定模型）。
三个环境变量控制后端：

- `FORGE_BACKEND`：从 `gate.yaml` 里选一个命名后端，默认使用会话默认值。
- `FORGE_OUTLET`：强制使用 `subprocess`、`inline` 或 `subagent`，默认自动探测。
- `FORGE_LLM_MODEL`：覆盖 CLI 后端的模型，默认值为 `claude-sonnet-4-6`。

**几个例子：**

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

**命名后端**（可选）定义在 `.code-forge/gate.yaml`（由 `code-forge init`
创建）的 `backends:` 键下：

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

完整参考：[docs/configuration.md](docs/configuration.md)。
HTTP 429/5xx 和 MCP 采样空回复的重试：
[Retry](docs/configuration.md#retry)。

编辑器配置指南：
- Claude Code：[docs/setup-claude-code.md](docs/setup-claude-code.md)
- Visual Studio Code：[docs/setup-vscode.md](docs/setup-vscode.md)
- Cursor：[docs/setup-cursor.md](docs/setup-cursor.md)
- PyCharm：[docs/setup-pycharm.md](docs/setup-pycharm.md)

## MCP 服务器（IDE 集成）

`code-forge-mcp` 是一个本地 stdio MCP 服务器，向支持 MCP 的编辑器提供 forge 工具。
这些编辑器包括 Claude Code、Visual Studio Code Copilot、Cursor 和 PyCharm AI Assistant。
评审路由到配置好的国内后端，调用方模型不评审自己的代码。

### 服务器工具

| 工具 | 用途 |
|------|---------|
| `forge_review` | 评审当前 git diff（快就内联返回，慢就返回 job_id） |
| `forge_gate_check` | 对暂存改动跑提交前门禁 |
| `forge_resolve_outlet` | 显示 forge 会用哪个后端（只读） |
| `forge_job_status` | 按 job_id 轮询一个长时间评审 |
| `forge_init` | 在工作区创建 `.code-forge/` |
| `forge_trust` | 信任 gate.yaml 里的后端 |

**前提：** 一个配置好的后端，API key 在服务器进程的环境里。没有的话
`forge_review` 关门失败（跟 CLI 一样）。一个服务器实例只服务一个项目，多
项目的话按项目配 `FORGE_PROJECT_DIR`（见 [docs/setup-mcp.md](docs/setup-mcp.md)）。

**Claude Code：**

```bash
claude mcp add forge -- code-forge-mcp
```

从仓库根目录启动 `claude`，服务器才能找到 `.code-forge/gate.yaml`。

**Visual Studio Code**（1.102+，`.vscode/mcp.json`）：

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

**坑：** 图形界面的编辑器不继承你的 shell 环境。要么用一个导出 API key 的
脚本包一层 `code-forge-mcp`，要么在服务器配置里设 `env`。基于 `pass` 的
包装脚本示例和各编辑器的 MCP 配置见 [docs/setup-mcp.md](docs/setup-mcp.md)。

**验证：** 调用 `forge_resolve_outlet`，它应该报出一个后端名，而不是
"key not set"。然后对一个真实 diff 调用 `forge_review`。

### 排障：残留的服务器进程

如果旧的 `code-forge-mcp` 进程越积越多（表现为内存偏高或多个进程编号），手动
清理：

```bash
pgrep -af code-forge-mcp          # list survivors
pkill -TERM -f code-forge-mcp     # graceful shutdown
sleep 3
pkill -KILL -f code-forge-mcp     # force-kill any that remain
```

服务器重启之后，上一个实例的任务编号就失效了。已完成的评审无论如何都会在
`.code-forge/` 下留下回执。

## 评审流程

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

## 包含什么

- `code-forge`：编排完整的五步评审流程。
- `qodo-review`：Pass 1，感知改动的预评审，按功能分组走查。
- `code-review-expert`：Pass 2，分析架构、安全及面向对象设计。
  设计原则包括单一职责、开闭、里氏替换、接口隔离和依赖倒置。
- `adversarial-qe`：Pass 3，红队质量工程，覆盖 12 个攻击维度。
- `kernel-fp-verify`：Step 3.5，10 步误报核验协议。
- `smoke-test`：Step 4，运行时验证，带 bash 断言原语。

## code-forge 增加了什么

- **多 pass 收敛。** 三个独立视角，连续三轮干净。任何一条发现都把计数器
  归零。Copilot、CodeRabbit、Cursor、Devin 都是单次评审。
- **反幻觉门禁。** code-forge 把大语言模型 (LLM, Large Language Model) 的评审输出当作不可信的主张。解析器
  确定的发现自动确认；LLM 的发现必须先过证伪才能处置；Step 4 真的把代码
  跑起来。只靠 prompt 的缓解手段最多减少 15% 的幻觉；工具落地能到 65-80%
  （CodeAnt 和 Suprmind 的数据，2026）。
- **真正的提交门禁（R1）。** 一个真实的 `.git/hooks/pre-commit`，跑测试
  套件，相对基线有新失败就拦。卡的是 diff 内容和测试结果，不是自称的
  标记。堵住了 PreToolUse 钩子够不着的终端和 IDE 绕过路径。
- **变异测试把关的评审（R2）。** 静态评审之后、裁决之前，按 diff 范围跑
  变异测试。每个注入改动代码的变异体都对着测试套件跑；存活的变异体标出
  抓不到这次改动的测试。没牙的测试在发现缺陷的同一轮就被拦下。
- **跨组件覆盖启发式（R3）。** 检测横跨多个源码区域、且函数签名有变的
  diff。启用可选组件映射后，以下两个条件同时满足时，会抛出一条不确定的发现。
  枢纽和依赖方在同一个 diff 里都变了。依赖方路径下没有匹配配置测试模式的集成测试。
- **裁决之前先执行。** 被评审的 diff 是跑过的，不只是读过的。声明的环境
  用 sha256 对照 lockfile 校验；执行在一次性目录里进行，被评审的树保持
  只读；超时会杀掉整个子进程组。证据刻意不对称：修复前测试失败是裁决
  输入；修复后的测试成功结果只做记录，不能用来确认一条发现。环境无法落地时，
  报告会直说，而不是对着构建从未用过的版本推理。
- **大 diff 不会被静默评审成干净。** 超过 token 预算的 diff 会沿 def-use
  关系拆开，每组单独评审，共享的 prompt 前缀放在各 pass 的角色句之前，
  后端可以缓存它。在一个 14 文件的 diff 上实测，此前三个 pass 全部因截断丢失，返回零发现。
  拆分后，15/15 个 pass 完成，每轮 16-22 条发现。
  每个 pass 的计费输入从 65,748 降到 21,987 token。预算内的 diff 保持逐字节相同的
  单 pass 路径。在推理过程中被截断的回复，只在裁决已经完整时才会被
  抢救，永远不会被算成一轮干净。

## 实测质量

在 `SWE-bench Verified` 构造的 150 条语料上实测（11 个仓库的 75 条真实缺陷
diff 和 75 条干净对照），每条跑一次，后端 `mimo-v2.5-pro`。默认的三轮干净
设置下，条目级：recall 0.800，precision 0.588，F1 0.678。同一深度的发现级：
precision 40.1%，recall 49.3%，F1 0.442。从一轮干净提到三轮，召回上升
（75 条缺陷从抓到 52 条到 60 条），精度没动。把证伪门关掉，150 条全部以
`HOLD` 退出，75 条干净对照一条不剩。
同一份语料后来又用 `agnes-cn` 和本机 `qwen-27b-dflash` 跑过深度 1。
后者使用 `Qwen3.8-27B UD-IQ4_XS` 加 DFlash2，分别关闭和开启思考。
国际站 Agnes 档位梯子（none / xhigh / max）和 `onmi-gemini3.6` 也跑过同一深度。
表格在[评测结果](docs/EVALUATION.md)。

这些数字是没有误差棒的点估计，而且因为基准事实不同，不能跟其他工具公开
的数字比。完整的表格、语料构造和注意事项在
[评测结果](docs/EVALUATION.md)。

## 诚实的局限

- **跨仓影响分析只到一层直接调用。** 兄弟仓库在 code-review-graph 里注册过、
  并且自己建过图时，code-forge 会报告那个仓库里谁直接调用了改动的符号。
  这条发现是建议性的，不阻断评审。它只看直接调用，不看调用方自己又被谁调用。
  没注册过的仓库得到空结果，不报错。Chromium `Cq-Depend` 那种跨仓库的
  提交依赖它也不认识。
- **不会从反馈里学习。** code-forge 不会根据被驳回的发现或开发者偏好做
  调整。每次评审都是独立的。`code-forge trust` 只记录 `gate.yaml` 的
  哈希，跟哪些发现被驳回无关。
- **没有长期可维护性评分。** code-forge 不评估技术债的累积。SonarQube 的
  技术债跟踪是最接近的自动化近似，那个数字是它自己的估算，不是代码的
  可测量属性。
- **没有性能回归套件。** 没有等价于 Rust `perf.rust-lang.org` 的基准
  harness。code-forge 能告诉你一个测试开始失败了，不能告诉你一次改动让
  热路径变慢了。
- **R3 检查的是产物存在，不是覆盖证明。** 跨组件检查确认预期路径下存在
  一个集成测试文件；它不验证这个测试是否真的练到了改动的那段代码。一个
  存在但过时的测试也能过门。

静态评审（三轮收敛）只是一层。code-forge 从自己的 Phase 2 经历里学到的
教训是：9 次静态 pass 和 639 个 mock 测试漏掉了 3 个 bug，动态验证抓到了。
验证落地（测试套件 + 变异测试 + e2e 覆盖检查）才是论点，不是 pass 的数量。

## 依赖

- Python 3.12 或更新
- `jq`，bash 冒烟原语要用
- Claude Code 或兼容的 AI 编程助手，用来调用 skill
- `mcp` Python 包（可选，`code-forge-mcp` 要用）：`pip install code-review-forge[mcp]`

改 code-forge 本身要装 dev extras，测试运行器、linter 和变异测试运行器都在里面。
semgrep 单独一个 extra：声明、`PATH` 和 forge venv 必须钉同一条版本线：

```bash
pip install -e '.[dev,mcp,semgrep]'
code-forge doctor
```

在上游仍提供二进制的平台上，Semgrep 的准入版本最高为 1.190。Intel macOS（包括 Rosetta 下的
x86_64 Python）继续使用低于 1.183 的版本，因为上游已停止提供 Intel Mac 二进制。
Apple Silicon 请使用原生 arm64 Python。安装 extra 时会自动选择对应平台的版本范围。

`doctor` 会为每个声明的依赖打印一行 `python-deps`，装漏或版本不对当场就能看见。
没有这一步，症状要等到很晚才出现。例如，在 `>=3.4` 的要求下装了 mutmut 2.x，
每次变异测试都会以模块路径错误中止。这个错误看起来像评审本身的缺陷。

dev extra 钉死 `pytest==9.2.0`。目标测试合同固定为 CPython 3.14，包括变异沙箱内的解释器。
CPython 3.12 的既有资格仍保留在 `QUALIFIED_RUNTIMES`
（`src/code_forge/_gate_pytest.py`）中，以兼容已有运行时。
Forge 本身仍可安装在 Python 3.12 或更新的版本上。
Linux 持续集成 (CI, Continuous Integration) 候选使用 stock Ubuntu 26.04，
不放宽 AppArmor；installed-wheel 控制保留 Python 3.12 并增加 3.14。
源码绑定、既有 hosted 证据及尚待完成的提升门禁见
[验证计划](docs/stock-runner-qualification.md)。

classifiers 中没有为钉死的 pytest 认证的 Python 版本：3.13。

## 其他安装方式

### git clone

```bash
git clone https://github.com/HouMinXi/forge.git
cd forge
./install.sh
```

把 6 个 skill 从 `~/.claude/skills/<name>` 逐个软链到本仓库的
`skills/<name>`。钩子要手动装，见 `hooks/README.md` 和
`hooks/settings-snippet.json`。

## 启用提交门禁（R1）

`install-skill` 和 `./install.sh` 只安装评审技能。要在提交时执行检查，请单独安装钩子。

要在 CI 里跑这道门而不是作为本地钩子，见 [docs/setup-ci.md](docs/setup-ci.md)。

1. 在 `.code-forge/gate.yaml` 里加一节 `test:`。没有的话 `gate-check` 会以
   `gate.yaml must have a 'test' section` 退出：

   ```yaml
   test:
     command: [python3, -m, pytest, -q]
     timeout_seconds: 900
   ```

   对 `gate-check`，`command[0]` 必须是已知的运行器（`python3`、`python`、
   `pytest`、`cargo`、`go`、`make`、`npm`、`npx`、`node`）；不允许 shell 元字符。
   其他使用方保持原有 `command` 行为。

   默认情况下，`timeout_seconds` 也同时约束每次变异基线尝试；设置
   `mutation_baseline_timeout_seconds` 可为变异基线单独设上限。在 CI 模式下，
   基线超时意味着没有变异证据，评审会以
   `CI: mutation not measured: baseline tests timed out after Ns` 判为失败
   （`LOCAL` 模式则记录为 dismissed 跳过）。

   `mutation_command` 可选，缺省沿用 `command`。它选择 `mutation-check`、
   暂存 INDEX 检查、LOCAL L2 和 CI 评审（inline 与 detached）用于变异基线和
   执行的测试，因此大仓库可以让 `gate-check` 继续跑全量测试，而只对覆盖
   本次暂存改动的测试做变异测量。显式 `mutation_command` 与 `command` 使用
   相同的运行器白名单和 shell 元字符规则；它在 `gate.yaml` 加载时校验，
   早于任何变异入口执行；`command` 的列表形状在加载时校验，运行器白名单和
   shell 元字符则在 `gate-check` 执行时校验。缺省回退保持原有 `command` 运行器行为；
   另有一道防止配置文件注入的检查：写入临时 mutmut `setup.cfg` 的值（含回退 `command`
   参数和 `also_copy`）在生成临时 `setup.cfg` 文件写入时若含 CR/LF 换行字符即被拒绝；
   显式 `mutation_command` 参数中的 CR/LF 则在 `gate.yaml` 加载时提前拒绝。
   `mutation_baseline_timeout_seconds` 缺省沿用 `timeout_seconds`，限制每次
   变异基线尝试；`mutation_timeout_seconds` 缺省为 600，限制变异执行本身。

   默认情况下，提交代码需要 Forge 评审回执。要接受六镜头独立评审，可在 `gate.yaml` 顶层设置
   `review_policy: six-lens`（只接受六镜头）或 `review_policy: either`（先检查六镜头，不通过再走 Forge）。
   六份报告通过校验后，钩子不再要求 Forge 回执，也不重复调用模型评审。测试和变异检查照常执行。
   六镜头凭证无需签名，不能证明评审人身份。启用前请查看[凭证格式和适用范围](docs/configuration.md#commit-review-policy)。

2. 首次安装时，在仓库根目录运行：

   ```bash
   code-forge install-hooks
   ```

   升级工具不会自动更新已有钩子。重新运行 `code-forge install-hooks` 更新。
   重装会保留能识别的 `pre-commit` 和 `commit-msg` 备份调用。
   首次安装时，已有自定义钩子必须可执行，才会移为备份并接入调用链。
   如果任一条链无法确认，或原钩子／备份不可执行，安装器不会改动任何钩子或备份；检查后再试。
   更新后可用 `code-forge doctor` 检查。

3. 如果设置了 `git config core.hooksPath`，安装器会拒绝写入。
   在现有 `pre-commit` 的代码检查分支末尾，按顺序加入以下命令。
   如果已有旧版检查，请替换旧命令。确保 `code-forge` 在命令搜索路径中。

   ```sh
   code-forge verify --head INDEX || exit 1
   code-forge mutation-check --head INDEX || exit 1
   exec code-forge gate-check
   ```

   这段自定义钩子示例仍用 Forge 回执，不读取 `review_policy`。它只运行上述三项检查，`exec` 之后的命令不会执行。
   检查期间不要更改 `HEAD` 或暂存区。自动安装的钩子还会检查提交内容是否变化。
   前两项检查针对暂存区。最后一项运行工作目录的测试，未暂存改动可能影响结果。

skill 提供评审 pass；这道门根据测试结果决定是否允许提交。没有它，一次从没
跑过的编辑器内评审也能到达提交。只暂存了非代码文件（文档、配置、元数据，
比如 `.md`、`.yaml`、`.toml`、`LICENSE`、`README`）的提交会被钩子识别并
自动跳过门禁，不需要回执也不需要 `--no-verify`。暂存了那个集合之外的任何
文件，包括未知扩展名，整个提交都会重新触发门禁。

## 钩子（参考实现）

- `check_worktree.sh`：PreToolUse Edit/Write，拦住在主 worktree 里的编辑。
- `check_non_ascii.sh`：PreToolUse Write/Edit，检测美国信息交换标准代码范围之外的字符。
- `check_read_before_edit.sh`：PreToolUse Edit，要求 1:1 的先读后改比例。
- `check_review_tracker.sh`：PostToolUse Bash，跟踪评审轮次状态机。
- `check_git_commit_review.sh`：PreToolUse Bash，拦住未评审的提交。
- `check_git_push_review.sh`：PreToolUse Bash，拦住未评审的推送。

有些钩子含有环境相关的逻辑（Kerberos 认证、模式匹配），需要你自己改。
见 `hooks/README.md`。

## Bash 冒烟原语

`skills/smoke-test/test-library/shell/` 带 19 个可复用的 bash 断言函数，
除了 `jq` 没有别的依赖：

- `run_and_capture`、`run_concurrent`、`concurrent_wait`
- `assert_success`、`assert_failure`、`assert_exit_code`
- `assert_output_contains`、`assert_output_not_contains`
- `assert_stderr_contains`、`assert_stderr_empty`
- `assert_file_exists`、`assert_file_not_exists`、`assert_file_contains`
- `assert_json_valid`
- `assert_no_zombie`、`assert_temp_clean`
- `assert_no_command_exec`、`assert_no_command_exec_json`、`assert_no_path_traversal`

`test-library/` 处有一个向后兼容的软链指向
`skills/smoke-test/test-library/`，给从
[bash-smoke-primitives](https://github.com/HouMinXi/bash-smoke-primitives)
迁移过来的用户。

## 文档

- [路线图](docs/ROADMAP.zh-CN.md) -- 已发布的里程碑、当前的和接下来的
- [评测结果](docs/EVALUATION.zh-CN.md) -- 在 `SWE-bench Verified` 语料上的评审质量实测
- [设计参考](docs/REFERENCES.zh-CN.md) -- 设计依赖的论文，以及每篇拿来做什么
- [docs/manual.md](docs/manual.md) -- 端到端走查（中英对照）
- [docs/configuration.md](docs/configuration.md) -- 逐字段的配置参考
- `evidence/cross-model-complementarity.md` -- 为什么是 3 个不同的评审 pass
- `evidence/design-iterations.md` -- 评审流程是怎么演进的
- `evidence/ground-truth-verification.md` -- 为什么冒烟测试必须注入 bug
- `evidence/shell-assertion-footguns.md` -- 5 个 bash 特有的坑
- `evidence/v9-model-coverage-matrix.md` -- 4 个模型的覆盖数据
- `hooks/README.md` -- 钩子安装与改造指南

## 参与

问题和讨论：<https://github.com/HouMinXi/forge/issues>。

## 许可证

Apache-2.0
