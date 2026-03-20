from __future__ import annotations
#!/usr/bin/env python3
"""
Rampage CLI - MySQL stress testing tool.
Database concurrency and crash recovery testing tool for MySQL.

Usage:
  rampage --host 127.0.0.1 --port 3306 --user root --tables 20 --threads 10 --seconds 120
  rampage --socket /tmp/mysql.sock --tables 10 --threads 5 --seconds 60 --no-delete
  rampage --config rampage.conf
"""

import argparse
import json
import logging
import os
import shutil
import random
import signal
import time
import sys
from pathlib import Path

from .driver import StressDriver


def setup_logging(verbose: bool = False, log_file: str = None):
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    handlers = [logging.StreamHandler(sys.stdout)]
    if log_file:
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        handlers.append(logging.FileHandler(log_file))
    logging.basicConfig(level=level, format=fmt, handlers=handlers)


def build_parser() -> argparse.ArgumentParser:
    from . import __version__
    p = argparse.ArgumentParser(
        prog="rampage",
        description=f"Rampage v{__version__} - MySQL concurrency and crash recovery stress testing tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Basic stress test against a running MySQL server
  rampage --host 127.0.0.1 --user root --password secret \\
           --tables 20 --threads 10 --seconds 120

  # Unix socket, no deletes, log all queries
  rampage --socket /tmp/mysql.sock --user root \\
           --tables 10 --threads 5 --seconds 60 \\
           --no-delete --log-all-queries

  # Heavy DDL with INPLACE algorithm only
  rampage --host 127.0.0.1 --user root \\
           --add-column 20 --drop-column 10 \\
           --alter-algorithm INPLACE

  # Partition stress testing
  rampage --host 127.0.0.1 --user root \\
           --partition-types all --max-partitions 16 \\
           --add-drop-partition 10 --tables 20

  # Encryption stress (requires keyring plugin)
  rampage --host 127.0.0.1 --user root \\
           --alter-table-encrypt 20 --rotate-master-key 5 \\
           --encryption-type keyring

  # Use a config file
  rampage --config rampage.conf
""",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    # ── Connection ──
    conn = p.add_argument_group("Connection")
    conn.add_argument("--host", "--address", default="127.0.0.1", help="MySQL host (default: 127.0.0.1)")
    conn.add_argument("--port", type=int, default=3306, help="MySQL port (default: 3306)")
    conn.add_argument("--socket", help="MySQL Unix socket path (overrides host/port)")
    conn.add_argument("--user", default="root", help="MySQL user (default: root)")
    conn.add_argument("--password", default="", help="MySQL password")
    conn.add_argument("--database", default="rampage_db", help="Database name (default: rampage_db)")

    # ── Table structure ──
    tbl = p.add_argument_group("Table Generation")
    tbl.add_argument("--tables", type=int, default=10, help="Number of tables (default: 10)")
    tbl.add_argument("--columns", type=int, default=10, help="Max columns per table (default: 10)")
    tbl.add_argument("--col-types-numeric", type=int, default=None,
                     help="Percentage of columns that are numeric types "
                          "(INT, BIGINT, SMALLINT, TINYINT, MEDIUMINT, FLOAT, DOUBLE, DECIMAL, BOOLEAN, BIT). "
                          "Default: 35")
    tbl.add_argument("--col-types-string", type=int, default=None,
                     help="Percentage of columns that are string types "
                          "(VARCHAR, CHAR, TEXT, MEDIUMTEXT, LONGTEXT, ENUM). "
                          "Default: 30")
    tbl.add_argument("--col-types-temporal", type=int, default=None,
                     help="Percentage of columns that are temporal types "
                          "(DATE, DATETIME, TIMESTAMP, YEAR). "
                          "Default: 20")
    tbl.add_argument("--col-types-binary", type=int, default=None,
                     help="Percentage of columns that are binary types "
                          "(BLOB, MEDIUMBLOB, LONGBLOB). "
                          "Default: 5")
    tbl.add_argument("--col-types-json", type=int, default=None,
                     help="Percentage of columns that are JSON. Default: 5")
    tbl.add_argument("--col-types-spatial", type=int, default=None,
                     help="Percentage of columns that are spatial types "
                          "(POINT, GEOMETRY). Default: 5")
    tbl.add_argument("--indexes", type=int, default=5, help="Max indexes per table (default: 5)")
    tbl.add_argument("--index-columns", type=int, default=10, help="Max columns per index (default: 10)")
    tbl.add_argument("--records", type=int, default=100, help="Initial records per table (default: 100)")
    tbl.add_argument("--exact-initial-records", action="store_true",
                     help="Insert exact --records count (default: approximate)")
    tbl.add_argument("--no-auto-inc", action="store_true", help="Disable auto-increment primary key columns")
    tbl.add_argument("--pk-prob", type=int, default=50,
                     help="Probability (%%) of adding primary key to a table (default: 50)")
    tbl.add_argument("--no-blob", action="store_true", help="Disable BLOB columns")
    tbl.add_argument("--no-virtual", action="store_true", help="Disable generated/virtual columns")
    tbl.add_argument("--no-json", action="store_true", help="Disable JSON columns")
    tbl.add_argument("--no-desc-index", action="store_true", help="Disable DESC index columns")
    tbl.add_argument("--no-column-compression", action="store_true", default=True,
                     help="Disable column compression (default: disabled)")
    tbl.add_argument("--column-compression", action="store_true",
                     help="Enable column compression (requires server support)")
    tbl.add_argument("--no-table-compression", action="store_true", help="Disable table compression")
    tbl.add_argument("--no-encryption", action="store_true", default=True,
                     help="Disable all encryption features (default: disabled)")
    tbl.add_argument("--encryption", action="store_true",
                     help="Enable table/tablespace encryption (requires keyring plugin)")
    tbl.add_argument("--no-tbs", action="store_true", help="Disable general tablespace usage")
    tbl.add_argument("--engine", default="InnoDB",
                     help="Storage engine: InnoDB, MyISAM, MEMORY (default: InnoDB)")
    tbl.add_argument("--row-format", default="DEFAULT",
                     help="Row format: DEFAULT, DYNAMIC, COMPRESSED, REDUNDANT, COMPACT, all (default: DEFAULT)")
    tbl.add_argument("--encryption-type", default="Y/N",
                     help="Encryption type: Y/N or keyring (default: Y/N)")

    # ── Partition ──
    part = p.add_argument_group("Partitioning")
    part.add_argument("--partition-types", help="Comma-separated: HASH,LINEAR_HASH,KEY,LINEAR_KEY,RANGE,RANGE_COLUMNS,LIST,LIST_COLUMNS or 'all'")
    part.add_argument("--max-partitions", type=int, default=25,
                      help="Maximum partitions per table (default: 25)")
    part.add_argument("--partition-probability", type=int, default=100,
                      help="Percentage of tables to partition when --partition-types is set (default: 100)")
    part.add_argument("--no-partition-tables", action="store_true", help="Disable partition tables entirely")
    part.add_argument("--only-partition-tables", action="store_true", help="Only create partition tables")

    # ── Temporary tables ──
    tmp = p.add_argument_group("Temporary Tables")
    tmp.add_argument("--temp-ratio", "--ratio-normal-temp", type=int, default=0,
                     help="Ratio of normal to temporary tables (e.g. 10 = 1 in 10 are temp, default: 0 = none)")
    tmp.add_argument("--no-temp-tables", action="store_true", help="Disable temporary tables")
    tmp.add_argument("--only-temp-tables", action="store_true", help="Only create temporary tables")

    # ── Tablespace ──
    tbs = p.add_argument_group("Tablespace")
    tbs.add_argument("--tbs-count", type=int, default=0,
                     help="Number of general tablespaces to create (default: 0)")
    tbs.add_argument("--undo-tbs-count", type=int, default=3,
                     help="Number of default undo tablespaces (default: 3)")

    # ── Workload ──
    wl = p.add_argument_group("Workload")
    wl.add_argument("--mode", choices=["all", "dml", "acl", "select-only", "dml-acl"],
                    default="all",
                    help="Workload mode: all (default), dml (DML/DDL only, no user mgmt), "
                         "acl (CREATE/ALTER/DROP USER, GRANT, REVOKE only), "
                         "select-only (read-only), dml-acl (both DML and ACL)")
    wl.add_argument("--threads", type=int, default=4, help="Worker threads (default: 4)")
    wl.add_argument("--seconds", type=int, default=60, help="Duration per step in seconds (default: 60)")
    wl.add_argument("--steps", type=int, default=3, help="Number of steps (default: 3)")
    wl.add_argument("--start-step", type=int, default=1,
                     help="Skip to this step (fast-forward setup, replay variables for steps 1..N-1)")
    wl.add_argument("--only-step", type=int, default=None,
                     help="Run ONLY this step number (fast-forward prior steps without workload)")
    wl.add_argument("--till-step", type=int, default=None,
                     help="Run all steps normally from 1 up to and including this step, then stop")
    wl.add_argument("--post-recovery-seconds", type=int, default=0,
                     help="After crash recovery, run workload for this many seconds then kill again "
                          "(0 = disabled). Tests crash-after-recovery stability.")
    wl.add_argument("--crash-during-recovery", type=int, default=0,
                     help="In N out of total steps, kill mysqld DURING crash recovery instead of "
                          "waiting for it to complete. Tests recovery-of-recovery. (0 = disabled)")
    wl.add_argument("--kill-after", type=int, default=0,
                     help="In managed mode, kill mysqld after this many seconds of workload "
                          "(0 = kill after full --seconds duration). Workload threads keep running "
                          "for --seconds total; the kill happens mid-workload at --kill-after.")
    wl.add_argument("--no-kill", action="store_true", default=False,
                     help="In managed mode, never intentionally kill mysqld. Rampage owns the "
                          "server lifecycle (starts it, monitors it, collects crash reports) but "
                          "runs the workload continuously without any kill/restart cycle. "
                          "Any crash is a genuine query-induced bug. Ideal for verifying that "
                          "SELECTs, DML, or nested function queries do not crash the server. "
                          "Use --steps to control how many continuous workload rounds to run. "
                          "Implies --kill-after is ignored.")
    wl.add_argument("--seed", type=str, default=None,
                     help="Random seed for reproducibility. Use an integer for deterministic runs, "
                          "or 'random' for auto-generated seed (default: random)")
    wl.add_argument("--queries-per-thread", type=int, default=0,
                    help="Max queries per thread (0 = unlimited, use --seconds)")
    wl.add_argument("--prepare", action="store_true",
                    help="Create tables and insert initial records, then exit")
    wl.add_argument("--test-connection", action="store_true",
                    help="Test connection to server and exit")
    wl.add_argument("--jlddl", action="store_true",
                    help="Load DDL (create tables) and exit without running workload")

    # ── SQL probabilities (higher = more likely relative to others) ──
    sql = p.add_argument_group("SQL Probabilities (relative weights)")
    # DML
    sql.add_argument("--insert-row", type=int, default=None, help="INSERT weight (default: 100)")
    sql.add_argument("--update-row", type=int, default=None, help="UPDATE weight (default: 50)")
    sql.add_argument("--update-with-cond", type=int, default=None, help="UPDATE with WHERE weight (default: 30)")
    sql.add_argument("--delete-row", type=int, default=None, help="DELETE weight (default: 10)")
    sql.add_argument("--delete-with-cond", type=int, default=None, help="DELETE with WHERE (no LIMIT) weight (default: 0)")
    sql.add_argument("--delete-all-row", type=int, default=None, help="DELETE all rows weight (default: 0)")
    sql.add_argument("--select-row", "--select-single-row", type=int, default=None,
                     help="SELECT weight (default: 50)")
    sql.add_argument("--select-all", "--select-all-row", type=int, default=None,
                     help="SELECT * weight (default: 10)")
    sql.add_argument("--replace-row", type=int, default=None, help="REPLACE weight (default: 10)")
    sql.add_argument("--select-join", type=int, default=None, help="SELECT JOIN weight (default: 5)")
    sql.add_argument("--insert-select", type=int, default=None, help="INSERT...SELECT weight (default: 5)")
    # Advanced SELECT
    sql.add_argument("--select-distinct", type=int, default=None, help="SELECT DISTINCT weight (default: 3)")
    sql.add_argument("--select-orderby", type=int, default=None, help="SELECT ... ORDER BY weight (default: 5)")
    sql.add_argument("--select-groupby", type=int, default=None, help="SELECT ... GROUP BY/HAVING weight (default: 5)")
    sql.add_argument("--select-subquery", type=int, default=None, help="SELECT with subquery (IN/EXISTS/ANY/ALL) weight (default: 5)")
    sql.add_argument("--select-derived", type=int, default=None, help="SELECT from derived table weight (default: 2)")
    sql.add_argument("--select-union", type=int, default=None, help="UNION/INTERSECT/EXCEPT weight (default: 3)")
    sql.add_argument("--select-cte", type=int, default=None, help="WITH CTE / recursive CTE weight (default: 3)")
    sql.add_argument("--select-window", type=int, default=None, help="Window functions (ROW_NUMBER, RANK, etc.) weight (default: 3)")
    sql.add_argument("--select-for-update", type=int, default=None, help="SELECT ... FOR UPDATE/SHARE weight (default: 3)")
    sql.add_argument("--select-expr", type=int, default=None, help="SELECT with CASE/IF/expressions weight (default: 3)")
    sql.add_argument("--select-nested-func", type=int, default=None,
                     help="SELECT with deeply-nested MySQL function calls weight (default: 3). "
                          "Generates expressions like ABS(FLOOR(LENGTH(UPPER(...)))) covering "
                          "string, numeric, and date/time functions. See --nested-func-depth.")
    sql.add_argument("--nested-func-depth", type=int, default=None, metavar="N",
                     help="Maximum nesting depth for --select-nested-func (default: 3). "
                          "Depth 1 = single function, depth 5 = five levels deep, e.g. "
                          "ABS(FLOOR(LENGTH(UPPER(TRIM(...))))). Higher values stress the "
                          "MySQL expression evaluator and optimizer more aggressively.")
    sql.add_argument("--select-multi-join", type=int, default=None, help="Multi-table/self/cross/natural JOIN weight (default: 3)")
    sql.add_argument("--select-index-hint", type=int, default=None, help="SELECT with USE/FORCE/IGNORE INDEX weight (default: 2)")
    # Multi-table UPDATE/DELETE
    sql.add_argument("--update-join", type=int, default=None, help="Multi-table UPDATE JOIN weight (default: 5)")
    sql.add_argument("--update-subquery", type=int, default=None, help="UPDATE with subquery weight (default: 3)")
    sql.add_argument("--delete-join", type=int, default=None, help="Multi-table DELETE JOIN weight (default: 3)")
    sql.add_argument("--delete-subquery", type=int, default=None, help="DELETE with subquery weight (default: 2)")
    # Disable groups
    sql.add_argument("--no-delete", action="store_true", help="Disable all DELETE statements")
    sql.add_argument("--no-insert", action="store_true", help="Disable all INSERT statements")
    sql.add_argument("--no-select", action="store_true", help="Disable all SELECT statements")
    sql.add_argument("--no-update", action="store_true", help="Disable all UPDATE statements")
    sql.add_argument("--no-ddl", action="store_true", help="Disable all DDL statements")
    # DDL - table
    sql.add_argument("--truncate", type=int, default=None, help="TRUNCATE weight (default: 2)")
    sql.add_argument("--optimize", type=int, default=None, help="OPTIMIZE weight (default: 1)")
    sql.add_argument("--analyze", type=int, default=None, help="ANALYZE weight (default: 1)")
    sql.add_argument("--check-table", type=int, default=None, help="CHECK TABLE weight (default: 1)")
    sql.add_argument("--check-preload", type=int, default=0,
                     help="CHECK TABLE before workload starts (default: 0 = off)")
    sql.add_argument("--recreate-table", type=int, default=None, help="DROP + recreate table weight (default: 0)")
    # DDL - index
    sql.add_argument("--add-index", type=int, default=None, help="ADD INDEX weight (default: 5)")
    sql.add_argument("--drop-index", type=int, default=None, help="DROP INDEX weight (default: 5)")
    sql.add_argument("--rename-index", type=int, default=None, help="RENAME INDEX weight (default: 0)")
    sql.add_argument("--alter-index-visibility", type=int, default=None, help="ALTER INDEX VISIBLE/INVISIBLE weight (default: 2)")
    # DDL - column
    sql.add_argument("--add-column", type=int, default=None, help="ADD COLUMN weight (default: 3)")
    sql.add_argument("--drop-column", type=int, default=None, help="DROP COLUMN weight (default: 2)")
    sql.add_argument("--rename-column", type=int, default=None, help="RENAME COLUMN weight (default: 1)")
    sql.add_argument("--modify-column", type=int, default=None, help="MODIFY COLUMN weight (default: 0)")
    # DDL - table-level
    sql.add_argument("--rename-table", type=int, default=None, help="RENAME TABLE weight (default: 0)")
    sql.add_argument("--alter-engine", type=int, default=None, help="ALTER ENGINE weight (default: 0)")
    sql.add_argument("--create-like", type=int, default=None, help="CREATE LIKE weight (default: 1)")
    # DDL - partition
    sql.add_argument("--add-drop-partition", type=int, default=None,
                     help="ADD/DROP PARTITION weight (default: 0)")
    # DDL - encryption & compression
    sql.add_argument("--alter-table-encrypt", type=int, default=None,
                     help="ALTER TABLE ENCRYPTION weight (default: 0)")
    sql.add_argument("--alter-table-compress", type=int, default=None,
                     help="ALTER TABLE COMPRESSION weight (default: 0)")
    sql.add_argument("--alt-discard-tbs", type=int, default=None,
                     help="ALTER TABLE DISCARD TABLESPACE weight (default: 0)")
    sql.add_argument("--alt-tbs-enc", type=int, default=None,
                     help="ALTER TABLESPACE ENCRYPTION weight (default: 0)")
    sql.add_argument("--alt-tbs-rename", type=int, default=None,
                     help="ALTER TABLESPACE RENAME weight (default: 0)")
    sql.add_argument("--alt-db-enc", type=int, default=None,
                     help="ALTER DATABASE ENCRYPTION weight (default: 0)")
    sql.add_argument("--alter-redo-log", type=int, default=None,
                     help="ALTER INSTANCE ENABLE/DISABLE REDO LOG weight (default: 0)")
    sql.add_argument("--rotate-master-key", type=int, default=None,
                     help="ROTATE INNODB MASTER KEY weight (default: 0)")
    sql.add_argument("--rotate-redo-log-key", type=int, default=None,
                     help="ROTATE INNODB REDO LOG KEY weight (default: 0)")
    sql.add_argument("--undo-tbs-sql", type=int, default=None,
                     help="CREATE/ALTER/DROP UNDO TABLESPACE weight (default: 0)")
    # DDL algorithm/lock
    sql.add_argument("--alter-algorithm", default="all",
                     help="ALTER TABLE ALGORITHM: INPLACE, COPY, DEFAULT, INSTANT, all (default: all)")
    sql.add_argument("--alter-lock", default="all",
                     help="ALTER TABLE LOCK: NONE, SHARED, EXCLUSIVE, DEFAULT, all (default: all)")
    # SET
    sql.add_argument("--set-global", type=int, default=None, help="SET GLOBAL weight (default: 2)")
    sql.add_argument("--set-session", "--set-variable", type=int, default=None,
                     help="SET SESSION weight (default: 5)")
    # User management
    sql.add_argument("--create-user", type=int, default=None,
                     help="CREATE USER weight (default: 0)")
    sql.add_argument("--alter-user", type=int, default=None,
                     help="ALTER USER weight (default: 0)")
    sql.add_argument("--drop-user", type=int, default=None,
                     help="DROP USER weight (default: 0)")
    sql.add_argument("--grant-user", type=int, default=None,
                     help="GRANT privileges weight (default: 0)")
    sql.add_argument("--revoke-user", type=int, default=None,
                     help="REVOKE privileges weight (default: 0)")
    sql.add_argument("--grant-db-count", type=int, default=None,
                     help="Number of sample databases to create for GRANT/REVOKE testing (default: 0)")
    sql.add_argument("--grant-tables-per-db", type=int, default=20,
                     help="Tables per grant database (default: 20)")
    sql.add_argument("--grant-rows-per-table", type=int, default=100,
                     help="Rows per table in grant databases (default: 100)")
    sql.add_argument("--user-threads", type=int, default=None,
                     help="Dedicated threads for user/privilege operations (default: auto = 25%% of --threads)")

    # ── Transaction control ──
    tx = p.add_argument_group("Transactions")
    tx.add_argument("--commit-ratio", "--commit-rollback-ratio", type=int, default=5,
                    help="Commit-to-rollback ratio (default: 5, i.e. 5 commits per 1 rollback; 0=all rollback)")
    tx.add_argument("--savepoint", "--savepoint-prb-k", type=int, default=10,
                    help="Probability (1-100) of using savepoint in transaction (default: 10)")
    tx.add_argument("--trx-prb-k", type=int, default=10,
                    help="Probability (out of 1000) of combining SQL into single transaction (default: 10)")
    tx.add_argument("--trx-size", type=int, default=100,
                    help="Average number of SQLs per transaction (default: 100)")

    # ── Logging ──
    lg = p.add_argument_group("Logging")
    lg.add_argument("--logdir", help="Log directory (default: <workdir>/logs)")
    lg.add_argument("--workdir", default="/tmp/rampage", help="Working directory (default: /tmp/rampage)")
    lg.add_argument("--log-all-queries", action="store_true", help="Log all queries per thread")
    lg.add_argument("--log-failed-queries", action="store_true", default=True,
                    help="Log failed queries per thread (default: True)")
    lg.add_argument("--log-succeeded-queries", action="store_true",
                    help="Log succeeded queries per thread")
    lg.add_argument("--log-query-duration", action="store_true", help="Log query duration in milliseconds")
    lg.add_argument("--log-query-numbers", action="store_true", help="Write query numbers to logs")
    lg.add_argument("--log-query-statistics", action="store_true", help="Extended query result output")
    lg.add_argument("--log-client-output", action="store_true", help="Log query output to separate file")
    lg.add_argument("--general-log", action="store_true", default=False,
                    help="Enable MySQL general log during workload for crash reproduction")
    lg.add_argument("--metadata-path", help="Path to save/load metadata file")
    lg.add_argument("--verbose", action="store_true", help="Verbose output")
    lg.add_argument("--no-shuffle", action="store_true", help="Execute SQL sequentially instead of randomly")

    # ── Server management (optional - for managed mysqld mode) ──
    srv = p.add_argument_group("Server Management (optional)")
    srv.add_argument("--mysqld", help="Path to mysqld binary (enables managed mode)")
    srv.add_argument("--datadir", help="MySQL data directory")
    srv.add_argument("--error-log", help="Path to MySQL error log file")
    srv.add_argument("--server-option", action="append", dest="server_options",
                     help="Raw mysqld options (repeatable, e.g. --server-option='--skip-grant-tables')")
    srv.add_argument("--mysqld-opt", action="append", dest="mysqld_opts",
                     help="mysqld server variables as var=value (repeatable). "
                          "Automatically prefixed with '--'. "
                          "Examples: --mysqld-opt innodb-buffer-pool-size=128M "
                          "--mysqld-opt innodb-log-file-size=48M "
                          "--mysqld-opt innodb-redo-log-capacity=100M "
                          "--mysqld-opt innodb-page-size=16k "
                          "--mysqld-opt log-bin=mysql-bin "
                          "--mysqld-opt max-connections=200")
    srv.add_argument("--step", type=int, help="Current step number (for driver script integration)")
    srv.add_argument("--mso", action="append", dest="mso_options",
                     help="Server options to SET during load: n:option=v1=v2 (repeatable)")
    srv.add_argument("--sof", help="Server options file for SET GLOBAL/SESSION during load")

    # ── Read Replica monitoring ──
    rr = p.add_argument_group("Read Replica Monitoring",
         "Monitor a read replica for crashes during stress testing. "
         "If the replica crashes, rampage stops, creates a bug report, and preserves state.")
    rr.add_argument("--rr-host", default=None,
                    help="Read replica host (default: same as --host)")
    rr.add_argument("--rr-port", type=int, default=None,
                    help="Read replica port number")
    rr.add_argument("--rr-socket", default=None,
                    help="Read replica Unix socket file")
    rr.add_argument("--rr-user", default=None,
                    help="Read replica user (default: same as --user)")
    rr.add_argument("--rr-password", default=None,
                    help="Read replica password (default: same as --password)")
    rr.add_argument("--rr-datadir", default=None,
                    help="Read replica datadir (for preserving crashed state)")
    rr.add_argument("--rr-error-log", default=None,
                    help="Read replica error log path")
    rr.add_argument("--rr-check-interval", type=int, default=5,
                    help="Seconds between replica health checks (default: 5)")
    rr.add_argument("--rr-stop-on-crash", action="store_true", default=True,
                    help="Stop rampage if replica crashes (default: True)")
    rr.add_argument("--rr-continue-on-crash", action="store_true", default=False,
                    help="Continue running even if replica crashes (just log and report)")

    # ── Grammar / pquery mode ──
    gr = p.add_argument_group("Grammar (pquery mode)")
    gr.add_argument("--infile", help="SQL grammar file (pquery mode)")
    gr.add_argument("--grammar-sql", type=int, default=0,
                    help="Weight for grammar SQL execution (default: 0)")
    gr.add_argument("--grammar-file", default="grammar.sql",
                    help="File for grammar SQL (default: grammar.sql)")
    gr.add_argument("--pquery", action="store_true",
                    help="Run in pquery 2.0 mode (execute from --infile)")

    # ── Config file ──
    p.add_argument("--config", "--config-file", help="Config file in JSON format")

    return p


def args_to_config(args) -> dict:
    """Convert argparse Namespace to config dict."""
    config = {}
    for key, val in vars(args).items():
        if val is not None:
            config[key.replace("-", "_")] = val

    # Handle partition types
    if config.get("partition_types"):
        pt = config["partition_types"]
        if pt.lower() == "all":
            config["partition_types"] = [
                "HASH", "LINEAR_HASH", "KEY", "LINEAR_KEY",
                "RANGE", "RANGE_COLUMNS", "LIST", "LIST_COLUMNS",
            ]
        else:
            config["partition_types"] = [x.strip().upper().replace("-", "_").replace(" ", "_")
                                         for x in pt.split(",")]

    if config.get("no_partition_tables"):
        config["partition_types"] = None

    # Merge --mysqld-opt values into server_options
    # --mysqld-opt var=value  →  --var=value appended to server_options
    mysqld_opts = config.pop("mysqld_opts", None)
    if mysqld_opts:
        if "server_options" not in config or config["server_options"] is None:
            config["server_options"] = []
        for opt in mysqld_opts:
            opt = opt.strip()
            # Add -- prefix if not already present
            if not opt.startswith("--"):
                opt = f"--{opt}"
            config["server_options"].append(opt)

    # Handle disable flags
    if config.get("no_delete"):
        config["delete_row"] = 0
        config["delete_with_cond"] = 0
        config["delete_all_row"] = 0
    if config.get("no_insert"):
        config["insert_row"] = 0
        config["replace_row"] = 0
        config["insert_select"] = 0
    if config.get("no_select"):
        config["select_row"] = 0
        config["select_all"] = 0
        config["select_join"] = 0
    if config.get("no_update"):
        config["update_row"] = 0
        config["update_with_cond"] = 0
    if config.get("no_ddl"):
        for ddl_key in ["truncate", "optimize", "analyze", "check_table", "recreate_table",
                        "add_index", "drop_index", "rename_index",
                        "add_column", "drop_column", "rename_column", "modify_column",
                        "rename_table", "alter_engine", "create_like", "add_drop_partition",
                        "alter_table_encrypt", "alter_table_compress", "alt_discard_tbs",
                        "alt_tbs_enc", "alt_tbs_rename", "alt_db_enc",
                        "alter_redo_log", "rotate_master_key", "rotate_redo_log_key",
                        "undo_tbs_sql"]:
            config[ddl_key] = 0

    if config.get("no_temp_tables"):
        config["temp_ratio"] = 0

    # --column-compression overrides --no-column-compression
    if config.get("column_compression"):
        config["no_column_compression"] = False

    # --encryption overrides --no-encryption
    if config.get("encryption"):
        config["no_encryption"] = False

    # Build column type distribution
    # Defaults: string/temporal/numeric heavy — good for stress testing
    ct_numeric = config.pop("col_types_numeric", None)
    ct_string = config.pop("col_types_string", None)
    ct_temporal = config.pop("col_types_temporal", None)
    ct_binary = config.pop("col_types_binary", None)
    ct_json = config.pop("col_types_json", None)
    ct_spatial = config.pop("col_types_spatial", None)

    # If any specified, use them; fill unspecified with 0
    if any(v is not None for v in [ct_numeric, ct_string, ct_temporal, ct_binary, ct_json, ct_spatial]):
        col_type_dist = {
            "numeric": ct_numeric or 0,
            "string": ct_string or 0,
            "temporal": ct_temporal or 0,
            "binary": ct_binary or 0,
            "json": ct_json or 0,
            "spatial": ct_spatial or 0,
        }
        total = sum(col_type_dist.values())
        if total == 0:
            col_type_dist = None  # all zero = use defaults
        elif total != 100:
            # Normalize to 100% (proportional scaling)
            for k in col_type_dist:
                col_type_dist[k] = round(col_type_dist[k] * 100 / total)
    else:
        # Defaults: string/temporal/numeric heavy
        col_type_dist = None  # None = use built-in defaults

    config["col_type_distribution"] = col_type_dist

    if config.get("only_temp_tables"):
        config["temp_ratio"] = 1  # All tables are temp

    # Handle --mode
    mode = config.get("mode", "all")

    # Standard DML/DDL defaults (applied only if user didn't set AND mode doesn't override)
    DML_DEFAULTS = {
        "insert_row": 100, "update_row": 50, "update_with_cond": 30,
        "delete_row": 10, "delete_with_cond": 0, "delete_all_row": 0,
        "select_row": 50, "select_all": 10, "replace_row": 10,
        "select_join": 5, "insert_select": 5,
        # Advanced SELECT
        "select_distinct": 3, "select_orderby": 5, "select_groupby": 5,
        "select_subquery": 5, "select_derived": 2, "select_union": 3,
        "select_cte": 3, "select_window": 3, "select_for_update": 3,
        "select_expr": 3, "select_nested_func": 3, "select_multi_join": 3, "select_index_hint": 2,
        # Multi-table UPDATE/DELETE
        "update_join": 5, "update_subquery": 3,
        "delete_join": 3, "delete_subquery": 2,
        # DDL
        "truncate": 2, "optimize": 1, "analyze": 1, "check_table": 1,
        "recreate_table": 0,
        "add_index": 5, "drop_index": 5, "rename_index": 0,
        "alter_index_visibility": 2,
        "add_column": 3, "drop_column": 2, "rename_column": 1, "modify_column": 0,
        "rename_table": 0, "alter_engine": 0, "create_like": 1,
        "add_drop_partition": 0,
        "alter_table_encrypt": 0, "alter_table_compress": 0,
        "alt_discard_tbs": 0, "alt_tbs_enc": 0, "alt_tbs_rename": 0,
        "alt_db_enc": 0, "alter_redo_log": 0, "rotate_master_key": 0,
        "rotate_redo_log_key": 0, "undo_tbs_sql": 0,
        "set_global": 2, "set_session": 5,
    }
    # All DML/DDL keys
    DML_DDL_KEYS = list(DML_DEFAULTS.keys())
    ACL_KEYS = ["create_user", "alter_user", "drop_user", "grant_user", "revoke_user"]

    # Check what the user explicitly set (present in config = explicitly passed)
    user_set_any_dml = any(k in config for k in DML_DDL_KEYS)
    user_set_any_acl = any(config.get(k, 0) > 0 for k in ACL_KEYS)

    if mode == "dml":
        for k in ACL_KEYS:
            config[k] = 0
        config["grant_db_count"] = 0
        # Apply DML defaults for anything user didn't explicitly set
        for k, v in DML_DEFAULTS.items():
            if k not in config:
                config[k] = v

    elif mode == "acl":
        # Zero out all DML/DDL
        for k in DML_DDL_KEYS:
            config[k] = 0
        config["_skip_rampage_db"] = True
        # Set ACL defaults if none specified
        if not any(config.get(k, 0) > 0 for k in ACL_KEYS):
            config["create_user"] = 20
            config["alter_user"] = 15
            config["drop_user"] = 5
            config["grant_user"] = 25
            config["revoke_user"] = 15
        if config.get("grant_db_count", 0) == 0:
            config["grant_db_count"] = 20

    elif mode == "select-only":
        for k in DML_DDL_KEYS + ACL_KEYS:
            config[k] = 0
        config["grant_db_count"] = 0
        config["select_row"] = 50
        config["select_all"] = 10
        config["select_join"] = 5

    elif mode == "dml-acl":
        # Apply DML defaults for anything user didn't explicitly set
        for k, v in DML_DEFAULTS.items():
            if k not in config:
                config[k] = v
        if not any(config.get(k, 0) > 0 for k in ACL_KEYS):
            config["create_user"] = 15
            config["alter_user"] = 10
            config["drop_user"] = 3
            config["grant_user"] = 20
            config["revoke_user"] = 12
        if config.get("grant_db_count", 0) == 0:
            config["grant_db_count"] = 20

    elif mode == "all":
        # Auto-detect: if user only specified ACL weights, treat as acl mode
        if user_set_any_acl and not user_set_any_dml:
            config["mode"] = "acl"
            for k in DML_DDL_KEYS:
                config[k] = 0
            config["_skip_rampage_db"] = True
            if config.get("grant_db_count", 0) == 0:
                config["grant_db_count"] = 20
        else:
            # Apply DML defaults for anything user didn't explicitly set
            for k, v in DML_DEFAULTS.items():
                if k not in config:
                    config[k] = v

    # Handle --only-step (fast-forward to step N, run only that step)
    if config.get("only_step"):
        only = config["only_step"]
        config["start_step"] = only
        config["steps"] = only

    # Handle --till-step (run all steps 1..N normally, then stop)
    if config.get("till_step"):
        config["steps"] = config["till_step"]
        config["start_step"] = 1  # run from beginning

    # Ensure start_step defaults
    config.setdefault("start_step", 1)

    return config


def load_config_file(path: str) -> dict:
    """Load configuration from JSON file."""
    with open(path) as f:
        return json.load(f)


def main():
    parser = build_parser()
    args = parser.parse_args()

    # Load config file if specified, then override with CLI args
    if args.config:
        config = load_config_file(args.config)
        cli_config = args_to_config(args)
        for k, v in cli_config.items():
            if k != "config":
                config[k] = v
    else:
        config = args_to_config(args)

    # Setup logging
    setup_logging(
        verbose=config.get("verbose", False),
        log_file=os.path.join(config.get("workdir", "/tmp/rampage"), "rampage.log"),
    )

    logger = logging.getLogger("rampage")

    from . import __version__
    logger.info(f"Rampage v{__version__} starting")

    # Set random seed
    seed_val = config.get("seed")
    if seed_val is not None:
        if isinstance(seed_val, str):
            if seed_val.lower() in ("random", "auto", ""):
                config.pop("seed", None)  # Let driver auto-generate
            else:
                try:
                    config["seed"] = int(seed_val)
                    random.seed(config["seed"])
                except ValueError:
                    logger.warning(f"Invalid seed value '{seed_val}', using random seed")
                    config.pop("seed", None)
        else:
            random.seed(seed_val)

    # --test-connection: verify connection and exit
    if config.get("test_connection"):
        import mysql.connector
        conn_cfg = {"host": config.get("host", "127.0.0.1"),
                    "port": config.get("port", 3306),
                    "user": config.get("user", "root"),
                    "password": config.get("password", "")}
        if config.get("socket"):
            conn_cfg = {"unix_socket": config["socket"],
                        "user": config.get("user", "root"),
                        "password": config.get("password", "")}
        try:
            conn = mysql.connector.connect(**conn_cfg)
            cur = conn.cursor()
            cur.execute("SELECT VERSION()")
            version = cur.fetchone()[0]
            conn.close()
            logger.info(f"Connection successful. Server version: {version}")
            sys.exit(0)
        except Exception as e:
            logger.error(f"Connection failed: {e}")
            sys.exit(1)

    # Run
    driver = None
    try:
        driver = StressDriver(config)

        if config.get("prepare") or config.get("jlddl"):
            driver.prepare_only()
            sys.exit(0)

        results = driver.run()

        if results.get("total_bugs", 0) > 0:
            sys.exit(1)
        sys.exit(0)

    except KeyboardInterrupt:
        lg = logging.getLogger("rampage")
        lg.warning("\n" + "=" * 60)
        lg.warning("  INTERRUPTED by user (Ctrl+C)")
        lg.warning("=" * 60)

        # Figure out what step we were on
        current_step = 0
        seed = config.get("seed", "unknown")
        if driver is not None:
            seed = driver.seed
            if hasattr(driver, '_last_completed_step'):
                current_step = driver._last_completed_step

        lg.info(f"  Seed: {seed}")
        lg.info(f"  Completed steps: {current_step}")
        lg.info("")

        # Interactive: ask user if they want to save repro
        try:
            answer = input("Save reproduction bundle with SQL replay scripts? [y/N]: ").strip().lower()
        except (EOFError, OSError):
            answer = "n"

        if answer in ("y", "yes"):
            try:
                workdir = config.get("workdir", "/tmp/rampage")
                repro_dir = os.path.join(workdir, "interrupted_repro")
                os.makedirs(repro_dir, exist_ok=True)

                db_name = config.get("database", "rampage_db")
                general_log = None
                # Try to get from driver object
                if driver is not None:
                    general_log = getattr(driver, '_general_log_file', None)
                # Fallback: if --general-log was set, check the default location
                if not general_log and config.get("general_log"):
                    workdir = config.get("workdir", "/tmp/rampage")
                    candidate = os.path.join(workdir, "general.log")
                    if os.path.exists(candidate):
                        general_log = candidate

                # Build mysql client connection string
                host = config.get("host", "127.0.0.1")
                port = config.get("port", 3306)
                user = config.get("user", "root")
                sock = config.get("socket")
                if sock:
                    mysql_cmd = f"mysql -u {user} -S {sock} -f"
                else:
                    mysql_cmd = f"mysql -h {host} -P {port} -u {user} -f"

                # Parse general log into per-thread SQL files
                thread_files = []
                if general_log and os.path.exists(general_log):
                    lg.info(f"Parsing general log: {general_log}")
                    conn_sqls = {}
                    try:
                        with open(general_log, "r", errors="replace") as f:
                            for line in f:
                                line = line.rstrip("\n\r")
                                if not line:
                                    continue
                                parts = line.split("\t")
                                conn_id = None
                                command = None
                                sql = None

                                for i, part in enumerate(parts):
                                    stripped = part.strip()
                                    if not stripped:
                                        continue
                                    if conn_id is None and stripped.isdigit():
                                        conn_id = int(stripped)
                                        continue
                                    if conn_id is not None and command is None:
                                        command = stripped
                                        sql = "\t".join(parts[i + 1:]).strip() if i + 1 < len(parts) else ""
                                        break

                                if conn_id is None or command is None:
                                    continue
                                if command == "Init DB" and sql:
                                    conn_sqls.setdefault(conn_id, []).append(f"USE `{sql.strip()}`")
                                    continue
                                if command != "Query" or not sql:
                                    continue
                                sql_up = sql.strip().upper()
                                if any(sql_up.startswith(s) for s in (
                                    "SET NAMES", "SELECT @@VERSION", "SHOW WARNINGS",
                                )):
                                    continue
                                conn_sqls.setdefault(conn_id, []).append(sql)

                        # Write per-thread SQL files
                        for idx, (cid, sqls) in enumerate(sorted(conn_sqls.items())):
                            if not sqls:
                                continue
                            fname = f"thread_{idx:02d}_tid{cid}.sql"
                            fpath = os.path.join(repro_dir, fname)
                            with open(fpath, "w") as tf:
                                tf.write(f"-- Connection ID: {cid}\n")
                                tf.write(f"-- Queries: {len(sqls)}\n\n")
                                has_use = any(s.strip().upper().startswith("USE ") for s in sqls[:5])
                                if not has_use:
                                    tf.write(f"USE `{db_name}`;\n\n")
                                for sql in sqls:
                                    sql = sql.rstrip("; \t")
                                    if sql:
                                        tf.write(f"{sql};\n")
                            thread_files.append(fname)

                        lg.info(f"Extracted {len(thread_files)} thread SQL files ({sum(len(v) for v in conn_sqls.values())} queries)")

                    except Exception as e:
                        lg.warning(f"Failed to parse general log: {e}")
                else:
                    lg.warning("No general log available. Run with --general-log to capture SQL.")

                # Generate setup SQL (CREATE TABLE + INSERT)
                setup_file = os.path.join(repro_dir, "repro_setup.sql")
                if driver is not None and driver.metadata.table_count() > 0:
                    try:
                        with open(setup_file, "w") as sf:
                            sf.write(f"CREATE DATABASE IF NOT EXISTS `{db_name}`;\n")
                            sf.write(f"USE `{db_name}`;\n\n")
                            for tname in sorted(driver.metadata.table_names()):
                                table = driver.metadata.get_table(tname)
                                if table:
                                    sf.write(f"{table.get_create_sql()};\n\n")
                        lg.info(f"Setup SQL: {setup_file}")
                    except Exception:
                        pass

                # Generate the main repro shell script
                repro_script = os.path.join(repro_dir, "repro_interrupted.sh")
                with open(repro_script, "w") as f:
                    f.write("#!/bin/bash\n")
                    f.write("# ═══════════════════════════════════════════════════════\n")
                    f.write("# Rampage interrupted run — SQL replay reproduction\n")
                    f.write(f"# Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                    f.write(f"# Seed: {seed}\n")
                    f.write(f"# Completed steps: {current_step}\n")
                    f.write(f"# Thread SQL files: {len(thread_files)}\n")
                    f.write("# ═══════════════════════════════════════════════════════\n")
                    f.write("# This script replays the exact SQL from the general log\n")
                    f.write("# against a running MySQL server using parallel threads.\n")
                    f.write("# ═══════════════════════════════════════════════════════\n\n")
                    f.write("set -e\n\n")

                    f.write("# ── Configuration ──\n")
                    f.write(f'MYSQL="{mysql_cmd}"\n')
                    f.write(f'DB="{db_name}"\n')
                    f.write(f'BUNDLE="$(cd "$(dirname "$0")" && pwd)"\n\n')

                    # Step 1: Setup
                    f.write('echo "=== Step 1: Create database and tables ==="\n')
                    if os.path.exists(setup_file):
                        f.write('$MYSQL < "$BUNDLE/repro_setup.sql"\n')
                    else:
                        f.write(f'$MYSQL -e "CREATE DATABASE IF NOT EXISTS `{db_name}`"\n')
                    f.write('echo "Setup complete."\n\n')

                    # Step 2: Replay threads in parallel
                    f.write('echo "=== Step 2: Replay SQL threads in parallel ==="\n')
                    if thread_files:
                        f.write(f'echo "Launching {len(thread_files)} parallel threads..."\n')
                        f.write("PIDS=()\n")
                        for tf in thread_files:
                            f.write(f'$MYSQL -D "$DB" -f < "$BUNDLE/{tf}" &\n')
                            f.write("PIDS+=($!)\n")
                        f.write("\n")

                        f.write('echo "Waiting for all threads to finish..."\n')
                        f.write("FAILED=0\n")
                        f.write('for PID in "${PIDS[@]}"; do\n')
                        f.write('    wait $PID 2>/dev/null || FAILED=$((FAILED+1))\n')
                        f.write("done\n\n")

                        f.write('echo ""\n')
                        f.write(f'echo "All {len(thread_files)} threads completed ($FAILED failures)."\n')
                    else:
                        f.write('echo "No thread SQL files — run rampage with --general-log"\n')
                    f.write("\n")

                    # Step 3: Verify server
                    f.write('echo "=== Step 3: Verify server is alive ==="\n')
                    f.write('$MYSQL -e "SELECT 1" &>/dev/null\n')
                    f.write('if [ $? -eq 0 ]; then\n')
                    f.write('    echo "Server is alive."\n')
                    f.write('else\n')
                    f.write('    echo "*** SERVER CRASHED during replay! ***"\n')
                    f.write('    exit 1\n')
                    f.write('fi\n')

                os.chmod(repro_script, 0o755)

                # Generate the rampage command repro too
                rampage_repro = os.path.join(repro_dir, "repro_rampage_cmd.sh")
                with open(rampage_repro, "w") as f:
                    f.write("#!/bin/bash\n")
                    f.write("# Re-run rampage with the same configuration\n")
                    f.write(f"# Seed: {seed}\n\n")

                    cmd_parts = ["python3 -m rampage"]
                    if config.get("mysqld"):
                        cmd_parts.append(f"--mysqld {config['mysqld']}")
                    if config.get("datadir"):
                        cmd_parts.append(f"--datadir {config['datadir']}")
                    if config.get("host"):
                        cmd_parts.append(f"--host {config['host']}")
                    if config.get("port"):
                        cmd_parts.append(f"--port {config['port']}")
                    if config.get("user"):
                        cmd_parts.append(f"--user {config['user']}")
                    if config.get("socket"):
                        cmd_parts.append(f"--socket {config['socket']}")
                    cmd_parts.append(f"--tables {config.get('tables', 10)}")
                    cmd_parts.append(f"--columns {config.get('columns', 10)}")
                    cmd_parts.append(f"--records {config.get('records', 100)}")
                    if config.get("exact_initial_records"):
                        cmd_parts.append("--exact-initial-records")
                    cmd_parts.append(f"--threads {config.get('threads', 4)}")
                    cmd_parts.append(f"--seconds {config.get('seconds', 60)}")
                    cmd_parts.append(f"--seed {seed}")
                    cmd_parts.append(f"--steps {config.get('steps', 3)}")
                    sql_keys = [
                        "insert_row", "update_row", "update_with_cond", "delete_row",
                        "replace_row", "select_row", "select_all",
                        "add_index", "drop_index", "add_column", "drop_column",
                        "set_session", "set_global", "trx_size", "trx_prb_k", "commit_ratio",
                        "kill_after", "post_recovery_seconds", "crash_during_recovery",
                        "no_kill",
                    ]
                    for key in sql_keys:
                        val = config.get(key)
                        if val is not None:
                            cmd_parts.append(f"--{key.replace('_', '-')} {val}")
                    for opt in config.get("server_options", []):
                        cmd_parts.append(f"--server-option='{opt}'")
                    if config.get("general_log"):
                        cmd_parts.append("--general-log")
                    pt = config.get("partition_types")
                    if pt:
                        cmd_parts.append(f"--partition-types {','.join(pt) if isinstance(pt, list) else pt}")

                    full_cmd = " \\\n    ".join(cmd_parts)

                    f.write(f"# Full run (all {config.get('steps', 3)} steps):\n")
                    f.write(f"{full_cmd}\n\n")

                    if current_step > 0:
                        f.write(f"# Partial run (steps 1..{current_step} only):\n")
                        f.write(f"{full_cmd} \\\n    --till-step {current_step}\n\n")
                        f.write(f"# Resume from step {current_step + 1}:\n")
                        f.write(f"{full_cmd} \\\n    --start-step {current_step + 1}\n")

                os.chmod(rampage_repro, 0o755)

                lg.info("")
                lg.info(f"Reproduction bundle saved: {repro_dir}/")
                lg.info(f"  SQL replay:  bash {repro_script}")
                lg.info(f"  rampage:    bash {rampage_repro}")
                if thread_files:
                    lg.info(f"  Thread SQLs: {len(thread_files)} files")
                    for tf in thread_files[:5]:
                        lg.info(f"    {tf}")
                    if len(thread_files) > 5:
                        lg.info(f"    ... and {len(thread_files) - 5} more")
            except Exception as e:
                lg.error(f"Failed to save repro bundle: {e}", exc_info=True)
        else:
            lg.info("Repro bundle not saved.")

        sys.exit(130)

    except KeyboardInterrupt:
        logging.getLogger("rampage").info("Interrupted by user.")
        sys.exit(130)
    except Exception as e:
        logging.getLogger("rampage").error(f"Fatal error: {e}", exc_info=True)
        # Preserve datadir if managed server crashed (core file might be there)
        try:
            if driver is not None and driver.server.is_managed() and driver.server.datadir:
                preserved = os.path.join(driver.workdir, "crashed_datadir")
                if os.path.isdir(driver.server.datadir) and not os.path.exists(preserved):
                    shutil.copytree(driver.server.datadir, preserved, dirs_exist_ok=True)
                    logging.getLogger("rampage").info(
                        f"Crashed datadir preserved at: {preserved}")
        except Exception:
            pass
        sys.exit(2)


if __name__ == "__main__":
    main()
