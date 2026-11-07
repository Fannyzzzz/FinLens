# 评测设计与结果口径

## 三类验证

```bash
# 完全离线：控制器回归。包含明确注入的故障。
python3 -m finlens eval --out runs/eval --repeat 3

# 真实模型 + 相同合成数据：工具规划、Schema 遵循和反思行为。
python3 -m finlens eval --mode live --out runs/eval-live

# 同一10题分别关闭/开启证据覆盖停止，生成配对 comparison.json。
python3 -m finlens ablate --mode demo --out runs/ablation-demo
python3 -m finlens ablate --mode live --credentials api_key.txt \
  --model deepseek-v4.1-flash-economy --append-v3 --out runs/ablation-live
```

真实模型实验仍用固定合成语料，不调用搜索引擎。这使覆盖策略配对实验使用相同资料，避免网页变化掩盖调度差异。故障注入仍保留，首次非法 JSON 是测试包装器注入的，不能把它统计成供应商的自然格式错误率。真实资料的抽取正确性用 `scripts/validate_real_corpus.py` 的人工核对表检验，与合成的10题调度集分别报告。

## 十道标准题

| ID | 检验点 | 标准行为 |
|---|---|---|
| simple_revenue | Router | local_financials；120亿元；零模型调用 |
| persistent_memory | Memory | 重建 Agent 后“它”仍为 A公司；70亿元 |
| multi_source | 多源检索 | 本地财报 + 新闻；海岳利润6亿元及审批风险 |
| conflict | 同口径冲突 | 8亿元与12亿元均保留，主动报告冲突 |
| empty_retry | 空结果 Reflection | 新闻为空后改词并切换研报；不能声称已覆盖新闻 |
| error_retry | 异常 Reflection | 财报异常后研报与新闻继续；80000万元与12亿元冲突 |
| json_repair | Fallback | 首次非法 JSON 后修复；流程继续 |
| long_context | 短期记忆 | 长文本压缩，预算内保留数值冲突 |
| no_evidence | 拒答 | 三个渠道都无证据，不能编造数字 |
| period_alignment | 金融口径 | 2026H1和Q3差异不判为同期间冲突 |

标准答案是人工编写的事实 ID、关键答案文本、工具多重集、是否冲突及路由。测试数据与期望没有交给模型作答案提示。`DemoModel` 是通用的小型固定调度策略，不按题目 ID 返回答案；其高通过率仅说明被设计覆盖的控制流路径正常。它只用于 `eval/ablate --mode demo` 的离线演示与回归，不被单元测试导入，也不作为真实模型能力证明。

工具故障仅注入第一次调用。`empty_retry` 包含两个显式标准答案分支：新闻未恢复时，应说明新闻覆盖不足；先换研报、之后新闻恢复并获得12亿元事实时，应报告8亿/12亿冲突。报告记录 `gold_outcome`，额外调用仍按最小工具基线扣分。第一轮真实联调暴露了原标准答案漏掉恢复分支的问题，原始报告仍保留，不能把评分规范变化混成模型提升。

## 指标

`Tool Accuracy = Σ |A_i ∩ G_i| / Σ max(|A_i|, |G_i|)`，其中 A/G 是 `(tool, resolved_company)` 的多重集，不是普通集合。重复工具会增加次数；错误公司、漏调用和额外调用都扣分。参数类型和长度不合法不计入正确调用，仍计入实际调用分母。工具顺序未纳入这个数值，Reflection 专项额外检查失败后下一步是否换工具且改词。

这个严格基线可能惩罚真实模型合理的额外检索。因此报告同时给出 actual_tools、expected_tools 和 trace，人工复核可区分“冗余但正确”与“错误调度”。不能只看单个 Tool Accuracy 数字下结论。

整题 pass 要求工具、答案关键事实、冲突、公司、路由、上下文预算及该题专项检查全部通过。事实检查基于 ID 与确定性渲染文本，不是开放域 QA 的语义准确率。不能据此声称自由生成事实正确率达到100%。

另行报告 `evidence_checks_pass_rate`：保留所有检查，仅去掉 `tools_exact`。它帮助分辨“多查了工具但证据行为正确”与“事实/错误恢复失败”。严格工具分数和整题分数始终保留，不因模型额外调用合理就改写原始结果。

Latency 以 `perf_counter` 按整题计时，包含所有轮次的本地持久化、模型/工具调用和 trace 读取，排除模型对象构造及语料设置。P50/P95 使用 nearest-rank。小样本 P95 很容易由一个慢题决定；应增加真实任务数量和重复次数，同时报告波动。

每题还输出 model_calls、tool_attempts、tool_calls、parse_recoveries、reflection_events、failed_observations、invalid_claims、context_compressions、observation_compressions、packet_truncations、max_input_token_estimate、conflict_count。`tool_attempts` 是 Agent 提出的/固定流程发起的调用动作；`tool_calls` 只统计真正进入 ToolRegistry 的执行，重复拦截和超时前未执行的动作不计入。`reflection_events` 只统计失败 Observation 后续实际进入 ModelInput 的次数；`failed_observations` 统计全部非 ok Observation。`context_compressions` 是两类压缩总数；新增两个拆分字段区分工具观察摘录压缩和模型输入包截断。若模型服务返回 Chat Completions `usage`，另汇总真实 `prompt_tokens` / `completion_tokens` 与覆盖调用数；未返回时写 `null`，不能把零当作无消耗。汇总还给出工具/模型调用总量和均值。`ablate` 在同一10题上先跑关闭覆盖表的基线，再跑开启覆盖表的版本，输出任务通过率、证据专项通过率、平均工具/模型调用、服务端 Token 用量和平均延迟的差值。实时服务的波动和样本量都限制因果解释；不要用一次运行声称统计显著。

## 故障与安全测试

测试分成两层，二者都不使用 `DemoModel`：

- **确定性控制器回归（92 项）**：`tests/support.py` 显式注入脚本化 JSON 决策和工具故障，验证未知工具、跨公司参数、重复调用、最大循环、解析失败、幻觉事实 ID、注入式文档文本、单位归一化、期间/口径/币种隔离、未来资料过滤、记忆隔离、请求适配器契约、空单季列拒绝填补、表格单位定位、覆盖表提前停止，以及“先取得证据、后触发 CoverageStop 仍保留事实”。HTTP 适配器测试使用 mock，真实联通需单独执行 live smoke。
- **真实模型 E2E（9 项）**：`tests/test_live_model.py` 在存在 `api_key.txt` 或环境凭证时调用真实 Chat Completions 模型，验证投资建议拦截且零工具调用、否定建议放行、多源冲突与算术、缺可比新闻的覆盖缺口、语料外公司拒答、跨轮实体记忆、单次非法 JSON 恢复、工具超时 Observation 回灌和 CLI `ask`。

```bash
python3 -m unittest discover -s tests -v
FINLENS_SKIP_REAL_TESTS=1 python3 -m unittest discover -s tests -v
```

默认完整套件会发起真实模型请求，产生费用；没有凭证时 9 项自动跳过。当前完整套件 102 项，当前环境下 92 项确定性回归和 9 项真实 E2E 通过，1 项可选 Chroma 依赖测试跳过。

## 继续深化时值得做的实验

这些是后续实验设计，当前版本没有虚构其结果：

1. 同一真实模型、同一资料，比较 Router 开/关对模型调用次数、延迟与任务成功率的影响。
2. 比较现有 BM25 与可选 Hybrid Search，再加入 Cross-Encoder；先新增人工 passage relevance 标注，报告 Recall@k、nDCG@k 和最终任务指标。当前只完成混合检索功能与边界测试，尚无可信的语义检索效果分数。
3. 比较截断、抽取压缩、模型摘要；记录 token 成本、关键事实保留率、冲突召回率。
4. 加入更正公告、跨币种、财年不齐、累计与单季、归母与扣非净利，测冲突 Precision/Recall 而非仅布尔命中。
5. 在人工核验的真实来源上审计 citation entailment：引用是否存在、是否支持该结论、是否最新，分别计分。

固定测试集只用于回归，不能同时用来调 prompt、训练并报告泛化成绩。后续真实实验应按公司/时间切分开发集与保留测试集，保存模型名、prompt版本、文档快照和评测日期。
