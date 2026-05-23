#!/usr/bin/env bash
set -euo pipefail

PAIR=${1:-1}
BENCH=${2:-bitgn/pac1-dev}
WORKERS=${3:-2}

# Load .env to get pair tokens
set +u
while IFS='=' read -r key value; do
  [[ -z "$key" || "$key" == \#* ]] && continue
  export "$key"="$value"
done < .env
set -u

case "$PAIR" in
  1)
    export BITGN_API_KEY="$BITGN_API_KEY_1"
    export OPENAI_API_KEY="$OPENAI_API_KEY_1"
    ;;
  2)
    export BITGN_API_KEY="$BITGN_API_KEY_2"
    export OPENAI_API_KEY="$OPENAI_API_KEY_2"
    ;;
  *)
    echo "Usage: $0 <pair:1|2> [bench_id] [workers]"
    echo "  pair     — token pair to use (1 or 2)"
    echo "  bench_id — e.g. bitgn/pac1-dev or bitgn/pac1-prod  (default: bitgn/pac1-dev)"
    echo "  workers  — concurrent tasks (default: 2)"
    exit 1
    ;;
esac

echo "pair=$PAIR bench=$BENCH workers=$WORKERS"
echo "BITGN_API_KEY=${BITGN_API_KEY:0:12}..."
echo "OPENAI_API_KEY=${OPENAI_API_KEY:0:12}..."

export BENCH_ID="$BENCH"
export MAX_CONCURRENT_TASKS="$WORKERS"

exec uv run python -u main.py
