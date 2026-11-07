# 真实资料导入与边界

FinLens 的真实语料由 `finlens/data/real_sources.json` 驱动，不在抽取器里写公司数字。导入器对每份 HTTPS 来源保存原始快照和 SHA-256；PDF 用 Poppler `pdftotext -layout` 提取文本，保留 PDF 页号，把页面按可识别章节标题分成片段，并把财务摘要/合并资产负债表的指标行单独形成表格片段。官网新闻保存网页原文和发布日期；它们默认只是待核验线索。

```mermaid
flowchart LR
  M[来源 manifest] --> S[HTTPS 原始快照 + SHA-256]
  S --> P[PDF 文本/HTML 正文]
  P --> C[章节与表格片段 + 页码]
  C --> F[明确表头/单位/期间的结构化事实]
  C --> U[证据不足的 pending]
  F --> R[检索与重排]
  U --> R
  R --> V[证据覆盖表与来源约束输出]
```

已核验的来源（资料截止 2026-10-28）：

| 来源 | 快照日期 | 抽取结果 |
|---|---|---|
| [宁德时代 2026 半年度报告](https://static.cninfo.com.cn/finalpage/2026-07-25/1225441586.PDF) | 2026-07-25 | 182页；4条财务事实，4条披露风险 |
| [比亚迪 2026 半年度报告](https://disc.static.szse.cn/download/disc/disk03/finalpage/2026-08-29/56e933c9-717e-42bd-8c21-3a0a11b8d2d0.PDF) | 2026-08-29 | 207页；4条财务事实，5条披露风险 |
| [宁德时代 2026 第三季度报告](https://static.cninfo.com.cn/finalpage/2026-10-21/1225613175.PDF) | 2026-10-21 | 13页；3条财务事实；本报告期现金流列为 `--`，待核验 |
| [宁德时代官网新闻](https://www.catl.com/news/10337.html) | 2026-10-27 | 官方新闻全文；无可比财务数字时不提升为事实 |
| [比亚迪官网新闻](https://media.byd.com/byd-officially-joins-the-united-nations-global-compact/?lang=eng) | 2026-10-27 | 官方新闻全文；无可比财务数字时不提升为事实 |

运行：

```bash
python3 -m finlens ingest --fetch
python3 scripts/validate_real_corpus.py
python3 -m finlens ask '结合财报和最新新闻，分析宁德时代近期盈利状况和潜在风险' \
  --mode live --credentials api_key.txt --model deepseek-v4.1-flash-economy --append-v3 \
  --data runs/real/corpus.json
```

`--fetch` 只下载不存在的快照；不加该参数会从已有快照离线重建。`--refresh --fetch` 重新获取并把旧快照保存在 `runs/real/raw/history/`。`runs/real/ingest_report.json` 给出各来源路径、哈希、页数、事实数和待核验原因。`scripts/validate_real_corpus.py` 有独立于抽取器的人工核对值，检查11条结构化事实、9条风险和单季空列。

离线财报抽取器目前适配可提取文本的中文财报常见表头，识别营收、归母净利润、经营现金流和合并负债。实时搜索返回的候选链接会抓取原文：文本 PDF 复用财报表格抽取器；HTML 只抽取附近明确绑定到同一报告期间的指标/数字/单位，并保留精确原文引用、发布日期、SHA256 和本地快照。图片扫描 PDF、没有可靠期间口径的数字、未识别 HTML 编码或正文继续作为待核验线索；不使用模型猜测数值。抓取限制为 HTTPS 公网主机、重定向重新校验、12 秒超时、每页 8 MB。相同官方财报的网页镜像不会被算作独立交叉来源。实时搜索通过博查 Web Search API 返回引用 URL，再由本项目抓取和核验原文；在线模式只使用一个 `web_search` 工具，不查询本地财报与研报索引。模型根据覆盖表判断资料是否足以回答。同期间同口径的独立研报可用于交叉核验，不要求必须有新闻文章；若缺少关键指标或可比来源，模型应输出 `partial` 并说明限制。

比亚迪媒体页的抓取响应返回波兰语正文，快照保持服务器原文与哈希，不自动翻译。该新闻仅作为来源线索展示，不参与中文财务结论的数值核验。
