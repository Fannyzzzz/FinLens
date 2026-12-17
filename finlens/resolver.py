"""Deterministic company / ticker / typo-tolerant entity resolution for tool calls."""
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


_COMPANIES_PATH = Path(__file__).resolve().parent / "data" / "companies.json"
_TICKER = re.compile(r"\b(\d{6})(?:\.(?:SH|SZ|BJ|HK))?\b", re.I)


def _edit_distance(a: str, b: str, cap: int = 2) -> int:
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > cap:
            return cap + 1
        prev = cur
    return prev[-1]


@dataclass
class CompanyResolution:
    company: str = ""
    candidates: List[Dict[str, str]] = field(default_factory=list)
    ambiguous: bool = False
    found_in_registry: bool = False
    reason: str = ""


class EntityResolver:
    """Resolves raw company names, short aliases, or 6-digit stock tickers."""

    def __init__(self, companies_path: Optional[Path] = None, extra_companies: Optional[List[str]] = None):
        path = Path(companies_path) if companies_path else _COMPANIES_PATH
        raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        self.registry: Dict[str, Dict] = dict(raw)
        for name in extra_companies or []:
            self.registry.setdefault(name, {"ticker": "", "full_name": name, "aliases": [name]})

        self._alias_map: Dict[str, List[str]] = {}
        self._all_aliases: List[tuple] = []
        for canonical_name, info in self.registry.items():
            names = [canonical_name, info.get("full_name", ""), info.get("ticker", "")] + list(
                info.get("aliases", [])
            )
            seen_local = set()
            for alias in names:
                alias = (alias or "").strip()
                if not alias or alias.casefold() in seen_local:
                    continue
                seen_local.add(alias.casefold())
                self._alias_map.setdefault(alias.casefold(), []).append(canonical_name)
                self._all_aliases.append((alias, canonical_name))

    def known_companies(self) -> List[str]:
        return list(self.registry.keys())

    def resolve(self, raw_company: str) -> CompanyResolution:
        query = (raw_company or "").strip()
        if not query:
            return CompanyResolution(reason="empty_company")

        folded = query.casefold()
        # 1. Exact match on canonical name or alias (if short 2-char prefix, check multi-entity collision)
        if folded in self._alias_map:
            matched = list(dict.fromkeys(self._alias_map[folded]))
            if len(query) <= 2:
                for canonical_name in self.registry:
                    if folded in canonical_name.casefold() and canonical_name not in matched:
                        matched.append(canonical_name)
            if len(matched) == 1:
                return CompanyResolution(
                    company=matched[0], found_in_registry=True, reason="exact_alias_match"
                )
            return CompanyResolution(
                candidates=self._candidate_rows(matched),
                ambiguous=True,
                found_in_registry=True,
                reason="ambiguous_alias",
            )

        # 2. 6-digit stock ticker match
        ticker_match = _TICKER.search(query)
        if ticker_match:
            code = ticker_match.group(1)
            matched = []
            for alias, canonical_name in self._all_aliases:
                if code == alias or alias.startswith(code + "."):
                    if canonical_name not in matched:
                        matched.append(canonical_name)
            if len(matched) == 1:
                return CompanyResolution(
                    company=matched[0], found_in_registry=True, reason="ticker_match"
                )
            if len(matched) > 1:
                return CompanyResolution(
                    candidates=self._candidate_rows(matched),
                    ambiguous=True,
                    found_in_registry=True,
                    reason="ambiguous_ticker",
                )

        # 3. Substring containment (e.g. "查一下宁德时代新能源" or short prefix hitting multiple)
        substring_hits = []
        for alias, canonical_name in self._all_aliases:
            if len(alias) >= 2 and (alias.casefold() in folded or folded in alias.casefold()):
                if canonical_name not in substring_hits:
                    substring_hits.append(canonical_name)
        if len(substring_hits) == 1:
            return CompanyResolution(
                company=substring_hits[0], found_in_registry=True, reason="substring_alias_match"
            )
        if len(substring_hits) > 1:
            return CompanyResolution(
                candidates=self._candidate_rows(substring_hits),
                ambiguous=True,
                found_in_registry=True,
                reason="ambiguous_substring",
            )

        # 4. Typo-tolerant edit distance <= 1 (for short names) or <= 2 (for longer names)
        fuzzy_hits = []
        for alias, canonical_name in self._all_aliases:
            if len(alias) < 2:
                continue
            cap = 1 if min(len(query), len(alias)) <= 4 else 2
            dist = _edit_distance(folded, alias.casefold(), cap=cap)
            if dist <= cap:
                fuzzy_hits.append((dist, canonical_name))
        if fuzzy_hits:
            best = min(d for d, _ in fuzzy_hits)
            best_companies = list(dict.fromkeys(c for d, c in fuzzy_hits if d == best))
            if len(best_companies) == 1:
                return CompanyResolution(
                    company=best_companies[0],
                    found_in_registry=True,
                    reason=f"fuzzy_match(d={best})",
                )
            return CompanyResolution(
                candidates=self._candidate_rows(best_companies),
                ambiguous=True,
                found_in_registry=True,
                reason="ambiguous_fuzzy",
            )

        # 5. Open-world company not in local registry (e.g. needs web fallback)
        return CompanyResolution(company=query, found_in_registry=False, reason="unregistered_entity")

    def _candidate_rows(self, names: List[str]) -> List[Dict[str, str]]:
        rows = []
        for name in names:
            info = self.registry.get(name, {})
            rows.append(
                {
                    "name": name,
                    "ticker": info.get("ticker", ""),
                    "full_name": info.get("full_name", name),
                }
            )
        return rows
