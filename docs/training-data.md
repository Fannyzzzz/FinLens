# 轨迹导出与最小 SFT 示例

`export_training.py` 读取**人工检查过**的 trace，每行导出一次模型公开决策。当前 trace 额外保存实际使用的 `SystemPrompt` 事件；旧 trace 没有该事件时，导出器会以当前代码提示词回填，并将 `prompt_origin` 标成 `current_code_fallback`、`sft_eligible` 设为 `false`，避免误把历史提示词当作精确复现。

每行明确包含：`system_prompt`、`user_query`、公开 `thought`、`action`（工具名及参数）或 `finish`、工具执行后的 `environment_feedback`（状态、报错、文档摘录）、`final_answer`、`final_status`、`trajectory_id`、`step` 和 `sft_eligible`。`messages` 是训练用的 `[system, user(ModelInput packet), assistant(Thought/Action JSON)]`。**当前动作的执行反馈不放进同一步的 user prompt**，否则会把未来观察泄漏给模型；下一步的 `ModelInput` 中已经包含上一轮 Observation。错误动作仍保留在 JSONL 供轨迹审计和将来设计奖励，但 `sft_eligible=false`，最小 SFT 脚本会跳过它们。`thought` 只是一句可公开的行动摘要，不是私有思维链。

```bash
# 先人工查看 trace 内容、来源、隐私与答案，再显式导出。
python3 scripts/export_training.py \
  --approved-trace runs/traces/已审核的轨迹.json \
  --out runs/train.jsonl

# 不装训练依赖也能核对可训练样本数。
python3 scripts/train_sft_example.py --data runs/train.jsonl --dry-run
```

`examples/training-sample-v2.jsonl` 是两条成功动作的**合成数据**格式示例；`examples/training-reflection-v2.jsonl` 另展示 `ok → error → ok` 的工具反馈和失败动作排除。这些样本不代表足够训练或已获得人类质量标签。实际训练应按公司和时间拆分训练/验证/保留测试集，清理近重复轨迹、错误来源、无效引用及隐私内容；不要把模型生成的正确外观当成人工标注。

在 **Python 3.10+**、有足够本地内存或 GPU 的独立环境中，可用开源可下载权重做最小 SFT 演示：

```bash
python -m pip install datasets trl transformers accelerate
python scripts/train_sft_example.py --data runs/train.jsonl \
  --model Qwen/Qwen2.5-0.5B-Instruct --out runs/sft-example --max-steps 10
```

脚本将 `sft_eligible=true` 的行转换为 conversational prompt-completion 格式，只对 assistant 的决策 JSON 计算 loss；`max-steps 10` 仅用于验证训练流水线。它不会训练用户使用的 DeepSeek API 模型，也不会自动上传数据或权重。若要做 RL，需要先定义独立的任务奖励、对照策略与人审的失败标签；这里的 Observation 和最终状态只是构建奖励的数据基础，不应直接当成现成 reward。

实现依据：[TRL SFTTrainer 数据格式与 completion-only loss](https://huggingface.co/docs/trl/main/sft_trainer)、[Transformers chat template](https://huggingface.co/docs/transformers/main/chat_templating)、[Qwen2.5-0.5B-Instruct 模型卡](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct)。
