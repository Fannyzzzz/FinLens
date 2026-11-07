# 运行样本

本目录是 2026-10-28 实际运行产生的可携带样本，不含 API Key。下列旧轨迹与 10 题评测使用合成金融资料；真实资料的原始快照、语料和逐题运行结果保存在本地 `runs/real/`，便于核对来源和版权边界。

- `demo-answer.md` / `demo-trace.json`：离线策略模拟器的回答与全轨迹。
- `live-trace.json`：指定真实模型的冲突题轨迹，包含公开决策摘要与实际工具参数。
- `training-sample.jsonl`：从已检查的离线轨迹导出3条工具调度监督样本，演示格式，不代表已进行微调。
- `training-sample-v2.jsonl`：新版逐决策格式；含 System Prompt、Query、公开 Thought/Action、执行后的 Observation/错误、最终回答和 SFT 资格标志。仅为合成样本。
- `training-reflection-v2.jsonl`：合成工具超时轨迹，反馈状态为 `ok → error → ok`；错误动作被保留但不作为 SFT 正例。
- `offline-eval-summary.json`：离线10题、3轮的汇总。
- `live-baseline-summary.json`：首轮完整真实模型报告，保留失败结果。
- `live-eval-summary.json`：最终真实模型报告，严格Tool Accuracy仍保留额外调用扣分。
- `run-manifest.json`：执行环境、模型及源码/数据/prompt摘要，便于追踪后续变化。
- `real-ingest-summary.json`：三份官方财报和两篇官网新闻的来源、快照哈希、抽取计数与待核验原因；不复制原文。
- `coverage-ablation-summary.json`：相同 10 道合成题上关闭/开启证据覆盖停止策略的真实模型配对实验摘要。

完整逐题报告与轨迹位于本地 `runs/`，默认被 Git 忽略。阅读 [真实资料说明](../docs/real-data.md) 和 [验证记录](../docs/validation.md) 理解来源、分数口径与实验限制；不要把合成数据调度成绩写成真实金融准确率。
