"""Build oracle-labeled decision JSONL for LoRA SFT.

Each sample is (system prompt, model packet, gold decision JSON). Gold decisions
come from deterministic rules over the evidence catalog, not from model
self-play: finish selects the facts/risks that match the question, action is
used only when the packet has no evidence and a tool can fill the gap.
"""
import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from finlens.agent import FinLens
from finlens.config import Config
from finlens.model import SYSTEM_PROMPT
from finlens.parsing import parse_decision
from finlens.router import requested_metrics, requested_period, requested_risk_topics
from finlens.schema import METRICS
from finlens.tools import Corpus, ToolRegistry


class OracleModel:
    """Deterministic policy used only to label training packets."""

    name = "oracle-labeler"

    def __init__(self):
        self.calls = []

    def complete(self, system, packet, **kwargs):
        decision = self.decide(packet)
        self.calls.append({"system": system, "packet": packet, "decision": decision})
        return decision

    @staticmethod
    def decide(packet):
        question = packet.get("question", "")
        company = packet.get("company") or ""
        metrics = requested_metrics(question)
        if not metrics and "盈利" in question:
            metrics = ["revenue", "net_profit"]
        period = requested_period(question)
        wants_risk = "风险" in question
        topics = requested_risk_topics(question) if wants_risk else []
        facts, risks = [], []
        for doc in packet.get("evidence", []):
            for fact in doc.get("facts", []):
                if (not metrics or fact["metric"] in metrics) and (not period or fact["period"] == period):
                    facts.append(fact["id"])
            for risk in doc.get("risks", []):
                if not topics or any(topic in risk.get("quote", "") for topic in topics):
                    risks.append(risk["id"])
        if facts or risks:
            coverage = (packet.get("coverage") or {}).get("decision")
            complete = (coverage == "sufficient") if coverage else bool(facts)
            return json.dumps({
                "thought": "证据目录已覆盖问题所需的指标/风险",
                "finish": {
                    "claim_ids": facts[:30], "risk_ids": risks[:30],
                    "completeness": "complete" if complete else "partial",
                    "reason": "已选择与问题期间和指标匹配的结构化事实" if facts else "已选择与问题主题匹配的风险摘录",
                },
            }, ensure_ascii=False)
        tools = [tool["name"] for tool in packet.get("tools", [])]
        model_attempts = [row for row in packet.get("attempts", []) if row.get("arguments")]
        if company and not model_attempts:
            tool = ("local_search" if "local_search" in tools else
                    "web_search" if "web_search" in tools else (tools[0] if tools else ""))
            if tool:
                labels = " ".join(METRICS[metric] for metric in metrics)
                query = (company + " " + (labels or question)).strip()[:300]
                return json.dumps({
                    "thought": "证据目录为空，定向查询本地/联网渠道",
                    "action": {"tool": tool, "arguments": {"company": company, "query": query}},
                }, ensure_ascii=False)
        return json.dumps({
            "thought": "现有渠道没有可核验证据",
            "finish": {"claim_ids": [], "risk_ids": [], "completeness": "partial",
                       "reason": "没有找到与问题期间/指标匹配的可核验证据"},
        }, ensure_ascii=False)


def _period_label(period):
    return period


def build_questions(corpus):
    rows = []
    seen = set()
    for doc in corpus.documents:
        for fact in doc.facts:
            key = (doc.company, fact.period, fact.metric)
            if key in seen:
                continue
            seen.add(key)
            label = METRICS[fact.metric]
            period = fact.period
            for template in (
                "查{company}{period}的{metric}",
                "{company}{period}{metric}是多少",
                "帮我查{company}{period}的{metric}",
                "请给出{company}{period}的{metric}",
                "{company}{period}的{metric}",
            ):
                rows.append({
                    "question": template.format(company=doc.company, period=period, metric=label),
                    "group": ("finish", doc.company, period, fact.metric),
                })
            # Gap scenario: force the gather channels empty so the gold decision
            # must be an action with the canonical company and metric query.
            for template in ("查{company}{period}的{metric}",
                             "帮我查{company}{period}{metric}",
                             "请给出{company}{period}的{metric}"):
                rows.append({
                    "question": template.format(company=doc.company, period=period, metric=label),
                    "group": ("gap", doc.company, period, fact.metric),
                    "fault": True,
                })
    # multi-metric combinations
    by_key = {}
    for doc in corpus.documents:
        for fact in doc.facts:
            by_key.setdefault((doc.company, fact.period), []).append(fact.metric)
    for (company, period), metrics in by_key.items():
        unique = sorted(set(metrics))
        for i in range(len(unique)):
            for j in range(i + 1, len(unique)):
                labels = METRICS[unique[i]] + "和" + METRICS[unique[j]]
                rows.append({
                    "question": "查{company}{period}的{labels}".format(company=company, period=period, labels=labels),
                    "group": ("finish", company, period, unique[i] + "+" + unique[j]),
                })
    # risks
    for doc in corpus.documents:
        if doc.risks:
            for template in ("{company}{period}主要风险", "分析{company}{period}的风险"):
                rows.append({
                    "question": template.format(company=doc.company, period=doc.period if hasattr(doc, "period") else ""),
                    "group": ("finish", doc.company, "", "risk"),
                })
    # no local evidence: action + abstain samples
    for company in ("华锡", "600519", "远山光伏"):
        rows.append({"question": "查{company}2026年上半年营业收入".format(company=company),
                     "group": ("action", company, "2026H1", "revenue")})
        rows.append({"question": "查{company}2026H1营业收入和归母净利润".format(company=company),
                     "group": ("action", company, "2026H1", "revenue+net_profit")})
    # tier-3 open metrics: labels outside the registry, extracted from statement rows
    for company in ("宁德时代", "比亚迪"):
        for label in ("研发费用", "存货", "在建工程"):
            rows.append({
                "question": "查{company}2026H1的{label}".format(company=company, label=label),
                "group": ("open", company, "2026H1", label),
                "open_label": label,
            })
    return rows


def _split_for(group):
    digest = hashlib.sha256("|".join(str(part) for part in group).encode()).hexdigest()
    bucket = int(digest[:8], 16) % 100
    if bucket < 70:
        return "train"
    if bucket < 85:
        return "dev"
    return "test"


def _force_holdout(groups):
    """Guarantee test/dev contain enough action/gap groups."""
    ordered = sorted(groups)
    action_like = [group for group in ordered if group[0] in ("action", "gap")]
    overrides = {}
    for group in action_like[:3]:
        overrides[group] = "test"
    for group in action_like[3:5]:
        overrides[group] = "dev"
    return overrides


def build_dataset(corpus_path, out_dir, top_k_values=(3, 5, 8)):
    corpus = Corpus(corpus_path)
    questions = build_questions(corpus)
    groups = {row["group"] for row in questions}
    overrides = _force_holdout(groups)
    rows, seen = [], set()
    with tempfile.TemporaryDirectory(prefix="finlens-sft-") as temporary:
        root = Path(temporary)
        for index, item in enumerate(questions):
            for top_k in top_k_values:
                config = Config(data_path=Path(corpus_path), sources=("local",),
                                state_dir=root / ("state-%d-%d" % (index, top_k)),
                                trace_dir=root / ("traces-%d-%d" % (index, top_k)),
                                max_steps=3, top_k=top_k)
                model = OracleModel()
                faults = ({"local_search": ["empty"]}
                          if item.get("fault") else None)
                registry = ToolRegistry(corpus, sources=("local",), faults=faults)

                class RuleSpecParser:
                    def __init__(self, label):
                        self.label = label
                    def parse(self, question, anchor_year, known_periods,
                              supported_companies, timeout=None):
                        from finlens.queryspec import SpecResult, build_required_from_spec
                        spec = build_required_from_spec(
                            {"metrics": [self.label],
                             "periods": [{"kind": "explicit", "value": requested_period(question) or "2026H1"}],
                             "risk": "风险" in question, "crosscheck": False, "ambiguous": []},
                            anchor_year, known_periods)
                        return SpecResult(spec=spec,
                                          entity_raw="",
                                          used_model=True)

                parser = (RuleSpecParser(item["open_label"])
                          if item.get("open_label") else None)
                agent = FinLens(config, model, registry, queryspec_parser=parser)
                answer = agent.ask(item["question"], session="sft")
                for call in model.calls:
                    try:
                        decision = json.loads(call["decision"])
                        parse_decision(json.dumps(decision, ensure_ascii=False))
                    except Exception:
                        continue
                    kind = ("action" if "action" in decision else
                            "finish" if decision.get("finish", {}).get("claim_ids") or decision.get("finish", {}).get("risk_ids") else
                            "abstain")
                    packet_json = json.dumps(call["packet"], ensure_ascii=False)
                    target = json.dumps(decision, ensure_ascii=False)
                    fingerprint = hashlib.sha256((call["system"] + packet_json + target).encode()).hexdigest()
                    if fingerprint in seen:
                        continue
                    seen.add(fingerprint)
                    rows.append({
                        "schema_version": "finlens-sft-v2",
                        "group": list(item["group"]),
                        "fault_scenario": bool(item.get("fault")),
                        "split": overrides.get(item["group"], _split_for(item["group"])),
                        "kind": kind,
                        "question": item["question"],
                        "status": answer.status,
                        "packet_chars": len(packet_json),
                        "system_prompt": call["system"],
                        "messages": [
                            {"role": "system", "content": call["system"]},
                            {"role": "user", "content": packet_json},
                            {"role": "assistant", "content": target},
                        ],
                    })
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for split in ("train", "dev", "test"):
        subset = [row for row in rows if row["split"] == split]
        with (out_dir / (split + ".jsonl")).open("w", encoding="utf-8") as handle:
            for row in subset:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    manifest = {
        "total": len(rows),
        "splits": {split: sum(row["split"] == split for row in rows) for split in ("train", "dev", "test")},
        "kinds": {kind: sum(row["kind"] == kind for row in rows) for kind in ("finish", "action", "abstain")},
        "groups": len(groups),
        "top_k_values": list(top_k_values),
        "max_packet_chars": max(row["packet_chars"] for row in rows) if rows else 0,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest, rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path("runs/real/corpus.json"))
    parser.add_argument("--out", type=Path, default=Path("runs/sft"))
    parser.add_argument("--top-k", type=int, nargs="+", default=[3, 5, 8])
    args = parser.parse_args()
    manifest, rows = build_dataset(args.data, args.out, tuple(args.top_k))
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    if rows:
        sample = rows[0]
        print("\nfirst sample:", sample["kind"], sample["question"], "packet_chars", sample["packet_chars"])
        print(sample["messages"][2]["content"][:600])


if __name__ == "__main__":
    main()
