#!/bin/bash
# Rampage - External Server Mode (Full Workload)
# Like run_external.sh but enables ALL SQL types (DML + DDL + complex queries).
#
# Usage:
#   ./run_external_full.sh [host] [port] [user] [extra rampage options...]

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HOST="${1:-127.0.0.1}"
PORT="${2:-3306}"
USER="${3:-root}"
shift 3 2>/dev/null || true

exec python3 -m rampage \
    --host "$HOST" --port "$PORT" --user "$USER" \
    --tables 250 --records 1000 --exact-initial-records \
    --threads 16 --seconds 300 --steps 10 \
    --seed 897319123 \
    --trx-size 5 --trx-prb-k 1000 --commit-ratio 100 \
    --general-log \
    "$@"
