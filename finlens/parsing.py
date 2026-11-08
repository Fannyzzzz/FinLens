"""Bounded JSON extraction + strict schema validation, never eval()."""
import json
import re

from .schema import Decision


class DecisionParseError(ValueError):
    pass


def validate(value):
    if not isinstance(value, dict) or set(value) - {"thought", "action", "finish"}:
        raise DecisionParseError("expected an object with thought and action OR finish")
    thought = value.get("thought")
    if not isinstance(thought, str) or not thought.strip() or len(thought) > 240:
        raise DecisionParseError("thought must be a short public decision summary (1..240 chars)")
    if ("action" in value) == ("finish" in value):
        raise DecisionParseError("exactly one of action and finish is required")
    if "action" in value:
        action = value["action"]
        if not isinstance(action, dict) or set(action) != {"tool", "arguments"}:
            raise DecisionParseError("action requires tool and arguments")
        args = action["arguments"]
        if not isinstance(action["tool"], str) or not isinstance(args, dict):
            raise DecisionParseError("invalid tool or arguments")
        if set(args) - {"company", "query", "sources"} or {"company", "query"} - set(args) \
                or any(not isinstance(v, str) for v in args.values()):
            raise DecisionParseError("arguments require company and query strings")
        if any(len(v) > 300 for v in args.values()):
            raise DecisionParseError("arguments too long")
        return Decision(thought=thought, action=action["tool"], arguments=args)
    finish = value["finish"]
    if not isinstance(finish, dict) or set(finish) - {"claim_ids", "risk_ids", "completeness", "reason", "out_of_scope"} or not {"claim_ids", "risk_ids"} <= set(finish):
        raise DecisionParseError("finish requires claim_ids and risk_ids; optional completeness, reason and out_of_scope")
    for name in ("claim_ids", "risk_ids"):
        items = finish[name]
        if not isinstance(items, list) or len(items) > 30 or any(not isinstance(i, str) or len(i) > 150 for i in items):
            raise DecisionParseError("evidence IDs must be bounded lists of strings")
    completeness = finish.get("completeness", "partial")
    reason = finish.get("reason", "")
    if completeness not in ("complete", "partial") or not isinstance(reason, str) or len(reason) > 240:
        raise DecisionParseError("finish completeness must be complete/partial and reason <=240 chars")
    out_of_scope = finish.get("out_of_scope", False)
    if not isinstance(out_of_scope, bool) or out_of_scope and (finish["claim_ids"] or finish["risk_ids"]):
        raise DecisionParseError("finish.out_of_scope must be boolean; out-of-scope finish requires empty evidence IDs")
    return Decision(thought=thought, finish=True, claim_ids=finish["claim_ids"], risk_ids=finish["risk_ids"],
                    completeness=completeness, completeness_reason=reason, out_of_scope=out_of_scope)


def parse_decision(raw):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 32000:
        raise DecisionParseError("model output missing or exceeds 32 KB")
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        value = None
    else:
        # Valid JSON with an invalid schema must not be mined for nested actions.
        return validate(value), "json"
    # Strip optional Markdown fences, then find one complete JSON object in prose.
    cleaned = re.sub(r"```(?:json)?\s*|```", "", raw, flags=re.I).strip()
    decoder = json.JSONDecoder()
    objects = []
    cursor = 0
    while cursor < len(cleaned) and len(objects) < 2:
        start = cleaned.find("{", cursor)
        if start < 0:
            break
        try:
            obj, consumed = decoder.raw_decode(cleaned[start:])
        except (ValueError, RecursionError):
            cursor = start + 1
            continue
        if isinstance(obj, dict) and ("action" in obj or "finish" in obj):
            objects.append(obj)
        cursor = start + consumed
    if len(objects) != 1:
        raise DecisionParseError("could not extract one unambiguous decision JSON object")
    return validate(objects[0]), "json_extraction"
