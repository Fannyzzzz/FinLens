> **重构提示（2026-11-07）**：本文记录重构前的实现或运行。`DemoModel`、合成演示数据、`demo/live`、`--web-only`、`live_ask.sh`、`ui_server.py` 已删除；当前用法见 [README](../README.md)，架构见 [architecture](architecture.md)。文中旧命令与旧评测数字不可直接复现或引用。

# FinLens：大厂面试项目讲解稿

这份材料按当前代码和运行记录写成。建议面试时先讲**模型负责决策、工具负责找资料、程序负责核验数字**，再按面试官的追问展开。项目处理公司基本面事实查询，不提供股票预测或投资建议。

## 30 秒开场

> FinLens 是我做的金融研究 Agent，核心是一个 Python 手写的 ReAct 控制循环。模型每轮拿到问题、工具列表、历史 Observation 和证据目录，输出一个 JSON 来决定调用工具还是结束。工具查不到、网络失败或 JSON 格式错误，都作为 Observation 进入下一轮，让模型在步数预算内修正。财务数字由原文解析成带单位、期间和页码的结构化事实，最终由确定性验证器生成答案与冲突提示。每次运行会留下可回放的 JSON trace。

## 2～3 分钟完整介绍

> 项目分为控制、检索和核验三层。控制层是 `FinLens.ask()`：手写 ReAct 循环，限制步数、超时和可调用工具；模型只输出 `thought + action` 或 `thought + finish` 的 JSON。检索层在离线模式查本地 `corpus.json`，默认 BM25 风格排序，可选本地向量索引与排名融合；联网模式调用搜索服务，随后抓原始网页或 PDF。核验层把可确认的数字表示为 `Fact`，包含指标、数值、单位、期间、口径和原文位置。模型选择事实 ID，程序验证 ID、对齐口径、检测冲突并拼接最终答案。
>
> 例如用户问“不需要投资建议，只查宁德上半年的营业收入和归母净利润”。一次真实模型运行里，模型先用公司法定全名查本地语料，工具提示该键不存在，但返回可用键“宁德时代”。错误被送进下一轮 ModelInput，模型修正公司名再查，拿到半年报第 7 页的两条结构化事实，第三轮输出 Finish。这次是 3 次主模型调用、2 次本地工具调用。这个例子展示了 Observation 驱动的纠错，不靠代码预先把“宁德”硬映射为某个公司。
>
> 金融场景里，模型自由生成数字的风险很高。所以模型负责规划，数字和引用来自已登记的 Fact；不同来源的数字必须按公司、指标、期间、口径、币种和计量基础对齐才能比较，冲突会展示双方。Trace 记录每轮输入、决策、工具结果、覆盖状态和最终验证，方便排查错误。

可用 [这份实际轨迹](../runs/traces/1d02e3332a9744a1b35b593d61da3230.json) 演示上述过程。`Thought` 是模型输出的简短公开理由，不是完整内部推理链。

## 架构图

```mermaid
flowchart LR
    U[用户问题] --> CLI[CLI / UI]
    CLI --> A[FinLens.ask]
    A --> R[Router + 实体记忆]
    R --> C[ContextMemory 组装 ModelInput]
    C --> M[主模型：Action 或 Finish]
    M --> P[JSON 解析与 Schema 校验]
    P -->|Action| T[run_tool → ToolRegistry]
    T -->|离线| L[本地语料检索]
    T -->|联网| W[搜索服务 + 原文抓取]
    L --> K[Reranker]
    W --> K
    K --> E[EvidenceStore]
    K --> O[Observation]
    O --> C
    E --> C
    P -->|Finish| V[Verification]
    E --> V
    V --> F[确定性答案 + 来源]
    A --> TR[JSON Trace]
    T --> TR
    V --> TR
```

| 模块 | 职责 | 代码入口 |
|---|---|---|
| 命令行 | 解析模式、数据路径、模型、检索和预算参数 | [`cli.main`](../finlens/cli.py#L18) |
| Agent 控制器 | 状态初始化、ReAct 循环、工具执行、最终返回 | [`FinLens.ask`](../finlens/agent.py#L35) |
| 主模型协议 | System Prompt、Chat Completions 请求 | [`model.py`](../finlens/model.py#L8) |
| 决策解析 | JSON 提取与 Action/Finish 字段校验 | [`parse_decision`](../finlens/parsing.py#L50) |
| 工具层 | 参数检查、本地筛选、联网服务分发 | [`ToolRegistry.call`](../finlens/tools.py#L86) |
| 数据导入 | PDF/HTML 转 Document 与 Fact | [`ingest_source`](../finlens/ingest.py#L475) |
| 排序 | BM25 风格打分或词法/向量排名融合 | [`Reranker.rank`](../finlens/retrieval.py#L25) |
| 覆盖判断 | 指标、期间、风险、来源、冲突、缺口与预算 | [`CoveragePlanner.assess`](../finlens/coverage.py#L36) |
| 核验与渲染 | 事实 ID、同口径比较、冲突与最终文本 | [`EvidenceStore`](../finlens/verification.py#L35) |

## 一次 ReAct 循环的数据流

```mermaid
sequenceDiagram
    participant U as 用户
    participant A as FinLens.ask
    participant M as 主模型
    participant T as ToolRegistry
    participant E as EvidenceStore
    participant V as Verification
    U->>A: 问题 + session
    A->>M: System Prompt + ModelInput
    M-->>A: JSON：thought + action
    A->>T: 工具名、company、query
    T-->>A: ToolResult：文档 / 空结果 / 错误
    A->>E: 保存合格 Document、Fact、Risk
    A->>A: 记录 Observation、Coverage、Trace
    A->>M: 下一轮 ModelInput：上次结果 + 证据目录
    M-->>A: JSON：继续 Action 或 Finish
    A->>V: 验证事实 ID、口径和冲突
    V-->>U: 代码生成的答案与引用
```

`ModelInput` 是准备好的输入事件；真正调用主模型的是 [`self.model.complete(...)`](../finlens/agent.py#L245)。一次模型响应同时包含 `thought` 和 Action/Finish；trace 把 `Decision` 与 `Thought` 分开记录。工具、排序和 PDF 解析由 Python 完成，不会在每个子步骤各调用一次主模型。

## 状态与停止条件

```mermaid
stateDiagram-v2
    [*] --> 组装上下文
    组装上下文 --> 模型决策
    模型决策 --> 工具执行: Action
    工具执行 --> 记录Observation
    记录Observation --> 组装上下文: 继续或修正
    模型决策 --> 解析错误: JSON / Schema 不合法
    解析错误 --> 记录Observation
    模型决策 --> 验证Finish: Finish
    验证Finish --> 记录Observation: 事实 ID 无效
    验证Finish --> 确定性渲染: 校验通过
    组装上下文 --> 降级输出: 步数/时间/上下文预算耗尽
    确定性渲染 --> [*]
    降级输出 --> [*]
```

每道题的短期状态包含 `company`、工具尝试记录 `attempts`、已选文档 ID、最近 Observation、`EvidenceStore`、Coverage 快照和指标。只有按 session 保存的公司实体记忆跨问题保留；它不缓存旧财务数字。[初始化代码](../finlens/agent.py#L59)

解析顺序是：`json.loads` → 若外围有代码围栏/说明文字，提取唯一完整 JSON → Schema 校验。少引号等损坏的 JSON 不由正则猜测修复；异常作为 `model_parser` Observation 送入下一轮。工具空结果、参数错误和临时网络错误也可变成 Observation。`max_steps`、调用次数、超时与重复动作限制控制循环成本。[解析器](../finlens/parsing.py#L50)、[错误回灌](../finlens/agent.py#L265)

## 证据如何流动

```mermaid
flowchart TD
    MAN[来源清单 + 原始 PDF/HTML] --> ING[ingest：切页/章节、抽 Fact]
    ING --> COR[本地 corpus.json：Document 列表]
    COR -->|source=local| FIN[local_financials]
    COR -->|source=news| NEW[news_search]
    COR -->|source=report| REP[report_search]
    FIN --> RANK[Rerank]
    NEW --> RANK
    REP --> RANK
    WEB[web_search] --> PROVIDER[博查 / 豆包 / AnySearch]
    PROVIDER --> FETCH[筛 URL → 抓 PDF/HTML 原文]
    FETCH --> PARSE[Document + Fact + pending]
    PARSE --> RANK
    RANK --> OBS[Observation + 证据目录]
```

离线三个工具读取**同一个** `corpus.json`，按文档 `source` 字段过滤；不是三个数据库。`ingest` 将原始快照放在 `runs/real/raw/`，结构化文档写入 `runs/real/corpus.json`。提问时 `Corpus` 将文件读入内存。目前真实语料有财报与新闻，没有研报时 `report_search` 不可用。[语料加载](../finlens/tools.py#L35)、[入库写盘](../finlens/ingest.py#L548)

开启 `--web-only` 后，当前实现只向模型提供 `web_search`，不会把本地和联网候选混到一起排序。搜索服务只提供候选链接；程序抓原文，原始网页/PDF 按 SHA-256 存入 `runs/web_snapshots/`，解析后的文档进入**本次问答**的证据库，不自动追加进长期语料。默认 `ensemble` 可并行查询三家；豆包搜索本身使用带搜索能力的模型接口，但与 ReAct 主模型调用分开。[联网分发](../finlens/tools.py#L104)、[原文抓取](../finlens/ingest.py#L161)

### PDF 中的数字怎样成为 Fact

```text
原文行：营业收入（千元） 276,916,580 178,886,253 54.80%
   ↓ pdftotext -layout 保留大致列位置
   ↓ 找“主要财务数据”页和“营业收入”行
   ↓ 检查本期/比较列、单位及报告期间
Fact(metric="revenue", value="276916580", unit="千元", period="2026H1",
     evidence_text=原文行, evidence_locator="PDF#page=7")
   ↓ 作为 Document.facts 写入 corpus.json
```

`Reranker` 接到的 `Document` **已经带有 Fact**。BM25 负责找相关文档，主模型负责选择引用的事实 ID，最终数值由程序读取 `Fact.value`。联网 HTML 只有在原文中明确绑定期间、指标、数值和单位时才提升为 Fact；抽不到就留 `pending`。这套解析依赖有限中文表头和可提取文本的 PDF，不能宣称适配任意财报。[PDF 抽取](../finlens/ingest.py#L286)、[HTML 抽取](../finlens/ingest.py#L126)

## Rerank、Coverage 与 Verification

默认 BM25 风格分数考虑查询词词频、词的稀有程度和文档长度，再加小幅来源和时效权重。包含所问指标/期间的结构化表格、风险原文和不同来源会优先占据本次 `top_k` 名额，剩余位置按分数填充。可选 `hybrid` 用本地 Chroma + SentenceTransformer 向量索引，与 BM25 名次融合；它不是训练型 Cross-Encoder。各次工具调用分别排序，选中 ID 随轮次累计，没有跨历次调用的全局重排。[BM25 排序](../finlens/retrieval.py#L25)、[混合排序](../finlens/retrieval.py#L211)

工具返回的合格文档先进入 `EvidenceStore`；模型上下文只拿有界证据目录及最近的 Observation。模型提交的事实 ID 必须有效且在当前可见证据目录里；非空选择优先使用，若模型只输出 Finish 而没有给出任何 ID，控制器按问题指标做一次确定性补选并记录 `EvidenceSelectionFallback`。Coverage 列出所问指标与期间、风险及跨来源可比性缺口：无缺口为 `sufficient`，有缺口但可继续查为 `searchable_gap`，预算或渠道不足则给出相应状态。模型仍需输出 Finish；程序负责校验 ID、对齐同口径数值并强制展示冲突。[上下文](../finlens/memory.py#L100)、[Coverage](../finlens/coverage.py#L36)、[最终校验](../finlens/verification.py#L135)

## 一个能现场展示的真实轨迹

[宁德时代简称纠错 trace](../runs/traces/1d02e3332a9744a1b35b593d61da3230.json) 的用户问题是：“不需要投资建议，只查宁德 2026 年上半年的营业收入和归母净利润，并注明来源。”它有 **3 次 ModelInput、2 次本地工具调用**：

| 步 | 模型看到什么 | 模型输出什么 | 程序收获什么 |
|---|---|---|---|
| 1 | 原问题、工具列表、空证据 | 用法定全名调用 `local_financials` | 工具找不到公司键；Observation 给出“宁德时代” |
| 2 | 上一步错误及 Coverage 缺口 | 改用“宁德时代”重查 | 找到半年报第 7 页的营收和归母净利润 Fact |
| 3 | 两条 Fact、来源和已覆盖状态 | `finish`，引用两条事实 ID | 程序验证模型选择并确定性生成答案 |

这证明该次运行中错误确实进入下一轮、模型确实修改了参数；不能从一条轨迹推断所有模糊公司名都能正确处理。最终答案也可能包含确定性选择器加入的风险摘录，因此最终文本不等于模型输出的 JSON。

## 面试官追问：建议回答

**为什么手写 ReAct？** 我希望每轮输入、模型决策、工具结果、错误恢复和停止原因都有明确代码入口与 trace，便于审计和评测。框架可以替换这层调度，但项目重点是把控制流解释清楚。

**模型负责什么，代码负责什么？** 模型理解问题、给工具传公司和查询词、看到 Observation 后决定重试或结束。代码负责工具权限、预算、检索、结构化事实抽取、证据校验和最终数字答案。

**JSON 少引号怎么办？** 解析错误变成 `model_parser` Observation，下一轮让模型修复。代码只提取完整合法的 JSON，不猜测补引号；修复占用 ReAct 步数。

**BM25 为什么能找财务表格？** BM25 排相关文档；额外的结构化 Fact 优先规则让已识别指标和期间的表格获得名额。若别名未被识别，或 PDF 格式超出抽取器支持范围，仍可能漏检。

**为什么财报、新闻、研报是三个本地工具？** 它们共享本地语料和检索实现，只按 `source` 过滤。拆分让模型明确换证据渠道，也方便 Coverage 记录尝试；合并为一个带 `source` 参数的工具也是可行设计。

**Coverage 是数到两个数字就停吗？** 它检查用户所需的指标、期间、风险和跨来源可比数据，还记录冲突与剩余渠道。`sufficient` 是覆盖信息，仍需模型 Finish 和最终校验。

**如何限制幻觉？** 模型给出事实 ID，程序只接受证据库中且当前可见的 ID；数字从 Fact 中取出，用 `Decimal` 归一化，同口径比较，最后生成引用。输入来源自身是否正确仍需抽取校验与人工核对。

**效果如何证明？** 展示 trace、确定性控制器回归、真实模型 E2E、真实资料抽取核对和固定题集消融，并说清评测范围。测试不使用 `DemoModel`：控制器/故障注入用显式脚本化决策，语义行为由 `tests/test_live_model.py` 调用真实模型验证；有凭证时完整套件会发起真实请求，离线用 `FINLENS_SKIP_REAL_TESTS=1`。离线 `DemoModel` 只用于无 Key 演示与固定题集控制流评测，其通过率不是开放域金融准确率；不要声称未完成的微调、训练型重排或生产级正确率。[评测口径](evaluation.md)、[验证记录](validation.md)

## 演示和阅读顺序

在项目根目录执行，下面命令不需要模型密钥：

```bash
python3 -m finlens ask '结合财报和新闻分析星河新能源盈利风险' --json
python3 -m finlens ask '查宁德时代2026年上半年的营业收入和归母净利润' --data runs/real/corpus.json --json
python3 -m finlens search '2026H1 营业收入 归母净利润' --company 宁德时代 --data runs/real/corpus.json --retrieval bm25
```

第一条用合成语料和 `DemoModel`；第二条用真实快照语料，但默认仍是 `DemoModel`。真实模型要显式加 `--mode live` 及凭证参数；实时网页搜索还要加 `--web-only`。读代码建议按 `cli.main → FinLens.ask → parse_decision → run_tool → ToolRegistry.call → Reranker.rank → CoveragePlanner.assess → EvidenceStore.render` 的顺序。

固定演示顺序和逐句口述稿见 [三条面试演示路径](demo-paths.md)：多源冲突校验 → 真实 PDF 页码溯源 → 错误恢复与渠道切换。三条路径都可离线运行，其中路径 3 使用测试专用故障注入，不能当作线上容错率证据。

需要现场证明“不是 DemoModel”时，使用 [真实大模型案例记录](live-model-cases.md)。里面是 5 条本地财报案例和 1 条联网案例，包含 `deepseek-v4.1-flash-economy` 的实际调用、答案、报告页码、模型决策链和 trace，覆盖 H1/Q3、法定名纠错、多轮实体记忆、证据不足、跨公司复核和本地语料外公司。本地快照用 `scripts/live_ask.sh '你的问题'`；面试官问本地没有的公司时，用 `scripts/live_ask_web.sh '你的问题'` 调用真实的 `web_search`。

现场展示时，最好准备一条成功纠错轨迹、一条证据不足轨迹、以及能打开原文页码的 Fact。同时坦诚项目边界：目前只覆盖有限 PDF/HTML 版式，季度单季与累计口径尚未全面支持，联网与本地模式不混检；真实搜索稳定性和开放域金融正确率还需要更大样本评测。
