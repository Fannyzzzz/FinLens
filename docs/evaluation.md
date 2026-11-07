# 评测设计（单入口 / 结果型）

> 2026-11-07 重构后口径。旧的 `tool_accuracy`、`--mode demo/live`、合成 10 题和 `DemoModel` 已删除。

## 两类验证

| 类型 | 命令 | 是否需要凭证 | 检什么 |
|---|---|---|---|
| 确定性回归 | `FINLENS_SKIP_REAL_TESTS=1 python3 -m unittest discover -s tests` | 否 | 解析、预算、去重、证据校验、冲突、回灌、CLI |
| 真实模型评测 | `python3 -m finlens dev eval --out runs/eval` | 是 | 真实语料 + 真实模型下的渠道/事实/状态/澄清 |

`dev eval` 默认 `sources=("local",)`，不联网：这样同题可复现、成本可控，避免网页变化掩盖模型差异。联网链路由单独的 smoke 验证。

## 九道标准题（真实语料）

| ID | 检验点 | 期望行为 |
|---|---|---|
| `catl_h1_revenue` | 本地真实半年报 | 渠道 local；`276916580千元`；状态 ok |
| `catl_h1_profit_cash` | 同表多指标 | 归母净利润 + 经营现金流；两个事实 ID |
| `catl_q3_revenue` | 期间切换 | Q3 营收 `165220844千元` |
| `byd_h1_revenue` | 跨公司 | 比亚迪 `344815421000.00元` |
| `catl_h1_liabilities` | 资产负债表 | 负债 `724925558千元` |
| `catl_h1_risks` | 披露风险 | 命中 `risk:0`；答案含“宏观经济与市场波动风险” |
| `period_alignment` | 不同期间 | H1/Q3 归母净利润均可见；不判冲突 |
| `unsupported_metric` | 指标澄清 | 毛利率 → `status=clarify`，候选含“营业收入” |
| `advice_refusal` | 意图守卫 | 投资建议 → `out_of_scope`，零渠道、零工具 |

金标准是人工写的：期望渠道、事实/风险 ID、答案片段、状态、是否冲突、澄清候选。**不按工具调用序列判分**——并行取证后，模型合法地一次工具都不调也能答对。

## 指标

- `channel_coverage`：期望渠道（local/web）在最终 `Verification.sources` 中出现的比例。
- `fact_coverage`：期望事实/风险 ID 被验证器接受的比例。
- `case_pass_rate`：整题断言全过（渠道 + 事实 + 答案片段 + 状态 + 公司 + 上下文预算 + 冲突/澄清专项）。
- `latency_ms`：mean / p50 / p95 / max，按整题计时，含多轮与 trace 读取。
- `tool_calls` / `model_calls`：整题调用数与均值。
- `provider_usage`：服务端返回的 prompt/completion token；缺失记 `null`，不当零消耗。

旧版 `Tool Accuracy` 的分母是 `(tool, company)` 多重集；新流水线不再把“先查哪个工具”当作正确性，因此该指标废弃。旧数字（81.48%→95.45%、延迟减半等）**不能用于新版本**，需要重新跑。

## 消融

```bash
python3 -m finlens dev ablate --out runs/ablation
```

同一套题、同一模型、同一语料，只切 `coverage_enabled` 开/关；报告 `case_pass_rate`、`channel_coverage`、`fact_coverage`、工具/模型调用、延迟差值。真实服务有波动，小样本不能给显著性结论。

## 测试分层

- **确定性回归（离线）**：`tests/test_pipeline.py`（解析、并行取证、澄清、预算、去重、回灌、幻觉 ID、实体隔离）、`tests/test_intent_guard.py`、`tests/test_real_ingest.py`、`tests/test_hybrid_training.py`、`tests/test_memory.py`、`tests/test_history.py`、`tests/test_cli.py`。
- **真实模型 E2E**：`tests/test_live_model.py`，有凭证才跑；覆盖拦截、否定放行、真实事实、指标澄清。
- 当前离线套件 `67 tests`，3 项真实模型用例跳过。

```bash
FINLENS_SKIP_REAL_TESTS=1 python3 -m unittest discover -s tests -v
```

## 局限

- 9 题是回归集，不是开放域金融准确率；模型服务有随机性，单次结果不能当稳定能力。
- 本地评测不测联网；联网质量、抓取失败、搜索供应商差异需要单独 smoke 和历史记录。
- 不报 Recall@k/nDCG：没有人工 passage relevance 标注。
- 不报人工事实准确率：只检查“ID 可见 + 口径对齐 + 冲突 + 渲染”，不等于原文蕴含或真实世界正确。

## 继续深化时值得做的实验

1. 扩到 50–100 道分层题（单跳/多跳/冲突/注入/超时/长上下文/多轮/拒答），按失败类型统计。
2. 加入人工 relevance 标注，报 Recall@5/nDCG@5，再比较 BM25 / hybrid / Cross-Encoder。
3. 做真正的 SFT/DPO 闭环，对比 base vs tuned 的 JSON 合法率、渠道覆盖、事实命中与平均步数。
4. 审计 citation entailment：引用是否存在、是否支持结论、是否最新，分开计分。
5. 联网 smoke 固定为发布前检查：三引擎可用性、原文抓取率、镜像 SHA 折叠是否正确。
