#!/bin/bash
# Rampage - Managed Server Mode (Full Workload)
# Like run_managed.sh but enables ALL SQL types (DML + DDL + complex queries).
# This generates more diverse internal states and is more likely to trigger bugs.
#
# Usage:
#   ./run_managed_full.sh /path/to/mysqld [extra rampage options...]

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
MYSQLD="${1:?Usage: $0 /path/to/mysqld [extra options...]}"
shift

if [ ! -x "$MYSQLD" ]; then
    echo "ERROR: mysqld not found or not executable: $MYSQLD"
    exit 1
fi

ulimit -c unlimited 2>/dev/null || true

exec python3 -m rampage \
    --mysqld "$MYSQLD" \
    --tables 250 --records 1000 --exact-initial-records \
    --threads 16 --seconds 300 --steps 10 \
    --seed 897319123 \
    --trx-size 5 --trx-prb-k 1000 --commit-ratio 100 \
    --post-recovery-seconds 100 \
    --crash-during-recovery 5 \
    --kill-after 100 \
    --general-log \
    "$@"
