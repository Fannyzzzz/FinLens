# 本地数据说明

完整原始财报、研报、生成索引和模型缓存不随公开仓库分发。请只准备你有权使用的文档。

## 准备步骤

在仓库根目录操作：

1. 将 PDF 放入 `data/raw_pdfs/`。
2. 复制占位模板：

   ```bash
   cp data/manifest.example.json data/raw_pdfs/manifest.json
   ```

3. 编辑活动 `manifest.json`，替换所有占位值。每个文档条目必须包含：
   - `doc_id`：唯一文档标识；
   - `company`、`report_title`、`report_period`；
   - `doc_kind`：如 `official_filing` 或 `research_report`；
   - `published_at`；
   - `filename`：`data/raw_pdfs/` 中的实际文件名；
   - `pages`：实际页数；
   - `sha256`：实际 PDF 的 SHA-256。

   不要保留未提供的文档或占位条目。
4. 配置模型接口后，标注文档元数据并建立索引：

   ```bash
   ./.venv/bin/python3 scripts/annotate_doc_meta.py
   ./.venv/bin/python3 scripts/rebuild_index.py
   ```

完成前 3 步后，也可直接运行 `./.venv/bin/python3 -m finlens`，由 CLI 在空索引时尝试自动初始化。

首次解析和向量检索可能需要下载 Docling 与 BGE 模型，需要额外网络、磁盘空间及处理时间。
