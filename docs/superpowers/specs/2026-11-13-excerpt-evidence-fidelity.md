# 摘录证据保真：模型抄不准行首缩进的设计选项

日期：2026-11-13
状态：待评审（文献门已过）

## 现状

forge 的 L1 评审要求每一路 pass 返回 `code_excerpts`：文件、起止行、以及逐字复现的源码内容。
`verify.assess_excerpt_evidence` 拿冻结 post-image 逐行比对，行尾空白忽略、行首空白不容忍；
只差行首空白的摘录判 `UNTRUSTED`（`verify.py:1386-1439`）。这个取向是对的：Python 的缩进有语义，
放宽等于放行不忠实证据。

提示词把改动以注解 diff 呈现：每行前缀 `[+ 3585] +`（新增）或 `[ 3586] …`（上下文），
并要求模型剥掉方括号列与 `+/-` 标记后原样复现右侧代码（`diff.py:739-775`）。
另有纯文本 post-image 块（`cli.py:1423-1500`），但只取每个 hunk 前后 40 行，
且单文件读取上限 50 KiB（`cli.py:1455`）。

## 问题

在 forge 自身这份改动上连跑 4 轮本地评审，每轮都因回执证据被拒而 FAIL。把回执里的摘录逐行对齐源码后：

| 分类 | 行数 | 占比 |
|---|---|---|
| 逐字一致 | 56 | 60.2% |
| 仅行首缩进不同 | 37 | 39.8% |
| 文本内容写错 | 0 | 0% |

缩进差异不是随机噪声：真实 28 空格 → 模型 0、32 → 4、36 → 8、40 → 12，**恒定减 28**，
即整块按其自身最小缩进做了 dedent。

### 为什么 dedent 会发生在这次改动上

被引用的 `src/code_forge/machine.py` 是 286 249 字节（约 279 KiB），超过 50 KiB 读取上限，
纯文本 post-image 只保留文件前 50 KiB；注解 diff 里的引文区在第 3585 行附近，落在截断之外。
模型手上只有带方括号和 `+/-` 前缀的注解行，必须自己剥前缀再把多行拼回去；
拼接时它把整块当一个代码块，按最小公共缩进做了 dedent。

另一类失败是输出截断：一条摘录声明 63-77 行却缺第 77 行，另一条声明 66 行只带 31 行。

## 文献

| # | 来源 | 结论 | 与本设计的关系 |
|---|---|---|---|
| 1 | Aider，《LLMs are bad at returning code in JSON》，2024-08-14，<https://aider.chat/2024/08/14/code-in-json.html> | 让模型把代码放进 JSON 会降低代码质量：引号与转义负担导致语法错误增多；基准为 Exercism Python 133 题，5 次运行取通过率均值，纯文本格式优于 JSON | 直接支持「不要要求模型在 JSON 里复现代码内容」，指向方案 C |
| 2 | Naik、Alenius、Fried、Rose，《CRScore: Grounding Automated Evaluation of Code Review Comments in Code Claims and Smells》，arXiv:2409.19801，2024-09-29（v2 2025-03-16） | 无参考评审质量度量，把评分锚在代码里的 claim 与 smell 上；与人工判断的 Spearman 相关 0.54 | 支持「把评审声明锚到代码坐标」的取向，说明坐标本身是可验证的一等证据 |
| 3 | Glukhov 等，《Diff-XYZ: A Benchmark for Evaluating Diff Understanding》，arXiv:2510.12487，2025-10-14（v2 2025-11-17） | diff 表示形式影响模型表现：大模型上 search-replace 格式最好，结构化 udiff 变体略弱；小模型对格式不敏感 | 说明注解 diff 不是中性载体；把「剥前缀」这一步交给模型是有代价的 |
| 4 | yepengfan/agent-registry，`skills/pr-review-loop/scripts/ground_findings.py`，<https://github.com/yepengfan/agent-registry> | 校验 `quoted_code` 是否与给定行区间一致，不一致就丢弃并统计 hallucination_rate；其 `normalize()` 逐行 strip 并压缩空白 | 同问题的现成实现：它选择放宽缩进，我们选择不容忍。可对照，不照抄 |
| 5 | GitHub Docs，《REST API endpoints for pull request review comments》，<https://docs.github.com/rest/pulls/comments> | 行内评论按 `line` 锚定，位置必须在 diff hunk 内，`position` 参数正在退场 | 说明「坐标」是平台原生的一等字段，内容不是锚定所必需 |
| 6 | reviewdog，<https://github.com/reviewdog/reviewdog> | 只对改动行发评论，`filter-mode` 控制越界结果 | 同类工具的通行做法：坐标 + 过滤，不要求模型复述原文 |

四路检索中 context7 只返回库文档（pytest、assert 类库），与本主题无关，记为该路无可用材料。
tavily 的 Claude Code Review「发评论前先验证候选问题」来自第三方汇总文章
（<https://www.startearly.ai/post/top-11-ai-code-review-tools>），属二手证据，只作旁证。

## 方案对比

| 方案 | 做法 | 成本 | 效果预期 | 风险 |
|---|---|---|---|---|
| A 提示词加禁令 | L1 提示词加一句：保留行首空白、逐字符复制、禁止 dedent | 低（改提示词 + 重算字节一致性 oracle） | 未知，靠模型服从 | 模型可能照旧归一化；改提示词要重算 `l1_prompt_digests_pre_p59.json` |
| B 补齐大文件的纯文本上下文 | 超 50 KiB 的文件不再截前 50 KiB，改为按 hunk 区间读取并渲染前后 40 行纯文本 | 中 | 高：引文区在纯文本块里可见，模型无需从注解行重建 | 提示词变长，需按 hunk 数设总预算 |
| C 内容由宿主填充 | 模型只给 `start_line`/`end_line`，`content` 由 forge 从 `_extract_post_image_lines` 填 | 高（改契约、schema、证据语义） | 最高：该类失败消失 | 证据含义从「我读过这几行」退化为「我指向这几行」，削弱伪造防护 |

方案 B 是针对性修复：实测根因是「引文区不在纯文本块内」，而不是「模型天生不会抄」——
同一批回执里文本内容错误为 0，说明模型读懂了代码，只是重建时丢了缩进。

## 建议

先做 B，再做 A 作为兜底；C 作为 B+A 无效时的备选，不在本轮动契约。

## 验收

在同一候选上连跑 3 轮本地评审，比对基线：

| 指标 | 基线 | 目标 |
|---|---|---|
| 仅缩进不同的摘录行占比 | 39.8%（37/93） | < 5% |
| 因回执被拒导致的 `RECEIPT_INVALID` | 每轮至少 1 次 | 0 |
| 产品面误报 | 0 条成立 | 不增加 |

## 数据夹具类（JSON/YAML 等生成或快照数据）

A+B 之后仍有稳定阻塞：`tests/fixtures/l1_prompt_digests_pre_p59.json` 的单行摘录被模型抹掉缩进，
判成 `RECEIPT_INVALID`。这类文件不是代码，逐行抄写既无评审价值也不可靠。

### 文献

| # | 来源 | 结论 | 与本设计的关系 |
|---|---|---|---|
| 7 | trusty-review 的 `FileFilter`（规格 REV-201/202），<https://docs.rs/trusty-review/latest/trusty_review/pipeline/diff_analyzer/file_filter/index.html> | 在送模型前做文件级噪声过滤，把文件分成 Kept / Dropped / SummaryOnly；lockfile、快照、生成代码直接丢弃，fixture/i18n 超过行数阈值转 SummaryOnly；原文点名称之为「fixture-churn problem」 | 直接先例：夹具类不该逐行评审，应转摘要 |
| 8 | difftastic，<https://difftastic.wilfred.me.uk> | 基于语法树的结构化 diff，空白与换行不进语法树，因此格式变化不算改动；支持 JSON 等格式 | 说明「按结构比较、忽略排版」在工程上可行 |
| 9 | RFC 8785 JSON Canonicalization Scheme，Rundgren 等，2020-06，<https://www.rfc-editor.org/rfc/rfc8785.html> | 定义 JSON 的规范序列化：属性按 UTF-16 码元排序、基本类型固定表示、无多余空白，产出可哈希的确定形式 | 提供「等价 JSON 有同一字节形式」的标准，可做摘要式证据 |
| 10 | jd（josephburnett/jd），<https://context7.com/josephburnett/jd> | JSON/YAML 的结构化 diff 与 patch，支持 RFC 6902 与 RFC 7386 | 说明数据文件可以按结构比对而不是按行 |

### 选项

| 方案 | 做法 | 成本 | 效果 | 风险 |
|---|---|---|---|---|
| D 类级摘要 | 按路径与扩展名识别夹具/生成数据，移出摘录契约；改为文件级摘要（行数、顶层键变化），发现问题仍可报，按文件锚定 | 低 | 直接消掉该类 mismatch | 数据文件失去逐行证据，需定义「哪些算夹具」并防误伤源码 |
| E 结构证据 | 对 JSON/YAML 要求 JSON Pointer + RFC 8785 规范摘要代替逐字引文；校验时解析两侧、按指针比对子树 | 中 | 缩进与键序无关，证据仍可验证 | 需要解析器与新增 schema 字段；非 JSON 数据退回类级摘要 |
| C 宿主填内容 | 模型只给坐标，内容由宿主填 | 高 | 一并消掉抄写误差 | 证据语义整体弱化，影响所有文件 |

### 建议

先用 D 处理夹具类（与成熟管线的做法一致），E 作为需要保留数据文件证据时的升级路径；
C 继续留作全局兜底，不因这一类问题提前动契约。

## 风险与边界

- 不接受「缩进差异判 VALID」：Python 缩进有语义，放宽等于放行不忠实证据；方案 A/B 都不改校验语义。
- 输出截断是另一类失败（模型提前停），B 不解决，需要单独的复现与度量。
- 方案 C 若实施，须单独评审，并与 `context_quotes` 的语义边界一起重新界定。
