"""Minimal LoRA SFT for FinLens decision JSON.

Only assistant tokens contribute to the loss. The base model is frozen; a LoRA
adapter is trained on (system prompt, model packet) -> gold decision.
"""
import argparse
import json
import math
import random
import time
from pathlib import Path

import torch
from peft import LoraConfig, get_peft_model
from transformers import AutoModelForCausalLM, AutoTokenizer, get_cosine_schedule_with_warmup


def load_rows(path, action_weight=1):
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    if action_weight > 1:
        rows = rows + [row for row in rows if row["kind"] == "action"] * (action_weight - 1)
    random.Random(42).shuffle(rows)
    return rows


def encode(tokenizer, messages, max_len):
    prompt_text = tokenizer.apply_chat_template(messages[:-1], tokenize=False, add_generation_prompt=True)
    full_text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=False)
    prompt_ids = tokenizer(prompt_text, add_special_tokens=False)["input_ids"]
    full_ids = tokenizer(full_text, add_special_tokens=False)["input_ids"]
    prefix = 0
    for a, b in zip(prompt_ids, full_ids):
        if a != b:
            break
        prefix += 1
    if len(full_ids) > max_len:
        return None
    labels = [-100] * prefix + full_ids[prefix:]
    return torch.tensor([full_ids], dtype=torch.long), torch.tensor([labels], dtype=torch.long)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, default=Path(".finlens/models/Qwen2.5-0.5B-Instruct"))
    parser.add_argument("--data", type=Path, default=Path("runs/sft/train.jsonl"))
    parser.add_argument("--out", type=Path, default=Path("runs/sft/adapter"))
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--max-len", type=int, default=3200)
    parser.add_argument("--action-weight", type=int, default=2)
    parser.add_argument("--dtype", choices=("fp32", "fp16", "bf16"), default="fp16")
    parser.add_argument("--log", type=Path, default=Path("runs/sft/train_log.jsonl"))
    args = parser.parse_args()

    torch.manual_seed(42)
    if torch.cuda.is_available():
        device = torch.device("cuda")
        torch.cuda.manual_seed_all(42)
    elif torch.backends.mps.is_available():
        device = torch.device("mps")
        torch.mps.manual_seed(42)
    else:
        device = torch.device("cpu")
    dtype = {"fp16": torch.float16, "bf16": torch.bfloat16, "fp32": torch.float32}[args.dtype]

    tokenizer = AutoTokenizer.from_pretrained(str(args.model), trust_remote_code=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    model = AutoModelForCausalLM.from_pretrained(str(args.model), torch_dtype=dtype,
                                                 trust_remote_code=True, low_cpu_mem_usage=True)
    model.config.use_cache = False
    model.to(device)
    lora = LoraConfig(
        r=16, lora_alpha=32, lora_dropout=0.05, bias="none",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        task_type="CAUSAL_LM",
    )
    model = get_peft_model(model, lora)
    model.gradient_checkpointing_enable()
    try:
        model.enable_input_require_grads()
    except Exception:
        pass
    model.train()
    model.print_trainable_parameters()

    rows = load_rows(args.data, args.action_weight)
    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.01)
    steps_per_epoch = math.ceil(len(rows) / (args.batch_size * args.grad_accum))
    total_steps = max(1, steps_per_epoch * args.epochs)
    scheduler = get_cosine_schedule_with_warmup(optimizer, num_warmup_steps=max(1, total_steps // 20),
                                                num_training_steps=total_steps)
    args.log.parent.mkdir(parents=True, exist_ok=True)
    log_handle = args.log.open("a", encoding="utf-8")
    started = time.perf_counter()
    step = 0
    skipped = 0
    for epoch in range(args.epochs):
        for index, row in enumerate(rows):
            encoded = encode(tokenizer, row["messages"], args.max_len)
            if encoded is None:
                skipped += 1
                continue
            input_ids, labels = (tensor.to(device) for tensor in encoded)
            output = model(input_ids=input_ids, labels=labels)
            loss = output.loss
            (loss / args.grad_accum).backward()
            if (index + 1) % args.grad_accum == 0 or index + 1 == len(rows):
                torch.nn.utils.clip_grad_norm_(params, 1.0)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
                if device.type == "cuda":
                    torch.cuda.empty_cache()
                elif device.type == "mps":
                    torch.mps.empty_cache()
                step += 1
                if step % 10 == 0 or step == 1:
                    record = {"epoch": epoch + 1, "step": step, "loss": round(float(loss.detach().cpu()), 5),
                              "lr": round(scheduler.get_last_lr()[0], 6),
                              "elapsed_s": round(time.perf_counter() - started, 2),
                              "rows": len(rows), "skipped": skipped}
                    print(json.dumps(record, ensure_ascii=False), flush=True)
                    log_handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                    log_handle.flush()
    args.out.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(args.out))
    tokenizer.save_pretrained(str(args.out))
    summary = {"epochs": args.epochs, "steps": step, "rows": len(rows), "skipped": skipped,
               "max_len": args.max_len, "dtype": args.dtype,
               "elapsed_s": round(time.perf_counter() - started, 2), "adapter": str(args.out)}
    (args.out / "train_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
