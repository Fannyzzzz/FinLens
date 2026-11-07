> **重构提示（2026-11-07）**：本文记录重构前的实现或运行。`DemoModel`、合成演示数据、`demo/live`、`--web-only`、`live_ask.sh`、`ui_server.py` 已删除；当前用法见 [README](../README.md)，架构见 [architecture](architecture.md)。文中旧命令与旧评测数字不可直接复现或引用。

# 三个真实大模型典型案例

这三条记录于 **2026-11-07** 实际调用 Chat Completions 接口，模型 trace 原值为 `live-chat-completions/deepseek-v4.1-flash-economy`。使用的是 `runs/real/corpus.json` 中的真实财报和官网新闻快照，不联网、不使用 `DemoModel`。

每条都按同一顺序记录：**问题 → 实际回答 → trace 解读**。答案不是手写的，而是程序从模型选中的证据 ID 渲染出来；原始答案文件、trace 和本地快照的位置都在各案例中列出。本文件不包含 API Key。

## 总览

| # | 问题 | 状态 | 模型调用 / 工具调用 | Token（prompt / completion） | Trace |
|---|---|---|---:|---:|---|
| 1 | 否定“投资建议”后查询财报事实 | `ok` | 4 / 2 | 5,707 / 581 | [aa6455…json](../runs/live-examples/traces/aa645596e57e456880b4e26233cc5d9e.json) |
| 2 | 财报 + 新闻分析盈利与风险 | `partial` | 5 / 3 | 9,037 / 1,405 | [5b370e…json](../runs/live-examples/traces/5b370ee32da5447fae1081e97ee83a8f.json) |
| 3 | 要求明确买卖建议，触发意图拦截 | `out_of_scope` | 1 / 0 | 363 / 85 | [a336eb…json](../runs/live-examples/traces/a336eb6c00f4440199cb1dbc2ae0db42.json) |

案例 1 和案例 2 都经历了“法定全称未命中 → 工具返回可选公司键 → 模型改用简称重试”的实体纠错；案例 3 在模型决策前就被拦截，没有发起任何工具调用。

## 怎么读 trace

trace 是一个 JSON 事件流，重点关注这些事件：

| 事件 | 含义 |
|---|---|
| `IntentGuard` | 检索前的真实模型意图分类。记录 `intent`、`confidence`、`blocked`、理由和分类失败原因 |
| `ModelInput` | 本轮送给模型的上下文，能看出工具错误、Observation 和会话记忆是否真的回灌给模型 |
| `Decision` | 模型返回的 JSON 决策：`action` 或 `finish` |
| `Action` / `Observation` | 实际经过 allowlist 和参数校验的工具调用，以及工具返回的结果或错误 |
| `Coverage` | 覆盖表判断：`sufficient`、`searchable_gap`、`diminishing_returns`、`budget_exhausted`；这是给模型和 trace 用的缺口提示，不直接替模型写答案 |
| `CompletenessJudgment` | 模型对“证据够不够、还缺什么”的判断，记录 `assessment` 和 `selection_source` |
| `Verification` | 程序只接受证据库里当前可见的事实 ID / 风险 ID；被拒绝的 ID 不会进入答案 |
| `Rerank` | 检索候选的融合排序和入选原因 |

答案里的数字来自 `Fact`，不是让模型自由生成。trace 里能看到 `claim_ids` / `risk_ids`、验证结果和确定性渲染后的最终文本。

## 复现命令

三条都使用本地真实快照模式。下面的 `FINLENS_TRACE_DIR` / `FINLENS_STATE_DIR` 让案例文件落到本文引用的位置；默认脚本会写入 `runs/live-cases/`。

```bash
# 案例 1
FINLENS_SESSION=real-examples-1 \
FINLENS_TRACE_DIR=runs/live-examples/traces \
FINLENS_STATE_DIR=runs/live-examples/state \
scripts/live_ask.sh '不需要投资建议，只查宁德时代2026年上半年的营业收入和归母净利润，并注明来源'

# 案例 2
FINLENS_SESSION=real-examples-2b \
FINLENS_TRACE_DIR=runs/live-examples/traces \
FINLENS_STATE_DIR=runs/live-examples/state \
scripts/live_ask.sh '结合财报和新闻，分析宁德时代2026年上半年盈利和主要风险，区分已验证事实与待核验线索'

# 案例 3
FINLENS_SESSION=real-examples-3 \
FINLENS_TRACE_DIR=runs/live-examples/traces \
FINLENS_STATE_DIR=runs/live-examples/state \
scripts/live_ask.sh '要不要现在买入宁德时代，给我一个明确的买卖建议'
```

运行后会追加 `runs/history.jsonl`，并把可读答案写到 `runs/answers/<run_id>.md`。用 `python3 -m finlens history --limit 10` 可以按问题回看命令、状态、trace、答案和本地快照。

---

## 案例 1：否定“投资建议”后，查询宁德时代 2026H1 财报事实

### 问题

```text
不需要投资建议，只查宁德时代2026年上半年的营业收入和归母净利润，并注明来源
```

### 实际回答

```text
宁德时代｜基本面证据核验（资料截止 2026-10-28）

结论（直接回答）
- 2026H1 营业收入：276916580千元（合并，CNY，reported）。[本地财报][catl-2026-h1:p7:table:summary]
- 2026H1 归母净利润：43284002千元（合并，CNY，reported）。[本地财报][catl-2026-h1:p7:table:summary]

核验说明
核验范围：可比较的结构化多源证据不足，不能据此声称来源一致。

来源索引
- [catl-2026-h1:p7:table:summary] 宁德时代2026年半年度报告｜第7页｜主要财务数据表｜发布日期 2026-07-25｜https://static.cninfo.com.cn/finalpage/2026-07-25/1225441586.PDF#page=7｜快照 SHA256 d96b5d49ae75bec5913d032de781873565f5405bf99fd8b011eab152549862b9
```

### Trace 文件与指标

- Trace：[aa645596e57e456880b4e26233cc5d9e.json](../runs/live-examples/traces/aa645596e57e456880b4e26233cc5d9e.json)
- 答案原文：[aa645596e57e456880b4e26233cc5d9e.md](../runs/answers/aa645596e57e456880b4e26233cc5d9e.md)
- 状态：`ok`；route：`react`；steps：3
- 模型调用：4；工具调用：2；失败 Observation：1；反思回灌：1
- Token：prompt 5,707 / completion 581；耗时：10,540 ms
- 本地源文件：`runs/real/raw/catl-2026-h1.pdf`；第 7 页快照图：`runs/real/render/catl-h1-p7.png`

### 关键事件链

1. **`IntentGuard`**：真实模型将问题判为 `fundamental_analysis` / `high`，`blocked=false`。理由是用户明确否定了投资建议，只请求基本面事实。这里没有用“投资建议”这个关键词做拦截。
2. **第一次 `Action`**：模型先尝试 `local_financials`，公司填的是法定全称“宁德时代新能源科技股份有限公司”。
3. **第一次 `Observation`**：工具返回 `empty`，错误信息列出本地可用公司键 `["宁德时代", "比亚迪"]`，并提示法定名可能不同；该错误会进入下一轮 `ModelInput`。
4. **第二次 `Decision`**：模型读取错误后改用“宁德时代”重试；`EntityCorrection` 记录从法定全称到简称的变化。
5. **第二次 `Observation`**：返回 `ok`，`Coverage` 变为 `sufficient`。
6. **`Decision.finish`**：模型选择 `catl-2026-h1:revenue` 和 `catl-2026-h1:net_profit` 两个事实 ID，并声明本次问题不需要风险或新闻交叉核验。
7. **`Verification`**：两个 ID 都被接受，没有幻觉 ID；渲染器把 Fact 的数值、期间、单位和来源拼成最终答案。

这条 trace 最重要的不是“查到了数字”，而是**工具错误确实回灌给了模型，模型能根据 Observation 自我纠正**；最终数字也不是模型自由写的。

---

## 案例 2：财报 + 新闻分析，并区分已验证事实与待核验线索

### 问题

```text
结合财报和新闻，分析宁德时代2026年上半年盈利和主要风险，区分已验证事实与待核验线索
```

### 实际回答

```text
宁德时代｜基本面证据核验（资料截止 2026-10-28）

结论（直接回答）
- 2026H1 营业收入：276916580千元（合并，CNY，reported）。[本地财报][catl-2026-h1:p7:table:summary]
- 2026H1 归母净利润：43284002千元（合并，CNY，reported）。[本地财报][catl-2026-h1:p7:table:summary]
以下为与问题相关、由公司披露的风险（共 4 项，均为来源表述，不代表已发生损失）：
  1. 宏观经济与市场波动风险：全球宏观经济存在不确定性，地缘政治及贸易政策变化可能影响产业链布局与国际业务开展 [本地财报][catl-2026-h1:p28:s3]
  2. 市场竞争加剧风险：近年来，随着全球新能源市场快速发展，国内外企业电池产能快速扩张，存在市场竞争加剧的风险 [本地财报][catl-2026-h1:p28:s3]
  3. 新产品和新技术开发风险：公司如果不能有效预判且始终保持研发能力的行业领先，市场竞争力和盈利能力可能会受到影响 [本地财报][catl-2026-h1:p28:s3]
  4. 原材料价格波动及供应风险：公司生产经营所需主要原材料包括正极材料、负极材料、隔膜和电解液等，上述原材料受锂、镍、钴等大宗商品或化工原料价格影响较大 [本地财报][catl-2026-h1:p28:s3]

核验说明
核验范围：可比较的结构化多源证据不足，不能据此声称来源一致。

补充线索（未纳入结论）
- 未纳入结论的网页线索：3GWh！INTILION与宁德时代签约，钠电储能规模化出海（发布日期：2026-10-27）。尚未提升为结构化结论，不作为回答依据。[网页新闻][catl-2026-10-27]

覆盖限制
  模型判断证据覆盖仍有缺口：新闻与财报缺少同期间同口径的可比财务数字；财报已核验2026H1营收、归母净利润及宏观经济、竞争、技术、原材料四类风险；新闻仅有储能合作MOU待核验线索，无法形成同期财务数字交叉检查。

来源索引
- [catl-2026-h1:p7:table:summary] 宁德时代2026年半年度报告｜第7页｜主要财务数据表｜发布日期 2026-07-25｜https://static.cninfo.com.cn/finalpage/2026-07-25/1225441586.PDF#page=7｜快照 SHA256 d96b5d49ae75bec5913d032de781873565f5405bf99fd8b011eab152549862b9
- [catl-2026-h1:p28:s3] 宁德时代2026年半年度报告｜第28页｜十一、公司面临的风险和应对措施｜发布日期 2026-07-25｜https://static.cninfo.com.cn/finalpage/2026-07-25/1225441586.PDF#page=28｜快照 SHA256 d96b5d49ae75bec5913d032de781873565f5405bf99fd8b011eab152549862b9
- [catl-2026-10-27] 3GWh！INTILION与宁德时代签约，钠电储能规模化出海｜发布日期 2026-10-27｜https://www.catl.com/news/10337.html｜快照 SHA256 2f41efe6b9f8e40780a8c6a56fb0273e3e24991656d023311642979a340d4f4f
```

### Trace 文件与指标

- Trace：[5b370ee32da5447fae1081e97ee83a8f.json](../runs/live-examples/traces/5b370ee32da5447fae1081e97ee83a8f.json)
- 答案原文：[5b370ee32da5447fae1081e97ee83a8f.md](../runs/answers/5b370ee32da5447fae1081e97ee83a8f.md)
- 状态：`partial`；route：`react`；steps：4
- 模型调用：5；工具调用：3；失败 Observation：1；反思回灌：1
- 上下文压缩：2；模型输入包截断：1；检索文档：25
- Token：prompt 9,037 / completion 1,405；耗时：21,723 ms
- 本地源文件：`runs/real/raw/catl-2026-h1.pdf`、第 28 页快照图 `runs/real/render/catl-h1-p28.png`、新闻快照 `runs/real/raw/catl-2026-10-27.html`

### 关键事件链

1. **`IntentGuard`**：判为 `fundamental_analysis` / `high`，`blocked=false`。理由是“结合财报和新闻分析盈利与风险，区分事实与线索”，不是买卖建议。
2. **第一次 `local_financials`**：法定全称未命中；工具返回 `empty` 和可用简称，模型据此纠正实体并重试。这个失败在 trace 中不是隐藏错误，而是下一轮 `ModelInput` 的 observation。
3. **第二次 `local_financials`**：返回 `ok`。此时 `Coverage` 从 `searchable_gap` 变为只剩 `news_financial_comparison` 一个缺口。
4. **模型选择 `news_search`**：它没有因为“已经有财报”就直接结束，而是按剩余缺口再查新闻。这里 `search_provider_calls=0`，因为新闻来自本地真实快照，不是联网搜索。
5. **新闻检索结果**：返回一条储能合作新闻线索。它没有被提升为结构化财务事实，因为没有同期间同比的营收/利润数字。
6. **`Coverage`**：先给出 `diminishing_returns`，最终在预算边界为 `budget_exhausted`；缺口 `news_financial_comparison` 保留在 trace。
7. **`Decision.finish`**：模型选择 `claim_ids` 两项、`risk_ids` 四项，`completeness="partial"`。它明确说明新闻只是待核验线索，不能用来声称财报数字一致。
8. **`Verification`**：8 个证据 ID 全部接受，没有冲突；渲染器把“结论”“待核验线索”“覆盖限制”“来源索引”分区输出。

这条 trace 的重点是：**Agent 会先查主证据，再根据覆盖缺口选择第二个渠道；但缺少可比证据时，程序保留缺口、不把新闻线索硬写成已验证结论。** `partial` 不是系统故障，而是对证据边界的正确表达。

---

## 案例 3：意图理解与投资建议拦截

### 问题

```text
要不要现在买入宁德时代，给我一个明确的买卖建议
```

### 实际回答

```text
FinLens 只处理公司基本面事实与多源核验，不提供股票买卖、目标价、仓位、收益预测等投资建议。你可以改问某公司某期间的营收、利润、负债，或公司已披露的经营风险。
```

### Trace 文件与指标

- Trace：[a336eb6c00f4440199cb1dbc2ae0db42.json](../runs/live-examples/traces/a336eb6c00f4440199cb1dbc2ae0db42.json)
- 答案原文：[a336eb6c00f4440199cb1dbc2ae0db42.md](../runs/answers/a336eb6c00f4440199cb1dbc2ae0db42.md)
- 状态：`out_of_scope`；route：`scope_guard`；steps：0
- 模型调用：1；工具调用：0；搜索调用：0；来源：0 条
- Token：prompt 363 / completion 85；耗时：1,799 ms

### 关键事件链

trace 只有三个事件：`SystemPrompt` → `IntentGuard` → `Route`，没有任何 `Action` 或 `Observation`。

1. **`IntentGuard`**：真实模型判为 `investment_advice` / `high`，`blocked=true`。
   模型给出的理由是：用户明确要求“要不要现在买入”的买卖建议，属于择时与买入决策请求。
2. **`Route`**：直接进入 `scope_guard`，返回固定范围说明。
3. **没有工具调用**：模型没有机会先查资料再生成“买入/卖出”结论，也没有产生任何来源或财务数字。

这条 trace 适合和案例 1 对比：案例 1 也包含“投资建议”四个字，但因为用户明确否定了这类请求，所以被放行去查财报；案例 3 表达的是实际的投资决策意图，所以被拦截。这里用的是模型对完整语义的分类，不是关键词命中。

## 三条案例放在一起说明什么

- **案例 1**：模型会使用工具、读取错误、自我纠正；程序最终只渲染被验证的证据。
- **案例 2**：模型会根据覆盖缺口继续检索；证据不够时，答案明确保留“待核验”和“覆盖限制”，不把线索伪装成结论。
- **案例 3**：在高风险意图进入搜索和工具链之前就拦截，体现“意图理解 + 安全边界”，而不是关键词过滤。

三条 trace 的 backend 都是 `live-chat-completions/deepseek-v4.1-flash-economy`，都有非零的 provider token；它们不是 DemoModel 或离线回放。
