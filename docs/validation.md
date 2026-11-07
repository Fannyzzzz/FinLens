# 验证记录

最近更新：2026-11-07（测试套件与 P0 修复）；其余评测数据保留原始测量日期。

本页把两种不同能力分开报告：真实资料的抽取与证据保真，和固定合成题上的 Agent 工具调度。后者不能代表开放域金融事实准确率。

## 真实资料闭环

来源 manifest 包含宁德时代、比亚迪的 3 份交易所披露 PDF，以及两家公司的 2 篇官网新闻。导入时保存原始文件、来源 URL、发布日期和 SHA-256；PDF 按页、章节和财务表格切分。当前语料有 762 个文档片段、11 条可定位财务事实、9 条发行人披露的风险摘录。`scripts/validate_real_corpus.py` 用独立于抽取器的人工作业值核对 11/11 条事实、9 条风险的页码及 5 份快照哈希，全部通过。另对新建目录直接获取财报 PDF 和官网新闻做过冷启动抓取验证。

严格保留了待核验项：宁德时代第三季度报告的“本报告期”经营现金流列为 `--`，不拿年初至报告期末的数值填补；两篇新闻没有同期间、同口径的可比财务数字，不提升成数值事实。真实语料的宁德时代、比亚迪提问都已用指定模型联调，各调用 2 次工具，均返回 `partial`，答案标出财报事实和风险来源，并说明新闻数字交叉验证缺口。详见 [真实资料说明](real-data.md)、`runs/real/ingest_report.json`、`runs/real/live-catl-answer-release.json` 和 `runs/real/live-byd-answer-release.json`。

这套抽取器有明确边界：需要来源 manifest 提供公司、报告期间与 URL；支持可提取文本的中文财报常见表头，不支持扫描件 OCR 或任意格式 PDF 的无配置自动抽取。网页新闻保存全文与元数据，但暂不做数值事实抽取。

## 证据覆盖停止策略

覆盖表按问题列出所需指标、期间、风险主题、来源和新闻数字交叉核验槽位。每次工具返回后更新已覆盖事实、冲突、缺口、剩余预算和可解决缺口的未试渠道，并在 `sufficient`、`searchable_gap`、`diminishing_returns`、`budget_exhausted` 之间作确定性选择。覆盖足够即停止；渠道耗尽则给出带缺口说明的部分结果。每轮快照和 `CoverageStop` 都进入 JSON trace。

配对消融使用同一套 10 道合成金融题、同一模型设置，基线关闭覆盖表，实验组开启覆盖表。`Tool Accuracy` 的分母会惩罚重复或额外调用；整题通过还检查事实、来源、冲突、公司、路由和故障恢复。

| 指标 | 关闭覆盖表 | 开启覆盖表 |
|---|---:|---:|
| 严格整题通过 | 5/10 | 9/10 |
| 证据专项通过 | 10/10 | 9/10 |
| Tool Accuracy | 81.48% | 95.45% |
| 工具调用总量 / 每题均值 | 27 / 2.7 | 22 / 2.2 |
| 模型调用总量 / 每题均值 | 33 / 3.3 | 21 / 2.1 |
| 服务端 prompt tokens | 36,326 | 21,618 |
| 服务端 completion tokens | 9,889 | 3,545 |
| 每题平均延迟 | 22.85 秒 | 11.13 秒 |

开启覆盖表后，平均工具调用减少 18.5%，模型调用减少 36.4%，服务端报告的输入 Token 减少 40.5%，平均延迟减少 51.3%。两组各有 1 次评测器主动注入的非法 JSON，因此服务端 `usage` 只覆盖 32/33 与 20/21 次模型接口决策；不是供应商自然错误率。开启覆盖表组的唯一失败是 `error_retry`：财报工具超时后模型切换新闻，再用短关键词重试财报，取得营收、两份净利润数值并检测出冲突；固定金标准要求走研报并出现其特定数值，所以严格答案与工具序列仍判失败。这个结果应原样保留，不能当作 10/10 宣传。

完整报告见 `runs/ablation-live-token/comparison.json`，可携带摘要见 `examples/coverage-ablation-summary.json`。这是固定样例上的工具规划实验，不是统计显著性证明。服务端波动和单轮 10 题的小样本限制延迟结论；前一轮无 Token 记录的配对实验曾得到不同严格通过数，说明模型调度存在波动。

## 回归与可复现性

当前完整套件（2026-11-07）共 102 项：92 项不依赖真实模型的确定性回归通过，9 项真实模型 E2E 通过，1 项可选 Chroma 依赖测试在系统 Python 未安装该依赖时跳过。实测 `Ran 102 tests in 111.892s`、`OK (skipped=1)`；真实模型为 `deepseek-v4.1-flash-economy`。设置 `FINLENS_SKIP_REAL_TESTS=1` 时，9 项真实调用跳过，离线套件约 0.3 秒完成、`OK (skipped=10)`。

确定性回归覆盖抽取空列与单位、证据定位、冲突、CoverageStop 仍保留已取得证据、反思重试、JSON 容错、记忆、注入式文本、混合检索的候选融合/公司及日期过滤、关键财务表格和风险摘录保留、向量索引指纹复用、真实 Chroma 持久化、Agent 混合模式轨迹与训练导出的未来反馈隔离及被拒绝 Finish 的反馈归属。真实模型 E2E 在 `tests/test_live_model.py`，覆盖投资建议拦截且零工具调用、否定建议放行、多源冲突与算术、覆盖缺口、未知公司拒答、跨轮实体记忆、非法 JSON 恢复、工具超时回灌和 CLI `ask`。**测试目录不再导入或实例化 `DemoModel`**：确定性用例注入脚本化决策，真实语义行为由真实模型用例验证；`DemoModel` 只用于离线演示和 `eval --mode demo`。模型网关的 `usage` 若返回，则逐题汇总真实 prompt/completion token；未返回时记为 `null`，不视为零消耗。API Key 仅供模型调用，未用于资料抓取或搜索。

新增模块后，默认 BM25 的 10 题离线回归在 `runs/eval-hybrid-change-final/report.json` 为 10/10、Tool Accuracy 1.0；`examples/training-sample-v2.jsonl` 和反思错误样例的 SFT 数据预检各识别 2 条可训练决策。真实 Chroma 与本地 `BAAI/bge-small-zh-v1.5` 已对 762 段真实语料完成持久化索引；缓存加载后离线查询可运行。宁德时代的“归母净利润 原材料价格波动风险”查询前 5 条同时包含 2026Q3 财务数据表、2026H1 风险原文和官网新闻，入选原因可在检索输出中检查。整条 Agent 混合模式以演示模型跑过真实语料，2 次工具调用得到带财报页码和新闻 URL 的 `partial` 结果，因缺少同期间同口径新闻财务数字而保留核验缺口。该小样本只验证功能与格式，尚未做人工相关性标注、语义检索收益对照或实际微调。

```bash
python3 -m finlens ingest --fetch
python3 scripts/validate_real_corpus.py
python3 -m unittest discover -s tests
FINLENS_SKIP_REAL_TESTS=1 python3 -m unittest discover -s tests
python3 -m finlens ablate --mode live --credentials api_key.txt \
  --model deepseek-v4.1-flash-economy --append-v3 --out runs/ablation-live-token
```

更早的真实模型评测见 `runs/live-eval-final/eval/report.json` 和 `examples/live-eval-summary.json`，当时只使用合成资料，且控制器与评分标准后来均有变化。不要把旧报告和当前消融解释为严格单变量比较。真实搜索引擎适配器仍只有 mock 契约测试，尚未提供独立的搜索服务 Key；当前真实新闻来自 manifest 中的官网 URL。
