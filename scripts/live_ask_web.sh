#!/usr/bin/env bash
# 真实模型 + 真实联网搜索的一键提问模板。
# 用法：scripts/live_ask_web.sh '你的问题'
# 适合问本地语料里没有的公司；会调用 web_search，抓取原始网页/PDF 后再回答。
# 可选环境变量：
#   FINLENS_SESSION=live-web        多轮演示时复用同一个 session
#   FINLENS_MODEL=...               覆盖模型名
#   FINLENS_SEARCH_PROVIDER=ensemble|bocha|doubao|anysearch
#   FINLENS_DATA=runs/real/corpus.json  仅用于公司别名解析
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "用法: scripts/live_ask_web.sh '你的问题'" >&2
  echo "示例: scripts/live_ask_web.sh '查中芯国际2026年上半年的营业收入和归母净利润'" >&2
  exit 2
fi

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

QUOTED_QUESTION=$(python3 -c 'import shlex, sys; sys.stdout.write(shlex.quote(sys.argv[1]))' "$1")
export FINLENS_COMMAND="scripts/live_ask_web.sh $QUOTED_QUESTION"

exec python3 -m finlens ask "$1" \
  --mode live \
  --credentials api_key.txt \
  --model "${FINLENS_MODEL:-deepseek-v4.1-flash-economy}" \
  --append-v1 \
  --web-only \
  --search-provider "${FINLENS_SEARCH_PROVIDER:-ensemble}" \
  --data "${FINLENS_DATA:-runs/real/corpus.json}" \
  --session "${FINLENS_SESSION:-live-web}" \
  --trace-dir "${FINLENS_TRACE_DIR:-runs/live-web/traces}" \
  --state-dir "${FINLENS_STATE_DIR:-runs/live-web/state}" \
  --max-steps "${FINLENS_MAX_STEPS:-4}" \
  --deadline-seconds "${FINLENS_DEADLINE:-240}" \
  --timeout-seconds "${FINLENS_TIMEOUT:-60}"
