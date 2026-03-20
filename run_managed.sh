#!/bin/bash
# Rampage - Managed Server Mode
# Starts its own mysqld, runs workload, kills, crash recovery, repeat.
#
# Usage:
#   ./run_managed.sh /path/to/mysqld [extra rampage options...]
#
# Example:
#   ./run_managed.sh /bv/myvol1/ag0/debug/install/bin/mysqld
#   ./run_managed.sh /bv/myvol1/ag0/debug/install/bin/mysqld --threads 32 --seconds 600

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
MYSQLD="${1:?Usage: $0 /path/to/mysqld [extra options...]}"
shift

if [ ! -x "$MYSQLD" ]; then
    echo "ERROR: mysqld not found or not executable: $MYSQLD"
    exit 1
fi

# Allow core dumps
ulimit -c unlimited 2>/dev/null || true

exec python3 -m rampage \
    --mysqld "$MYSQLD" \
    --tables 250 --records 1000 --exact-initial-records \
    --threads 16 --seconds 300 --steps 10 \
    --seed 897319123 \
    --insert-row 500 --update-row 300 --update-with-cond 200 \
    --replace-row 200 \
    --update-join 0 --update-subquery 0 \
    --delete-row 0 --delete-join 0 --delete-subquery 0 \
    --select-row 0 --select-all 0 --select-join 0 \
    --select-distinct 0 --select-orderby 0 --select-groupby 0 \
    --select-subquery 0 --select-cte 0 --select-window 0 \
    --select-for-update 0 --select-union 0 --select-multi-join 0 \
    --select-index-hint 0 --select-expr 0 \
    --insert-select 0 --create-like 0 \
    --add-index 0 --drop-index 0 --alter-index-visibility 0 \
    --add-column 0 --drop-column 0 --rename-column 0 \
    --rename-table 0 --alter-engine 0 \
    --truncate 0 --optimize 0 --analyze 0 --check-table 0 \
    --set-session 0 --set-global 0 \
    --trx-size 5 --trx-prb-k 1000 --commit-ratio 100 \
    --post-recovery-seconds 100 \
    --crash-during-recovery 5 \
    --kill-after 100 \
    --general-log \
    "$@"
