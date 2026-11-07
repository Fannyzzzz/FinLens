"""Minimal local SFT example for approved FinLens decision JSONL.

The model learns to emit a public Thought/Action JSON decision. The current
step's environment_feedback is audit metadata and is NEVER in its prompt.
The next step's ModelInput packet already contains prior observations.
"""
import argparse
import json
from pathlib import Path


def load_prompt_completions(path):
    examples = []
    for line_number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if not row.get("sft_eligible"):
            continue
        messages = row.get("messages", [])
        if len(messages) != 3 or [m.get("role") for m in messages] != ["system", "user", "assistant"]:
            raise ValueError("invalid messages at line %d" % line_number)
        examples.append({"prompt": messages[:2], "completion": [messages[2]]})
    if not examples:
        raise ValueError("no sft_eligible decisions in JSONL")
    return examples


def main():
    parser = argparse.ArgumentParser(description="SFT 示例；先用 --dry-run 检查数据，不自动上传模型")
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--model", default="Qwen/Qwen2.5-0.5B-Instruct")
    parser.add_argument("--out", type=Path, default=Path("runs/sft-example"))
    parser.add_argument("--max-steps", type=int, default=10)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    examples = load_prompt_completions(args.data)
    print(json.dumps({"eligible_decisions": len(examples), "first_target_role": "assistant"}, ensure_ascii=False))
    if args.dry_run:
        return
    try:
        from datasets import Dataset
        from trl import SFTConfig, SFTTrainer
    except ImportError:
        raise SystemExit("Training requires Python 3.10+ and: pip install datasets trl transformers accelerate")
    dataset = Dataset.from_list(examples)
    config = SFTConfig(
        output_dir=str(args.out), max_steps=args.max_steps,
        per_device_train_batch_size=1, gradient_accumulation_steps=1,
        learning_rate=2e-5, max_length=4096, completion_only_loss=True,
        save_strategy="no", logging_steps=1, report_to="none",
    )
    trainer = SFTTrainer(model=args.model, args=config, train_dataset=dataset)
    trainer.train()
    trainer.save_model(str(args.out))
    print("Saved local SFT model to " + str(args.out.resolve()))


if __name__ == "__main__":
    main()
