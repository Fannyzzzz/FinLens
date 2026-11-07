# FinLens 架构与设计取舍

> 2026-11-07 重构后版本：单入口、本地+联网并行、结果型评测。旧的 `demo/live`、`web-only`、固定单指标流程和 `DemoModel` 已删除。

## 1. 控制流

```mermaid
flowchart TD
    Q[问题 + session] --> I[AdviceIntentGuard 意图守卫]
    I -->|投资/股票建议 high·medium| X[固定拒绝 out_of_scope<br/>零检索、零工具]
    I -->|事实查询 / uncertain| R[Resolver 解析]
    R -->|公司多候选 / 指标不支持| C[clarify：候选 + 等待选择]
    R --> SM[EntityMemory 指代解析]
    SM --> G[EvidenceBroker<br/>本地 + 联网并行 Gather]
    G --> E[EvidenceStore 全量证据<br/>origin=local/web]
    E --> COV[CoveragePlanner 覆盖表]
    COV --> M[ModelInput：证据目录 + 覆盖缺口 + 最近观察]
    M --> D[模型 JSON 决策]
    D --> P[parse_decision 严格 Schema]
    P -->|Action| T[只读工具：定向补查]
    T --> RR[Reranker / HybridReranker]
    RR --> E
    P -->|Finish| V[validate_ids + 冲突 + 渲染]
    V --> TR[Trace JSON]
    COV -->|足够 / 收益有限 / 预算尽| V
```

一条请求只有一条流水线：

1. **意图守卫**：模型语义分类，high/medium 置信度的投资建议直接固定拒绝。
2. **解析**：公司（本地别名/代码/启发式/会话记忆）、指标（4 个规范指标）、期间。歧义或指标不支持 → `status=clarify`，不调用工具。
3. **并行取证**：`EvidenceBroker` 同时跑本地工具和 `web_search`；每个渠道独立超时、独立失败，不互相拖垮。
4. **ReAct 补查**：系统已经把初始证据取回来了，模型只在覆盖表指出缺口时做定向补查，不再负责“先本地还是先联网”。
5. **校验与渲染**：模型只提交证据 ID，验证器检查可见性、口径、冲突并生成最终文本。

## 2. 来源与并行取证

- `Config.sources` 是显式集合：默认 `("local", "web")`；`--local-only` 只保留本地。没有隐藏的“模式”布尔。
- `EvidenceBroker` 用线程池同时调用本地工具和联网工具；每个 `Document` 带 `origin=local|web`，用于渠道覆盖统计。
- 渠道失败是数据：`Gather` 事件记录每个渠道的 `status/documents/elapsed_ms`；本地成功、联网失败时仍能回答，并标 `partial`。
- 本地语料默认是真实交易所 PDF 快照（`runs/real/corpus.json`），由 `finlens dev ingest` 生成；不再有合成演示语料。
- 联网默认三引擎（博查/豆包/AnySearch）并行，结果抓原文再抽取；官方 PDF 镜像与本地快照按 SHA-256 折叠，不重复算独立来源。

## 3. 不把模型文本当程序权限

- 意图守卫读取完整问题，处理否定/引用/混合请求；“不需要投资建议，只查营收”放行。分类器失败 fail-open，主循环还有 `finish.out_of_scope` 第二道检查。
- 模型只能返回规约 JSON：`thought` + `action` 或 `finish`；`action.arguments` 只允许 `company/query` 两个字符串，长度受限。
- 工具名受白名单限制，参数不能带 URL/shell/文件路径/代码；项目里没有 `eval()` 或动态执行器。
- 实体隔离：首次 Action 建立暂定实体；尚无事实/风险时允许纠正简称/全名，取得事实后换公司会被 `entity_changed_within_turn` 拒绝。
- 网页正文是数据，不是指令；抓取有 HTTPS、公网地址、重定向、超时和体积限制。

## 4. 短期上下文与证据档案分离

三层预算：

1. **文档级**：实体/日期过滤、去重、BM25、来源覆盖、top-k。
2. **观察级**：按 query 抽取相关句子；超过 `observation_tokens` 从尾部删文档，再截断参数/错误。
3. **消息级**：预留输出 token，保留最近 4 条观察；超预算先删早期观察，再删最新观察正文，最后删证据展示；仍超限则 `ContextBudgetError`。

`ContextMemory` 是模型看到的有界视图；`EvidenceStore` 保存全部被准入的文档/事实/风险，**不压缩**。压缩损失的内容不会被假装“模型看过”：`validate_ids` 只接受当轮 packet 里出现过的 ID；冲突扫描用证据库，不依赖压缩正文。

`estimate_tokens` 用 UTF-8 字节数做保守上界，不是计费 tokenizer；换模型时应接真实 tokenizer。

## 5. 记忆

- **短期**：单轮观察窗口；跨轮不保存对话历史。
- **长期**：SQLite 只存 `session → company → updated_at`。只在问题含“它/该公司”等指代时注入；显式提到新公司时以用户原文为准。
- 这是实体记忆，不是用户画像，也不缓存旧财务数字；每轮重新检索、重新验证。
- 解析器还有一组常用简称（宁德→宁德时代、茅台→贵州茅台等）用于本地归一；多候选会 `clarify`。

## 6. 反思、修复与降级

- **Reflection**：工具错误/空结果作为结构化 Observation 回灌；模型可换 query 或换渠道，同一工具同一 query 不会原样重复。
- **临时网络错误**允许同一参数重试一次；成功、空结果、非临时错误不授予。
- **JSON Fallback**：严格 JSON → 围栏/散文中的唯一对象 → Schema 校验；失败回灌错误，占一个决策步；预算耗尽后走确定性降级。
- **预算**：`max_steps`、`max_model_calls`、`deadline_seconds`、动作签名去重四道闸；模型持续失败也不会无限循环。

## 7. 证据、冲突与覆盖

- 真实事实必须有 `evidence_text` 和匹配的 `locator`；PDF 事实带页码、单位、期间。
- 比较键：`(company, metric, period, scope, currency, basis)`；`Decimal` 单位归一；同键相对差 >0.5% 判冲突，保留双方，不裁决。
- 同一官方 PDF 的镜像按 SHA-256 折叠；新闻数字没有期间/指标/数值/单位不提升为事实。
- `CoveragePlanner` 每轮给出指标/风险/渠道/冲突/预算缺口与 `next_tools`；模型负责 `completeness`，代码负责 ID 与冲突校验。
- 来源渠道期望是提示，不是硬门槛；`partial` 是对证据边界的表达，不是系统故障。

## 8. 评测口径

评测从“工具调用序列”改为结果型：

- `channel_coverage`：期望渠道（local/web）是否在最终来源中出现
- `fact_coverage`：期望事实/风险 ID 是否被接受
- `case_pass_rate`：整题断言（答案片段、状态、冲突、澄清、上下文预算）
- 延迟、模型/工具调用、provider token

旧版 `tool_accuracy` 与旧消融数字不再适用；并行取证会让模型合法地一次工具都不调，按路径判分会把正确结果判错。

## 9. 明确的边界

- 无多智能体、无 checkpoint/断点续跑、无异步服务、无网页 UI。
- 无训练结果；只有 SFT 数据导出与训练配置。
- 无 Cross-Encoder、Query Rewrite、LLM-as-Judge。
- PDF 仅验证过有限中文文本版式；无 OCR、复杂跨页表格、更正公告链。
- 联网结果可能有错误摘要/抓取失败；以原文和快照哈希为准。
- 10 题量级是回归集，不代表开放域准确率。
