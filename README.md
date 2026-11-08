# FinLens

面向**公司基本面分析与多源资料交叉验证**的金融研究 Agent。单入口、手写 ReAct、本地财报与联网检索并行取证、证据约束输出；不提供股票预测或投资建议。

**一条命令：**

```bash
python3 -m finlens '查宁德时代2026年上半年营业收入和归母净利润'
```

不带问题则进入对话模式：

```bash
python3 -m finlens
```

---

## 它做什么

每一轮都走同一条流水线，没有 `demo/live`、`local/web` 模式开关：

```text
意图守卫 → 公司/指标/期间解析 → 本地 + 联网并行取证 → 证据合并/去重/冲突校验
        → ReAct 缺口补查 → 验证器渲染 → JSON trace
```

- **默认本地 + 联网并行**：本地查已导入的真实财报快照，联网并行查博查/豆包/AnySearch 并抓取原文；任一渠道失败不会终止整轮。
- **解析失败会澄清**：公司有多个候选、或指标不在支持集合时，返回 `status=clarify`，CLI 打印候选项并等待选择；`--non-interactive` 返回 JSON。
- **模型只选证据 ID**：数字、单位归一、同比计算和引用全部由代码从结构化 `Fact` 渲染，模型无法伪造引用或数字。
- **冲突不裁决**：按公司/指标/期间/口径/币种/计量基础六元组对齐，超过 0.5% 才判冲突；保留双方原值并提示回查。
- **全链路 trace**：`Gather / ModelInput / Decision / Action / Observation / Coverage / Verification` 等事件写入 `runs/traces/`。

---

## 运行前提

1. Python 3.9+。
2. 项目根目录 `api_key.txt`：模型网关的 base URL 与 key（格式见 [docs/live-model-cases.md](docs/live-model-cases.md) 的凭证说明；文件已在 `.gitignore` 中）。默认模型为 `deepseek-v4.1-flash-economy`，可用 `--model` 覆盖。
3. 真实语料 `runs/real/corpus.json`。首次使用或想刷新快照：

```bash
python3 -m finlens dev ingest --fetch   # 需要 Poppler 的 pdftotext 和网络
```

当前语料包含宁德时代、比亚迪、贵州茅台、美的集团、隆基绿能；762 个文档切片、11 条可定位财务事实、9 条风险摘录。

**只想本地、不联网（更快、更省）：**

```bash
python3 -m finlens '查宁德时代2026H1营业收入' --local-only
```

---

## 常用命令

```bash
# 单轮提问
python3 -m finlens '查华锡2026年上半年营业收入和归母净利润'

# 多轮对话；/forget 清除当前 session 的公司指代记忆
python3 -m finlens --session interview

# 结构化输出（脚本用）
python3 -m finlens '查宁德时代2026H1营业收入' --json --non-interactive

# 简短问答，不等待澄清
python3 -m finlens '查宁德时代2026H1毛利率' --assume-top
```

| 参数 | 作用 |
|---|---|
| `--local-only` | 只查本地语料；默认是本地 + 联网 |
| `--json` | 输出完整 Answer（含 metrics、sources、candidates） |
| `--non-interactive` | 遇到 `clarify` 直接返回 JSON，不等待输入 |
| `--assume-top` | 出现歧义时自动采用第一个候选 |
| `--max-steps` / `--deadline-seconds` | 循环步数与整轮时限 |
| `--retrieval bm25\|hybrid` | 检索方式；默认 BM25 |
| `--session` | 会话 ID，用于跨轮实体记忆 |

### 维护命令

```bash
python3 -m finlens dev eval --out runs/eval          # 结果型评测（需要模型凭证）
python3 -m finlens dev ablate --out runs/ablation    # 覆盖策略开/关配对
python3 -m finlens dev ingest --fetch                # 抓取交易所 PDF / 官网新闻
python3 -m finlens dev index                         # 建立 Chroma 向量索引（可选）
python3 -m finlens dev search '归母净利润' --company 宁德时代
python3 -m finlens dev history --limit 10
python3 -m finlens dev forget --session interview
```

旧的 `finlens ask/chat/eval/...` 仍可用，但主入口只有 `finlens "问题"`；`dev` 用于维护，不出现在默认帮助里。

---

## 支持的公司与指标

**指标（4 个）：** 营业收入、归母净利润、负债总额、经营活动现金流量净额。

以下输入会触发 `clarify` 而不是误映射：

- 扣非净利润、利润总额、营业利润（不会被当成归母净利润）
- 毛利率、净资产收益率/ROE、资产负债率、EBITDA（当前不支持）

**公司解析：** 本地简称/别名/股票代码优先；本地未命中时用启发式抽取，再由模型从原文写成标准全名；联网结果作为最终证据来源。多候选会要求选择。

---

## 证据与核验

- 模型只能提交 `claim_ids/risk_ids`；`validate_ids` 只接受**本轮模型上下文里出现过**的 ID。
- 真实事实必须带原文行与 `locator`；PDF 事实带页码、单位、期间。
- 同一份官方 PDF 的镜像按 SHA-256 折叠，不当作独立来源。
- 新闻数字只有在同片段内同时出现期间/指标/数值/单位时才提升为事实；否则只进“补充线索（未纳入结论）”。
- 冲突强制展示，模型不能删改；`completeness` 只表达任务覆盖，不改变事实校验。

---

## 评测

评测已从“工具调用序列”改成**结果型指标**：渠道覆盖、事实/风险命中、冲突行为、澄清行为、状态与延迟/Token。

```bash
python3 -m finlens dev eval --out runs/eval
python3 -m finlens dev ablate --out runs/ablation
```

报告字段：`channel_coverage`、`fact_coverage`、`case_pass_rate`、`p50/p95` 延迟、模型/工具调用、provider token。

当前一轮：**30/30 通过**，`channel_coverage=1.0`、`fact_coverage=1.0`，平均 5.94s / p95 13.24s，57 次模型调用，55,031 / 11,104 token（`runs/eval-30/report.json`）。

两个有实际变量的消融：

- **sources**（`local` vs `local+web`，6 题子集）：质量同为 6/6；web 覆盖率 0→1，但平均延迟 +50.4s、搜索调用 +18。
- **retrieval**（`bm25` vs `hybrid`，30 题）：质量同为 30/30，延迟差在噪声内；在这组简单题上 hybrid 没有可测收益。

覆盖策略开/关在新流水线上差值为 0，属于负结果，不建议当简历亮点。旧版 `tool_accuracy` 与旧数字（81.48%→95.45%）**不再适用**。

---

## 测试

```bash
FINLENS_SKIP_REAL_TESTS=1 python3 -m unittest discover -s tests -v
```

离线套件不调用真实模型；`test_live_model.py` 需要凭证，没有时自动跳过。当前套件 67 项（3 项真实模型用例在离线时跳过）。

---

## 离线 SFT 对照（可选实验）

`scripts/` 里包含一套决策 LoRA 实验：规则标注的决策样本 877 条（`build_sft_dataset.py`，含开放指标与缺口 action 样本）→ Qwen2.5-0.5B LoRA（`train_lora.py`，支持 checkpoint/续训/早停）→ base vs tuned 决策评估（`eval_decision.py`）。134 条留出 test：**JSON 合法率 0%→99.25%，工具/公司选择 0→100%，claim F1 0→0.975**，生成延迟减半。详见 [docs/sft.md](docs/sft.md)。线上仍使用 hosted 模型，此实验不进产品路径。

## 边界（主动说，别被问出来）

- 没有多智能体、没有 checkpoint/断点续跑、没有异步/部署服务、没有网页 UI。
- 没有训练结果；只有 SFT 数据导出与训练配置。
- 没有 Cross-Encoder、Query Rewrite、LLM-as-Judge。
- PDF 只验证过有限中文文本版式；不支持扫描件 OCR、复杂跨页表格、更正公告链。
- 联网结果可能有错误摘要、无关链接、抓取失败；以原文与 SHA-256 为准。
- 10 题量级仍是回归集，不代表开放域金融准确率。

---

## 文档

- [架构与设计取舍](docs/architecture.md)
- [真实资料闭环](docs/real-data.md)
- [数据接入说明](docs/data-contract.md)
- [评测设计](docs/evaluation.md)
- [真实大模型案例](docs/live-model-cases.md)（历史运行记录，命令已改为 `python3 -m finlens`）
- [面试深挖手册](docs/interview-deep-dive.md)（含重构前说明，核心机制仍适用）
- [训练数据说明](docs/training-data.md)
