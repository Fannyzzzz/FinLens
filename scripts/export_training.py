"""Export reviewed, public Agent decisions and post-action feedback as JSONL.

Usage: python3 scripts/export_training.py --approved-trace path.json --out train.jsonl
One line is one model decision. Tool feedback is metadata after that decision,
never inserted into the pre-action SFT prompt (which would leak the future).
No private chain-of-thought is requested or exported.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from finlens.model import SYSTEM_PROMPT
from finlens.parsing import parse_decision


def _feedback(events, index, decision):
    step = events[index]["step"]
    later = events[index + 1:]
    if "action" in decision:
        tool = decision["action"]["tool"]
        for event in later:
            if event["kind"] in ("Decision", "ModelInput"):
                break
            if event["kind"] == "Observation" and event["step"] == step and event["tool"] == tool:
                return {"kind": "observation", **{key: event.get(key) for key in
                        ("tool", "status", "error", "retryable", "documents", "compressed")}}
            if event["kind"] == "ActionRejected" and event["step"] == step:
                return {"kind": "action_rejected", "tool": tool, "status": "error",
                        "error": event.get("reason"), "documents": []}
        return {"kind": "missing_observation", "tool": tool, "status": "missing",
                "error": "tool action has no matching observation", "documents": []}
    verification = None
    for event in later:
        if event["kind"] in ("Decision", "ModelInput"):
            break
        if event["kind"] == "Observation" and event.get("step") == step and event.get("tool") == "verifier":
            return {"kind": "verification_rejected", "status": "error",
                    "error": event.get("error"), "retryable": event.get("retryable")}
        if event["kind"] == "Verification":
            verification = event
            break
    if verification is None:
        return {"kind": "missing_verification", "status": "missing", "error": "finish not verified"}
    accepted_claims = verification.get("accepted_claim_ids", [])
    accepted_risks = verification.get("accepted_risk_ids", [])
    matched = (set(decision["finish"]["claim_ids"]) == set(accepted_claims) and
               set(decision["finish"]["risk_ids"]) == set(accepted_risks) and
               not verification.get("rejected"))
    return {"kind": "verification", "status": "ok" if matched else "error",
            "accepted_claim_ids": accepted_claims, "accepted_risk_ids": accepted_risks,
            "rejected": verification.get("rejected", [])}


def export(paths, output):
    records = []
    for path in paths:
        trace = json.loads(Path(path).read_text(encoding="utf-8"))
        events = trace.get("events", [])
        prompt_event = next((event for event in events if event.get("kind") == "SystemPrompt"), None)
        prompt = prompt_event["content"] if prompt_event else SYSTEM_PROMPT
        prompt_origin = "trace" if prompt_event else "current_code_fallback"
        packet = None
        terminal = trace.get("result", {})
        for index, event in enumerate(events):
            if event.get("kind") == "ModelInput":
                packet = event["packet"]
            if event.get("kind") != "Decision" or packet is None:
                continue
            decision = event["decision"]
            parse_decision(json.dumps(decision, ensure_ascii=False))
            feedback = _feedback(events, index, decision)
            eligible = (prompt_origin == "trace" and feedback["status"] == "ok" and
                        terminal.get("status") in ("ok", "partial"))
            record = {
                "schema_version": "finlens-training-v2",
                "trajectory_id": trace.get("run_id"), "step": event["step"],
                "source_trace": Path(path).name,
                "system_prompt": prompt, "prompt_origin": prompt_origin,
                "user_query": trace.get("question", packet.get("question", "")),
                "thought": decision["thought"],
                "action": decision.get("action"), "finish": decision.get("finish"),
                "environment_feedback": feedback,
                "final_answer": terminal.get("text", ""), "final_status": terminal.get("status"),
                "sft_eligible": eligible,
                "messages": [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": json.dumps(packet, ensure_ascii=False)},
                    {"role": "assistant", "content": json.dumps(decision, ensure_ascii=False)},
                ],
            }
            records.append(record)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records), encoding="utf-8")
    return len(records)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="仅导出你明确审核过的 trace；请先去除敏感信息和不适合训练的样本")
    parser.add_argument("--approved-trace", action="append", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    count = export(args.approved_trace, args.out)
    print("Exported %d reviewed decisions to %s" % (count, args.out.resolve()))
