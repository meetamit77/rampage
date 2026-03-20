from __future__ import annotations
"""
Workload engine: multi-threaded SQL executor.
Each thread connects to MySQL and executes random transactions in a loop.
Multi-threaded workload execution engine.
"""

import logging
import os
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

import mysql.connector
from mysql.connector import Error as MySQLError

from .models import MetadataManager
from .sql_generator import SQLGenerator

logger = logging.getLogger("rampage.workload")


@dataclass
class WorkloadStats:
    """Thread-safe statistics counters."""
    queries_executed: int = 0
    queries_failed: int = 0
    queries_succeeded: int = 0
    transactions_committed: int = 0
    transactions_rolled_back: int = 0
    errors: list = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record_success(self):
        with self._lock:
            self.queries_executed += 1
            self.queries_succeeded += 1

    def record_failure(self, sql: str, error: str):
        with self._lock:
            self.queries_executed += 1
            self.queries_failed += 1
            self.errors.append({"sql": sql, "error": error})

    def record_commit(self):
        with self._lock:
            self.transactions_committed += 1

    def record_rollback(self):
        with self._lock:
            self.transactions_rolled_back += 1

    def summary(self) -> dict:
        with self._lock:
            total = self.queries_executed or 1
            return {
                "total_queries": self.queries_executed,
                "succeeded": self.queries_succeeded,
                "failed": self.queries_failed,
                "success_rate": f"{self.queries_succeeded / total * 100:.1f}%",
                "committed": self.transactions_committed,
                "rolled_back": self.transactions_rolled_back,
                "unique_errors": len(set(e["error"][:80] for e in self.errors)),
            }


class WorkerThread(threading.Thread):
    """A single worker thread that executes random SQL in a loop."""

    # Shared crash detection: when one thread detects server death, all threads see it
    _server_crashed = threading.Event()
    _crash_time = None
    _crash_lock = threading.Lock()

    SQL_TRAIL_SIZE = 200  # last N queries kept per thread for crash forensics

    def __init__(self, thread_id: int, conn_config: dict, metadata: MetadataManager,
                 options: dict, stats: WorkloadStats, stop_event: threading.Event,
                 log_dir: str, thread_name: str = None):
        self.thread_label = thread_name or f"Thread-{thread_id}"
        super().__init__(name=self.thread_label, daemon=True)
        self.thread_id = thread_id
        self.conn_config = conn_config
        self.metadata = metadata
        self.options = options
        self.stats = stats
        self.stop_event = stop_event
        self.log_dir = log_dir
        self.connection = None
        self.log_all = options.get("log_all_queries", False)
        self.log_failed = options.get("log_failed_queries", True)
        self.commit_ratio = options.get("commit_ratio", 5)  # N commits per 1 rollback
        self.savepoint_prob = options.get("savepoint", 0)  # Probability of savepoint
        self.trx_prb_k = options.get("trx_prb_k", 10)  # Probability/1000 of grouping into trx
        self.trx_size = options.get("trx_size", 100)  # Average SQLs per transaction
        self.thread_log_file = os.path.join(log_dir, f"thread-{thread_id}.log")
        # User management threads use autocommit (DDL causes implicit commit anyway)
        self._is_user_thread = thread_name is not None and "UserMgmt" in thread_name

        # Per-thread RNG for deterministic reproducibility with same seed
        seed = options.get("seed")
        step_num = options.get("_step_num", 1)
        if seed is not None:
            self.rng = random.Random(seed + step_num * 1000 + thread_id)
        else:
            self.rng = random.Random()

        # --- Crash forensics ---
        # Ring buffer: last N queries executed by this thread (for crash analysis)
        self.sql_trail: list[dict] = []  # [{sql, timestamp, success, error?}]
        # Track SET SESSION variables applied to this connection
        self.session_vars_applied: list[str] = []

    @classmethod
    def reset_crash_state(cls):
        """Reset shared crash state between steps."""
        cls._server_crashed.clear()
        cls._crash_time = None

    @classmethod
    def signal_crash(cls):
        """Signal that the server has crashed."""
        with cls._crash_lock:
            if not cls._server_crashed.is_set():
                cls._crash_time = time.time()
                cls._server_crashed.set()

    def _connect(self) -> bool:
        try:
            cfg = dict(self.conn_config)
            cfg["connection_timeout"] = 10
            cfg["autocommit"] = True if self._is_user_thread else False
            self.connection = mysql.connector.connect(**cfg)
            # Set short lock wait timeout to prevent threads from hanging
            try:
                cursor = self.connection.cursor()
                cursor.execute("SET SESSION innodb_lock_wait_timeout = 1")
                cursor.execute("SET SESSION lock_wait_timeout = 2")
                # Explicitly ensure autocommit is OFF for DML threads
                if not self._is_user_thread:
                    cursor.execute("SET autocommit = 0")
                cursor.close()
            except MySQLError:
                pass
            return True
        except (MySQLError, Exception) as e:
            logger.error(f"[{self.thread_label}] Connection failed: {e}")
            return False

    def _reconnect(self) -> bool:
        try:
            if self.connection:
                self.connection.close()
        except Exception:
            pass
        self.connection = None
        return self._connect()

    def _refresh_table_metadata(self, sql: str):
        """After successful DDL, refresh the table's column list from the database.
        This keeps the in-memory metadata in sync so subsequent DML uses
        correct column names."""
        import re
        # Extract table name from ALTER TABLE `name` or RENAME TABLE `old` TO `new`
        sql_upper = sql.upper().strip()
        table_name = None
        if sql_upper.startswith("ALTER TABLE"):
            m = re.search(r'ALTER\s+TABLE\s+`?(\w+)`?', sql, re.IGNORECASE)
            if m:
                table_name = m.group(1)
        elif sql_upper.startswith("RENAME TABLE"):
            # RENAME TABLE old TO new — update the new name
            m = re.search(r'RENAME\s+TABLE\s+`?(\w+)`?\s+TO\s+`?(\w+)`?', sql, re.IGNORECASE)
            if m:
                old_name, new_name = m.group(1), m.group(2)
                table = self.metadata.get_table(old_name)
                if table:
                    self.metadata.remove_table(old_name)
                    table.name = new_name
                    self.metadata.add_table(table)
                return

        if not table_name:
            return

        try:
            cursor = self.connection.cursor()
            cursor.execute(f"SHOW COLUMNS FROM `{table_name}`")
            rows = cursor.fetchall()
            cursor.close()
        except Exception:
            return

        if not rows:
            return

        table = self.metadata.get_table(table_name)
        if not table:
            return

        # Rebuild column list from SHOW COLUMNS output
        # SHOW COLUMNS returns: Field, Type, Null, Key, Default, Extra
        from .models import Column, ColumnType
        new_columns = []
        for row in rows:
            col_name = row[0]
            col_type_str = row[1].upper()
            nullable = row[2] == "YES"
            extra = str(row[5]) if row[5] else ""
            is_auto = "auto_increment" in extra.lower()
            is_generated = "GENERATED" in extra.upper() or \
                           "VIRTUAL" in extra.upper() or \
                           "STORED" in extra.upper()

            # Map MySQL type string to ColumnType enum
            ctype = self._parse_column_type(col_type_str)
            length = None
            # Extract length from type like VARCHAR(100), CHAR(50)
            lm = re.search(r'\((\d+)', col_type_str)
            if lm:
                length = int(lm.group(1))

            new_columns.append(Column(
                name=col_name,
                col_type=ctype,
                length=length,
                nullable=nullable,
                auto_increment=is_auto,
                is_generated=is_generated,
            ))

        with table._lock:
            table.columns = new_columns

    @staticmethod
    def _parse_column_type(type_str: str):
        """Map a MySQL SHOW COLUMNS type string to ColumnType enum."""
        from .models import ColumnType
        type_str = type_str.upper().strip()
        # Strip unsigned, zerofill, etc.
        base = type_str.split("(")[0].split(" ")[0]
        mapping = {
            "TINYINT": ColumnType.TINYINT,
            "SMALLINT": ColumnType.SMALLINT,
            "MEDIUMINT": ColumnType.MEDIUMINT,
            "INT": ColumnType.INT,
            "INTEGER": ColumnType.INT,
            "BIGINT": ColumnType.BIGINT,
            "FLOAT": ColumnType.FLOAT,
            "DOUBLE": ColumnType.DOUBLE,
            "DECIMAL": ColumnType.DECIMAL,
            "NUMERIC": ColumnType.DECIMAL,
            "BIT": ColumnType.BIT,
            "BOOLEAN": ColumnType.BOOLEAN,
            "BOOL": ColumnType.BOOLEAN,
            "VARCHAR": ColumnType.VARCHAR,
            "CHAR": ColumnType.CHAR,
            "TEXT": ColumnType.TEXT,
            "TINYTEXT": ColumnType.TEXT,
            "MEDIUMTEXT": ColumnType.MEDIUMTEXT,
            "LONGTEXT": ColumnType.LONGTEXT,
            "BLOB": ColumnType.BLOB,
            "TINYBLOB": ColumnType.BLOB,
            "MEDIUMBLOB": ColumnType.MEDIUMBLOB,
            "LONGBLOB": ColumnType.LONGBLOB,
            "DATE": ColumnType.DATE,
            "DATETIME": ColumnType.DATETIME,
            "TIMESTAMP": ColumnType.TIMESTAMP,
            "TIME": ColumnType.TIME,
            "YEAR": ColumnType.YEAR,
            "JSON": ColumnType.JSON,
            "ENUM": ColumnType.ENUM,
            "SET": ColumnType.ENUM,
            "POINT": ColumnType.POINT,
            "GEOMETRY": ColumnType.GEOMETRY,
            "BINARY": ColumnType.BLOB,
            "VARBINARY": ColumnType.BLOB,
        }
        return mapping.get(base, ColumnType.VARCHAR)

    def _log_query(self, sql: str, success: bool, error: str = ""):
        if self.log_all or (self.log_failed and not success):
            status = "OK" if success else f"FAIL: {error}"
            try:
                with open(self.thread_log_file, "a") as f:
                    f.write(f"{sql}; /* {status} */\n")
            except Exception:
                pass

    def _record_trail(self, sql: str, success: bool, error: str = ""):
        """Record query in the ring buffer for crash forensics."""
        entry = {
            "sql": sql,
            "ts": time.time(),
            "ok": success,
        }
        if error:
            entry["err"] = error[:200]  # truncate long errors
        self.sql_trail.append(entry)
        # Keep only last N entries
        if len(self.sql_trail) > self.SQL_TRAIL_SIZE:
            self.sql_trail = self.sql_trail[-self.SQL_TRAIL_SIZE:]

    def _is_connection_lost(self, e: Exception) -> bool:
        """Check if an exception indicates the MySQL server has gone away."""
        err_str = str(e).lower()
        errno = getattr(e, 'errno', 0) or 0
        lost_phrases = [
            "lost connection", "server has gone away", "broken pipe",
            "connection reset", "not connected", "connection refused",
            "mysql server has gone away",
        ]
        if errno in (2006, 2013, 2055, 1053, 1317):
            return True
        return any(phrase in err_str for phrase in lost_phrases)

    def save_crash_trail(self):
        """Save the SQL trail to a file when a crash is detected."""
        trail_file = os.path.join(self.log_dir, f"crash_trail_thread-{self.thread_id}.log")
        try:
            with open(trail_file, "w") as f:
                f.write(f"-- Crash trail for {self.thread_label}\n")
                f.write(f"-- {len(self.sql_trail)} queries before crash\n")
                f.write(f"-- Session variables applied: {len(self.session_vars_applied)}\n\n")

                # Write session variables first
                if self.session_vars_applied:
                    f.write("-- === SESSION VARIABLES ===\n")
                    for sv in self.session_vars_applied:
                        f.write(f"{sv};\n")
                    f.write("\n")

                f.write("-- === SQL TRAIL (oldest to newest) ===\n")
                for i, entry in enumerate(self.sql_trail):
                    ts = time.strftime("%H:%M:%S", time.localtime(entry["ts"]))
                    status = "OK" if entry["ok"] else f"FAIL: {entry.get('err', '?')}"
                    f.write(f"-- [{ts}] [{status}]\n")
                    f.write(f"{entry['sql']};\n\n")

                # Mark the last query specially
                if self.sql_trail:
                    f.write(f"-- >>> LAST QUERY BEFORE CRASH (above) <<<\n")

        except Exception as ex:
            logger.debug(f"[{self.thread_label}] Failed to save crash trail: {ex}")

    def run(self):
        if not self._connect():
            logger.error(f"[{self.thread_label}] Could not connect, exiting.")
            return

        generator = SQLGenerator(self.metadata, self.options, rng=self.rng)
        tx_count = 0
        savepoint_active = False
        consecutive_errors = 0
        dirty_writes = 0

        logger.info(f"[{self.thread_label}] Started.")

        while not self.stop_event.is_set() and not self._server_crashed.is_set():
            sql = generator.generate()
            if sql is None:
                time.sleep(0.01)
                continue

            try:
                cursor = self.connection.cursor()

                # Maybe create a savepoint
                if self.savepoint_prob > 0 and self.rng.randint(1, 100) <= self.savepoint_prob:
                    try:
                        cursor.execute("SAVEPOINT sp1")
                        savepoint_active = True
                    except Exception:
                        savepoint_active = False

                # Add per-query timeout hint for SELECTs
                sql_upper = sql.strip().upper()
                if sql_upper.startswith("SELECT") or sql_upper.startswith("(SELECT") or sql_upper.startswith("WITH"):
                    if "MAX_EXECUTION_TIME" not in sql_upper and sql_upper.startswith("SELECT"):
                        sql = sql.replace("SELECT", "SELECT /*+ MAX_EXECUTION_TIME(5000) */", 1)

                # Track SET SESSION/GLOBAL for crash forensics
                if sql_upper.startswith("SET SESSION") or sql_upper.startswith("SET @@SESSION"):
                    self.session_vars_applied.append(sql)

                cursor.execute(sql)
                try:
                    cursor.fetchall()
                except Exception:
                    pass
                cursor.close()
                self.stats.record_success()
                self._log_query(sql, True)
                self._record_trail(sql, True)
                consecutive_errors = 0

                # After successful DDL that changes columns, refresh metadata
                # so subsequent queries use correct column names
                if sql_upper.startswith("ALTER TABLE") or sql_upper.startswith("RENAME TABLE"):
                    self._refresh_table_metadata(sql)

                # Track writes for commit purposes
                if any(sql_upper.startswith(w) for w in ("INSERT", "UPDATE", "DELETE", "REPLACE")):
                    dirty_writes += 1

            except Exception as e:
                # Catch ALL exceptions: MySQLError, _mysql_connector.MySQLInterfaceError, etc.
                error_str = str(e)
                errno = getattr(e, 'errno', 0) or 0
                self.stats.record_failure(sql, error_str)
                self._log_query(sql, False, error_str)
                self._record_trail(sql, False, error_str)

                # Check if server crashed (connection lost)
                if self._is_connection_lost(e):
                    self.signal_crash()
                    logger.error(f"[{self.thread_label}] SERVER CRASH DETECTED — "
                                 f"Lost connection. Last SQL: {sql[:500]}")
                    self.save_crash_trail()
                    break

                # Deadlock or lock wait timeout
                if errno in (1213, 1205):
                    try:
                        self.connection.rollback()
                    except Exception:
                        pass
                    tx_count = 0
                    dirty_writes = 0
                    savepoint_active = False
                    consecutive_errors = 0
                    continue

                consecutive_errors += 1
                if consecutive_errors > 10:
                    logger.warning(f"[{self.thread_label}] {consecutive_errors} consecutive errors, reconnecting...")
                    if not self._reconnect():
                        self.signal_crash()
                        logger.error(f"[{self.thread_label}] Reconnect failed — server likely crashed.")
                        self.save_crash_trail()
                        break
                    tx_count = 0
                    dirty_writes = 0
                    savepoint_active = False
                    consecutive_errors = 0
                    continue

            # Transaction management (skip for user management threads)
            if self._is_user_thread:
                continue

            tx_count += 1
            half = max(1, self.trx_size // 2)
            tx_size = self.rng.randint(max(1, self.trx_size - half), self.trx_size + half)
            if tx_count >= tx_size or dirty_writes >= max(1, self.trx_size):
                try:
                    if savepoint_active and self.rng.random() < 0.25:
                        self.connection.cursor().execute("ROLLBACK TO SAVEPOINT sp1")
                        savepoint_active = False

                    if self.commit_ratio == 0 or (self.commit_ratio > 0 and
                            self.rng.randint(0, self.commit_ratio) == 0):
                        self.connection.rollback()
                        self.stats.record_rollback()
                    else:
                        self.connection.commit()
                        self.stats.record_commit()
                except Exception as e:
                    if self._is_connection_lost(e):
                        self.signal_crash()
                        logger.error(f"[{self.thread_label}] SERVER CRASH during commit/rollback.")
                        self.save_crash_trail()
                        break
                    try:
                        self.connection.rollback()
                    except Exception:
                        pass
                tx_count = 0
                dirty_writes = 0
                savepoint_active = False

        # If crash was signaled by another thread, save our trail too
        if self._server_crashed.is_set():
            self.save_crash_trail()

        # Final cleanup
        try:
            if self.connection:
                self.connection.commit()
                self.connection.close()
        except Exception:
            pass
        logger.info(f"[{self.thread_label}] Stopped.")


class WorkloadEngine:
    """Manages multiple worker threads executing against MySQL.
    Supports separate thread pools for DML/DDL and user/privilege operations."""

    # Keys that belong to user management workload
    USER_MGMT_KEYS = {
        "create_user", "alter_user", "drop_user", "grant_user", "revoke_user",
    }

    def __init__(self, conn_config: dict, metadata: MetadataManager,
                 options: dict, log_dir: str,
                 replica_crash_event: threading.Event = None):
        self.conn_config = conn_config
        self.metadata = metadata
        self.options = options
        self.log_dir = log_dir
        self.stats = WorkloadStats()
        self.stop_event = threading.Event()
        self.threads: list[WorkerThread] = []
        self._crash_detected = False
        self._replica_crash_event = replica_crash_event

    def _split_options(self) -> tuple:
        """Split options into DML/DDL options and user-management options."""
        dml_opts = {}
        user_opts = {}
        for k, v in self.options.items():
            if k in self.USER_MGMT_KEYS:
                user_opts[k] = v
            else:
                dml_opts[k] = v
                # User threads also need non-weight options
                if k.startswith("_") or k.startswith("log_") or k in (
                    "commit_ratio", "savepoint", "trx_size", "trx_prb_k",
                    "alter_algorithm", "alter_lock",
                ):
                    user_opts[k] = v
        return dml_opts, user_opts

    # Keys that belong to DML/DDL workload
    DML_DDL_KEYS = {
        "insert_row", "update_row", "update_with_cond",
        "delete_row", "delete_with_cond", "delete_all_row",
        "select_row", "select_all", "replace_row",
        "select_join", "insert_select",
        # Advanced SELECT
        "select_distinct", "select_orderby", "select_groupby",
        "select_subquery", "select_derived", "select_union",
        "select_cte", "select_window", "select_for_update",
        "select_expr", "select_nested_func", "select_multi_join", "select_index_hint",
        # Multi-table UPDATE/DELETE
        "update_join", "update_subquery",
        "delete_join", "delete_subquery",
        # DDL
        "truncate", "optimize", "analyze", "check_table", "recreate_table",
        "add_index", "drop_index", "rename_index",
        "alter_index_visibility",
        "add_column", "drop_column", "rename_column", "modify_column",
        "rename_table", "alter_engine", "create_like", "add_drop_partition",
        "alter_table_encrypt", "alter_table_compress", "alt_discard_tbs",
        "alt_tbs_enc", "alt_tbs_rename", "alt_db_enc",
        "alter_redo_log", "rotate_master_key", "rotate_redo_log_key",
        "undo_tbs_sql", "set_global", "set_session",
    }

    def _has_user_workload(self) -> bool:
        """Check if any user management actions are configured."""
        return any(self.options.get(k, 0) > 0 for k in self.USER_MGMT_KEYS)

    def _has_dml_workload(self) -> bool:
        """Check if any DML/DDL actions are configured."""
        return any(self.options.get(k, 0) > 0 for k in self.DML_DDL_KEYS)

    def start(self, num_threads: int):
        """Start worker threads, splitting into DML and user-management pools."""
        os.makedirs(self.log_dir, exist_ok=True)

        has_user_work = self._has_user_workload()
        has_dml_work = self._has_dml_workload()

        if has_user_work and has_dml_work:
            # Both pools needed
            dml_opts, user_opts = self._split_options()

            explicit_user_threads = self.options.get("user_threads", 0)
            if explicit_user_threads > 0:
                user_thread_count = min(explicit_user_threads, num_threads - 1)
            else:
                user_thread_count = max(1, num_threads // 4)
            dml_thread_count = max(1, num_threads - user_thread_count)

            logger.info(f"Starting {dml_thread_count} DML threads + "
                         f"{user_thread_count} user-management threads "
                         f"({dml_thread_count + user_thread_count} total)...")

            for i in range(dml_thread_count):
                worker = WorkerThread(
                    thread_id=i,
                    conn_config=self.conn_config,
                    metadata=self.metadata,
                    options=dml_opts,
                    stats=self.stats,
                    stop_event=self.stop_event,
                    log_dir=self.log_dir,
                )
                self.threads.append(worker)
                worker.start()

            for i in range(user_thread_count):
                tid = dml_thread_count + i
                worker = WorkerThread(
                    thread_id=tid,
                    conn_config=self.conn_config,
                    metadata=self.metadata,
                    options=user_opts,
                    stats=self.stats,
                    stop_event=self.stop_event,
                    log_dir=self.log_dir,
                    thread_name=f"UserMgmt-{i}",
                )
                self.threads.append(worker)
                worker.start()

        elif has_user_work and not has_dml_work:
            # ACL-only mode — all threads do user management
            _, user_opts = self._split_options()
            logger.info(f"Starting {num_threads} user-management threads (ACL-only mode)...")

            for i in range(num_threads):
                worker = WorkerThread(
                    thread_id=i,
                    conn_config=self.conn_config,
                    metadata=self.metadata,
                    options=user_opts,
                    stats=self.stats,
                    stop_event=self.stop_event,
                    log_dir=self.log_dir,
                    thread_name=f"UserMgmt-{i}",
                )
                self.threads.append(worker)
                worker.start()

        else:
            # DML-only or all mode — all threads do DML/DDL
            logger.info(f"Starting {num_threads} DML threads...")
            for i in range(num_threads):
                worker = WorkerThread(
                    thread_id=i,
                    conn_config=self.conn_config,
                    metadata=self.metadata,
                    options=self.options,
                    stats=self.stats,
                    stop_event=self.stop_event,
                    log_dir=self.log_dir,
                )
                self.threads.append(worker)
                worker.start()

    def wait(self, timeout: float):
        """Wait for the specified duration then signal stop."""
        logger.info(f"Running workload for {timeout} seconds...")
        start = time.time()
        heartbeat_interval = 10  # Log stats every N seconds
        self._crash_detected = False

        while time.time() - start < timeout:
            if self.stop_event.is_set():
                break
            # Check if any thread signaled a server crash
            if WorkerThread._server_crashed.is_set():
                logger.error("SERVER CRASH DETECTED by worker thread!")
                self._crash_detected = True
                break
            # Check if replica crashed
            if self._replica_crash_event and self._replica_crash_event.is_set():
                logger.error("READ REPLICA CRASH — stopping workload!")
                break
            elapsed = time.time() - start
            if int(elapsed) % heartbeat_interval == 0 and int(elapsed) > 0:
                s = self.stats.summary()
                logger.info(
                    f"[Heartbeat] {elapsed:.0f}s elapsed | "
                    f"Queries: {s['total_queries']} | "
                    f"Success: {s['success_rate']} | "
                    f"Commits: {s['committed']} Rollbacks: {s['rolled_back']}"
                )
                # Re-apply dirty page settings every heartbeat to combat
                # external resets (monitoring scripts, config reloads, etc.)
                try:
                    import mysql.connector
                    rconn = mysql.connector.connect(**self.conn_config)
                    rcur = rconn.cursor()
                    for s in [
                        "SET GLOBAL innodb_flush_log_at_trx_commit = 0",
                        "SET GLOBAL innodb_adaptive_flushing = OFF",
                        "SET GLOBAL innodb_page_cleaners = 1",
                        "SET GLOBAL innodb_io_capacity_max = 100",
                        "SET GLOBAL innodb_io_capacity = 100",
                        "SET GLOBAL innodb_max_dirty_pages_pct = 99",
                        "SET GLOBAL innodb_max_dirty_pages_pct_lwm = 0",
                    ]:
                        try:
                            rcur.execute(s)
                        except Exception as ex:
                            logger.debug(f"  Re-apply failed: {s} — {ex}")
                    rcur.close()
                    rconn.close()
                except Exception as ex:
                    logger.warning(f"Failed to re-apply dirty page settings: {ex}")

                # Log dirty page settings after re-apply to verify
                if int(elapsed) == heartbeat_interval:
                    try:
                        import mysql.connector
                        dconn = mysql.connector.connect(**self.conn_config)
                        dcur = dconn.cursor()
                        dcur.execute("SELECT @@innodb_max_dirty_pages_pct, "
                                     "@@innodb_io_capacity, "
                                     "@@innodb_io_capacity_max")
                        dr = dcur.fetchone()
                        dcur.execute("SHOW STATUS LIKE 'Innodb_buffer_pool_pages_dirty'")
                        dirty_row = dcur.fetchone()
                        dirty_pages = dirty_row[1] if dirty_row else "?"
                        dcur.close()
                        dconn.close()
                        logger.info(f"[Heartbeat] InnoDB after re-apply: dirty_pct={dr[0]}, "
                                    f"io_cap={dr[1]}, io_cap_max={dr[2]}, "
                                    f"dirty_pages={dirty_pages}")
                    except Exception:
                        pass
                # Detect mass thread death (likely server crash)
                alive_count = sum(1 for t in self.threads if t.is_alive())
                if self.threads and alive_count == 0:
                    logger.error("All worker threads died — server crash!")
                    self._crash_detected = True
                    break
            time.sleep(1)

    def stop(self):
        """Signal all threads to stop and wait for them."""
        logger.info("Stopping workload...")
        self.stop_event.set()
        for t in self.threads:
            t.join(timeout=30)
        alive = [t for t in self.threads if t.is_alive()]
        if alive:
            logger.warning(f"{len(alive)} threads did not stop cleanly.")

        # If crash detected, produce a crash summary
        if self._crash_detected or WorkerThread._server_crashed.is_set():
            self._crash_detected = True
            self._write_crash_summary()

    def _write_crash_summary(self):
        """Write a comprehensive crash summary with forensics info."""
        summary_file = os.path.join(self.log_dir, "CRASH_SUMMARY.log")
        try:
            with open(summary_file, "w") as f:
                f.write("=" * 72 + "\n")
                f.write("RAMPAGE CRASH SUMMARY\n")
                f.write(f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write("=" * 72 + "\n\n")

                s = self.stats.summary()
                f.write(f"Queries at crash: {s['total_queries']} "
                        f"(success: {s['success_rate']})\n")
                f.write(f"Commits: {s['committed']} Rollbacks: {s['rolled_back']}\n\n")

                # Per-thread last queries and session state
                f.write("=" * 72 + "\n")
                f.write("PER-THREAD LAST QUERIES BEFORE CRASH\n")
                f.write("=" * 72 + "\n\n")
                for t in self.threads:
                    f.write(f"--- {t.thread_label} ---\n")
                    if t.sql_trail:
                        last = t.sql_trail[-1]
                        f.write(f"  LAST SQL: {last['sql'][:500]}\n")
                        f.write(f"  Status: {'OK' if last['ok'] else 'FAIL: ' + last.get('err', '?')}\n")
                        f.write(f"  Trail size: {len(t.sql_trail)} queries\n")
                    else:
                        f.write(f"  (no queries recorded)\n")
                    if t.session_vars_applied:
                        f.write(f"  Session vars: {len(t.session_vars_applied)}\n")
                    f.write("\n")

                # Crash trail files
                f.write("=" * 72 + "\n")
                f.write("CRASH FORENSICS FILES\n")
                f.write("=" * 72 + "\n\n")
                trail_files = []
                for fn in sorted(os.listdir(self.log_dir)):
                    if fn.startswith("crash_trail_"):
                        trail_files.append(fn)
                        f.write(f"  {os.path.join(self.log_dir, fn)}\n")
                if not trail_files:
                    f.write("  (no crash trail files found)\n")

                f.write("\n")
                f.write("=" * 72 + "\n")
                f.write("REPRODUCTION GUIDE\n")
                f.write("=" * 72 + "\n\n")
                f.write("1. Check datadir for core file:\n")
                f.write("   ls -la <datadir>/core*\n\n")
                f.write("2. Get stack trace from core file:\n")
                f.write("   gdb <mysqld-binary> <core-file> -batch \\\n")
                f.write("       -ex 'set pagination off' \\\n")
                f.write("       -ex 'thread apply all bt full' \\\n")
                f.write("       -ex 'quit'\n\n")
                f.write("3. Check MySQL error log for assertion/signal info:\n")
                f.write("   grep -i 'signal\\|assertion\\|abort\\|segfault' <error-log>\n\n")
                f.write("4. Per-thread crash trails contain last 50 queries + session vars.\n")
                f.write("   These can be replayed sequentially against a fresh server\n")
                f.write("   to attempt single-thread reproduction.\n\n")
                f.write("5. For full multi-threaded reproduction, rerun with same --seed.\n")
                f.write("   The step-level SET GLOBAL variables are logged in rampage.log.\n\n")

            logger.warning(f"Crash summary saved: {summary_file}")
        except Exception as ex:
            logger.error(f"Failed to write crash summary: {ex}")

    def get_stats(self) -> dict:
        return self.stats.summary()

    def run(self, num_threads: int, duration: float):
        """Convenience method: start, wait, stop. Returns stats dict."""
        # Reset crash state from any previous step
        WorkerThread.reset_crash_state()

        # Pre-workload: set InnoDB parameters to allow dirty pages to accumulate
        try:
            import mysql.connector
            cfg = {k: v for k, v in self.conn_config.items() if k != "database"}
            cfg["connection_timeout"] = 10
            conn = mysql.connector.connect(**cfg)
            cursor = conn.cursor()
            dirty_page_settings = [
                "SET GLOBAL innodb_max_dirty_pages_pct = 90",
                "SET GLOBAL innodb_max_dirty_pages_pct_lwm = 0",
                "SET GLOBAL innodb_flush_log_at_trx_commit = 0",
                "SET GLOBAL innodb_io_capacity = 100",
                "SET GLOBAL innodb_io_capacity_max = 200",
            ]
            for sql in dirty_page_settings:
                try:
                    cursor.execute(sql)
                except Exception:
                    pass
            cursor.close()
            conn.close()
        except Exception:
            pass

        self.start(num_threads)
        self.wait(duration)
        self.stop()

        stats = self.get_stats()
        stats["_crash_detected"] = self._crash_detected
        stats["_crash_log_dir"] = self.log_dir if self._crash_detected else None
        return stats
