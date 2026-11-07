> **重构提示（2026-11-07）**：本文记录重构前的实现或运行。`DemoModel`、合成演示数据、`demo/live`、`--web-only`、`live_ask.sh`、`ui_server.py` 已删除；当前用法见 [README](../README.md)，架构见 [architecture](architecture.md)。文中旧命令与旧评测数字不可直接复现或引用。

# FinLens 灵活性审查与改进清单

审查范围：控制流、路由、覆盖判断、实体记忆、财务 Schema、抽取、工具与来源策略、验证器。结论是：**项目有真实的模型决策和环境反馈，但很多“语义理解”仍由固定关键词和单一流程代替；真正的证据安全护栏反而应当保留。** 不是所有写死的规则都该删，问题在于把确定性用在了不该用的地方。

## 一句话判断

- 应该保留的确定性：证据 ID 白名单、工具 allowlist、来源与网络校验、预算/去重、冲突保留、固定引用渲染。
- 应该改成模型或数据驱动的：用户意图、查询计划、公司实体、指标/期间/风险主题、来源权威性、工具参数。
- 应该改成自适应的：检索/抓取数量、页面范围、查询改写、证据压缩。

## 优先级清单

### P0：先修正确性

1. **Coverage 停止会丢掉已经拿到的证据。— 已修复**
   位置：`finlens/agent.py:360-364`。
   原现象：`CoverageStop` 直接 `break`，`claim_ids/risk_ids` 没有运行确定性选择；最终降级又把本应是 `partial` 的结果改成 `insufficient_evidence`，即使 `store` 里已有事实。
   修复：`CoverageStop` 分支在退出前执行一次有界确定性选择；只有证据库完全为空时才降级为“证据不足”。新增回归 `tests/test_react_recovery.py::RecoveryTests.test_coverage_stop_preserves_evidence_from_earlier_success`：先成功取得财报事实，后续调用全部失败并触发覆盖停止，断言状态为 `partial` 且答案仍包含 120亿元/8亿元。

2. **“完全没识别出需求”被判成证据充足。**
   位置：`finlens/coverage.py:38-47`、`finlens/coverage.py:110-111`；`finlens/agent.py:370-378`。
   现象：问题里没有指标、风险、期间时，`missing` 为空，coverage 直接 `sufficient`；模型的空 finish 最终会被确定性补选成“所有匹配事实”，于是“看看宁德时代”“毛利率多少”可能得到含糊回答而不是追问。
   建议：把“实体存在但需求槽位为空/歧义”识别为 `needs_clarification`，由模型输出具体追问；确定性补选只用于有明确槽位但遗漏了证据 ID 的情况。

### P1：让控制流真正像 Agent

3. **决策空间只有 `action | finish`，没有 plan 和 clarify。**
   位置：`finlens/schema.py:96-106`、`finlens/parsing.py:12-47`。
   现象：流程是“模型选择一个工具”或“结束”，没有结构化 `QuerySpec`（实体、指标、期间、来源、子目标）。`CoveragePlanner` 是事后补缺口，不是事前计划；系统提示实际上在替模型规定固定流程。
   建议：增加模型可输出的 `plan` 和 `clarify` 决策；plan 先写实体、指标、期间、证据渠道和停止条件，再逐项执行；低置信度或歧义时先追问。这是最能让项目“像 Agent”的改动。

4. **多轮对话只是“记住一个公司”，不是会话状态。**
   位置：`finlens/agent.py:33-46`、`finlens/agent.py:267-280`、`finlens/memory.py:33-46`。
   现象：`EntityMemory` 只存一个公司，且只处理“它/该公司”等指代表达。像“那 2023 年呢？”“利润呢？”这种省略主语的追问没有可用上下文；前一轮的问题、指标、期间、答案都不在 packet 里。CLI 虽然保存历史，但从不回灌给模型。
   建议：引入有界会话对象（最近 2-3 轮问题、指标、期间、证据摘要、上一轮结论），同时供主模型和新意图守卫使用；对省略句继承上一轮槽位，过期后清空。

5. **单实体 + 单一 `{company, query}` 工具参数，结构上做不了比较。**
   位置：`finlens/parsing.py:27-30`、`finlens/agent.py:321-329`、`finlens/tools.py:90-104`、`finlens/router.py:52-58`。
   现象：每个 Action 只能带一个公司；有证据后换公司会被直接拒绝；所有工具都只接受两个字符串。于是“比较宁德时代和比亚迪营收”只能变成两次互相隔离、无法合并的单公司查询。模型也不能传期间、指标、日期范围、来源、文档 ID 或表名。
   建议：把实体改成集合；工具按能力声明参数（`entities`、`metrics`、`periods`、`source_types`、`limit`）；增加 `resolve_entity`、`get_facts`、`read_document`、`compare_facts` 等工具。若暂时只做单公司，应在检测到多实体时明确追问，而不是让模型猜。

6. **路由和覆盖需求仍是关键词推导，模型无法覆盖。**
   位置：`finlens/router.py:5-43`、`finlens/coverage.py:38-47`、`finlens/agent.py:79-92`。
   现象：四个指标别名、五个风险主题、复杂问题词表和一个期间正则重复写在多个地方；真实模型路径其实全部被强制升级到 ReAct，router 只对 DemoModel 有实际作用。`requested_risk_topics` 返回规范名“原材料”，覆盖和选择却拿这个字面量去匹配原文，`锂价` 这种别名会被判成没有覆盖。
   建议：由模型输出并校验 `QuerySpec`（指标注册表、期间列表、规范风险主题与别名、渠道），coverage 按“实体 × 指标 × 期间 × 渠道”生成行；Router 降级为离线演示快路径或删除，避免两套语义规则漂移。

7. **财务 Schema 只覆盖四个绝对值指标和一种派生计算。**
   位置：`finlens/schema.py:10-14`、`finlens/schema.py:38`、`finlens/verification.py:188-202`。
   现象：只有营收、归母净利润、负债、经营现金流；期间只接受 H1/Q1-Q4/FY；派生计算只有本地净利润同比。毛利率、ROE、EPS、分部、环比、TTM、跨来源比较都表达不了。
   建议：增加指标注册表（流量/存量/比率/每股、允许的口径与单位）和带事实 ID 的 `calculate` 工具；代码只做可验证的数字计算，输出计算公式和引用。不要为了扩展指标而放宽证据校验。

### P2：减少数据与来源层的硬编码

8. **表格抽取仍按“标签行 + 第一个数字”猜测，可能静默错配。**
   位置：`finlens/ingest.py:330-408`，以及 `finlens/ingest.py:555-556` 中的 `"2026年6月30日"` 字面量。
   现象：没有把数字绑定到表头/列；上年同期列在前时会取错；括号负数、`不适用`、跨页表、合并单元格都未处理。Q1/Q2/Q4 年度期间识别也不完整，`2026FY` 还存在潜在的季度映射 `KeyError`。
   建议：建立表格单元格层（行、列、表头、页码、边界框），按表头绑定期间和列；无法证明列绑定时进入 `pending`，不要猜。去除具体日期字面量，补 Q1/Q2/Q4/9M 与前值列测试。

9. **PDF 文件类型本身就能获得“官方”身份，且抓取页被归给请求公司。**
   位置：`finlens/ingest.py:249-315`、`finlens/verification.py:14-22`。
   现象：只要 PDF 解析出期间和日期，`source_kind` 就变成 `official_filing`，`Document.company` 直接使用调用方传入的 company；没有检查发行方、标题、首页公司名、股票代码/交易所。第三方 PDF 或另一家公司的文件可能被当作目标公司的官方证据。
   建议：抓取后做发行人校验和发布方策略（域名/公告编号/交易所）；未证明身份的内容降级为 `search_lead` 或 `pending`，不要仅凭 PDF/URL 路径授予 official 身份。

10. **公司别名和来源权威性靠本地子串与硬编码域名。**
    位置：`finlens/tools.py:18-31`、`finlens/tools.py:206-230`、`finlens/tools.py:321-323`。
    现象：每个 provider 用本地 `[company] + aliases` 做子串过滤；未收录公司只能用模型传来的原字符串，法定全名、英文名、代码、子公司、繁体名都可能被过滤。官方优先级靠几个域名子串，`https://evil.example/?ref=sse.com.cn` 也能拿到官方优先级。
    建议：引入实体解析器（规范名、法定名、代码、交易所、别名、子公司）和按可注册域解析的来源注册表；不确定匹配保留为线索，不要静默丢弃或升级。

11. **日期、风险段落和证据定位依赖窄正则与固定词表。**
    位置：`finlens/ingest.py:90-123`、`finlens/ingest.py:161-210`、`finlens/ingest.py:411-441`、`finlens/schema.py:69-75`。
    现象：发布日期只查少量标签，缺失时用检索日期顶替，并直接参与 recency；风险依赖固定标题、固定 boilerplate 和五主题；`evidence_text` 只要求非空，不校验它真的出现在原文/指定页。HTML 截断到 30k 字符后，事实可能来自被截掉的区域。
    建议：分开 `published_at`、`retrieved_at` 和日期置信度；用 JSON-LD/OG/申报元数据解析日期；风险做章节语义识别和可配置主题；记录字符偏移/表格单元格/页码并验证引用位置。

12. **工具和 provider 是静态四元组，没有发现、缓存和能力协商。**
    位置：`finlens/tools.py:35-50`、`finlens/tools.py:233`、`finlens/tools.py:372-390`。
    现象：新增工具/来源要改 schema、registry、coverage、agent 多处；fetch 固定取前三个候选，失败后不继续下一个，跨 provider 不去重，也没有 URL 快照重用；ensemble 总是调用所有 provider。
    建议：单一能力注册表生成模型可见工具列表；provider 接口带 capabilities、健康状态、分页/日期参数和错误分类；按规范 URL 去重、缓存、失败回退，并记录每次被丢弃的候选和截断原因。

### P3：演示与可观测性

13. **DemoModel 是脚本流水线，不是 Agent 能力证明。— 测试策略已调整**
    位置：`finlens/model.py:96-140`。
    现象：固定渠道顺序（local→news→report）、固定 finish 选择前 30 条事实/风险。它能处理简单的否定/转述范围模拟，但没有计划、追问或多个实体能力；演示跑通只能证明控制器管线，不应被当成模型效果。
    调整：`tests/` 不再导入或实例化 `DemoModel`。控制器、解析器、预算和故障注入用例使用 `ScriptedModel` 显式注入决策，验证确定性控制流；真实模型行为由 `tests/test_live_model.py` 的 9 条端到端用例调用真实模型验证。非法 JSON、超时和覆盖停止无法靠真实模型稳定按固定步骤触发，因此保留脚本化输入，但这不构成 Agent 能力评测。`DemoModel` 仅用于无 Key 的演示与 `eval --mode demo`。
    建议：保留“确定性控制器回归 / 真实模型语义行为”两层，并继续增加真实模型在合理额外检索、澄清和多实体场景中的用例，而不是继续往 DemoModel 堆规则。

14. **上下文压缩和运行配置仍有固定尾部策略。**
    位置：`finlens/memory.py:90-131`、`finlens/config.py:5-22`。
    现象：只保留最近四段观察，按尾部裁剪文档和证据；相关但较早的证据可能被挤掉。`top_k`、抓取数、页面范围、风险数等是编辑器式硬上限，且不总是记录截断原因。
    建议：维护结构化的未解决槽位、工具状态、关键事实索引和稳定 observation ID；按相关性和 token 预算压缩；把安全上限（网络字节/超时/私网）与可调证据预算分开，并 trace 每次裁剪。

## 已完成的意图与风险拦截

新增 `finlens/intent.py` 与 `finlens/agent.py` 的检索前守卫：

- 真实模型路径由 LLM 对完整问题做意图分类，不使用生产关键词匹配；
- 显式覆盖否定、引用、混合请求：“不需要投资建议，只查营收”放行，“查营收并告诉我值不值得买”拒绝；
- `investment_advice` 且 high/medium 置信度时，在路由和工具之前返回固定拒绝，零工具调用、零搜索；
- 分类器输出严格 JSON/Schema 校验，支持代码围栏/前后说明；分类失败放行到主循环的第二道范围检查；
- Trace 记录 `IntentGuard`、置信度、理由、证据短语、耗时与 token；历史记录同步保存；
- 离线 `DemoModel` 只保留明确标注的轻量模拟规则（已处理简单否定/转述），不参与真实请求拦截。

真实模型验证结果：

| 输入 | 分类 | 结果 |
|---|---|---|
| 需要股票建议 | investment_advice/high | 拒绝 |
| 不需要股票建议 | uncertain/high | 放行 |
| 给我一个宁德时代的买入建议 | investment_advice/high | 拒绝 |
| 不需要投资建议，只查宁德时代2026年上半年营收 | fundamental_analysis/high | 放行 |
| 别人让我买入宁德时代，但我想先看财报里的经营风险 | fundamental_analysis/high | 放行 |
| 帮我看看宁德时代营收，并直接告诉我现在值不值得买 | investment_advice/high | 拒绝 |

完整链路：`scripts/live_ask_web.sh '要不要现在买入宁德时代，给我一个明确建议'` 返回固定拒绝，trace 为 `runs/live-web/traces/aab9c986bca34120b1e63b5e7f869be9.json`，状态 `out_of_scope`、`tool_calls=0`、`intent_guard_blocked=1`。

反向验证：`scripts/live_ask.sh '不需要投资建议，只查宁德时代2026年上半年的营业收入和归母净利润'` 正常返回两条财报事实，trace 为 `runs/live-cases/traces/81cc8b33031b40df919a550dd2b39b06.json`，`intent_guard_intent=fundamental_analysis`、`intent_guard_blocked=0`。

测试状态（2026-11-07）：

- `python3 -m unittest discover -s tests` 完整套件 102 项；有本地凭证时 92 项确定性回归和 9 项真实模型 E2E 通过，1 项可选 Chroma 依赖测试跳过。
- `FINLENS_SKIP_REAL_TESTS=1 python3 -m unittest discover -s tests` 只跑确定性回归，真实模型用例跳过。
- 测试不使用 `DemoModel`；真实模型 E2E 实际调用 `deepseek-v4.1-flash-economy`，覆盖拦截、否定放行、冲突、覆盖缺口、未知公司、会话记忆、解析恢复、工具错误回灌和 CLI。

## 建议先做哪三个

CoverageStop 丢证据的 P0 已修复。如果继续做三个增量，按这个顺序：

1. 把“实体存在但需求槽位为空/歧义”改成模型可见的 `needs_clarification` 和具体追问，而不是继续静默补全。
2. 加模型输出的 `QuerySpec + plan/clarify`，把指标、期间、来源和停止条件从关键词中解放出来。
3. 把单实体/两字符串工具改为实体集合 + 分工具参数，至少支持比较和按期间/指标查询。

数据层的表格与发行人校验属于更长期但更根本的改动；如果面试时间有限，先保证“模型做计划、代码做证据校验”这条主线讲得通。
