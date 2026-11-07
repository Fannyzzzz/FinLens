# 数据接入与冲突演示

运行时通过 `--data path/to/corpus.json` 替换语料。先登记公司，再添加带来源的文档，不需要修改控制器。演示默认 corpus 位于 `finlens/data/corpus.json`。真实资料可从 `finlens/data/real_sources.json` 中的官方 URL 抓取并自动抽取：

```bash
python3 -m finlens ingest --fetch
python3 scripts/validate_real_corpus.py
```

`runs/real/raw` 保存原始快照，`runs/real/corpus.json` 是可重建产物，`runs/real/ingest_report.json` 记录每份来源的 SHA-256、页数、事实数和待核验项。要重新抓取源站内容，可加 `--refresh --fetch`；旧快照会归档到 `runs/real/raw/history`，复现旧结果时不要刷新快照。

## 最小格式

```json
{
  "as_of": "2026-10-28",
  "companies": {"你的公司全名": ["简称"]},
  "documents": [
    {
      "id": "company-report-2026h1-p12",
      "company": "你的公司全名",
      "source": "local",
      "title": "2026年半年度报告",
      "text": "此处保存与指标对应的原文摘录。",
      "published_at": "2026-08-28",
      "locator": "https://发布机构域名/原始公告.pdf#page=12",
      "synthetic": false,
      "facts": [
        {
          "id": "company-profit-2026h1",
          "metric": "net_profit",
          "value": "8",
          "unit": "亿元",
          "period": "2026H1",
          "scope": "合并",
          "currency": "CNY",
          "basis": "reported",
          "evidence_text": "原表格中的指标行",
          "evidence_locator": "https://发布机构域名/原始公告.pdf#page=12"
        }
      ],
      "risks": ["此处保存人工核对的风险摘录，不添加没有原文支持的因果结论。"]
    }
  ]
}
```

上面是格式示例，不是真实财务数据。应用接入前必须替换示例数字和定位为真实、核对过的资料。

## 字段约束

| 字段 | 约束与含义 |
|---|---|
| `source` | `local` 财报、`news` 新闻、`report` 研报摘录 |
| `metric` | `revenue` 营业收入、`net_profit` 归母净利润、`liabilities` 负债总额、`operating_cashflow` 经营活动现金流量净额 |
| `value` | 十进制字符串，禁止 NaN/Infinity；数值绝对值不超过 1e18 |
| `unit` | 元、千元、万元、亿元；先统一单位再比较 |
| `period` | `YYYYH1/H2`、`YYYYQ1..Q4` 或 `YYYYFY`；不要把前三季度累计误标成 Q3 单季 |
| `scope` | 如合并、母公司，必须准确填写 |
| `currency` | 如 CNY、USD；不自动换汇 |
| `basis` | 如 reported、adjusted；有更正/重述时应显式区分并说明版本 |
| `published_at` | ISO 日期，晚于运行截止日的文档被过滤 |
| `locator` | 原始 URL 或文件/页码定位；用于审计，不是由模型生成 |
| `synthetic` | 合成数据必须为 true；真实资料经核对后才设 false |
| `page / section / chunk_type` | PDF 原始页号、章节名、`section` 或 `table` 切片类型 |
| `snapshot_sha256` | 原始下载文件的 SHA-256，用于复现和防止静默替换 |
| `pending` | 未满足抽取条件的指标或新闻声明，含原因及原文定位；不得提升为事实 |

自动导入时，财务摘要只抽取标明“本报告期”的营收、归母净利润与经营现金流；合并资产负债表只取“负债合计”本期列。必须同时识别单位和比较列，行换行时按相邻行拼接。若单季列为 `--`，保留 `pending`，绝不拿年初至报告期末累计值填充。风险摘录只来自“公司面临的风险和应对措施”章节，最终回答明确标记它是发行人披露的风险线索而非已发生损失。新闻全文和搜索摘要都不自动生成结构化财务数字。

文档 ID 与事实 ID 在整个 corpus 中必须唯一。正文上限 20 万字符，每篇最多 30 个结构化事实和 10 条风险摘录，corpus 上限 10 MB。这是本地演示的资源边界；更大语料应在外部索引中分块检索，而非全部塞进一个文件。

默认数值比较仅考虑完全相同的维度。暂不支持 YTD 累计、滚动12个月、每股收益、比例指标、汇率转换与复杂财年映射；扩展前应先扩展 Schema 和单元测试，不能把不兼容字段塞进已有指标。`net_profit` 专指归母净利润，不可拿归母/扣非/总净利润混用。

## 制造可复现冲突

默认已经包含：

- `local-xh-2026h1 / xh-profit-h1`：2026H1 合并 CNY reported，8 亿元。
- `news-xh-conflict / xh-profit-news`：相同维度，12 亿元。
- `report-xh-risk / xh-profit-report`：相同维度，80000 万元，等于 8 亿元。

运行 `python3 -m finlens ask '结合财报、新闻和研报分析A公司盈利风险'`。应保留 8、12、80000 三个原值，但识别前者与研报单位换算后一致，与新闻冲突。把新闻期间改为 2026Q3 后，该差异不应作为 2026H1 冲突。请复制语料后修改，以免污染基准评测。

## 真实新闻的边界

博查搜索返回的引用链接先作为不可信线索。FinLens 只抓取通过 HTTPS/公网地址校验的来源，并把原文快照保存到 `runs/web_snapshots/`。文本 PDF 可复用已验证的财报表格抽取器；HTML 只接受在原文中有明确期间、指标、数值、单位及原文定位的数字事实。检索日期与网页发布日期分开显示；没有明确证据的数字仍保留为待核验项。

只有具备原文数字、单位、期间和定位的网页证据才能进入自动冲突检测。搜索到与本地快照相同的官方财报时，按 `official_filing` 标记，不把同一原始文件的镜像误认为独立新闻核验；研报页面以 `source=report` 标记。`--web-only` 开启在线模式后只使用 `web_search`，不检索本地财报/研报内容；工具会搜索官方披露、新闻和研报并抓取原文。若同时载入快照语料，它仅用于公司别名解析，不作为在线回答证据。在线官方 PDF 按 `official_filing` 标记，新闻和研报按页面类型分类；官方披露的镜像不会冒充独立来源。
