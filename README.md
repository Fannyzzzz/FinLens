# FinLens

面向上市公司财报问答与多跳推理的命令行 Agent。FinLens 将表格感知 PDF 解析、混合检索、函数调用、确定性计算和输出核验组合在同一条可审计流程中。

## 主要功能

- 使用 Docling / PyMuPDF 解析财报正文与表格，并保留页码、单位、币种和报表口径。
- 使用 SQLite、BM25 与 ChromaDB 建立本地索引，通过 RRF 融合检索结果。
- 由支持 Function Calling 的模型自主调用本地检索、联网检索和计算器工具。
- 使用受限 AST 与 `Decimal` 进行计算，并核验引用编号和核心数值来源。
- 将回答、证据和计算记录保存为本地 Trace，便于复查。

## 环境要求

- Python 3.9 或更高版本。
- 支持 OpenAI-style `/chat/completions` 和原生 Function Calling 的模型接口。
- 首次使用本地向量检索或 Docling 解析时，可能需要联网下载 BGE 与 Docling 模型，并占用额外磁盘空间。

下方命令以 macOS/Linux 为例。Windows 可将 `./.venv/bin/python3` 替换为 `.venv\Scripts\python.exe`。

## 安装

```bash
python3 -m venv .venv
./.venv/bin/python3 -m pip install -e .
cp api_key.example.json api_key.txt
```

## 配置模型接口

编辑 `api_key.txt`：

```json
{
  "base_url": "https://your-provider.example.com/v1",
  "api_key": "your-api-key",
  "search_key": ""
}
```

- `base_url` 建议填写到服务商要求的 `/v1` 或 `/v3` 路径。
- 默认模型名为 `deepseek-v4.1-flash-economy`。如果提供商没有该模型，请通过 `FINLENS_MODEL` 或 CLI `--model` 设置为账号实际可用的模型。
- `search_key` 是可选的 Bocha 搜索密钥，也可用 `FINLENS_SEARCH_KEY` 环境变量设置。
- 如需豆包 ARK 搜索，还需显式设置 `FINLENS_SEARCH_MODEL`，且接口必须支持 `web_search_options`。
- 默认不发送 `thinking` 参数；服务商支持并需要时，可设置 `FINLENS_THINKING=disabled` 或 `enabled`。

也可通过 `FINLENS_API_BASE` 和 `FINLENS_API_KEY` 配置主模型接口。`api_key.txt`、模型缓存和运行输出均已加入 `.gitignore`，不要提交真实凭据。

## 准备本地语料（可选）

原始财报、生成索引和模型缓存不随仓库提供。如需使用本地检索，请按 [data/README.md](data/README.md) 准备 PDF 和活动 manifest。

未准备本地语料时，Agent 可在模型判断有必要的情况下使用联网检索；主模型接口仍然必需。

## 运行

```bash
# 单轮提问
./.venv/bin/python3 -m finlens "宁德时代2025年第三季度营业收入是多少？"

# 多轮交互
./.venv/bin/python3 -m finlens

# 禁用联网，仅查询本地索引
./.venv/bin/python3 -m finlens --local-only "你的问题"
```

如果活动 manifest 已准备且本地索引为空，CLI 会尝试自动初始化索引。运行记录、回答和 Trace 保存在 `runs/`。

## 离线测试

安装项目依赖后运行：

```bash
./.venv/bin/python3 -m unittest tests.test_foundation tests.test_tools_and_agent -v
```

这些测试使用模拟数据，不需要外部语料或真实模型 API。

## 许可与免责声明

原创代码和文档按 [MIT License](LICENSE) 发布。第三方依赖与模型适用各自许可，参见 [NOTICE.md](NOTICE.md)。

FinLens 仅用于财报研究与工程演示，不提供也不构成投资建议。模型输出可能存在遗漏或错误，使用数值前请回到交易所公告、审计报告等原始披露文件核验。
