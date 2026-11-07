"""Explicit local credential loading. Never log file contents or secrets."""
import json
import os
import re
from pathlib import Path


def load_credentials(path):
    raw = Path(path).read_text(encoding="utf-8").strip()
    base, key = None, None
    try:
        values = json.loads(raw)
    except ValueError:
        values = {}
    if isinstance(values, dict):
        base = values.get("base_url") or values.get("api_base")
        key = values.get("api_key") or values.get("apikey")
    lines = [line.strip().strip('"\'') for line in raw.splitlines() if line.strip()]
    if not base:
        urls = re.findall(r"https://[^\s\"'<>]+", raw)
        if len(urls) == 1:
            base = urls[0].rstrip(",;，；")
    if not key:
        for index, line in enumerate(lines):
            match = re.match(r"(?i)^(?:api[\s_-]*key|apikey|密钥)\s*[:=：]?\s*(.*)$", line)
            if match:
                key = match.group(1).strip().strip('"\'')
                if not key and index + 1 < len(lines):
                    key = lines[index + 1]
                break
    if not base or not key or any(ch.isspace() for ch in key):
        raise ValueError("credentials format not recognized; use JSON with base_url and api_key (values are never printed)")
    base = base.rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[:-len("/chat/completions")]
    os.environ["FINLENS_API_BASE"] = base
    os.environ["FINLENS_API_KEY"] = key
    # The user may keep a second search-provider key on the final non-empty
    # line. It is read separately and never used as the model credential.
    last_line = next((line.strip().strip("\"'") for line in reversed(raw.splitlines())
                      if line.strip()), "")
    # Only accept a bare final token as the optional search key. A regular
    # model-only JSON/key-value file must never be mistaken for a Bocha key.
    if (len(last_line) >= 24 and last_line != key and not any(ch.isspace() for ch in last_line)
            and "=" not in last_line and not last_line.startswith(("{", "[", "https://"))):
        os.environ["FINLENS_SEARCH_KEY"] = last_line

