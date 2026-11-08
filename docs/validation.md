# 验证记录（重构后）

> 2026-11-07 单入口重构后。旧版 Tool Accuracy/合成 10 题/消融数字属于重构前口径，已失效，不再引用。

## 测试

```bash
FINLENS_SKIP_REAL_TESTS=1 python3 -m unittest discover -s tests -v
```

当前结果：

```text
Ran 67 tests
OK (skipped=3)
```

3 项跳过是真实模型 E2E（无凭证或 `FINLENS_SKIP_REAL_TESTS=1`）。确定性回归覆盖：解析器、并行取证、clarify、预算/去重、错误回灌、幻觉 ID、实体隔离、单位/期间/币种/口径、冲突、reranker、上下文预算、CLI、真实 PDF 抽取、hybrid、记忆、历史。

## 真实模型 smoke（本地）

```bash
python3 -m finlens '查宁德时代2026年上半年营业收入和归母净利润' --local-only --max-steps 3 --json
```

| 指标 | 值 |
|---|---|
| status | `ok` |
| company | 宁德时代 |
| gather | `ok`，local 25 篇 / web 0 |
| model_calls | 2（意图守卫 + 1 决策） |
| tool_calls | 0（初始证据已由 Gather 取得） |
| prompt / completion | 2,248 / 302 |
| latency | 5,500 ms |
| 答案 | `276916580千元`、`43284002千元`，来源第 7 页 |

## 真实模型 smoke（本地 + 联网）

```bash
python3 -m finlens '查华锡2026年上半年的营业收入和归母净利润' --max-steps 3 --deadline-seconds 180 --json
```

| 指标 | 值 |
|---|---|
| status | `ok`（模型判 complete；验证器仍写“多源可比较证据不足”） |
| company | 华锡有色（模型从联网结果归一） |
| gather | `partial`：local 0 / web 6 |
| model_calls | 3 |
| prompt / completion | 3,369 / 1,399 |
| latency | 65,959 ms |
| 答案 | `30.39亿元`、`5.34亿元`，来源为网页新闻 |

这条同时暴露两个边界：联网结果里同一新闻的标题会重复/乱码；两条“营收/净利润”可能以不同单位重复渲染。已在文档与测试中保留，不当作稳定能力。

## 重构后评测（30 题，2026-11-07）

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

覆盖：11 单指标、4 多指标、3 风险、2 期间/跨公司、5 不支持指标、2 意图守卫、2 股票代码/无本地财报、1 多轮。仍是回归集，不代表开放域准确率。

## sources 消融（6 题子集）

```bash
python3 -m finlens dev ablate --variant sources --out runs/ablation-sources-6 --repeat 1 --limit 6
```

| 指标 | local | local+web |
|---|---:|---:|
| 通过 | 6/6 | 6/6 |
| channel_coverage | 1.0 | 1.0 |
| web_coverage | 0.0 | 1.0 |
| 平均延迟 | 6.1s | 64.1s |
| 模型调用均值 | 2.0 | 3.83 |
| 搜索调用 | 0 | 18 |

结论：在本地已能回答的题上，联网不增加事实覆盖，只增加 web 渠道、延迟和调用；它更适合本地无数据/需要外部核验的场景。跨来源重复事实已做 canonical 化（本地/官方优先，0.5% 容差）。

## retrieval 消融（30 题）

```bash
python3 -m finlens dev ablate --variant retrieval --out runs/ablation-retrieval-30 --repeat 1
```

| 指标 | BM25 | hybrid |
|---|---:|---:|
| 通过 | 30/30 | 30/30 |
| channel/fact | 1.0 / 1.0 | 1.0 / 1.0 |
| 平均延迟 | 5.62s | 6.11s（噪声内） |

结论：这组题词面与指标名高度重合，hybrid 没有可测收益；要证明语义检索收益，需要 paraphrase/多跳题和人工 relevance 标注。

## coverage 消融（负结果）

覆盖表开/关在 9 题旧集上都是 9/9，差值 0。新流水线先并行取证，覆盖表只影响后续提示，不再决定渠道选择。**不要引用旧版“覆盖表提升工具准确率/降低调用”的数字。**

## 历史材料

- 重构前的消融（Tool Accuracy 81.48%→95.45%、模型调用 3.3→2.1 等）保存在 `examples/coverage-ablation-summary.json` 与 `runs/ablation-live-token/`，**只作历史对照**。
- 旧版 6 条真实模型案例保存在 `docs/live-model-cases.md` 与 `runs/live-cases/`；命令已不适用（`live_ask.sh` 已删除），但 trace 仍可读。

## SFT 决策 LoRA（v2 协议定稿，2026-11-08）

数据、训练、评估口径详见 [docs/sft.md](sft.md)。134 条留出 test 上：

| 指标 | base Qwen2.5-0.5B | LoRA tuned |
|---|---:|---:|
| JSON 合法率 | 0% | **99.25%（133/134）** |
| 工具选择（14 条 action） | 0% | **100%** |
| 公司名准确率 | 0% | **100%** |
| claim F1 | 0.0 | **0.975** |
| risk F1 | 0.0 | 0.958 |
| completeness 准确率 | 0% | 97.5% |
| 生成延迟 | 12.6s | 6.1s |

数据 877 条（v2：合并 local_search 工具、含扣非/资产总额/营业成本/利润表指标与开放指标样本）；实际训练 40 步早停（dev 连续满分），2 小时 14 分（M4/MPS，与人共用机器）。报告：`runs/sft-v2/eval_report.json`。

定位：证明“决策协议、证据选择、实体归一跟随可被 0.5B 学会”，不声称达到线上 hosted 模型水平。

## 边界

- 30 题是回归集，不是开放域准确率；样本仍小。
- 联网质量、抓取失败、供应商差异需要单独 smoke；本地评测不覆盖。
- 没有人工 passage relevance 标注，不报 Recall@k/nDCG。
- 没有训练结果；SFT 数据管线与训练配置就绪，但未训练。
