"""Explicit local credential loading. Never log file contents or secrets."""
import json
import os
import re
from pathlib import Path
from typing import Optional


DEFAULT_CREDENTIAL_CANDIDATES = (
    Path(__file__).resolve().parent.parent / "api_key.txt",
)


def resolve_credential_path(path: Optional[Path] = None) -> Path:
    if path is not None and Path(path).is_file():
        return Path(path)
    for candidate in DEFAULT_CREDENTIAL_CANDIDATES:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "api_key.txt not found in project root; copy api_key.example.json "
        "or set FINLENS_API_BASE and FINLENS_API_KEY"
    )


def load_credentials(path: Optional[Path] = None) -> Path:
    resolved = resolve_credential_path(path)
    raw = resolved.read_text(encoding="utf-8").strip()
    base, key, search_key = None, None, None
    try:
        values = json.loads(raw)
    except ValueError:
        values = {}
    if isinstance(values, dict):
        base = values.get("base_url") or values.get("api_base")
        key = values.get("api_key") or values.get("apikey")
        search_key = values.get("search_key") or values.get("finlens_search_key")
    lines = [line.strip().strip("\"'") for line in raw.splitlines() if line.strip()]
    if not base:
        urls = re.findall(r"https://[^\s\"'<>]+", raw)
        if len(urls) == 1:
            base = urls[0].rstrip(",;，；")
    if not key:
        for index, line in enumerate(lines):
            match = re.match(r"(?i)^(?:api[\s_-]*key|apikey|密钥)\s*[:=：]?\s*(.*)$", line)
            if match:
                key = match.group(1).strip().strip("\"'")
                if not key and index + 1 < len(lines):
                    key = lines[index + 1]
                break
    if not base or not key or any(ch.isspace() for ch in key):
        raise ValueError("credentials format not recognized; use JSON with base_url and api_key")
    base = base.rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[:-len("/chat/completions")]
    os.environ["FINLENS_API_BASE"] = base
    os.environ["FINLENS_API_KEY"] = key
    if search_key:
        os.environ["FINLENS_SEARCH_KEY"] = str(search_key).strip()
    return resolved
