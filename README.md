# FinLens

面向**公司基本面分析与多源资料交叉验证**的金融研究 Agent。手写 ReAct 控制流，不依赖 LangChain、LangGraph 或 Agent 框架。适合展示 Agent 调度、Context Engineering、错误反思、证据校验和可复现评测；不做股票预测或投资建议。

**默认合成演示可直接运行，无第三方运行时依赖，无需 API Key。** Python 3.9+。演示使用虚构的星河新能源、海岳储能，所有数字和新闻均为合成数据。离线模式的 `DemoModel` 是控制流模拟器，不是大模型。真实 PDF 导入另需系统命令 `pdftotext`（Poppler）。

## 五分钟运行

### 本地可视化界面

```bash
source .venv/bin/activate
python scripts/ui_server.py
# 浏览器打开 http://127.0.0.1:8765
```

界面可切换演示/真实快照语料、离线模拟/真实大模型、BM25/Hybrid 检索，并设置 ReAct 最大步数。结果区展示答案和来源链接；时间线可展开查看模型输入、Thought 摘要、工具参数、Observation、Rerank、Coverage 和 Verification。真实模型模式从项目根目录 `api_key.txt` 读取火山方舟凭证；启用网页搜索后默认并行调用博查、豆包和 AnySearch，并抓取其返回的网页/PDF 原文。服务仅监听本机回环地址，按 `Ctrl+C` 停止。默认最多 3 步，可在界面调高至 6 步；模型调用和部分搜索服务都可能产生费用。

实时新闻搜索只在明确勾选后启用；已有的真实资料快照不需要联网搜索。方舟返回的候选链接会经过 HTTPS/公网地址校验、大小与超时限制，再抓取原文；可提取文本的 PDF 复用财报表格抽取器，HTML 仅在原文明确标注期间、指标、数值和单位时生成结构化事实。原始页面按 SHA256 保存到 `runs/web_snapshots/`，trace 记录抓取状态、事实数、快照路径和摘要哈希。官方财报的网页镜像不会被当成独立新闻交叉验证；无法确认口径的数值仍标记待核验。每次运行 trace 保存在 `runs/ui-traces/`。

在项目根目录执行：

```bash
python3 -m finlens ask '帮我结合财报和最新新闻，分析星河新能源近期盈利状况和潜在风险。'
python3 -m finlens chat --session interview
python3 scripts/demo.py
python3 scripts/demo_paths.py --path all
python3 -m unittest discover -s tests -v
python3 -m finlens eval --out runs/eval --repeat 3
python3 -m finlens history --limit 10
```

交互模式先问 `查一下某公司营收`，再问 `那它的负债呢？`。真实模型模式把原始问题交给模型提取公司实体，并将首次工具 Action 中的公司名写入 SQLite；后续代词问题会把该公司注入模型上下文。模型可以查询本地语料未收录的公司；本地无数据时工具返回 `Data not found`，开启联网搜索后可继续查网页来源。`/forget` 清除该会话的实体记忆；`/exit` 退出。命令行也支持 `python3 -m finlens forget --session interview`。

真实模型演示需要本地 `api_key.txt`，会产生模型调用费用。本地语料模式默认使用真实财报快照，不访问网页：

```bash
scripts/live_ask.sh '查宁德时代2026年上半年的营业收入和归母净利润'
```

如果面试官问一个本地语料没有的公司，用联网搜索模式；它会抓取搜索返回的原始网页/PDF 后再回答：

```bash
scripts/live_ask_web.sh '查中芯国际2026年上半年的营业收入和归母净利润'
```

完整参数、6 条真实案例（含中芯国际联网案例）和原始 trace 见 [真实大模型案例记录](docs/live-model-cases.md)。每次 `ask` / `chat` 还会在 `runs/history.jsonl` 追加运行索引，并把可读答案写到 `runs/answers/<run_id>.md`；用 `python3 -m finlens history` 即可按问题回顾命令、trace、答案和本地快照位置。

无需安装即可用 `python3 -m finlens`；如需 `finlens` 命令，执行 `python3 -m pip install -e .`。安装工具可能需要联网获取构建依赖，但直接运行不需要。

## 演示看点

合成半年报的归母净利润为 **8 亿元**，合成新闻同口径声称 **12 亿元**。输出同时保留二者并提示：

```text
2026H1 归母净利润：8亿元。[本地财报][local-xh-2026h1]
2026H1 归母净利润：12亿元。[网页新闻][news-xh-conflict]
数据存在冲突……需回查原始公告及更正记录。
```

财报同时给出上年同期 10 亿元；代码按本地财报口径计算同比下降 20%，保留计算来源，并说明该计算不能消除多源分歧。不同公司的事实不会混用；2026H1 与 2026Q3 的差异不会被误判为同期间冲突。

## 核心机制与代码位置

| 机制 | 实现 | 关键约束 |
|---|---|---|
| 手写 ReAct | `finlens/agent.py` | Thought → Action → Observation；步数、模型调用数、请求超时、协作式截止时间；相同调用去重 |
| 意图与风险拦截 | `finlens/intent.py`、`finlens/agent.py` | 真实模型在检索前按完整语义识别投资/股票建议，理解否定与引用；high/medium 置信度直接拒绝且零工具调用；分类失败放行给主循环范围检查 |
| Router | `finlens/router.py` | 真实模型判断服务范围；离线演示保留单指标固定流程；固定流程失败升级 |
| 短期记忆 | `finlens/memory.py` | 抽取式压缩、最近观察窗口、输出预算预留、最后一次错误保留、完整消息预算校验 |
| 长期记忆 | `EntityMemory` | SQLite 持久化模型 Action 确认的公司实体；仅为代词问题注入记忆；按 session 隔离 |
| RAG Rerank | `finlens/retrieval.py` | 默认 BM25；可选 ChromaDB + sentence-transformers 向量检索，按词法/向量排名融合；公司/日期过滤、关键财务表格与风险摘录保留 |
| Reflection | `agent.py` / `model.py` | 空结果和错误回灌模型；临时网络错误允许原参数重试一次，其他重复调用仍受限；JSON 修复占用 ReAct 步数 |
| JSON Fallback | `finlens/parsing.py` | 严格 JSON → 代码围栏/前后说明提取 → Schema 校验 → 一次模型修复 → 确定性降级 |
| Verification | `finlens/verification.py` | 单位归一化、同期间/口径/币种/基础比较；白名单事实 ID；代码生成引用和算术 |
| 真实资料导入 | `finlens/ingest.py` | 交易所 PDF 与官网新闻快照；章节/表格切片；数值、单位、期间、页码、原文行；不完整证据待核验 |
| 证据覆盖与完整性判断 | `finlens/coverage.py`、`finlens/agent.py` | 代码整理指标、风险、来源、冲突和预算供模型决策；模型输出 complete/partial；模型给出的非空证据 ID 优先，空选择时按问题指标确定性补选；程序校验证据 ID 与冲突 |
| Trace | `finlens/trace.py` | JSON 记录公开决策摘要、工具参数、压缩观察、检索评分、验证结果、时延 |
| Evaluation | `finlens/evaluation.py` | 10 道可检查标准答案；工具准确率、任务通过率、调用次数、延迟；覆盖策略开关的配对消融 |

`Thought` 是一句**公开决策摘要**，不是模型私有思维链。轨迹可以用于人工审阅后的工具调度监督，不应把模拟轨迹直接宣称为高质量金融微调数据。

## 接入真实模型与新闻

模型接口采用可配置的 Chat Completions 兼容 HTTP 协议；兼容端点的参数支持可能不同，当前发送 `temperature`、`max_tokens` 与 `messages`。可接入支持此协议的服务。不要把密钥粘贴到聊天或提交到 Git。

```bash
export FINLENS_API_BASE='https://你的服务商域名/v1'
export FINLENS_MODEL='你的模型名'
export FINLENS_API_KEY='在本机填写模型Key'

# 真实模型 + 固定模拟资料：先验证模型调度，避免网络检索变化干扰。
python3 -m finlens ask '结合财报和新闻分析星河新能源盈利风险' --mode live
python3 -m finlens eval --mode live --out runs/eval-live

# 可选：真实网页搜索（三引擎联合）
python3 -m finlens ask '结合财报和最新新闻分析你已接入的公司盈利风险' --mode live --web-only --credentials api_key.txt --model deepseek-v4.1-flash-economy --append-v3 --data runs/real/corpus.json
```

默认 `--search-provider ensemble` 并行查询博查 `POST https://api.bochaai.com/v1/web-search`、豆包方舟内置网页搜索和 AnySearch 财经公告垂直搜索；也可用 `--search-provider bocha|doubao|anysearch` 选择单家。AnySearch 支持匿名额度；博查 Key 可放在 `api_key.txt` 最后一行，豆包使用方舟模型凭证。搜索调用与 ReAct 主模型决策分开，返回的引用链接由 FinLens 再抓取原文并抽取。搜索失败和空结果会作为可反思的工具 Observation 回灌。默认不联网；`--web-only`（兼容别名 `--live-news`）必须显式启用；开启后 ReAct 只调用网页搜索工具。

本地凭证文件也可以显式读取，支持 `base_url/api_key` JSON、键值行或标签与值分行。当前已验证的模型为 `deepseek-v4.1-flash-economy`；Agent Plan 的 OpenAI 兼容接口使用 `/api/plan/v3`。`--append-v3` 会为该地址追加 `/v3`，同时保留旧 `--append-v3` 别名：

```bash
python3 -m finlens chat --mode live --credentials api_key.txt --model deepseek-v4.1-flash-economy --append-v3 --session interview
python3 scripts/live_smoke.py --credentials api_key.txt --model deepseek-v4.1-flash-economy --append-v3
python3 scripts/live_smoke.py --credentials api_key.txt --model deepseek-v4.1-flash-economy --append-v3 --eval-only
```

`api_key.txt` 已在 `.gitignore` 中；地址、密钥不写入代码或 trace。凭证只加载到当前进程的环境变量。若换用已经带 `/v1` 的标准地址，不需要额外拼接路径。

## 真实资料闭环

`finlens/data/real_sources.json` 登记公司公告 PDF 与官网新闻，并为在线查询提供公司别名。抓取的原始文件、SHA-256、发布日期、来源 URL、章节/表格切片及抽取报告都保存在 `runs/real/`，供离线复现与测试。**在线查询开启 `--web-only` 后只暴露 `web_search`，不会检索本地快照；** `--data runs/real/corpus.json` 在线模式下用于公司名称别名解析。网页搜索默认由博查、豆包和 AnySearch 联合提供。

```bash
# 需要 Poppler 的 pdftotext；首次下载加 --fetch，已有快照可省略。
python3 -m finlens ingest --fetch
python3 scripts/validate_real_corpus.py

# 真实 PDF/新闻快照 + 指定真实模型
python3 -m finlens ask '结合财报和最新新闻，分析宁德时代近期盈利状况和潜在风险' \
  --mode live --credentials api_key.txt --model deepseek-v4.1-flash-economy --append-v3 \
  --data runs/real/corpus.json

# 单季现金流列为“--”时，明确拒绝拿累计值填补。
python3 -m finlens ask '查宁德时代2026年第三季度经营活动现金流量净额' \
  --data runs/real/corpus.json
```

通用抽取器只提升有明确本期列、比较列和单位的财务摘要/合并资产负债表指标；风险只摘录发行人“风险和应对措施”章节。新闻全文保留为来源线索，未核验具体财务口径时不产生数字事实。模型根据覆盖表判断完整性：独立研报可替代新闻渠道完成数值交叉核验，不会仅因缺少新闻文章强制返回 `partial`；事实 ID、来源口径和冲突仍由程序校验。三季报单季现金流列为空，抽取报告把它标为 `current_period_column_is_blank`。目前只支持可提取文本的中文披露 PDF；扫描件 OCR、任意版式和公告更正链尚未覆盖。新增公司可修改 manifest 后重跑，不需要在抽取器中硬编码其财务数值。字段及验证边界见 [数据接入说明](docs/data-contract.md)。

## 可选 Hybrid Search

默认 BM25 仍无需额外依赖。向量模式使用本地 ChromaDB 与 `BAAI/bge-small-zh-v1.5`（通过 sentence-transformers 加载）；首次运行要下载模型权重。当前项目的 Python 3.9 环境使用兼容的 `sentence-transformers` 3.x；创建隔离环境后安装：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[rag]'
.venv/bin/python -m finlens index --data runs/real/corpus.json
.venv/bin/python -m finlens search '归母净利润与原材料风险' --company 宁德时代 \
  --data runs/real/corpus.json --retrieval hybrid
.venv/bin/python -m finlens ask '分析宁德时代盈利与风险' --data runs/real/corpus.json \
  --retrieval hybrid --mode live --credentials api_key.txt \
  --model deepseek-v4.1-flash-economy --append-v3
```

索引存在 `.finlens/chroma/`，模型缓存位于 `.finlens/model-cache/`。默认 BGE 模型锁定官方仓库 revision `7999e1d`；索引按语料内容、模型标识和 revision 命名，避免语料或默认权重变化后误用旧向量。自定义模型若未固定权重版本，需要自行清理旧 collection。BM25 和向量各取候选，按 `0.55/(1+词法排名) + 0.45/(1+向量排名)` 融合，再加小幅来源与时效先验；当问题同时要求财务指标和风险时，top-k 还保留对应的结构化表格与披露原文。trace 记录两路排名、向量距离和入选原因。这是透明的排名融合基线，不是训练型 Cross-Encoder。先运行 `index` 可把下载和建索引的冷启动耗时与 Agent 每题耗时分开，比较延迟时必须分别报告。具体约束见 [架构说明](docs/architecture.md)。

## 评测与结果解释

```bash
python3 -m finlens eval --out runs/eval
```

输出 `report.json`、逐题 `cases.jsonl` 与全部 trace。标准答案在 `finlens/data/eval_cases.json`：简单营收、持久指代、多源风险、冲突、空结果、异常、JSON 修复、长上下文、无证据拒答、期间对齐。

覆盖策略可用 `--no-coverage` 关闭，`python3 -m finlens ablate --mode demo --out runs/ablation-demo` 在同一10题上分别运行策略开/关；真实模型可加 `--mode live --credentials ... --model ... --append-v3`。报告同时给出严格任务通过率、证据专项通过率、工具调用、模型调用和延迟，不能只看单一 Tool Accuracy。实测数据和原始报告见 [验证记录](docs/validation.md)；[运行样本](examples/README.md) 可用于讲解。

Tool Accuracy 的计数单位是 `(tool_name, company)`：按多重集计算正确调用次数，分母取实际调用与标准调用数量的较大者，再跨题汇总。多调、少调和错误公司都会扣分；参数类型/长度也会检查。另有整题通过率，要求答案包含指定事实、冲突行为和专项断言全部正确。它不等于整个金融答案的事实准确率。

延迟给出 mean / P50 / P95 / max，按整题计时，多轮题包含全部轮次。离线结果只有本地代码耗时，不代表真实模型或外部 API 延迟。10 道合成题是回归集，不能据此宣称生产可靠性。详细口径见 [评测设计](docs/evaluation.md)。

## 测试与真实模型验证

```bash
# 完整套件：有本地凭证时包含真实模型端到端测试，约 2 分钟并产生 API 费用
python3 -m unittest discover -s tests -v

# 只跑确定性回归，不发起模型请求
FINLENS_SKIP_REAL_TESTS=1 python3 -m unittest discover -s tests -v
```

当前完整套件 102 项：92 项不依赖真实模型的确定性回归、9 项真实模型 E2E（`tests/test_live_model.py`）、1 项可选 Chroma 依赖测试（未安装时跳过）。当前 macOS 环境实测完整套件 `OK (skipped=1)`；无凭证时 9 项真实调用自动跳过。

真实模型 E2E 使用仓库的 `deepseek-v4.1-flash-economy`（可用 `FINLENS_MODEL` 覆盖）和真实财报快照，覆盖：投资建议拦截且零工具调用、否定建议后正常查数、多源冲突与算术校验、缺少可比新闻的覆盖缺口、语料外公司拒答、跨轮实体记忆、单次非法 JSON 恢复、工具超时后的 Observation 回灌，以及 CLI `ask` 全链路。

**测试中不使用 `DemoModel`。** 控制器、解析器和故障注入用例使用 `tests/support.py` 显式注入脚本化 JSON 决策；这类测试需要稳定触发非法格式、超时和预算边界，不能依赖真实模型随机产生故障。`DemoModel` 只保留在不需 API Key 的离线演示、`scripts/demo_paths.py` 和 `finlens eval --mode demo` 中，不作为 Agent 能力证明。

## 可审计轨迹与监督数据

```bash
python3 -m finlens ask '结合财报和新闻分析A公司盈利风险' --json
python3 scripts/export_training.py --approved-trace runs/traces/你已审核的轨迹.json --out runs/train.jsonl
python3 scripts/train_sft_example.py --data runs/train.jsonl --dry-run
```

导出格式显式包含 System Prompt、Query、公开 Thought/Action、执行后的 Observation/错误、最终回答及 `sft_eligible`。失败动作会作为反馈保留但不被训练脚本当作正确目标；后续动作的输入中包含先前错误。最小 SFT 脚本与限制见 [训练数据说明](docs/training-data.md)。

每个运行的 JSON 包含 `Route / Memory / ModelInput / Decision / Thought / Action / Rerank / Observation / Coverage / CoverageStop / Verification` 等事件。工具正文只记录受限摘录，结构化证据与来源保留在模型输入/验证事件；不会记录 API Key 或完整供应商错误响应。请自行审核用户输入和资料里的敏感信息，程序没有声称能自动完成全面脱敏。训练导出保留成功与失败决策，明确标记可用的 SFT 正例；不自动上传或启动微调。

## 面试材料与边界

- [三条面试演示路径](docs/demo-paths.md)：冲突校验、真实 PDF 溯源、错误恢复，含 3 分钟口述稿和追问。
- [真实大模型案例记录](docs/live-model-cases.md)：5 条本地财报案例 + 1 条联网案例，含 `deepseek-v4.1-flash-economy` 实际调用、答案、报告页码、决策链和 trace，以及本地/联网一键运行模板。
- [三个真实大模型典型案例](docs/three-real-model-cases.md)：财报事实、多源风险与待核验边界、投资建议拦截，逐条列出问题、实际回答和 trace 解读。
- [架构与设计取舍](docs/architecture.md)：状态机、预算、错误恢复、证据边界。
- [真实资料闭环](docs/real-data.md)：官方来源、快照、表格抽取与待核验范围。
- [面试项目讲解稿](docs/interview-project-guide.md)：口述稿、架构与数据流图、状态图、真实 trace 和常见追问。
- [面试讲解与简历表达](docs/interview.md)：结合安全研究与交易所数据分析背景，解释为什么这么设计。
- [数据接入说明](docs/data-contract.md)：扩展公司、期间、单位、来源定位。
- [可复现评测](docs/evaluation.md)：指标定义、离线/真实模型区别、改进实验。
- [灵活性审查与改进清单](docs/agent-rigidity-review.md)：哪些硬编码是合理的证据护栏，哪些语义判断仍应交给模型，以及当前意图/风险拦截的真实案例。

默认重排是透明的词法基线；可选 Hybrid Search 已接入，但未训练 Cross-Encoder，也没有人工相关性标注来证明语义检索收益。长期记忆是实体记忆，非通用语义记忆；最终答案采用证据约束模板，而非任意自由生成。真实文档抽取已在两家公司的 PDF 上验证，但还需更多版式与人审标注才能估计跨公司泛化。
