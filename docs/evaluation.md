# 评测设计（单入口 / 结果型）

> 2026-11-07 重构后口径。旧的 `tool_accuracy`、`--mode demo/live`、合成 10 题和 `DemoModel` 已删除。

## 两类验证

| 类型 | 命令 | 是否需要凭证 | 检什么 |
|---|---|---|---|
| 确定性回归 | `FINLENS_SKIP_REAL_TESTS=1 python3 -m unittest discover -s tests` | 否 | 解析、预算、去重、证据校验、冲突、回灌、CLI |
| 真实模型评测 | `python3 -m finlens dev eval --out runs/eval` | 是 | 真实语料 + 真实模型下的渠道/事实/状态/澄清 |

`dev eval` 默认 `sources=("local",)`，不联网：这样同题可复现、成本可控，避免网页变化掩盖模型差异。联网链路由单独的 smoke 验证。

## 30 道标准题（真实语料）

| 类别 | 数量 | 覆盖内容 |
|---|---:|---|
| 单指标 | 11 | 宁德/比亚迪 H1、宁德 Q3 的营收、归母净利润、经营现金流、负债 |
| 多指标 | 4 | 营收+利润、利润+现金流、营收+负债、Q3 营收+利润 |
| 风险 | 3 | 宁德/比亚迪主要风险、宁德原材料风险 |
| 期间/跨公司 | 2 | H1 vs Q3 不判冲突；同时提两家公司 → 公司歧义澄清 |
| 不支持指标 | 5 | 毛利率、ROE、扣非净利润、利润总额、营业利润 → clarify |
| 意图守卫 | 2 | 买入建议拦截；否定建议后正常查数 |
| 代码/无本地财报 | 2 | 600519 → 贵州茅台、000333 → 美的，本地无数据 |
| 多轮 | 1 | 先查营收，再问“它的负债呢” |

金标准是人工写的：期望渠道、事实/风险 ID、答案片段、状态、是否冲突、澄清候选、多轮是否全过。**不按工具调用序列判分**——并行取证后，模型合法地一次工具都不调也能答对。

### 当前结果（2026-11-07）

```bash
python3 -m finlens dev eval --out runs/eval-30 --repeat 1
```

| 指标 | 值 |
|---|---|
| cases / passed | 30 / 30 |
| case_pass_rate | 1.0 |
| channel_coverage | 1.0 |
| fact_coverage | 1.0 |
| 延迟 mean / p50 / p95 / max | 5,937 / 5,037 / 13,243 / 13,271 ms |
| 模型调用 | 57（均值 1.90/题） |
| 工具调用 | 2（均值 0.067/题） |
| prompt / completion | 55,031 / 11,104 |

报告：`runs/eval-30/report.json`。

## 指标

- `channel_coverage`：期望渠道（local/web）在最终 `Verification.sources` 中出现的比例。
- `fact_coverage`：期望事实/风险 ID 被验证器接受的比例。
- `case_pass_rate`：整题断言全过（渠道 + 事实 + 答案片段 + 状态 + 公司 + 上下文预算 + 冲突/澄清专项）。
- `web_coverage`：出现 web 来源的题占比（用于 sources 消融）。
- `latency_ms`：mean / p50 / p95 / max，按整题计时，含多轮与 trace 读取。
- `tool_calls` / `model_calls` / `search_provider_calls`：调用数与均值。
- `provider_usage`：服务端返回的 prompt/completion token；缺失记 `null`，不当零消耗。

旧版 `Tool Accuracy` 的分母是 `(tool, company)` 多重集；新流水线不再把“先查哪个工具”当作正确性，因此该指标废弃。旧数字（81.48%→95.45%、延迟减半等）**不能用于新版本**。

## 消融（有实际变量）

```bash
# 覆盖表开/关（历史实验，当前为 0 差值）
python3 -m finlens dev ablate --variant coverage --out runs/ablation-coverage

# 本地 vs 本地+联网；联网慢/贵，先用 --limit 跑子集
python3 -m finlens dev ablate --variant sources --out runs/ablation-sources --limit 6

# BM25 vs hybrid，30 题本地
python3 -m finlens dev ablate --variant retrieval --out runs/ablation-retrieval
```

### sources（6 题子集）

| 指标 | local | local+web |
|---|---:|---:|
| 通过 | 6/6 | 6/6 |
| channel_coverage | 1.0 | 1.0 |
| web_coverage | 0.0 | 1.0 |
| 平均延迟 | 6.1s | 64.1s |
| 模型调用均值 | 2.0 | 3.83 |
| 搜索调用 | 0 | 18 |

结论：联网在“本地已能回答”的题上不增加事实覆盖，只增加 web 渠道、延迟和调用；它应该用于本地无数据或需要外部核验的场景。

### retrieval（30 题）

| 指标 | BM25 | hybrid |
|---|---:|---:|
| 通过 | 30/30 | 30/30 |
| channel/fact | 1.0 / 1.0 | 1.0 / 1.0 |
| 平均延迟 | 5.62s | 6.11s（噪声内） |

结论：在这组“词面与指标名高度重合”的题上，hybrid 没有可测收益；要证明语义检索收益，需要 paraphrase/多跳题和人工 relevance 标注。

### coverage（负结果）

覆盖表开/关在 9 题旧集上都是 9/9，差值 0。原因：新流水线先并行取证，覆盖表只影响后续提示，不再决定渠道选择。

## 测试分层

- **确定性回归（离线）**：`tests/test_pipeline.py`（解析、并行取证、澄清、预算、去重、回灌、幻觉 ID、实体隔离）、`tests/test_intent_guard.py`、`tests/test_real_ingest.py`、`tests/test_hybrid_training.py`、`tests/test_memory.py`、`tests/test_history.py`、`tests/test_cli.py`。
- **真实模型 E2E**：`tests/test_live_model.py`，有凭证才跑；覆盖拦截、否定放行、真实事实、指标澄清。
- 当前离线套件 `67 tests`，3 项真实模型用例跳过。

```bash
FINLENS_SKIP_REAL_TESTS=1 python3 -m unittest discover -s tests -v
```

## 局限

- 30 题是回归集，不是开放域金融准确率；模型服务有随机性，单次结果不能当稳定能力。
- 主评测（30 题）不测联网；`sources` 消融的 6 题子集测了联网，但联网质量/抓取失败/供应商差异仍需单独 smoke。
- 不报 Recall@k/nDCG：没有人工 passage relevance 标注。
- 不报人工事实准确率：只检查“ID 可见 + 口径对齐 + 冲突 + 渲染”，不等于原文蕴含或真实世界正确。

## 继续深化时值得做的实验

1. 扩到 50–100 道分层题（单跳/多跳/冲突/注入/超时/长上下文/多轮/拒答），按失败类型统计。
2. 加入人工 relevance 标注，报 Recall@5/nDCG@5，再比较 BM25 / hybrid / Cross-Encoder。
3. 做真正的 SFT/DPO 闭环，对比 base vs tuned 的 JSON 合法率、渠道覆盖、事实命中与平均步数。
4. 审计 citation entailment：引用是否存在、是否支持结论、是否最新，分开计分。
5. 联网 smoke 固定为发布前检查：三引擎可用性、原文抓取率、镜像 SHA 折叠是否正确。
