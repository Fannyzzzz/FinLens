# 第三方许可说明

仓库根目录的 MIT License 仅适用于 FinLens 原创代码与原创文档，不改变第三方依赖、模型权重和用户自行准备的财报、研报等材料的原有许可或权利归属。

## 运行时依赖

- **PyMuPDF**：其发行包元数据标明采用 **GNU AFFERO GPL 3.0 或 Artifex Commercial License 双授权**。使用、修改、部署或分发包含 PyMuPDF 的软件时，应根据自身场景选择并遵守相应许可；本项目 MIT License 不构成对 PyMuPDF 的再授权。
- Docling、ChromaDB、Sentence Transformers、rank-bm25、jieba 及其他直接、间接依赖均适用各自发行包或上游项目提供的许可。

## 模型与外部材料

`BAAI/bge-small-zh-v1.5`、Docling 布局与 TableFormer 模型，以及用户配置的远程模型均属于第三方材料。模型权重不随本仓库分发；首次使用时可能由相应工具下载。使用者应遵守模型发布方和服务提供商的许可及使用条款。

本仓库不分发完整财报、券商研报或真实公告测试样本。使用者需自行从有权来源取得本地语料，并遵守相应的使用条件。
