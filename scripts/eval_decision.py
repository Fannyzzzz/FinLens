"""Decision-level evaluation for base vs LoRA-tuned FinLens models.

Scores JSON validity, schema validity, claim/risk F1, completeness, and
action tool/company/query accuracy on a held-out JSONL split.
"""
import argparse
import json
import re
import time
from pathlib import Path

import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer

from finlens.parsing import parse_decision, DecisionParseError
from finlens.retrieval import tokenize


def extract_decision(text):
    cleaned = re.sub(r"```(?:json)?\s*|```", "", text, flags=re.I).strip()
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", cleaned):
        try:
            value, _ = decoder.raw_decode(cleaned[match.start():])
        except ValueError:
            continue
        if isinstance(value, dict) and ("action" in value or "finish" in value):
            return value
    return None


def parse_prediction(text):
    value = extract_decision(text)
    if value is None:
        return None, "no_json"
    try:
        decision, _ = parse_decision(json.dumps(value, ensure_ascii=False))
    except DecisionParseError as exc:
        return None, str(exc)[:80]
    return decision, ""


def f1(predicted, expected):
    predicted = set(predicted or [])
    expected = set(expected or [])
    if not predicted and not expected:
        return 1.0
    if not predicted or not expected:
        return 0.0
    hit = len(predicted & expected)
    precision = hit / len(predicted)
    recall = hit / len(expected)
    return 2 * precision * recall / (precision + recall) if precision + recall else 0.0


def query_f1(predicted, expected):
    a = set(tokenize(predicted or ""))
    b = set(tokenize(expected or ""))
    return f1(a, b)


def generate(model, tokenizer, prompt, max_new_tokens=192):
    inputs = tokenizer(prompt, return_tensors="pt", add_special_tokens=False).to(model.device)
    with torch.inference_mode():
        output = model.generate(
            **inputs, max_new_tokens=max_new_tokens, do_sample=False,
            pad_token_id=tokenizer.pad_token_id, eos_token_id=tokenizer.eos_token_id,
        )
    generated = tokenizer.decode(output[0][inputs["input_ids"].shape[1]:], skip_special_tokens=False)
    return generated.split("<|im_end|>")[0].strip()


def evaluate_split(rows, model, tokenizer, max_new_tokens):
    results = []
    for row in rows:
        gold = json.loads(row["messages"][-1]["content"])
        prompt = tokenizer.apply_chat_template(row["messages"][:-1], tokenize=False,
                                                add_generation_prompt=True)
        started = time.perf_counter()
        text = generate(model, tokenizer, prompt, max_new_tokens)
        elapsed = (time.perf_counter() - started) * 1000
        decision, error = parse_prediction(text)
        action_gold = gold.get("action") or {}
        finish_gold = gold.get("finish") or {}
        action_pred = (decision.arguments if decision and decision.action else {})
        if decision and decision.finish:
            finish_pred = {"claim_ids": decision.claim_ids, "risk_ids": decision.risk_ids,
                           "completeness": decision.completeness}
        else:
            finish_pred = None
        result = {
            "question": row["question"], "kind": row["kind"],
            "json_ok": decision is not None,
            "schema_ok": decision is not None,
            "error": error,
            "tool_ok": (bool(decision and decision.action == action_gold.get("tool")))
                        if action_gold else None,
            "company_ok": (action_pred.get("company") == action_gold.get("arguments", {}).get("company"))
                           if action_gold else None,
            "query_f1": query_f1(action_pred.get("query"), action_gold.get("arguments", {}).get("query"))
                        if action_gold else None,
            "claim_f1": (f1(finish_pred["claim_ids"], finish_gold.get("claim_ids"))
                         if finish_gold and finish_pred is not None else
                         0.0 if finish_gold else None),
            "risk_f1": (f1(finish_pred["risk_ids"], finish_gold.get("risk_ids"))
                        if finish_gold and finish_pred is not None else
                        0.0 if finish_gold else None),
            "completeness_ok": ((finish_pred["completeness"] == finish_gold.get("completeness"))
                                if finish_gold and finish_pred is not None else
                                False if finish_gold else None),
            "latency_ms": round(elapsed, 3),
            "output": text[:500],
        }
        results.append(result)
    return results


def summarize(results):
    def mean(values):
        values = [value for value in values if value is not None]
        return round(sum(values) / len(values), 4) if values else None
    return {
        "samples": len(results),
        "json_rate": mean([1.0 if r["json_ok"] else 0.0 for r in results]),
        "action_samples": sum(r["tool_ok"] is not None for r in results),
        "finish_samples": sum(r["claim_f1"] is not None for r in results),
        "tool_accuracy": mean([1.0 if r["tool_ok"] else 0.0 for r in results if r["tool_ok"] is not None]),
        "company_accuracy": mean([1.0 if r["company_ok"] else 0.0 for r in results if r["company_ok"] is not None]),
        "query_f1": mean([r["query_f1"] for r in results if r["query_f1"] is not None]),
        "claim_f1": mean([r["claim_f1"] for r in results if r["claim_f1"] is not None]),
        "risk_f1": mean([r["risk_f1"] for r in results if r["risk_f1"] is not None]),
        "completeness_accuracy": mean([1.0 if r["completeness_ok"] else 0.0
                                       for r in results if r["completeness_ok"] is not None]),
        "latency_ms": mean([r["latency_ms"] for r in results]),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, default=Path(".finlens/models/Qwen2.5-0.5B-Instruct"))
    parser.add_argument("--adapter", type=Path, default=Path("runs/sft/adapter"))
    parser.add_argument("--split", type=Path, default=Path("runs/sft/test.jsonl"))
    parser.add_argument("--out", type=Path, default=Path("runs/sft/eval_report.json"))
    parser.add_argument("--max-new-tokens", type=int, default=192)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--arms", choices=("both", "tuned"), default="both")
    args = parser.parse_args()

    rows = [json.loads(line) for line in args.split.read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.limit:
        rows = rows[:args.limit]
    if torch.cuda.is_available():
        device = "cuda"
    elif torch.backends.mps.is_available():
        device = "mps"
    else:
        device = "cpu"

    def load_model():
        model = AutoModelForCausalLM.from_pretrained(str(args.model), dtype=torch.float16,
                                                     low_cpu_mem_usage=True).to(device)
        model.eval()
        return model
    tokenizer = AutoTokenizer.from_pretrained(str(args.model), trust_remote_code=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    # Fresh model per arm: wrapping LoRA onto a model that already ran long
    # generation produced corrupted outputs on MPS.
    base = load_model()
    print("evaluating base...", flush=True)
    if args.arms in ("both", "base"):
        base_results = evaluate_split(rows, base, tokenizer, args.max_new_tokens)
    else:
        base_results = []
    del base
    if device == "cuda":
        torch.cuda.empty_cache()
    elif device == "mps":
        torch.mps.empty_cache()

    tuned_model = load_model()
    tuned = PeftModel.from_pretrained(tuned_model, str(args.adapter))
    tuned.eval()
    print("evaluating adapter...", flush=True)
    tuned_results = evaluate_split(rows, tuned, tokenizer, args.max_new_tokens)
    del tuned, tuned_model

    report = {
        "model": str(args.model), "adapter": str(args.adapter), "split": str(args.split),
        "base": {"summary": summarize(base_results) if base_results else None,
                 "results": base_results},
        "tuned": {"summary": summarize(tuned_results), "results": tuned_results},
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"base": report["base"]["summary"], "tuned": report["tuned"]["summary"]},
                     ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
