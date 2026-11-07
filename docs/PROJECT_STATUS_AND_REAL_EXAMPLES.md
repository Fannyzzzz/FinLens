> **重构提示（2026-11-07）**：本文记录重构前的实现或运行。`DemoModel`、合成演示数据、`demo/live`、`--web-only`、`live_ask.sh`、`ui_server.py` 已删除；当前用法见 [README](../README.md)，架构见 [architecture](architecture.md)。文中旧命令与旧评测数字不可直接复现或引用。

# FinLens 最新联网搜索实测

更新时间：2026-11-02。本文只记录最新一次三引擎联合实测，不累积旧案例。

## 查询与结论

真实问题：**“美的集团2026年第三季度报告披露的营业收入和归母净利润分别是多少？请给出报告原文链接和页码，并核对不同来源。”**

本次以真实 DeepSeek 模型运行 FinLens ReAct，一次并行调用博查、豆包、AnySearch，随后抓取搜索结果中的网页/PDF。完整运行 trace：[6069755a5670445aa138b0e5d06d7f83.json](../runs/traces/6069755a5670445aa138b0e5d06d7f83.json)。三个引擎各自的原始搜索事件 JSON：[博查](../runs/traces/latest-search-comparison/bocha.json)、[豆包](../runs/traces/latest-search-comparison/doubao.json)、[AnySearch](../runs/traces/latest-search-comparison/anysearch.json)。切片文件保留各自的搜索结果条目、摘要、链接、抓取状态和抽取统计；完整 trace 还包括 Agent 输入、Action、Observation、Coverage、Verification、最终回答与指标。

最终从报告第 2 页读到：

- 2026Q3 营业收入：107,322,446 千元，即 1,073.22446 亿元。
- 2026Q3 归母净利润：14,947,334 千元，即 149.47334 亿元。

官方 PDF：[巨潮资讯 PDF，第 2 页](https://static.cninfo.com.cn/finalpage/2026-10-30/1225645132.PDF#page=2)。同一文件的新浪镜像与巨潮 PDF SHA-256 相同（`9c52a6175a6f41e4dec481127e278dfe3dc832901defd0e4ed053a47cc597805`），因此它们是同一份报告的两个 URL，**不能算两个独立来源**。新闻报道可提供独立的相同数字，例如[新京报](https://www.bjnews.com.cn/detail/1793278048129513.html)。

原始 trace 的生成版本将所有联网资料的 `source` 记作 `news`，因此最终文字误写“结构化多源证据不足”。后续已修正验证器，按来源本身区分官方财报和新闻，并折叠同 SHA 的 PDF 镜像；但不篡改原始 trace。也就是说，trace 中最终文本仍是代码修复前的原始结果，而上面的证据判断按原始证据重新核对。当前测试状态见下方“这次对代码的修正”。

原始运行的 Agent 答案为 `status=ok`，`model_calls=2`、`tool_calls=1`、`search_provider_calls=3`、`retrieved_documents=9`、耗时约 77.4 秒。`ok` 表示控制流程结束，不自动代表交叉验证文字正确；本次就是一个验证器分类缺陷的例子。

## 三家搜索引擎的原始返回与质量

### 豆包搜索

**原始搜索结果：**标题“美的集团股份有限公司2026 年第三季度报告”，URL `https://static.cninfo.com.cn/finalpage/2026-10-30/1225645132.PDF`。模型返回的文本正文为空（trace 的 `answer_excerpt` 是空字符串），但 API 注释中有官方 PDF 与两个其他来源链接。FinLens 抓取了巨潮 PDF 和中财网公告页；PDF 抽出 3 条结构化事实，包含目标营收和净利润。PDF 下载快照：[9c52a617…805.pdf](../runs/web_snapshots/9c52a6175a6f41e4dec481127e278dfe3dc832901defd0e4ed053a47cc597805.pdf)。

**质量判断：**本次三家中最有价值的结果，直接给到巨潮资讯官方报告，并成功读取表格。局限是豆包的可读文本正文为空、另一个公告页未抽出结构化事实，而且本次工具调用约 58.8 秒，等待较久。

原始搜索事件：[doubao.json](../runs/traces/latest-search-comparison/doubao.json)。

### AnySearch

**原始搜索结果：**首条是“美的集团股份有限公司2026 年第三季度报告”，链接指向新浪文件镜像。返回摘要原文片段：

> 归属于上市公司股东的净利润（千元）…14,947,334…41,393,371…

同次结果还包含公司官网 2025 年年报、Moomoo 的 2026 三季报公告、IT之家报道、港交所公告等。FinLens 成功下载首条 PDF 并抽取 3 条事实；镜像 SHA-256 与豆包找到的巨潮 PDF 完全相同。`finance.news` 垂直检索还带回了若干无关/旧期间结果。

**质量判断：**同样成功找到并读取报告，摘要可见关键财务表数字；但本次直接链接是新浪镜像而非官方域名，检索结果混有旧年报和非目标公告。它适合补充召回，官方性需要进一步核验。

原始搜索事件：[anysearch.json](../runs/traces/latest-search-comparison/anysearch.json)。该 API 本次匿名请求成功，没有配置 AnySearch Key。

### 博查

**原始搜索结果：**首条为 CFi 中财网“三季报”页面，摘要包含公告编号 `2026-079` 和财务表格，摘要中可见营业收入 `107,322,446` 千元、归母净利润 `14,947,334` 千元。随后还有证券之星、新京报、腾讯、智通财经等新闻报道，多个摘要给出 1,073.22 亿元和 149.47 亿元。

**抓取情况：**CFi 原文页抓取报 `URLError`，不能把搜索摘要冒充已抓取原文。新京报页面成功抓取并结构化抽出 2 条事实；其页面内容包含大量其他公司新闻串接，正文清理仍有改进空间。博查本次没有返回可用的官方 PDF 链接。

**质量判断：**做媒体报道补充和跨来源交叉比对较好，能搜到报告页面及精确摘要；原文抓取稳定性和结果正文噪声弱于豆包/AnySearch 的 PDF 路径。

原始搜索事件：[bocha.json](../runs/traces/latest-search-comparison/bocha.json)。

## 这次对代码的修正

- 官方报告按 `source_kind=official_filing` 识别为官方来源，不再因为通过网页搜索下载就误归类成新闻。
- 相同 SHA-256 的官方 PDF 镜像不再当成独立证据；不同单位的原始报告值保留来源单位展示。
- 验证器的来源多样性检查基于来源类型，而不是 HTTP 获取通道。
- 回归测试结果（2026-11-07）：`python3 -m unittest discover -s tests` 共 102 项，92 项确定性回归和 9 项真实模型 E2E 通过，1 项可选 Chroma 测试跳过；测试不使用 `DemoModel`。当时版本的记录为 56 项通过、1 项跳过，已随测试重构更新。

运行配置：`--search-provider ensemble`（默认）同时调用三家；也支持 `bocha`、`doubao`、`anysearch` 单独运行。三家结果合并后再进行原文抓取、结构化抽取和证据校验。联网结果仍可能包含错误摘要、无关链接和抓取失败，最终应以报告原文和快照哈希为准。
