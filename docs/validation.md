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

## 待重跑的评测

`dev eval/ablate` 需要真实模型凭证。当前没有把重构后的新数字写进本文，避免拿旧口径冒充新成绩。

```bash
python3 -m finlens dev eval --out runs/eval --repeat 1
python3 -m finlens dev ablate --out runs/ablation --repeat 1
```

报告关注：`channel_coverage`、`fact_coverage`、`case_pass_rate`、p50/p95 延迟、模型/工具调用、provider token。

## 历史材料

- 重构前的消融（Tool Accuracy 81.48%→95.45%、模型调用 3.3→2.1 等）保存在 `examples/coverage-ablation-summary.json` 与 `runs/ablation-live-token/`，**只作历史对照**。
- 旧版 6 条真实模型案例保存在 `docs/live-model-cases.md` 与 `runs/live-cases/`；命令已不适用（`live_ask.sh` 已删除），但 trace 仍可读。

## 边界

- 9 题是回归集，不是开放域准确率。
- 联网质量、抓取失败、供应商差异需要单独 smoke；本地评测不覆盖。
- 没有人工 passage relevance 标注，不报 Recall@k/nDCG。
- 没有训练结果；SFT 数据管线与训练配置就绪，但未训练。
