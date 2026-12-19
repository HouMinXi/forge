# 路线图

[English](ROADMAP.md)

审查证据、抓虫和性能进展见[审查流水线路线图](review-pipeline-roadmap.zh-CN.md)；性能实验详见[英文性能路线图](review-performance-roadmap.md)。

已经发布的、正在测的、接下来要做的。日期是里程碑在 `main` 上收口的那一天。每一条都能在代码树或 `git log` 里找到对应物，没有把计划写成功能的情况。

## 已发布的里程碑

| 版本 | 主题 | 收口日期 | 加了什么 |
|---|---|---|---|
| v2.0 | 基础 | 2026-05-20 | 把评审循环做成状态机：五种处置（CONFIRMED / UNCERTAIN / DISMISSED / FIXED / PENDING），LOCAL / CI / HOLD 三种模式，连续干净轮计数器，十个退出码，每个工作区一把文件锁。 |
| v2.1 | 动态门禁 | 2026-05-27 | 真正的 `pre-commit` 钩子，跑测试套件、发现新失败就拦（`gate-check`、`install-hooks`）；静态评审之后按 diff 范围做变异测试；跨组件覆盖启发式；每个 pass 一份回执，外加 `code-forge verify`。 |
| v2.2 | 可信的评审执行 | 2026-06-04 | 可插拔的评审后端，按 `FORGE_BACKEND` 解析；outlet 选择（subprocess / inline / subagent），后端不可达时关门失败；lint 层的 Python 工具链自动探测。 |
| v2.3 | 后端接线 | 2026-06-09 | Anthropic、OpenAI 兼容和 Vertex 三种 API 后端端到端接通并自用；评审者独立，调用方模型永远不给自己的 diff 打分；卡住的评审有解围机制。 |
| v2.4 | 诚实的绿灯 | 2026-06-15 | 信任门：仓库自带的 `gate.yaml` 没有显式 `code-forge trust` 就不能把 API key 指向外部地址。配置流向 shell 的污点规则，修复验证，裁决诚实性，代码图分诊，守护进程状态。 |
| v2.5 | 可发布与跨仓库 | 2026-06-26 | `gate.yaml` 自带 JSON schema 和行内注释；横跨两个仓库的改动联合评审；连续超时熔断（退出码 6）；截断假绿守卫；评审者金丝雀；死代码误报过滤。 |
| v2.6 | 落地 | 2026-06-29 | 五家国内 API 服务商的重试和错误码处理；按改动声明意图契约（`--contract FILE`）；`code-forge-mcp`，给 IDE 客户端用的 stdio MCP 服务器。 |
| v2.7 | 服务商能力 | 2026-07-01 | 按服务商透传参数和 SSE 流式；MCP sampling，让客户端自己的模型订阅充当评审后端；一轮 55 条发现的可用性整改。 |
| v2.8 | 上手与吞吐 | 2026-08-16 | 用户级配置 `~/.config/code-forge/config.yaml`；`setup-mcp`；三个评审 pass 并行跑；诚实的部分结果，带 `passes=N/M`；`--focus` 参数；Go / C / C++ / Java / JS / TS 的 lint 支持；`doctor` 审计哪些工具真的跑了。 |
| v2.9 | 环境落地 | 2026-08-30 | 每条发现都带认知依据。环境清单分层（declared / observed / absent）。裁决之前先在一次性目录里执行被评审的 diff，lockfile 用 sha256 校验。大 diff 沿 def-use 关系拆开评审，不再静默截断；`doctor --live` 探测真实后端。 |

每一行背后的提交范围和分阶段证据在项目规划文件里的里程碑归档中；上表是面向用户的摘要。

## 当前进展（2026-12-07）

以 [main 的 `295a7197`](https://github.com/HouMinXi/forge/commit/295a71978748dd13bf8c42383417719147ca6f27) 为准。
原计划仍属于 **v3.0 评审质量实测**；旧标题「v3.1，拆分评审」是规划标签，
不代表已发布版本或另一个已验收里程碑。详见[原分阶段计划](gsd/ROADMAP.md)。

| 原计划 | main 已有什么 | 还差什么 |
|---|---|---|
| Phase 56–58：指标、语料、深度和消融 | 已有评测器、150 个基于补丁的样本，以及[深度与证伪消融记录](EVALUATION.zh-CN.md)。 | 这是补丁语料的历史结果，不等于 Phase 60 的完整源码检出。 |
| Phase 59：判断线（A1–A4） | 畸形证伪回复记为错误，不算「不确定」。[20 条人工标注校准](../tests/calibration/falsify/README.md)记录首轮实测 8/20；[原计划快照](gsd/ROADMAP.md)记录后来达到 13/20。 | 13/20 没达到原定 18/20，本文未登记新的同条件结果。保留基线，不为勾清单拆提示词。 |
| Phase 59：证据线（B1–B4） | 已有[上下文来源合同](../src/code_forge/context_sources.py)和[提示词接线](../src/code_forge/factories.py)（B1/B2）。[#574](https://github.com/HouMinXi/forge/issues/574) 有限结案：4 个合成留出样本、24 份有效响应。两组都发现同样的 2 个独立预置回归，在 2 个干净对照上都没有误阻塞；定向组多报的一条是重复项。只签收 1 个真实修订案例，未做独立计时人工对照。 | 在这 4 个合成样本上，未观察到额外的独立真问题，保留基线。这不证明两组等效，不替代 B3/B4，不切默认，也不算生产 Step 3.5 验收。 |
| Phase 59.1：审查镜头 | [#284](https://github.com/HouMinXi/forge/pull/284) 已交付独立信任、默认关闭的开关。 | 镜头开关对比（LENS-03）还要等 EVAL60-01 冻结语料；只替换补充材料的 A/B 不是这个对比。 |
| Phase 60：完整检出与对照 | [准备记录](gsd/phases/60-full-checkout-corpus-and-comparison/preparation-20261010/PREPARATION-PROPOSAL.md)显示，当时 75 对里只有 1 对完整源码仅作上下文验收，其余 74 对在当时范围内未获准入。 | 这个修订上没找到已验收的完整检出清单或 Phase 60 匹配结果。历史数量不是今天的盘点。源码盘点可以先做；正式匹配对照（EVAL60-02）须等 EVAL60-01 语料通过验证，并验收 [Phase 59 的调查能力](gsd/ROADMAP.md#phase-59-judgment-and-evidence)：受限源码与调用关系查询、受控实验和调用审计。 |

### 其他跟踪事项

- [#33](https://github.com/HouMinXi/forge/issues/33) 按有限范围结案：
  `# noqa` 位点、固定样本的执行证据、已注册跨仓直接调用方、重复遍历计数。
  不算完整 R3、耗时性能回归、多跳或反馈学习。
- [#70](https://github.com/HouMinXi/forge/issues/70) 和
  [#631](https://github.com/HouMinXi/forge/issues/631) 按各自范围结案。
  普通单仓 CI CLI 子进程评审在省略报告选择器、且本轮终态与裁决一致时，
  默认向 stderr 输出分类摘要。
  JSON 报告仍须显式启用，普通 MCP 默认沿用旧呈现方式。[手册](manual.md)另行记录了
  单独交付的 LOCAL 文本摘要。SARIF 计数和门禁未改。
  [#400](https://github.com/HouMinXi/forge/issues/400) 是仍开放的变异诊断报告提案。
- [#537](https://github.com/HouMinXi/forge/issues/537) 仍是仅影子评估的稀疏镜头提案；
  [#572](https://github.com/HouMinXi/forge/issues/572) 另行验收现有用户服务启动。
  [#85](https://github.com/HouMinXi/forge/issues/85) 由维护者推进，原生子进程变异资格未记为完成。

### 下一步：刷新 Phase 60 的源码盘点

沿用原来的 75 对，不另造一套语料。先复核原来固定的那一对，再在有限范围内试下一对。
交一张可复核的表：原始每对一行，记录基线树、派生树、补丁方向、源码可取性及缺失原因。
区分「尚未检查」「已检查但不可用」「符合源码准入」；不换样本。
第二对即使没成功，盘点仍可交付。盘点不等于 EVAL60-01 语料冻结，
也不授权启动 EVAL60-02 或 LENS-03。

## 延期或不在范围内

裁决前执行容器化（Phase 53b）仍等真实需求。反馈学习、技术债评分、通用性能基准，
以及超出已注册直接调用方的跨仓分析，不在支持范围内。
[README 的局限](../README.zh-CN.md#诚实的局限)仍是支持边界。
