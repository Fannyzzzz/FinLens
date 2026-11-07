"""LoRA SFT for FinLens decision JSON with checkpointing and early stopping.

- Saves a resumable checkpoint every --save-every optimizer steps (adapter +
  optimizer + scheduler + progress) and at every epoch boundary.
- Runs a small dev evaluation every --eval-every steps; the best checkpoint by
  dev decision-score is kept in --adapter-best.
- Early stops when the dev score has not improved for --patience evaluations.
- --resume continues from the latest checkpoint in --checkpoints.

Only assistant tokens contribute to the loss.
"""
import argparse
import json
import math
import random
import shutil
import sys
import time
from pathlib import Path

import torch
from peft import LoraConfig, get_peft_model
from transformers import AutoModelForCausalLM, AutoTokenizer, get_cosine_schedule_with_warmup

sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_decision as ed  # noqa: E402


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


def _cpu_state(state):
    return {k: (v.to("cpu") if torch.is_tensor(v) else v) for k, v in state.items()}


def save_checkpoint(directory, model, tokenizer, optimizer, scheduler, progress):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(directory))
    tokenizer.save_pretrained(str(directory))
    torch.save({
        "optimizer": _cpu_state(optimizer.state_dict()),
        "scheduler": scheduler.state_dict(),
        "progress": progress,
        "rng": torch.get_rng_state().to("cpu"),
    }, directory / "trainer_state.pt")
    (directory / "progress.json").write_text(json.dumps(progress, ensure_ascii=False, indent=2), encoding="utf-8")


def latest_checkpoint(root):
    root = Path(root)
    if not root.is_dir():
        return None
    candidates = []
    for child in root.iterdir():
        state = child / "trainer_state.pt"
        progress = child / "progress.json"
        if state.is_file() and progress.is_file():
            try:
                candidates.append((json.loads(progress.read_text(encoding="utf-8"))["step"], child))
            except (json.JSONDecodeError, KeyError):
                continue
    if not candidates:
        return None
    return max(candidates, key=lambda pair: pair[0])[1]


def _mixed_sample(rows, limit):
    """Deterministic dev subset that keeps action/abstain rows visible."""
    by_kind = {}
    for row in rows:
        by_kind.setdefault(row["kind"], []).append(row)
    share = max(1, limit // max(1, len(by_kind)))
    chosen = []
    for kind in sorted(by_kind):
        chosen.extend(by_kind[kind][:share])
    for row in rows:
        if len(chosen) >= limit:
            break
        if row not in chosen:
            chosen.append(row)
    return chosen[:limit]


def dev_score(rows, model, tokenizer, max_new_tokens):
    """0-1 score: finish rows -> claim/risk F1; action rows -> tool+company exact."""
    scores = []
    for row in rows:
        gold = json.loads(row["messages"][-1]["content"])
        prompt = tokenizer.apply_chat_template(row["messages"][:-1], tokenize=False,
                                                add_generation_prompt=True)
        text = ed.generate(model, tokenizer, prompt, max_new_tokens)
        decision, _ = ed.parse_prediction(text)
        if decision is None:
            scores.append(0.0)
            continue
        if gold.get("action"):
            action_gold = gold["action"]
            ok = (decision.action == action_gold.get("tool") and
                  decision.arguments.get("company") == action_gold.get("arguments", {}).get("company"))
            scores.append(1.0 if ok else 0.0)
        else:
            finish = gold.get("finish") or {}
            claim = ed.f1(decision.claim_ids, finish.get("claim_ids"))
            if finish.get("risk_ids"):
                risk = ed.f1(decision.risk_ids, finish.get("risk_ids"))
                scores.append((claim + risk) / 2)
            else:
                scores.append(claim)
    return round(sum(scores) / len(scores), 4) if scores else 0.0


def run_dev_eval(rows, model, tokenizer, max_new_tokens, step, epoch, eval_log, started):
    was_training = model.training
    model.eval()
    t0 = time.perf_counter()
    score = dev_score(rows, model, tokenizer, max_new_tokens)
    elapsed = round(time.perf_counter() - t0, 2)
    if was_training:
        model.train()
    record = {"kind": "eval", "step": step, "epoch": epoch, "dev_score": score,
              "dev_rows": len(rows), "eval_s": elapsed,
              "elapsed_s": round(time.perf_counter() - started, 2)}
    print(json.dumps(record, ensure_ascii=False), flush=True)
    eval_log.write(json.dumps(record, ensure_ascii=False) + "\n")
    eval_log.flush()
    return score, record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, default=Path(".finlens/models/Qwen2.5-0.5B-Instruct"))
    parser.add_argument("--data", type=Path, default=Path("runs/sft/train.jsonl"))
    parser.add_argument("--dev", type=Path, default=Path("runs/sft/dev.jsonl"))
    parser.add_argument("--out", type=Path, default=Path("runs/sft/adapter"))
    parser.add_argument("--adapter-best", type=Path, default=Path("runs/sft/adapter-best"))
    parser.add_argument("--checkpoints", type=Path, default=Path("runs/sft/checkpoints"))
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--max-len", type=int, default=3200)
    parser.add_argument("--action-weight", type=int, default=2)
    parser.add_argument("--dtype", choices=("fp32", "fp16", "bf16"), default="fp16")
    parser.add_argument("--save-every", type=int, default=5, help="optimizer steps per resumable checkpoint")
    parser.add_argument("--keep-step-checkpoints", type=int, default=2)
    parser.add_argument("--eval-every", type=int, default=10, help="optimizer steps between dev evals; 0 disables")
    parser.add_argument("--eval-limit", type=int, default=8, help="dev rows sampled per evaluation")
    parser.add_argument("--eval-max-new-tokens", type=int, default=128)
    parser.add_argument("--patience", type=int, default=2, help="evaluations without improvement before early stop")
    parser.add_argument("--min-evals", type=int, default=2, help="never early-stop before this many evals")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--log", type=Path, default=Path("runs/sft/train_log.jsonl"))
    parser.add_argument("--eval-log", type=Path, default=Path("runs/sft/eval_log.jsonl"))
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
    model = AutoModelForCausalLM.from_pretrained(str(args.model), dtype=dtype,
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
    dev_rows_all = [json.loads(line) for line in args.dev.read_text(encoding="utf-8").splitlines()
                    if line.strip()]
    eval_rows = (dev_rows_all[:args.eval_limit] if args.eval_limit else dev_rows_all)

    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.01)
    steps_per_epoch = math.ceil(len(rows) / (args.batch_size * args.grad_accum))
    total_steps = max(1, steps_per_epoch * args.epochs)
    scheduler = get_cosine_schedule_with_warmup(optimizer, num_warmup_steps=max(1, total_steps // 20),
                                                num_training_steps=total_steps)

    start_step, start_row, start_epoch = 0, 0, 0
    best_score, best_evals_ago, evals_done = -1.0, 0, 0
    if args.resume:
        checkpoint = latest_checkpoint(args.checkpoints)
        if checkpoint:
            state = torch.load(checkpoint / "trainer_state.pt", map_location="cpu")
            optimizer.load_state_dict(state["optimizer"])
            scheduler.load_state_dict(state["scheduler"])
            progress = state["progress"]
            start_step = progress["step"]
            start_row = progress["rows_done"]
            start_epoch = progress.get("epoch", 0)
            best_score = progress.get("best_score", -1.0)
            evals_done = progress.get("evals_done", 0)
            if state.get("rng") is not None:
                torch.set_rng_state(state["rng"].to(device).to("cpu").to(torch.uint8))
            print(json.dumps({"kind": "resume", "checkpoint": str(checkpoint), "step": start_step,
                              "rows_done": start_row}, ensure_ascii=False), flush=True)

    args.log.parent.mkdir(parents=True, exist_ok=True)
    if not args.resume and args.log.exists():
        rotated = args.log.with_suffix(".prev.jsonl")
        shutil.move(str(args.log), str(rotated))
    log_handle = args.log.open("a", encoding="utf-8")
    eval_log = args.eval_log.open("a", encoding="utf-8")
    started = time.perf_counter()
    step, rows_done, skipped = start_step, start_row, 0
    epoch = start_epoch
    stop_reason = None

    def micro_batches():
        for epoch_index in range(args.epochs):
            for index, row in enumerate(rows):
                yield epoch_index + 1, index, row

    pending = 0
    for current_epoch, index, row in micro_batches():
        # Data order is deterministic (seeded shuffle), so a resume point can be
        # expressed as a global row index across epochs.
        if (current_epoch - 1) * len(rows) + index < start_row:
            continue
        epoch = current_epoch
        encoded = encode(tokenizer, row["messages"], args.max_len)
        if encoded is None:
            skipped += 1
            rows_done += 1
            continue
        input_ids, labels = (tensor.to(device) for tensor in encoded)
        output = model(input_ids=input_ids, labels=labels)
        loss = output.loss
        (loss / args.grad_accum).backward()
        pending += 1
        rows_done += 1
        if pending == args.grad_accum or (index + 1 == len(rows) and current_epoch == args.epochs):
            torch.nn.utils.clip_grad_norm_(params, 1.0)
            optimizer.step()
            scheduler.step()
            optimizer.zero_grad(set_to_none=True)
            pending = 0
            step += 1
            if device.type == "cuda":
                torch.cuda.empty_cache()
            elif device.type == "mps":
                torch.mps.empty_cache()
            if step % 10 == 0 or step == 1 or step == total_steps:
                record = {"kind": "train", "epoch": epoch, "step": step, "total_steps": total_steps,
                          "loss": round(float(loss.detach().cpu()), 5),
                          "lr": round(scheduler.get_last_lr()[0], 6),
                          "rows_done": rows_done, "skipped": skipped,
                          "elapsed_s": round(time.perf_counter() - started, 2)}
                print(json.dumps(record, ensure_ascii=False), flush=True)
                log_handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                log_handle.flush()
            if args.save_every and step % args.save_every == 0:
                ckpt_dir = args.checkpoints / ("step-%04d" % step)
                save_checkpoint(ckpt_dir, model, tokenizer, optimizer, scheduler,
                                {"step": step, "rows_done": rows_done, "epoch": epoch,
                                 "best_score": best_score, "evals_done": evals_done})
                step_ckpts = sorted(Path(args.checkpoints).glob("step-*"))
                for stale in step_ckpts[:-args.keep_step_checkpoints]:
                    shutil.rmtree(stale, ignore_errors=True)
            if args.eval_every and step % args.eval_every == 0:
                evals_done += 1
                score, _ = run_dev_eval(eval_rows, model, tokenizer, args.eval_max_new_tokens,
                                        step, epoch, eval_log, started)
                if score > best_score:
                    best_score = score
                    best_evals_ago = 0
                    save_checkpoint(args.adapter_best, model, tokenizer, optimizer, scheduler,
                                    {"step": step, "rows_done": rows_done, "epoch": epoch,
                                     "best_score": best_score, "evals_done": evals_done,
                                     "dev_score": score})
                    (args.adapter_best / "dev_score.json").write_text(
                        json.dumps({"step": step, "dev_score": score}, ensure_ascii=False), encoding="utf-8")
                else:
                    best_evals_ago += 1
                if evals_done >= args.min_evals and best_evals_ago >= args.patience:
                    stop_reason = ("early_stop: dev score %.4f not improved for %d evals "
                                   "(best %.4f at eval %d)" % (score, best_evals_ago, best_score,
                                                               evals_done - best_evals_ago))
                    break
        if stop_reason:
            break

    # Epoch/finish bookkeeping + final checkpoint of the last state.
    final_dir = args.checkpoints / ("step-%04d" % step) if step else args.checkpoints / "step-0000"
    save_checkpoint(final_dir, model, tokenizer, optimizer, scheduler,
                    {"step": step, "rows_done": rows_done, "epoch": epoch,
                     "best_score": best_score, "evals_done": evals_done})
    if stop_reason is None and best_score >= 0 and not args.adapter_best.exists():
        save_checkpoint(args.adapter_best, model, tokenizer, optimizer, scheduler,
                        {"step": step, "rows_done": rows_done, "epoch": epoch,
                         "best_score": best_score, "evals_done": evals_done})
    args.out.mkdir(parents=True, exist_ok=True)
    if args.adapter_best.is_dir():
        for name in ("adapter_config.json", "adapter_model.safetensors"):
            source = args.adapter_best / name
            if source.is_file():
                shutil.copy(source, args.out / name)
        for name in ("tokenizer_config.json", "tokenizer.json", "vocab.json", "merges.txt",
                     "special_tokens_map.json", "added_tokens.json", "chat_template.jinja"):
            source = args.adapter_best / name
            if source.is_file() and not (args.out / name).exists():
                shutil.copy(source, args.out / name)
        score_file = args.adapter_best / "dev_score.json"
        if score_file.is_file():
            shutil.copy(score_file, args.out / "dev_score.json")
    else:
        model.save_pretrained(str(args.out))
        tokenizer.save_pretrained(str(args.out))
    summary = {"epochs_requested": args.epochs, "steps": step, "total_steps": total_steps,
               "rows": len(rows), "rows_done": rows_done, "skipped": skipped,
               "max_len": args.max_len, "dtype": args.dtype, "device": str(device),
               "best_dev_score": best_score, "evals_done": evals_done,
               "stop_reason": stop_reason or "completed",
               "adapter": str(args.out), "adapter_best": str(args.adapter_best),
               "elapsed_s": round(time.perf_counter() - started, 2)}
    (args.out / "train_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                                 encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
