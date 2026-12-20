# Forge 路径证据 WIP（离线）

这一版只拼出「状态写入 → 条件提前返回 → 后面的动作」的源码证据，不评价问题、不记 clean pass、不改 Forge 默认三轮。

## 复跑

需要 Node.js（本次为 24.22.3）、TypeScript 6.0.3，以及含有清单中 Git 对象的本机 OmniRoute。不会检出、安装依赖、运行 OmniRoute 或联网。冻结脚本需 Git 支持 `--attr-source`，在临时空仓库只读借用提交对象；属性取自冻结提交，不继承本机的 diff 排序。

```sh
export OMNI_REPO="$HOME/code/OmniRoute"
export FORGE_TYPESCRIPT="$OMNI_REPO/node_modules/typescript"
node --test path-evidence.test.cjs
node path-evidence.cjs "$OMNI_REPO" cases.json initial > initial.json
node path-evidence.cjs "$OMNI_REPO" cases.json repair > repair.json
sha256sum -c replay.sha256
python3 test-freeze-holdouts.py
python3 freeze-holdouts.py "$OMNI_REPO" > holdouts.replay.json
cmp holdouts.json holdouts.replay.json
```

- [#20409 原版](https://github.com/cheaper-inference/OmniRoute/commit/7c7b7af439b959418bf4f7d0377d8d516e416fce)：写记录 L800，预算条件 L804、返回 L809，动作 L897。预算控制这一行是 `claim_guard_effect`。
- [同基底修复版](https://github.com/cheaper-inference/OmniRoute/commit/aed73870314cbbe783364fbec6da8883a1b88061)：预算条件 L771、返回 L776，写记录 L791，动作 L865。同一个预算控制变成 `guard_claim_effect`。修复版仍有别的取消/退出路径，不能用这项对照宣称全文件无 bug。
- 两版均保留真实 Git 字节摘要、文件与行号、外层条件、局部 helper 或显式输入文件中的工厂方法证据。不从评论、测试文本或未来回滚中读取答案。

## 能做什么，不能做什么

输入先指定源码范围和业务词汇（对象字面量的状态字段、状态值、动作名），工具自动找代码位置。不是自动识别业务语义，也不读仓库之外的依赖。支持窄范围的 TypeScript 函数、局部调用、显式导入中的简单工厂方法、条件返回、直接 for 循环和直接动作调用；提取不到不等于没问题。它不是完整控制流图，不证明条件可满足、同一逻辑目标的数据流、被调用函数一定写成功、异常是否会发生，或跨轮运行轨迹。显示的源码片段每段有长度上限，以对应 Git blob 原文为准。输出不能直接作为 finding 或升级门禁。

## 留出验证门槛

`holdouts.json` 冻结两份上游最早观察到的自动审核版本，并核对当时报告的 base 是 head 的唯一父提交；不能仅靠历史元数据证明 PR 创建瞬间的 head。它们是**待验证的留出输入**，不是已覆盖案例。这里只封存来源合约及 diff 摘要，不把机器人评论或修复提交放进模型输入。没有为这两份输入事后调整抽取器，是否落在当前支持的语言/状态机制仍须先核查；不支持计为缺覆盖，不偷换样本或算干净。

A 用当前证据布局；B 用相同冻结源码加本工具的路径证据。两边模型、短格式、输入预算、输出上限和重试规则一致，替换同预算的证据区而不是给 B 更多上下文。先锁范围、角色选择和调用预算，再运行；先按无组别的候选逐项核实真实根因和误报，再揭组别。B 至少多抓一个有独立源码依据且已复核的根因，不丢 A 已抓到的根因、不增加误报，才值得下一轮；无法做同范围对比则不计分。这一包没有模型调用、盲评结果或上线结论。

## 开发对照：让同一条断言实际区分原版与修复版

```sh
FORGE_TYPESCRIPT="$HOME/code/OmniRoute/node_modules/typescript" \
  node development-control.cjs "$HOME/code/OmniRoute"
```

仅从上述两份固定的公开 Git 提交取重试循环片段，用本地桩代替真实请求，不运行整个应用、不使用模型或网络。只使用可信的本地 TypeScript 安装及这两份源码；Node 的 `vm` 不是执行任意不可信代码的安全沙箱。

- 预算用尽：两版均走 `max_attempts_exceeded`，且请求桩均未调用。同一条「不得记派发」断言原版因留下派发记录而报 `FAIL_EXPECTED`，修复版报 `PASS`。
- 预算正常：两版都记录派发并调用请求桩，防止只因整个执行路径没跑而误判通过。
- 命令退出 0 表示上述正反预期均得到验证。此例已用于开发，不计入留出集或召回率；也不代表整个文件干净、评审通过或默认行为有变。
