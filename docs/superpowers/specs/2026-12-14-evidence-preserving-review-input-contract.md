# 证据保全离线回放：最小输入契约与 fixture 草案

本文补充 [首期范围 spec](2026-12-14-evidence-preserving-review.md)，目标为 Forge #677。仅定义实现验收，不实现采集器、回放器或生产接线。起草时 PR head 为 `68e30dafc869287243d1bb0f00ecf7f17080c7c2`。

## 1. 先证明宿主工件可消费

首个实现 PR 必须指明现有宿主记录的生产位置、格式和缺失字段，并交付一份通过真实宿主记录路径生成的合成 fixture。可以使用合成 Git 仓库和假后端；不得联网、付费调用、执行被审代码或开启生产默认开关。手写模板不能替代宿主采集验收。

若现有记录不能绑定精确请求、patch 和响应，则先实现测试专用采集适配器。不得从文件名、时间戳、模型字段或另一次重试反推归属。旧 attempted 工件缺少绑定时标为 unavailable；不能宣称它没有候选。

宿主生成仅描述记录来源，不是密码学真实性证明。同用户可改写的清单与文件，即使摘要一致，也不因此成为防篡改证据。回放只接受明确登记的采集适配器及版本；未知适配器拒绝，不从不可信工件加载或执行适配器代码。

## 2. 最小输入清单模板

以下是待实现接口的模板，不是可运行 fixture。尖括号字段必须由宿主生成；不得把占位值或全零摘要当有效身份。`request.json` 是宿主输出的凭据剥离请求记录；不保存 Authorization、Cookie 或 API key。其摘要只绑定所保留的记录，不证明网关实际路由或上游服务身份。

```json
{
  "schema_version": "forge-offline-candidate-input-v1",
  "capture": {
    "adapter_id": "<registered-host-adapter>",
    "adapter_version": "<version>",
    "producer_revision": "<exact-forge-revision>",
    "run_id": "<host-run-id>",
    "call_id": "<host-physical-response-id>",
    "pass_name": "qodo",
    "attempt_index": 1,
    "complete": true
  },
  "host_binding": {
    "record_path": "attempt-binding.json",
    "record_sha256": "<sha256>",
    "record_bytes": 1
  },
  "subject": {
    "repository_id": "fixture/evidence-replay",
    "object_format": "sha1",
    "base_commit": "<full-base-oid>",
    "base_tree": "<full-base-tree-oid>",
    "head_commit": "<full-head-oid>",
    "head_tree": "<full-head-tree-oid>",
    "patch": {
      "path": "subject.patch",
      "sha256": "<sha256>",
      "bytes": 1,
      "scope_paths": ["svc.py"],
      "render_profile": "<versioned-canonical-profile>"
    },
    "files": [
      {
        "path": "svc.py",
        "change_kind": "modified",
        "base_mode": "100644",
        "head_mode": "100644",
        "base_blob": "<full-base-blob-oid>",
        "head_blob": "<full-head-blob-oid>",
        "head_sha256": "<sha256>"
      }
    ]
  },
  "request": {
    "record_path": "request.json",
    "record_sha256": "<sha256>",
    "record_bytes": 1,
    "prompt_path": "prompt.utf8",
    "prompt_sha256": "<sha256>",
    "prompt_bytes": 1,
    "subject_patch_sha256": "<same-patch-sha256>"
  },
  "response": {
    "path": "reply.utf8",
    "sha256": "<sha256>",
    "bytes": 1,
    "capture_kind": "complete-model-content-utf8"
  },
  "original_pass": {
    "integrity": "incomplete",
    "rejection_code": "pass_excerpt_evidence_failed",
    "diagnostic_path": "pass-validation.json",
    "diagnostic_sha256": "<sha256>",
    "diagnostic_bytes": 1
  }
}
```

所有 bytes 均为实际文件字节数；示例中的 1 只是结构示意。请求记录内部必须重复绑定 run_id、call_id、pass_name、attempt_index、subject 身份、patch 和 prompt 摘要；清单与记录不一致时拒绝。模型自报的 call_id 不参与归属判断。

`reply.utf8` 精确定义为宿主完整接收的单个逻辑模型回复内容的 UTF-8 字节，必须在严格 JSON 解析、修复和引文校验之前保存。它不是 HTTP/SSE 传输原始体。流式拼装、continuation、自动纠错或多次请求合并的回复，若采集适配器不能给出明确来源链，首期标 unavailable，不能声称单次原始回复。物理尝试各自隔离；不得把不同尝试的候选或引文拼成一个回复。

### 宿主采集时的关联记录

`attempt-binding.json` 是登记过的宿主适配器在采集时写出的关联记录，不是回放器根据外层清单、文件名、时间戳或内容相似度补算的索引。实际发送边界锁定 `run_id/call_id/pass_name/attempt_index`、冻结 subject 身份、精确 patch、凭据剥离请求及 prompt；接收边界将解析前的回复内容绑定到**同一次物理尝试**。验证边界只允许把由该回复产生的原 pass 诊断关联回来。某个 pass 有多个尝试时，不得用另一次回复或按 pass 汇总的诊断填空。

关联记录必须版本化，记录适配器 ID、版本和生产者版本，载明上述身份，以及 patch、请求记录、prompt、回复内容、诊断五个工件的 SHA-256 和字节数。宿主应在五项都完成且归属可证明后才发布完整记录；旁车不得覆盖原件。回放先核对关联记录自己的摘要、长度和版本，再将其身份及各工件的摘要、长度分别与外层清单和实读字节比较。关联记录缺失或未完成标 `unavailable`，已存在但身份或字节冲突标 `rejected`。不加签名；该约束只检测绑定不一致，不声称能发现攻击者同时重写关联记录、内容和清单。

答案不放进请求清单或 prompt。另存 fixture 的 `expected.json`，列出原始候选序号、期望准入结果及原因码，仅由测试评分器读取。具体代码包路径和外壳结构在实现前对齐现有严格解析器；此模板不另造模型回复格式。

## 3. 精确 patch 与 blob 是两个独立约束

- patch 为该宿主请求实际使用的精确补丁字节；保存字节、摘要、scope 和渲染配置。受支持的请求适配器必须证明它与 prompt 中实际送审的 diff 对应，不能仅凭可编辑的 subject_patch_sha256 自报字段放行。
- 根据 base/head 原始对象和 scope 重建 canonical patch，与捕获字节逐字节比较。固定 diff 算法、上下文、前后缀、重命名策略、属性来源和影响渲染的 Git 配置；禁用 replacement、external diff、textconv 及隐式拉取。不能重建或 profile 不支持时标 unavailable；字节不符拒绝，不静默换一份补丁。
- blob 验证文本来自该版本；patch 验证锚点属于该次改动。引文逐字正确但锚点只在未改动上下文行，仍拒绝。首期主锚点范围必须落在 patch 的新增目标行；不得用上下文行凑范围。引文范围单独记录，可含相邻未改动行，但必须覆盖主锚点并与目标 blob 完整匹配。
- 校验 head/base tree 与 commit 对应，blob 与 tree 路径和 mode 对应。仓库名只是命名空间，不能替代对象身份或证明仓库来源。

## 4. 三层校验与旁车输出

| 层 | 拒绝条件 | 影响 |
| --- | --- | --- |
| 响应外壳 | 非法 UTF-8／JSON、重复键、缺 findings 数组、调用绑定冲突、摘要或长度不符 | 整份响应不准入 |
| 单条候选 | 结构、路径、坐标、锚点、自身引文或 blob 身份不符 | 只拒绝该候选 |
| 原 pass 完整性 | 原有背景引文、覆盖或完整性失败 | 不获信用；不撤销其他候选的独立证据 |

不得使用会先验证整个候选数组并连坐失败的转换器。背景引文不能替代候选引文。候选序号取过滤前 findings 数组的零基下标，排序和过滤后不得重编号；候选身份由版本化结构编码的 run/call/attempt/原始序号确定，不能靠描述或行号去重。

旁车明确包含 `review_credit: false`。候选准入只有 `pending_semantic_review`、`rejected`、`unavailable`；不得输出 CONFIRMED、PASS 或生成现有门禁可读回执。原因码版本化并与自由文本分离。正常 pass 不进入抢救，记录 `not_applicable`，不改其原件或信用。成功处理完一批输入与候选是否准入分开：拒绝数、不可用数、跳过数和完成状态必须可见，不能把空候选当干净评审。

## 5. 必补边界与最小验收矩阵

1. 好候选、坏候选和坏背景引文共存：好候选恰好一次待复核，坏候选独立拒绝，pass 仍不完整。
2. 引文在 blob 正确但锚点是 patch 上下文行：拒绝；只给有效新增行锚点时通过证据准入。
3. 交换 call、attempt、pass、patch、prompt、回复或诊断：不准入。单独覆盖两条对照：只换同补丁的另一物理尝试回复，或只换另一物理尝试的 pass 诊断；各自重算外层清单的摘要及长度，保留原 `attempt-binding.json`，两个对照均须拒绝。
4. 文件、诊断、宿主关联记录或采集完成标记缺失：unavailable；文件存在但摘要、长度、tree/blob 身份冲突：rejected。缺失不等于零候选。
5. 非法 JSON、任意层重复键、非有限数字（至少分别覆盖 `NaN` 与 `1e999`）及结构／深度超限：响应外壳拒绝；坐标为布尔、浮点、零、负数、倒序或越界：单条拒绝。现有 `loads_reply_json()` 的重复键与深度检查不能替代对非有限数字的外壳校验。
6. CRLF、LF、末行无换行、制表符、缩进和 BOM：实现须写明逐字匹配规则并给正反 fixture；不做 `.strip()` 或隐式换行归一化。只允许 JSON 解码产生语义字符串，不额外修补文本。
7. 工件路径逃逸、绝对路径、符号链接、非常规文件、读取期间被替换：拒绝安全违规；数量、文件大小、总字节和运行时间有界。不跟随模型提供的路径读取仓库外文件。
8. 删除／重命名、symlink、gitlink、二进制、非 UTF-8、INDEX／WORKING：明确 unsupported 原因；不从当前工作树补证。Git 对象缺失不得联网拉取。
9. 同一候选重复出现在不同数组位置：保留两个原始身份，不做语义合并；本期不计算最终根因数。
10. 两次回放旁车内容一致，重试或并发不覆盖原始输入；遇部分写入不得发布完整成功标记。输出目录不得覆盖任何输入或原评审工件。
11. 首个 fixture 必须由真实宿主采集路径加假后端生成；同时交付生成说明、明确 producer 版本、无凭据工件及预期答案。生成不代表执行被审项目或模型。
12. 关闭实验／正常回复对照保持原入口的 prompt、输出、退出状态、请求数和 clean-round 行为。fixture 通过不等于语义缺陷验证，更不批准生产启用。

首期只以这些输入绑定、逐条准入和可复跑输出验收；新增 L2、缩进容错、自动上下文检索或门禁资格均另行评审。
