> **重构提示（2026-11-07）**：本文记录重构前的实现或运行。`DemoModel`、合成演示数据、`demo/live`、`--web-only`、`live_ask.sh`、`ui_server.py` 已删除；当前用法见 [README](../README.md)，架构见 [architecture](architecture.md)。文中旧命令与旧评测数字不可直接复现或引用。

# 真实大模型案例记录

本文件只记录 **真实大模型 + 真实财报/网页原文** 的运行结果，不使用合成的星河新能源，也不使用 `DemoModel` 控制流模拟。

> 如果只需要三条适合面试现场讲解的精简案例，见 [三个真实大模型典型案例](three-real-model-cases.md)：财报事实、多源风险与待核验边界、投资建议拦截，逐条含问题、实际回答和 trace 解读。

- 运行日期：2026-11-04 / 2026-11-05
- 模型后端（trace 原值）：`live-chat-completions/deepseek-v4.1-flash-economy`
- 调用方式：OpenAI-compatible Chat Completions
- 语料：`runs/real/corpus.json`，包含宁德时代、比亚迪的真实财报快照
- 原始答案：`runs/live-cases/case-*.json`
- 原始 trace：`runs/live-cases/traces/`
- 凭证：本地 `api_key.txt`；**本文件不包含 Key**

> 前 5 条案例没有开启联网搜索，在本地真实财报快照上运行；第 6 条使用 `--web-only` 联网搜索并抓取原始 PDF。本地模式可复现，也不会把搜索服务的临时故障混进案例；联网模式用于回答本地语料没有的公司。

## 总览：6 条真实案例

| # | 问题 | 公司 / 期间 | 状态 | 模型调用 / 工具调用 | 原始 trace |
|---|---|---|---|---|---|
| 1 | H1 营收、归母净利润和来源 | 宁德时代 2026H1 | `ok` | 3 / 2 | `244cfa87affb4f10a8a23684c9477394.json` |
| 2 | 追问“那它的主要风险呢” | 宁德时代 2026H1 | `ok` | 3 / 2 | `d083557cae6d4c9d9eae7b46b2b2defa.json` |
| 3 | Q3 营收、归母净利润和页码 | 宁德时代 2026Q3 | `ok` | 3 / 2 | `6ebfa49613d24969bd2171284e46fca9.json` |
| 4 | 查不存在的 2025Q3 单季数据 | 宁德时代 2025Q3 | `partial` | 4 / 2 | `3886003c690544f9acef72c780cd9f40.json` |
| 5 | H1 营收、归母净利润和页码 | 比亚迪 2026H1 | `ok` | 3 / 2 | `e0931c76d3d14e01bcf50e5145e97520.json` |
| 6 | H1 营收、归母净利润（联网） | 中芯国际 2026H1 | `ok` | 3 / 2 | `df7efb2d556b4d2e8dbdd021016a149e.json` |

六条 trace 的 `backend` 都是 `live-chat-completions/deepseek-v4.1-flash-economy`，并且都有非零 `provider_prompt_tokens` / `provider_completion_tokens`。这不是离线模拟器。

---

## 一键运行模板

本地真实财报快照（只查宁德时代、比亚迪）：

```bash
scripts/live_ask.sh '你的问题'
```

联网搜索（适合问本地语料没有的公司）：

```bash
scripts/live_ask_web.sh '你的问题'
```

例如：

```bash
scripts/live_ask.sh '查宁德时代2026年上半年的营业收入和归母净利润'
scripts/live_ask_web.sh '查中芯国际2026年上半年的营业收入和归母净利润'
```

`live_ask_web.sh` 内部固定使用 `--web-only --search-provider ensemble`，模型只能调用 `web_search`；搜索结果中的网页或 PDF 原文会被抓取到 `runs/web_snapshots/`，再抽取事实。默认 `ensemble` 会并行查博查、豆包和 AnySearch，任意一家有结果就能继续。

多轮演示时，用同一个 session：

```bash
FINLENS_SESSION=demo-1 scripts/live_ask.sh '查宁德时代2026年上半年的营业收入和归母净利润'
FINLENS_SESSION=demo-1 scripts/live_ask.sh '那它的主要风险呢？'
```

`live_ask.sh` 内部固定使用：

```text
--mode live
--credentials api_key.txt
--model deepseek-v4.1-flash-economy --append-v1
--data runs/real/corpus.json
--session live-demo（可用 FINLENS_SESSION 覆盖）
--trace-dir runs/live-cases/traces
--state-dir runs/live-cases/state
--max-steps 4 --deadline-seconds 180 --timeout-seconds 60
```

`live_ask_web.sh` 内部固定使用：

```text
--mode live
--credentials api_key.txt
--model deepseek-v4.1-flash-economy --append-v1
--web-only --search-provider ensemble
--data runs/real/corpus.json   # 只用于本地公司别名解析
--session live-web（可用 FINLENS_SESSION 覆盖）
--trace-dir runs/live-web/traces
--state-dir runs/live-web/state
--max-steps 4 --deadline-seconds 240 --timeout-seconds 60
```

需要换数据或模型时：

```bash
FINLENS_DATA=finlens/data/corpus.json \
FINLENS_MODEL=其他模型名 \
scripts/live_ask.sh '你的问题'
```

只启用一个搜索引擎时：

```bash
FINLENS_SEARCH_PROVIDER=anysearch \
scripts/live_ask_web.sh '查中芯国际2026年上半年的营业收入和归母净利润'
```

联网模式等价的手写命令是：

```bash
python3 -m finlens ask '你的问题' \
  --mode live --credentials api_key.txt \
  --model deepseek-v4.1-flash-economy --append-v1 \
  --web-only --search-provider ensemble \
  --data runs/real/corpus.json \
  --session live-web \
  --trace-dir runs/live-web/traces \
  --state-dir runs/live-web/state \
  --max-steps 4 --deadline-seconds 240 --timeout-seconds 60
```

---

## 案例 1：宁德时代 2026H1，法定名纠错 + 第 7 页财报

**问题**

```text
不需要投资建议，只查宁德2026年上半年的营业收入和归母净利润，并注明来源。
```

### 实际输出

```text
宁德时代｜基本面证据核验（资料截止 2026-10-28）
- 2026H1 营业收入：276916580千元（合并，CNY，reported）。
  [本地财报][catl-2026-h1:p7:table:summary]
- 2026H1 归母净利润：43284002千元（合并，CNY，reported）。
  [本地财报][catl-2026-h1:p7:table:summary]
核验范围：可比较的结构化多源证据不足，不能据此声称来源一致。
```

### 输出 / 报告位置

| 内容 | 位置 |
|---|---|
| 最终答案 JSON | `runs/live-cases/case-catl.json` |
| 完整 trace | `runs/live-cases/traces/244cfa87affb4f10a8a23684c9477394.json` |
| 报告原文 | `https://static.cninfo.com.cn/finalpage/2026-07-25/1225441586.PDF#page=7` |
| 证据 ID | `catl-2026-h1:p7:table:summary` |
| 快照 SHA-256 | `d96b5d49ae75bec5913d032de781873565f5405bf99fd8b011eab152549862b9` |

### 模型实际做了什么

| 步 | 模型 Action | Observation |
|---|---|---|
| 1 | `local_financials(company="宁德时代新能源科技股份有限公司")` | `empty`：语料只有公司键 `宁德时代`、`比亚迪` |
| 2 | 模型读错误后改用 `company="宁德时代"` | `ok`：返回半年报第 7 页结构化事实 |
| 3 | `finish(claim_ids=[revenue, net_profit])` | 验证器接受 2 条事实 |

### 这条案例说明了什么

- **模型负责纠错，代码不硬编码别名。** “宁德”没有被提前映射成“宁德时代”；第一次查法定全名失败，错误文本作为 Observation 回灌，模型自己改成可用键。
- **最终数字不是模型写的。** 模型只提交事实 ID，`EvidenceStore` / `Verification` 从结构化 Fact 中取数值、单位和期间，模板负责渲染。
- **来源可以落到原文页。** 输出里的 `p7`、URL 的 `#page=7` 和 SHA-256 都来自导入时保存的快照元数据。

### 指标

```text
status=ok  route=react  model_calls=3  tool_calls=2
latency=11371ms  provider_tokens=5353 prompt / 586 completion
```

对应代码链路：`cli.main → FinLens.ask → ModelInput/Decision → ToolRegistry.call → local_financials → Reranker → EvidenceStore → Verification.render → trace`。

---

## 案例 2：多轮追问，代词由实体记忆解析

**第一轮**先运行案例 1，session 使用 `live-catl`；**第二轮**只问：

```text
那它的主要风险呢？
```

运行方式：

```bash
FINLENS_SESSION=live-catl scripts/live_ask.sh '不需要投资建议，只查宁德2026年上半年的营业收入和归母净利润，并注明来源。'
FINLENS_SESSION=live-catl scripts/live_ask.sh '那它的主要风险呢？'
```

### 实际输出（节选）

```text
宁德时代｜基本面证据核验（资料截止 2026-10-28）
- 风险线索（来源表述，非已发生损失）：宏观经济与市场波动风险……
- 风险线索（来源表述，非已发生损失）：市场竞争加剧风险……
- 风险线索（来源表述，非已发生损失）：新产品和新技术开发风险……
- 风险线索（来源表述，非已发生损失）：原材料价格波动及供应风险……
```

### 输出 / 报告位置

| 内容 | 位置 |
|---|---|
| 最终答案 JSON | `runs/live-cases/case-memory.json` |
| 完整 trace | `runs/live-cases/traces/d083557cae6d4c9d9eae7b46b2b2defa.json` |
| 报告原文 | `https://static.cninfo.com.cn/finalpage/2026-07-25/1225441586.PDF#page=28` |
| 证据 ID | `catl-2026-h1:p28:s3` |
| 快照 SHA-256 | `d96b5d49ae75bec5913d032de781873565f5405bf99fd8b011eab152549862b9` |

### 关键 trace

```json
{"kind": "Memory", "company": "宁德时代", "resolution": "session_memory"}
```

第一轮 `ModelInput.packet.company` 已经是 `宁德时代`，虽然第二轮问题里只有“它”。

### 这条案例说明了什么

- 长期记忆只保存 `session → company` 的实体映射，**不缓存上一轮答案，也不缓存财务数字**。
- 第二轮仍然重新调用 `local_financials` 取风险原文，避免把“上次模型回答”当成新的事实来源。
- 模型仍然先尝试法定全名，收到可用键后改成简称；记忆解决的是“它是谁”，不替代工具检索。

### 指标

```text
status=ok  route=react  model_calls=3  tool_calls=2
latency=14814ms  provider_tokens=5011 prompt / 871 completion
```

---

## 案例 3：宁德时代 2026Q3，最新季度 + 第 1 页

**问题**

```text
查宁德时代2026年第三季度的营业收入和归母净利润，并给出来源页码
```

### 实际输出

```text
宁德时代｜基本面证据核验（资料截止 2026-10-28）
- 2026Q3 营业收入：165220844千元（合并，CNY，reported）。
  [本地财报][catl-2026-q3:p1:table:summary]
- 2026Q3 归母净利润：21246061千元（合并，CNY，reported）。
  [本地财报][catl-2026-q3:p1:table:summary]
核验范围：可比较的结构化多源证据不足，不能据此声称来源一致。
```

### 输出 / 报告位置

| 内容 | 位置 |
|---|---|
| 最终答案 JSON | `runs/live-cases/case-catl-q3.json` |
| 完整 trace | `runs/live-cases/traces/6ebfa49613d24969bd2171284e46fca9.json` |
| 报告原文 | `https://static.cninfo.com.cn/finalpage/2026-10-21/1225613175.PDF#page=1` |
| 证据 ID | `catl-2026-q3:p1:table:summary` |
| 快照 SHA-256 | `476611fe240b90088319c852de4e89d8ab1537b858d2ffbca573af5f8c5419b3` |

### 这条案例说明了什么

- 同一个“法定名 → 可用键”纠错路径在不同报告、不同期间上重复出现，说明不是只对 H1 写死的分支。
- 2026Q3 数据来自三季报第 1 页“主要财务数据”表，输出可以定位到原始 PDF 页码。
- 单位是“千元”，和比亚迪案例的“元”不同；模板保留 Fact 的单位，不做隐式改单位。

### 指标

```text
status=ok  route=react  model_calls=3  tool_calls=2
latency=9915ms  provider_tokens=5383 prompt / 565 completion
```

---

## 案例 4：证据不足，不编造 2025Q3

**问题**

```text
查询宁德时代2025年第三季度的营业收入和归母净利润，并给出报告页码。
```

本地快照只有 2026 年半年报和 2026 年三季报；2026 三季报里有 2025 年 1–9 月累计数，但没有 2025Q3 单季结构化数据。

### 实际输出（节选）

```text
宁德时代｜基本面证据核验（资料截止 2026-10-28）
核验范围：可比较的结构化多源证据不足，不能据此声称来源一致。
覆盖限制：模型判断证据覆盖仍有缺口：营业收入（2025Q3）、归母净利润（2025Q3）；
仅取得2026年三季报，含2025年1-9月累计数；未取得2025Q3单季营业收入、
归母净利润及报告页码，故无法完成该期间核验。
```

### 输出 / 报告位置

| 内容 | 位置 |
|---|---|
| 最终答案 JSON | `runs/live-cases/case-boundary.json` |
| 完整 trace | `runs/live-cases/traces/3886003c690544f9acef72c780cd9f40.json` |
| 被拒绝的 `finish` | trace 中的 `model_parser` Observation，原因是 `reason <=240 chars` |
| 可用报告 | H1：`...1225441586.PDF#page=7`；Q3：`...1225613175.PDF#page=1` |

### 真实决策链

| 步 | 发生了什么 |
|---|---|
| 1 | 模型用法定全名查 2025Q3 → `empty`，工具返回可用键 |
| 2 | 模型改成 `宁德时代` 重查 → `ok`，但只有 2026 年报告 |
| 3 | 模型第一次 `finish` 的 reason 超过 240 字符，被 `model_parser` 拒绝并回灌 |
| 4 | 模型输出 `completeness="partial"`，说明无法取得 2025Q3 单季数据 |

### 这条案例说明了什么

- **“没有数据”没有被模型补成数字。** 最终 `Verification` 没有接受任何 2025Q3 财务 claim。
- **Schema 约束是真实生效的。** 第三个决策不是 JSON 语法错误，而是 reason 超长；程序拒绝后模型改了下一轮输出。
- **当前答案模板仍有局限。** 模型没有选择财务事实时，控制器会做一次确定性风险补选，所以输出里仍可能出现风险摘录；这不代表用户问的期间已经得到回答。

### 指标

```text
status=partial  route=react  model_calls=4  tool_calls=2
parse_recoveries=1  latency=43300ms  provider_tokens=7613 prompt / 3142 completion
```

---

## 案例 5：比亚迪 2026H1，跨公司复核

**问题**

```text
查询比亚迪2026年半年度报告的营业收入和归母净利润，给出数值、单位、报告发布日期和原文页码。
```

### 实际输出

```text
比亚迪｜基本面证据核验（资料截止 2026-10-28）
- 2026H1 营业收入：344815421000.00元（合并，CNY，reported）。
  [本地财报][byd-2026-h1:p7:table:summary]
- 2026H1 归母净利润：12325408000.00元（合并，CNY，reported）。
  [本地财报][byd-2026-h1:p7:table:summary]
核验范围：可比较的结构化多源证据不足，不能据此声称来源一致。
```

### 输出 / 报告位置

| 内容 | 位置 |
|---|---|
| 最终答案 JSON | `runs/live-cases/case-byd.json` |
| 完整 trace | `runs/live-cases/traces/e0931c76d3d14e01bcf50e5145e97520.json` |
| 报告原文 | `https://disc.static.szse.cn/download/disc/disk03/finalpage/2026-08-29/56e933c9-717e-42bd-8c21-3a0a11b8d2d0.PDF#page=7` |
| 证据 ID | `byd-2026-h1:p7:table:summary` |
| 快照 SHA-256 | `2648a8c4ebf637da4eeb79e58791c1faf457daa687914e325ff37d1b9676a48c` |

模型同样先尝试 `比亚迪股份有限公司`，收到可用键后改成 `比亚迪`，然后提交两条 claim ID。

### 指标

```text
status=ok  route=react  model_calls=3  tool_calls=2
latency=8675ms  provider_tokens=5677 prompt / 448 completion
```

### 这条案例说明了什么

- 流程不只对宁德时代有效；换一家发行人、另一个 PDF 版式也能跑通。
- 比亚迪的单位是“元”，宁德时代是“千元”；两个案例的输出都保留各自报告单位。
- 但只能说明当前抽取器支持这两家公司/这些版式，不能外推成“任意财报都能解析”。

---

## 案例 6：中芯国际 2026H1，联网搜索本地没有的公司

**问题**

```text
查中芯国际2026年上半年的营业收入和归母净利润
```

### 命令

```bash
scripts/live_ask_web.sh '查中芯国际2026年上半年的营业收入和归母净利润'
```

这条命令使用真实模型 + `--web-only`，模型只能调用 `web_search`。它适合现场回答“本地语料没有的公司”这类追问。

### 实际输出

```text
中芯国际集成电路制造有限公司｜基本面证据核验（资料截止 2026-11-05）
- 2026H1 营业收入：38635115千元（合并，CNY，reported）。[官方财报][web-5439daab2f309cc7]
- 2026H1 归母净利润：4467431千元（合并，CNY，reported）。[官方财报][web-5439daab2f309cc7]
核验范围：可比较的结构化多源证据不足，不能据此声称来源一致。
```

后面还会列出未通过结构化核验的网页线索，例如搜狐证券的公告备忘、AnySearch 返回的公司百科和新闻页面。这些只会作为“待核验线索”，不会被拼成财务数字。

### 输出 / 报告位置

| 内容 | 位置 |
|---|---|
| 最终答案 | `runs/live-web/traces/df7efb2d556b4d2e8dbdd021016a149e.json` 的 `result.text` |
| 完整 trace | `runs/live-web/traces/df7efb2d556b4d2e8dbdd021016a149e.json` |
| 抓取的半年报 PDF | `https://file.finance.sina.com.cn/211.154.219.97:9494/MRGG/CNSESH_STOCK/2026/2026-8/2026-08-28/12559855.PDF#page=7` |
| 证据 ID | `web-5439daab2f309cc7:revenue`、`web-5439daab2f309cc7:net_profit` |
| 快照 SHA-256 | `6a44b7cfe77129d47089ae71bee8c71d2733ae694b8910485e6c3e444de5cb13` |
| 本地 PDF 快照 | `runs/web_snapshots/6a44b7cfe77129d47089ae71bee8c71d2733ae694b8910485e6c3e444de5cb13.pdf` |

### 模型实际做了什么

| 步 | 模型 Action | Observation |
|---|---|---|
| 1 | `web_search(company="中芯国际集成电路制造有限公司", query="... 2026 上半年 ...")` | 博查和豆包没有返回匹配引用；AnySearch 返回候选并抓到 2 个网页，但没有抽出结构化指标 |
| 2 | 模型改关键词，明确搜索“半年度报告 / 营业收入 / 归母净利润 / 人民币 / 官方” | AnySearch 返回 7 个候选，抓到 2 个原文；半年报 PDF 第 7 页抽出 3 条 Fact |
| 3 | `finish(claim_ids=[revenue, net_profit])` | 验证器接受 2 条事实，输出 PDF 第 7 页的营收和归母净利润 |

### 这条案例说明了什么

- **联网模式真的绕开了本地语料。** 这次 `tools` 列表里只有 `web_search`，本地语料没有中芯国际，最终证据来自抓取的半年报 PDF。
- **模型负责改写检索词。** 第一次搜索只拿到网页线索，模型根据空结果把关键词改得更精确，第二次才抓到财报原文；这不是硬编码的“中芯国际分支”。
- **结构化边界仍然存在。** 新闻网页没有同时出现可绑定的期间、指标、数值和单位，所以只作为待核验线索；最终两个数字来自 PDF 中抽出的 Fact，并经过验证器。
- **联网搜索有波动。** 同一天只用 `FINLENS_SEARCH_PROVIDER=anysearch` 重跑时，只拿到 2026Q1 报告并遇到网络错误，最终返回 `insufficient_evidence`；所以默认用 `ensemble` 增加冗余。外部搜索不能保证每次都成功。
- **注意日期口径。** 输出里的“发布日期 2026-11-05”是抓取/检索日期；报告本身的日期在来源 URL 中是 `2026-08-28`。现场演示时应打开来源链接核对原文。

### 指标

```text
status=ok  route=react  model_calls=3  tool_calls=2
search_provider_calls=6  latency=88040ms
provider_tokens=6227 prompt / 697 completion
retrieved_documents=5
```

### 同一模板的第二次联网验证：美的集团

同一天用同一个命令查询另一家本地没有的公司：

```bash
scripts/live_ask_web.sh '查美的集团2026年上半年的营业收入和归母净利润'
```

这次抓到了半年报 PDF 和新闻网页。官方 PDF 给出营收 `260042490千元`、归母净利润 `26446037千元`；某篇新闻给出归母净利润 `195.95亿元`。验证器把两个归母净利润保留为冲突，输出“数据存在冲突……需回查原始公告及更正记录”，没有替用户选一个。trace 在 `runs/live-web/traces/de8a5aedd1384bb0b1d86ce562714350.json`，指标为 `model_calls=4`、`tool_calls=2`、`conflicts=1`、`latency=119809ms`。

这说明联网模式不只是“能搜到”，仍然沿用本地模式的确定性核验：多来源数字不一致时，程序强制展示冲突。

---

## 现在可以问什么方向

### 有结构化事实、可以优先演示的方向

| 公司 | 期间 | 可以问的指标 | 风险章节 |
|---|---|---|---|
| 宁德时代 | 2026H1 | 营业收入、归母净利润、经营活动现金流、负债合计 | 第 28 页“公司面临的风险和应对措施” |
| 宁德时代 | 2026Q3 | 营业收入、归母净利润、负债合计 | 该季报未抽取风险章节 |
| 比亚迪 | 2026H1 | 营业收入、归母净利润、经营活动现金流、负债合计 | 第 36 页“公司面临的风险和应对措施” |

经营活动现金流也能查；如果一次问多个指标，可能会同时带出 2026Q3 现金流 `pending` 的提示，这是“本期列为空白”的真实边界，不是模型编造。

### 推荐直接复制的问题

```bash
# 单公司、多指标（已验证：营收 p7、净利润 p7、负债 p74）
scripts/live_ask.sh '查宁德时代2026年上半年的营业收入、归母净利润和负债合计'

# 最新季度、要求页码
scripts/live_ask.sh '查宁德时代2026年第三季度的营业收入和归母净利润，并给出来源页码'

# 换一家公司（已验证：负债 p66、经营现金流 p7）
scripts/live_ask.sh '查比亚迪2026年上半年的负债合计和经营活动现金流'

# 风险方向
scripts/live_ask.sh '宁德时代2026年半年报披露的主要风险有哪些？'

# 多轮指代
FINLENS_SESSION=demo-1 scripts/live_ask.sh '查宁德时代2026年上半年的营业收入和归母净利润'
FINLENS_SESSION=demo-1 scripts/live_ask.sh '那它的主要风险呢？'

# 故意问一个没有数据的期间，展示不编造
scripts/live_ask.sh '查询宁德时代2025年第三季度的营业收入和归母净利润，并给出报告页码。'

# 现场被问一个本地语料没有的公司：联网搜索
scripts/live_ask_web.sh '查中芯国际2026年上半年的营业收入和归母净利润'
```

### 当前不建议问的方向

- **跨公司比较**：`“比较宁德时代和比亚迪 2026H1 营收”` 不适合作为单轮演示。当前控制器在取得证据后保持实体隔离，跨公司问题应拆成两次问。
- **本地语料没有的期间/公司**：`2025Q3` 单季、美的集团、伊利股份等不在 `runs/real/corpus.json` 里；本地模式会返回 `insufficient_evidence` 或 `partial`，不会编造数字。中芯国际已经用联网模式验证通过；其他公司优先改用 `scripts/live_ask_web.sh`，或者把官方财报加入 manifest 重新 `ingest`。
- **2026Q3 宁德时代经营现金流**：导入时本期列是空白，记录为 `pending`，不能当作已核验事实。
- **实时新闻、股价、投资建议**：`live_ask.sh` 只查本地快照；联网使用 `live_ask_web.sh`，但外部搜索有网络波动。投资建议/股票预测是项目明确不做的范围。
- **任意 PDF / 扫描件**：当前只验证过有限中文文本 PDF；扫描件、复杂跨页表格、公告更正链没有覆盖。

## 联网结果保存在哪里、怎么找回

联网模式的答案和证据**不会写回** `runs/real/corpus.json`，但会留下五类文件：

| 内容 | 位置 | 说明 |
|---|---|---|
| 运行历史索引 | `runs/history.jsonl` | 每次提问追加一行：问题、命令、状态、trace、答案副本、下载文件和指标 |
| 可直接阅读的答案 | `runs/answers/<run_id>.md` | 和 trace 同名的 Markdown 副本，包含问题、时间、命令、trace 路径和最终答案 |
| 最终答案 + 决策过程 | `runs/live-web/traces/<run_id>.json` | `result.text` 是最终答案；`events` 是模型输入、工具调用、搜索结果和验证记录 |
| 抓取到的原文 | `runs/web_snapshots/<sha256>.pdf` 或 `.html` | 原始 PDF/HTML 字节，按内容 SHA-256 命名；同内容会复用同一文件 |
| 搜索候选链接 | trace 的 `SearchProvider.citations` | 所有返回的链接、标题、摘要和发布时间；不保证每个都抓取 |

不是所有搜索结果都会下载。当前每个搜索服务最多抓取前 3 个通过 URL/内容校验的候选；抓取失败的候选只保留链接，并记录在 trace 的 `fetch_errors` 里。

### 下次直接查历史

`ask` / `chat` 默认都会写 `runs/history.jsonl`，不需要额外参数。离开当前对话后，直接在项目根目录运行：

```bash
# 最近 10 次提问：问题、状态、trace、答案副本、下载了哪些原文
python3 -m finlens history --limit 10

# 按问题关键词过滤
python3 -m finlens history --question 华锡

# 查看完整 JSON，包含每个证据 ID 到本地文件的映射
python3 -m finlens history --question 华锡 --json
```

华锡有色这次运行在历史里的核心字段：

```text
question:  查华锡有色2026年上半年的营业收入和归母净利润
command:   scripts/live_ask_web.sh '查华锡有色2026年上半年的营业收入和归母净利润'
trace:     runs/live-web/traces/05221bcff63a4665ac412bc77fe1222e.json
answer:    runs/answers/05221bcff63a4665ac412bc77fe1222e.md
snapshots: 4
```

### 证据 ID 怎么对应到本地文件

最终答案里的 `[官方财报][web-c4a315a658ee501d]` 不是文件路径。要找到它的本地原文，看三个地方，任选其一：

1. **答案末尾的来源索引**：`web-*` 来源会直接显示 `｜本地文件 /.../runs/web_snapshots/<sha256>.pdf`。
2. **trace 的 `Verification.sources`**：每个来源包含 `id`、`locator`、`snapshot_sha256`、`snapshot_path`。
3. **`python3 -m finlens history --json`**：`snapshots` 数组直接给出 `document_id -> snapshot_path`。

例如 `web-c4a315a658ee501d` 这次的对应关系：

| 证据 ID | 来源 | 本地快照 |
|---|---|---|
| `web-c4a315a658ee501d` | 半年报 PDF 第 6 页 | `runs/web_snapshots/34546633410939fa8f43c8c62e961ed9683fc1fb48e2d6049f084076c5f2b751.pdf` |
| `web-700a57ddf519b24f` | 半年度业绩说明会公告 | `runs/web_snapshots/53a5fd76b76ea5f7947c264bf37e49d6fa2c17a5677f7fdf578354f4750a8614.html` |
| `web-eacc013b0c26ef5b` | 东方财富公告列表 | `runs/web_snapshots/cb0cbdb233e119d04cb0145e36cc74fcf64008ea9a15ed8db4ac5a47e0c4cac7.html` |
| `web-de35060d5389cedf` | 公司官网 | `runs/web_snapshots/73a1c4a895e9869c6d26fda1bd4ba9971f858a6626c464fbb09faa8b0dcb30d9.html` |

`bocha-*` 开头的 ID 是“只返回了链接、没有抓取成功”的候选；它们没有本地文件，但 URL 仍在 trace 的 `SearchProvider.citations` 里。

如果历史索引本身丢了，还可以直接回 trace：

```bash
grep -R "查华锡有色2026年上半年的营业收入和归母净利润" runs/live-web/traces
python3 -m json.tool runs/live-web/traces/05221bcff63a4665ac412bc77fe1222e.json | less
```

`runs/` 在 `.gitignore` 里，不会进入 Git；离开对话不会删除这些文件，但手动清理 `runs/` 会一起删掉历史索引、答案副本和快照。会话记忆只保存 `session → 公司`，不保存答案，所以找回历史答案要靠 `runs/history.jsonl`、`runs/answers/` 和 trace。

## 怎么快速看 trace

例如：

```bash
python3 -m json.tool runs/live-cases/traces/244cfa87affb4f10a8a23684c9477394.json | less
```

重点看这些事件：

```text
ModelInput   模型实际看到的上下文
Decision     模型输出的 Action / Finish
Action       程序实际执行的工具和参数
Observation  工具返回、空结果或错误
Coverage     指标、期间、风险、来源覆盖情况
Verification 接受/拒绝的事实 ID 和冲突
```

## 这 6 条案例证明了什么、没有证明什么

| 已经证明 | 没有证明 |
|---|---|
| 真实模型会调用工具、读取 Observation、修正公司名 | 不能证明所有简称/错别字都能纠正 |
| 最终数字来自结构化 Fact，不是模型自由生成 | 不能证明抽取出的数字一定与原文完全一致 |
| 多轮 session 能解析代词 | 不是完整用户画像或跨会话记忆 |
| 没有数据的期间会返回 `partial` | 不能证明开放域金融问答准确率 |
| 两家公司、两种 PDF 版式可解析 | 不能证明任意财报版式都可解析 |
| 联网模式可以查本地语料没有的公司 | 外部搜索可能空结果/超时，不能保证每次复现 |

这些是面试演示案例，不是生产准确率评测；更完整的评测口径见 [可复现评测](evaluation.md)。

## 相关文件

- `scripts/live_ask.sh`：真实模型 + 本地快照一键运行模板
- `scripts/live_ask_web.sh`：真实模型 + 联网搜索一键运行模板
- `runs/live-cases/case-*.json`：5 条本地案例的最终答案
- `runs/live-cases/traces/*.json`：本地案例的完整运行 trace
- `runs/live-web/traces/*.json`：联网案例的完整运行 trace
- `runs/web_snapshots/`：联网抓取的网页/PDF 原文快照
- [三条离线演示路径](demo-paths.md)：不需要 API Key 的 DemoModel 路径
- [面试项目讲解稿](interview-project-guide.md)
- [架构与设计取舍](architecture.md)
