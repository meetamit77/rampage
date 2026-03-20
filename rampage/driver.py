from __future__ import annotations
"""
Driver module: orchestrates multi-step testing, crash recovery simulation,
server health monitoring, and bug directory creation.
Orchestrates multi-step stress testing with crash recovery.
"""

import json
import logging
import os
import random
import shutil
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import mysql.connector
from mysql.connector import Error as MySQLError

from .models import MetadataManager
from .table_generator import generate_tables
from .workload import WorkloadEngine, WorkerThread

logger = logging.getLogger("rampage.driver")


class ServerManager:
    """Manages MySQL server start/stop/health checks.
    Can work with an external already-running server, or manage a local mysqld."""

    def __init__(self, conn_config: dict, mysqld_path: str = None,
                 datadir: str = None, server_options: list[str] = None):
        self.conn_config = conn_config
        self.mysqld_path = mysqld_path
        self.datadir = datadir
        self.server_options = server_options or []
        self.process: Optional[subprocess.Popen] = None
        self._managed = mysqld_path is not None

    def is_managed(self) -> bool:
        return self._managed

    def initialize_datadir(self, force_fresh: bool = False) -> bool:
        """Initialize a fresh MySQL datadir using mysqld --initialize-insecure.
        
        Args:
            force_fresh: If True, delete existing datadir and create a new one.
                        If False, reuse existing datadir if it has data.
        """
        if not self._managed or not self.datadir:
            return True

        if force_fresh and os.path.isdir(self.datadir):
            logger.info(f"Removing existing datadir: {self.datadir}")
            shutil.rmtree(self.datadir, ignore_errors=True)
        elif os.path.isdir(self.datadir):
            contents = os.listdir(self.datadir)
            if "ibdata1" in contents or "mysql" in contents or "ib_logfile0" in contents:
                logger.info(f"Datadir {self.datadir} already initialized, reusing.")
                return True
            # Directory exists but empty — remove it
            if not contents:
                os.rmdir(self.datadir)

        logger.info(f"Initializing fresh datadir: {self.datadir}")
        os.makedirs(os.path.dirname(self.datadir) or ".", exist_ok=True)

        cmd = [
            self.mysqld_path,
            "--initialize-insecure",
            f"--datadir={self.datadir}",
        ]
        logger.info(f"Running: {' '.join(cmd)}")
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode != 0:
                logger.error(f"mysqld --initialize-insecure failed (rc={result.returncode})")
                if result.stderr:
                    for line in result.stderr.strip().split("\n")[-20:]:
                        logger.error(f"  {line}")
                return False
            logger.info("Datadir initialized successfully.")
            return True
        except subprocess.TimeoutExpired:
            logger.error("mysqld --initialize-insecure timed out after 120 seconds.")
            return False
        except Exception as e:
            logger.error(f"Failed to initialize datadir: {e}")
            return False

    def preserve_datadir(self, dest: str) -> bool:
        """Preserve the current datadir by moving it to dest for crash investigation."""
        if not self.datadir or not os.path.isdir(self.datadir):
            return False
        try:
            logger.info(f"Preserving crashed datadir: {self.datadir} → {dest}")
            shutil.copytree(self.datadir, dest, dirs_exist_ok=True)
            return True
        except Exception as e:
            logger.warning(f"Failed to preserve datadir: {e}")
            return False

    def reset_datadir(self) -> bool:
        """Delete the current datadir and reinitialize a fresh one for the next step."""
        if not self._managed or not self.datadir:
            return True
        return self.initialize_datadir(force_fresh=True)

    def start_server(self) -> bool:
        """Start mysqld if we're in managed mode.
        Automatically initializes the datadir on first use."""
        if not self._managed:
            return True

        if not self.mysqld_path or not os.path.exists(self.mysqld_path):
            logger.error(f"mysqld not found at: {self.mysqld_path}")
            return False

        # Initialize datadir if needed (first run only)
        if not self.initialize_datadir():
            return False

        cmd = [
            self.mysqld_path,
            "--no-defaults",
            f"--datadir={self.datadir}",
            f"--socket={self.conn_config.get('unix_socket', '/tmp/rampage.sock')}",
            f"--port={self.conn_config.get('port', 3306)}",
            "--core-file",
            "--log-error-verbosity=3",
        ] + self.server_options

        logger.info(f"Starting mysqld: {' '.join(cmd)}")
        try:
            self.process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            cwd=self.datadir)
            # Wait for server to come up
            for _ in range(60):
                if self.check_health():
                    logger.info("Server started successfully.")
                    return True
                time.sleep(1)
            logger.error("Server did not start within 60 seconds.")
            return False
        except Exception as e:
            logger.error(f"Failed to start mysqld: {e}")
            return False

    def stop_server(self, graceful: bool = True) -> bool:
        """Stop the server gracefully or kill it."""
        if not self._managed or self.process is None:
            return True

        if graceful:
            logger.info("Shutting down server gracefully...")
            try:
                conn = mysql.connector.connect(**self.conn_config)
                cursor = conn.cursor()
                cursor.execute("SHUTDOWN")
                conn.close()
            except MySQLError:
                pass  # Expected - connection drops
            self.process.wait(timeout=60)
        else:
            logger.warning("KILLING server (simulating crash)...")
            self.process.send_signal(signal.SIGKILL)
            self.process.wait(timeout=30)

        self.process = None
        return True

    def kill_server(self) -> bool:
        """Kill server to simulate a crash."""
        return self.stop_server(graceful=False)

    def check_health(self) -> bool:
        """Check if server is alive and responding.
        Retries a few times with increasing timeout to avoid false positives
        on busy servers."""
        cfg = {k: v for k, v in self.conn_config.items() if k != "database"}
        for attempt in range(3):
            try:
                cfg["connection_timeout"] = 10 + (attempt * 10)  # 10s, 20s, 30s
                conn = mysql.connector.connect(**cfg)
                cursor = conn.cursor()
                cursor.execute("SELECT 1")
                cursor.fetchone()
                conn.close()
                return True
            except Exception as e:
                if attempt < 2:
                    logger.warning(f"Health check attempt {attempt+1}/3 failed: {e}")
                    time.sleep(3)
                else:
                    logger.error(f"Health check failed after 3 attempts: {type(e).__name__}: {e}")
        return False

    def check_error_log(self, error_log_path: str) -> list[str]:
        """Scan MySQL error log for critical errors."""
        critical_patterns = [
            "Assertion failure", "mysqld got signal", "InnoDB: Fatal error",
            "corrupted", "SIGABRT", "SIGSEGV", "core dumped",
            "InnoDB: Database page corruption",
            "Cannot allocate memory",
        ]
        issues = []
        if not os.path.exists(error_log_path):
            return issues
        try:
            with open(error_log_path) as f:
                for line in f:
                    for pattern in critical_patterns:
                        if pattern.lower() in line.lower():
                            issues.append(line.strip())
                            break
        except Exception:
            pass
        return issues


import threading


class ReplicaMonitor:
    """Monitors a read replica for crashes during primary stress testing.
    
    Runs a background health-check thread that periodically connects to the
    replica. If the replica becomes unreachable, it signals the main workload
    to stop and creates a bug report.
    """

    def __init__(self, config: dict):
        self.enabled = False
        self.conn_config = {}
        self.datadir = config.get("rr_datadir")
        self.error_log = config.get("rr_error_log")
        self.check_interval = config.get("rr_check_interval", 5)
        self.stop_on_crash = not config.get("rr_continue_on_crash", False)

        # Always initialize state (even if not enabled)
        self._crashed = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._crash_time = None
        self._crash_error = None
        self._last_repl_status = None

        # Build replica connection config
        rr_port = config.get("rr_port")
        rr_socket = config.get("rr_socket")
        if not rr_port and not rr_socket:
            return  # No replica configured

        self.enabled = True
        if rr_socket:
            self.conn_config["unix_socket"] = rr_socket
        else:
            self.conn_config["host"] = config.get("rr_host") or config.get("host", "127.0.0.1")
            self.conn_config["port"] = rr_port
        self.conn_config["user"] = config.get("rr_user") or config.get("user", "root")
        self.conn_config["password"] = config.get("rr_password") or config.get("password", "")

    def start(self):
        """Start the background replica health-check thread."""
        if not self.enabled:
            return
        # Reset state from any previous step
        self._stop.clear()
        # Don't clear _crashed — if it crashed, it stays crashed

        # Verify initial connectivity
        if not self._check_health():
            logger.warning("Read replica not reachable at startup — "
                          "it may have already crashed!")
            self._crash_time = time.strftime("%Y-%m-%d %H:%M:%S")
            self._crash_error = "Read replica unreachable at monitor start"
            self._crashed.set()
            return

        logger.info(f"Read replica monitor started (checking every {self.check_interval}s)")
        conn_desc = self.conn_config.get("unix_socket") or \
            f"{self.conn_config.get('host')}:{self.conn_config.get('port')}"
        logger.info(f"  Replica: {conn_desc}")
        if self.datadir:
            logger.info(f"  Datadir: {self.datadir}")

        self._thread = threading.Thread(target=self._monitor_loop, daemon=True,
                                         name="ReplicaMonitor")
        self._thread.start()

    def stop(self):
        """Stop the monitoring thread."""
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)

    @property
    def crashed(self) -> bool:
        return self._crashed.is_set()

    @property
    def crash_event(self) -> threading.Event:
        return self._crashed

    def _check_health(self) -> bool:
        """Single health check against the replica."""
        cfg = dict(self.conn_config)
        cfg["connection_timeout"] = 10
        try:
            conn = mysql.connector.connect(**cfg)
            cursor = conn.cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            # Capture replication status
            try:
                cursor.execute("SHOW REPLICA STATUS")
                row = cursor.fetchone()
                if row:
                    # Store column names and values
                    desc = [d[0] for d in cursor.description]
                    self._last_repl_status = dict(zip(desc, row))
            except Exception:
                try:
                    cursor.execute("SHOW SLAVE STATUS")
                    row = cursor.fetchone()
                    if row:
                        desc = [d[0] for d in cursor.description]
                        self._last_repl_status = dict(zip(desc, row))
                except Exception:
                    pass
            cursor.close()
            conn.close()
            return True
        except Exception as e:
            return False

    def _monitor_loop(self):
        """Background thread: periodically check replica health."""
        consecutive_failures = 0
        while not self._stop.is_set():
            self._stop.wait(timeout=self.check_interval)
            if self._stop.is_set():
                break

            if self._check_health():
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                if consecutive_failures >= 3:
                    # 3 consecutive failures = replica is down
                    self._crash_time = time.strftime("%Y-%m-%d %H:%M:%S")
                    self._crash_error = f"Read replica unreachable after {consecutive_failures} checks"
                    self._crashed.set()
                    logger.error(f"READ REPLICA CRASH DETECTED at {self._crash_time}!")
                    logger.error(f"  {self._crash_error}")
                    break
                else:
                    logger.warning(f"Replica health check failed ({consecutive_failures}/3)")

    def get_crash_info(self) -> dict:
        """Return crash diagnostics for bug report."""
        info = {
            "crash_time": self._crash_time,
            "crash_error": self._crash_error,
            "replica_conn": {k: v for k, v in self.conn_config.items() if k != "password"},
            "datadir": self.datadir,
            "error_log": self.error_log,
        }
        if self._last_repl_status:
            # Include key replication fields
            for key in ["Relay_Master_Log_File", "Exec_Master_Log_Pos",
                        "Relay_Log_File", "Relay_Log_Pos",
                        "Seconds_Behind_Master", "Seconds_Behind_Source",
                        "Last_Error", "Last_IO_Error", "Last_SQL_Error",
                        "Slave_IO_Running", "Slave_SQL_Running",
                        "Replica_IO_Running", "Replica_SQL_Running",
                        "Source_Log_File", "Read_Source_Log_Pos"]:
                if key in self._last_repl_status:
                    info[key] = self._last_repl_status[key]
        return info

    def create_crash_report(self, bug_collector, step_num: int, step_log_dir: str,
                            config: dict, general_log_file: str = None,
                            primary_conn_config: dict = None) -> str:
        """Create a detailed bug report for a replica crash with repro scripts."""
        crash_info = self.get_crash_info()
        bug_dir = bug_collector.create_bug_report(
            step=step_num,
            error_type="read_replica_crash",
            details=crash_info,
            datadir=self.datadir,
            error_log=self.error_log,
            mysqld_path=config.get("mysqld"),
            step_log_dir=step_log_dir,
            config=config,
        )

        if not bug_dir:
            return bug_dir

        # Build primary mysql client command
        if primary_conn_config:
            p_host = primary_conn_config.get("host", "127.0.0.1")
            p_port = primary_conn_config.get("port", 3306)
            p_user = primary_conn_config.get("user", "root")
            p_sock = primary_conn_config.get("unix_socket")
            if p_sock:
                mysql_primary = f"mysql -u {p_user} -S {p_sock} -f"
            else:
                mysql_primary = f"mysql -h {p_host} -P {p_port} -u {p_user} -f"
        else:
            mysql_primary = "mysql -h 127.0.0.1 -P 3306 -u root -f"

        # Build replica mysql client command
        rr_sock = self.conn_config.get("unix_socket")
        if rr_sock:
            mysql_replica = f"mysql -u {self.conn_config.get('user', 'root')} -S {rr_sock}"
        else:
            mysql_replica = (f"mysql -h {self.conn_config.get('host', '127.0.0.1')} "
                           f"-P {self.conn_config.get('port', 3307)} "
                           f"-u {self.conn_config.get('user', 'root')}")

        db_name = config.get("database", "rampage_db")
        repro_dir = os.path.join(bug_dir, "repro_bundle")
        os.makedirs(repro_dir, exist_ok=True)

        # Parse general log to extract per-thread SQL files
        thread_sql_files = []
        if general_log_file and os.path.exists(general_log_file):
            try:
                threads = {}
                with open(general_log_file) as f:
                    for line in f:
                        parts = line.strip().split("\t")
                        if len(parts) >= 3:
                            conn_id = parts[1] if len(parts) > 1 else ""
                            cmd = parts[2] if len(parts) > 2 else ""
                            sql = parts[3] if len(parts) > 3 else ""
                            if cmd == "Query" and sql:
                                skip = any(s in sql.upper() for s in [
                                    "SET NAMES", "SELECT @@VERSION", "SHOW WARNINGS",
                                    "SET SESSION", "SET GLOBAL",
                                ])
                                if not skip:
                                    if conn_id not in threads:
                                        threads[conn_id] = []
                                    threads[conn_id].append(sql)

                for conn_id, sqls in threads.items():
                    if not sqls:
                        continue
                    fname = f"thread_{conn_id}.sql"
                    fpath = os.path.join(repro_dir, fname)
                    with open(fpath, "w") as tf:
                        tf.write(f"USE {db_name};\n")
                        for sql in sqls:
                            tf.write(f"{sql};\n")
                    thread_sql_files.append(fname)

                logger.info(f"Extracted {len(thread_sql_files)} thread SQL files from general log")
            except Exception as e:
                logger.warning(f"Failed to parse general log: {e}")

        # Generate repro_rr_crash.sh
        repro_script = os.path.join(repro_dir, "repro_rr_crash.sh")
        try:
            with open(repro_script, "w") as f:
                f.write("#!/bin/bash\n")
                f.write("# Reproduction script for READ REPLICA CRASH\n")
                f.write("# This replays SQL against the PRIMARY server.\n")
                f.write("# Replication applies changes to the replica, triggering the crash.\n")
                f.write("#\n")
                f.write("# Prerequisites:\n")
                f.write("#   1. Primary server running with binlog enabled\n")
                f.write("#   2. Replica server running and replicating from the primary\n")
                f.write("#   3. Replication is healthy (SHOW REPLICA STATUS → IO/SQL running)\n")
                f.write("#\n")
                f.write(f"# Primary: {mysql_primary}\n")
                f.write(f"# Replica: {mysql_replica}\n")
                f.write(f"# Crash time: {self._crash_time}\n")
                f.write(f"#\n")
                f.write("set -e\n\n")

                f.write(f"PRIMARY=\"{mysql_primary}\"\n")
                f.write(f"REPLICA=\"{mysql_replica}\"\n")
                f.write(f"DB=\"{db_name}\"\n")
                f.write(f"SCRIPT_DIR=\"$(cd \"$(dirname \"$0\")\" && pwd)\"\n\n")

                # Step 1: Verify replication is healthy
                f.write("echo '=== Step 1: Verify replication is healthy ==='\n")
                f.write("$REPLICA -e \"SHOW REPLICA STATUS\\G\" 2>/dev/null || "
                        "$REPLICA -e \"SHOW SLAVE STATUS\\G\"\n")
                f.write("echo ''\n\n")

                # Step 2: Create database and tables on primary
                f.write("echo '=== Step 2: Create database and tables on PRIMARY ==='\n")
                if os.path.exists(os.path.join(repro_dir, "repro_setup.sql")):
                    f.write("$PRIMARY < $SCRIPT_DIR/repro_setup.sql\n")
                else:
                    f.write(f"$PRIMARY -e \"CREATE DATABASE IF NOT EXISTS {db_name}\"\n")
                f.write("echo 'Tables created on primary (will replicate to replica)'\n")
                f.write("sleep 2\n\n")

                # Step 3: Verify replica has the tables
                f.write("echo '=== Step 3: Verify replica received tables ==='\n")
                f.write(f"$REPLICA -D $DB -e \"SHOW TABLES\" || "
                        "echo 'WARNING: Replica may not have synced yet'\n")
                f.write("sleep 1\n\n")

                # Step 4: Replay SQL against primary in parallel
                f.write("echo '=== Step 4: Replay workload against PRIMARY ==='\n")
                f.write("echo 'SQL threads replaying in parallel...'\n")
                f.write("PIDS=()\n")
                if thread_sql_files:
                    for sql_file in thread_sql_files:
                        f.write(f"$PRIMARY -D $DB -f < $SCRIPT_DIR/{sql_file} &\n")
                        f.write("PIDS+=($!)\n")
                else:
                    f.write("echo 'No thread SQL files found — general log may not have been enabled'\n")
                    f.write("echo 'Run rampage with --general-log to capture SQL for reproduction'\n")
                f.write("\n")

                # Step 5: Monitor replica while SQL runs
                f.write("echo '=== Step 5: Monitor replica for crash ==='\n")
                f.write("echo 'Checking replica health every 2 seconds...'\n")
                f.write("CRASHED=0\n")
                f.write("while true; do\n")
                f.write("    # Check if any SQL replay is still running\n")
                f.write("    ALIVE=0\n")
                f.write("    for PID in \"${PIDS[@]}\"; do\n")
                f.write("        kill -0 $PID 2>/dev/null && ALIVE=$((ALIVE+1))\n")
                f.write("    done\n")
                f.write("    [ $ALIVE -eq 0 ] && break\n\n")
                f.write("    # Check replica health\n")
                f.write("    if ! $REPLICA -e 'SELECT 1' > /dev/null 2>&1; then\n")
                f.write("        echo '*** REPLICA CRASH DETECTED ***'\n")
                f.write("        CRASHED=1\n")
                f.write("        break\n")
                f.write("    fi\n")
                f.write("    sleep 2\n")
                f.write("done\n\n")

                f.write("# Wait for remaining SQL threads\n")
                f.write("for PID in \"${PIDS[@]}\"; do\n")
                f.write("    wait $PID 2>/dev/null || true\n")
                f.write("done\n\n")

                f.write("if [ $CRASHED -eq 1 ]; then\n")
                f.write("    echo 'Replica crashed! Check replica error log for details.'\n")
                f.write("    exit 1\n")
                f.write("else\n")
                f.write("    echo 'All SQL replayed. Replica survived.'\n")
                f.write("    echo 'Checking final replication status...'\n")
                f.write("    sleep 5\n")
                f.write("    $REPLICA -e \"SHOW REPLICA STATUS\\G\" 2>/dev/null || "
                        "$REPLICA -e \"SHOW SLAVE STATUS\\G\"\n")
                f.write("    exit 0\n")
                f.write("fi\n")

            os.chmod(repro_script, 0o755)
            logger.info(f"Replica crash repro script: {repro_script}")
        except Exception as e:
            logger.warning(f"Failed to generate repro script: {e}")

        # Save replica crash info
        rr_info_file = os.path.join(bug_dir, "replica_crash_info.txt")
        try:
            with open(rr_info_file, "w") as f:
                f.write("=" * 60 + "\n")
                f.write("READ REPLICA CRASH REPORT\n")
                f.write("=" * 60 + "\n\n")
                f.write(f"Crash time: {crash_info.get('crash_time')}\n")
                f.write(f"Error: {crash_info.get('crash_error')}\n\n")

                conn_desc = self.conn_config.get("unix_socket") or \
                    f"{self.conn_config.get('host')}:{self.conn_config.get('port')}"
                f.write(f"Primary: {mysql_primary}\n")
                f.write(f"Replica: {conn_desc}\n")
                f.write(f"Replica datadir: {self.datadir or 'not specified'}\n")
                f.write(f"Replica error log: {self.error_log or 'not specified'}\n\n")

                f.write("Reproduction:\n")
                f.write(f"  bash {repro_script}\n\n")

                if self._last_repl_status:
                    f.write("Last known replication status:\n")
                    f.write("-" * 40 + "\n")
                    for key in sorted(self._last_repl_status.keys()):
                        f.write(f"  {key}: {self._last_repl_status[key]}\n")
                f.write("\n")

                if self.error_log and os.path.exists(self.error_log):
                    f.write("Replica error log (last 100 lines):\n")
                    f.write("-" * 40 + "\n")
                    try:
                        with open(self.error_log) as ef:
                            lines = ef.readlines()
                            for line in lines[-100:]:
                                f.write(f"  {line}")
                    except Exception:
                        f.write("  (could not read error log)\n")

            logger.info(f"Replica crash info saved: {rr_info_file}")
        except Exception as e:
            logger.warning(f"Failed to write replica crash info: {e}")

        # Preserve replica datadir
        if self.datadir and os.path.isdir(self.datadir):
            preserved = os.path.join(bug_dir, "replica_datadir")
            try:
                shutil.copytree(self.datadir, preserved, dirs_exist_ok=True)
                logger.info(f"Replica datadir preserved: {preserved}")
            except Exception as e:
                logger.warning(f"Failed to preserve replica datadir: {e}")

        # Generate README
        readme = os.path.join(repro_dir, "README.txt")
        try:
            with open(readme, "w") as f:
                f.write("READ REPLICA CRASH — Reproduction Guide\n")
                f.write("=" * 50 + "\n\n")
                f.write("This bug was caused by SQL executed on the PRIMARY server.\n")
                f.write("The changes replicated to the read replica, which then crashed.\n\n")
                f.write("To reproduce:\n\n")
                f.write("1. Set up a primary-replica replication pair\n")
                f.write("2. Ensure replication is healthy:\n")
                f.write(f"   {mysql_replica} -e 'SHOW REPLICA STATUS\\G'\n\n")
                f.write("3. Run the repro script (replays SQL against PRIMARY):\n")
                f.write(f"   bash {os.path.basename(repro_script)}\n\n")
                f.write("4. The script monitors the replica for crashes.\n")
                f.write("   If the replica crashes, it exits with code 1.\n\n")
                f.write("Thread SQL files:\n")
                for sf in thread_sql_files:
                    f.write(f"  {sf}\n")
                if not thread_sql_files:
                    f.write("  (none — run rampage with --general-log to capture)\n")
        except Exception:
            pass

        return bug_dir


class BugCollector:
    """Collects and saves bug-related information when issues are found.
    Includes crash forensics: core file analysis, stack traces, SQL replay scripts."""

    def __init__(self, base_dir: str):
        self.base_dir = base_dir
        self.bug_count = 0
        os.makedirs(base_dir, exist_ok=True)

    def create_bug_report(self, step: int, error_type: str, details: dict,
                          datadir: str = None, error_log: str = None,
                          mysqld_path: str = None, step_log_dir: str = None,
                          config: dict = None) -> str:
        """Create a bug directory with all relevant information."""
        self.bug_count += 1
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bug_dir = os.path.join(self.base_dir, f"bug_{self.bug_count}_{timestamp}")
        os.makedirs(bug_dir, exist_ok=True)

        # Save bug info
        info = {
            "bug_id": self.bug_count,
            "step": step,
            "timestamp": timestamp,
            "error_type": error_type,
            "details": details,
        }

        # Save reproduction command
        if config:
            info["reproduction_command"] = self._build_repro_command(config)
            info["seed"] = config.get("seed")
            info["step_at_crash"] = step

        with open(os.path.join(bug_dir, "bug_info.json"), "w") as f:
            json.dump(info, f, indent=2, default=str)

        # Copy data directory snapshot
        if datadir and os.path.exists(datadir):
            try:
                dest = os.path.join(bug_dir, "datadir_snapshot")
                shutil.copytree(datadir, dest, dirs_exist_ok=True)
                logger.info(f"Datadir saved to {dest}")
            except Exception as e:
                logger.warning(f"Failed to copy datadir: {e}")

        # Copy error log
        if error_log and os.path.exists(error_log):
            try:
                shutil.copy2(error_log, os.path.join(bug_dir, "error.log"))
            except Exception:
                pass

        # Find and analyze core file
        core_info = self._analyze_core_file(datadir, mysqld_path, bug_dir)
        if core_info:
            info["core_file"] = core_info
            # Rewrite bug_info with core info
            with open(os.path.join(bug_dir, "bug_info.json"), "w") as f:
                json.dump(info, f, indent=2, default=str)

        # Copy per-thread crash logs from step_log_dir
        if step_log_dir:
            self._collect_crash_logs(step_log_dir, bug_dir)

        # Generate reproduction script
        self._generate_repro_script(bug_dir, config, step_log_dir)

        logger.warning(f"Bug #{self.bug_count} saved to {bug_dir}")
        return bug_dir

    def _analyze_core_file(self, datadir: str, mysqld_path: str, bug_dir: str) -> dict:
        """Find core file in datadir and extract stack trace using gdb."""
        if not datadir:
            return None

        # Search for core files
        core_file = None
        search_dirs = [datadir, os.path.dirname(datadir) if datadir else None, "/tmp", "."]
        for d in search_dirs:
            if not d or not os.path.exists(d):
                continue
            for f in os.listdir(d):
                if f.startswith("core") or f.endswith(".core"):
                    candidate = os.path.join(d, f)
                    # Check if recent (within last 10 minutes)
                    try:
                        age = time.time() - os.path.getmtime(candidate)
                        if age < 600:  # 10 minutes
                            core_file = candidate
                            break
                    except OSError:
                        continue
            if core_file:
                break

        if not core_file:
            logger.info("No recent core file found in datadir")
            return None

        logger.info(f"Found core file: {core_file}")
        result = {"core_file_path": core_file}

        # Copy core file to bug dir (can be huge, so try symlink first)
        try:
            core_dest = os.path.join(bug_dir, os.path.basename(core_file))
            try:
                os.symlink(core_file, core_dest)
                result["core_saved_as"] = f"symlink -> {core_file}"
            except OSError:
                shutil.copy2(core_file, core_dest)
                result["core_saved_as"] = core_dest
        except Exception as e:
            result["core_copy_error"] = str(e)

        # Try to get stack trace with gdb
        stacktrace = self._get_gdb_stacktrace(core_file, mysqld_path, bug_dir)
        if stacktrace:
            result["stacktrace_file"] = os.path.join(bug_dir, "stacktrace.txt")
            result["crash_function"] = self._extract_crash_function(stacktrace)

        return result

    def _get_gdb_stacktrace(self, core_file: str, mysqld_path: str, bug_dir: str) -> str:
        """Extract stack trace from core file using gdb."""
        # Try to find mysqld binary
        mysqld = mysqld_path
        if not mysqld:
            # Try common locations
            for p in ["/usr/sbin/mysqld", "/usr/local/mysql/bin/mysqld",
                      "/usr/bin/mysqld"]:
                if os.path.exists(p):
                    mysqld = p
                    break

        if not mysqld:
            # Try to find from core file using 'file' command
            try:
                import subprocess
                out = subprocess.run(["file", core_file], capture_output=True, text=True, timeout=10)
                # Parse "from 'mysqld'" or similar
                if "from '" in out.stdout:
                    binary_name = out.stdout.split("from '")[1].split("'")[0]
                    # Try 'which'
                    which = subprocess.run(["which", binary_name], capture_output=True, text=True, timeout=5)
                    if which.returncode == 0:
                        mysqld = which.stdout.strip()
            except Exception:
                pass

        if not mysqld:
            logger.warning("Cannot find mysqld binary for gdb analysis. "
                          "Use --mysqld /path/to/mysqld to enable stack trace extraction.")
            return None

        try:
            import subprocess
            # GDB batch commands for full stack trace
            gdb_commands = [
                "set pagination off",
                "set logging on",
                "bt full",
                "info threads",
                "thread apply all bt",
                "quit",
            ]
            gdb_script = os.path.join(bug_dir, "gdb_commands.txt")
            with open(gdb_script, "w") as f:
                for cmd in gdb_commands:
                    f.write(cmd + "\n")

            result = subprocess.run(
                ["gdb", "-batch", "-x", gdb_script, mysqld, core_file],
                capture_output=True, text=True, timeout=120,
            )

            stacktrace = result.stdout + result.stderr
            st_file = os.path.join(bug_dir, "stacktrace.txt")
            with open(st_file, "w") as f:
                f.write(f"=== GDB Stack Trace ===\n")
                f.write(f"Core file: {core_file}\n")
                f.write(f"Binary: {mysqld}\n")
                f.write(f"{'=' * 72}\n\n")
                f.write(stacktrace)

            logger.info(f"Stack trace saved to {st_file}")
            return stacktrace

        except FileNotFoundError:
            logger.warning("gdb not found — install gdb for automatic stack trace extraction")
            # Try lldb as fallback
            try:
                result = subprocess.run(
                    ["lldb", "-c", core_file, "-o", "bt all", "-o", "quit"],
                    capture_output=True, text=True, timeout=120,
                )
                stacktrace = result.stdout + result.stderr
                st_file = os.path.join(bug_dir, "stacktrace.txt")
                with open(st_file, "w") as f:
                    f.write(stacktrace)
                return stacktrace
            except Exception:
                pass
            return None
        except subprocess.TimeoutExpired:
            logger.warning("gdb timed out analyzing core file")
            return None
        except Exception as e:
            logger.warning(f"gdb analysis failed: {e}")
            return None

    def _extract_crash_function(self, stacktrace: str) -> str:
        """Extract the function name where the crash occurred from stack trace."""
        lines = stacktrace.split("\n")
        for line in lines:
            # Look for frame #0 or signal handler frame
            if line.strip().startswith("#0 ") or "signal handler" in line.lower():
                # Extract function name
                parts = line.strip().split()
                for i, p in enumerate(parts):
                    if p == "in" and i + 1 < len(parts):
                        return parts[i + 1].split("(")[0]
                    if "(" in p and "#" in line[:5]:
                        return p.split("(")[0]
        return "unknown"

    def _collect_crash_logs(self, step_log_dir: str, bug_dir: str):
        """Copy crash trail and thread log files to bug report."""
        if not step_log_dir or not os.path.exists(step_log_dir):
            return
        log_dest = os.path.join(bug_dir, "thread_logs")
        os.makedirs(log_dest, exist_ok=True)
        for f in os.listdir(step_log_dir):
            if (f.startswith("crash_trail_") or f.startswith("crash-") or
                    f.startswith("thread-") or f == "CRASH_SUMMARY.log"):
                try:
                    shutil.copy2(os.path.join(step_log_dir, f), os.path.join(log_dest, f))
                except Exception:
                    pass

    def _build_repro_command(self, config: dict) -> str:
        """Build the rampage command line that can reproduce this crash."""
        parts = ["rampage"]
        key_map = {
            "host": "--host", "port": "--port", "user": "--user",
            "password": "--password", "socket": "--socket",
            "tables": "--tables", "records": "--records",
            "threads": "--threads", "seconds": "--seconds", "steps": "--steps",
            "seed": "--seed",
            "trx_size": "--trx-size", "trx_prb_k": "--trx-prb-k",
            "commit_ratio": "--commit-ratio",
            "insert_row": "--insert-row", "update_row": "--update-row",
            "update_with_cond": "--update-with-cond",
            "update_join": "--update-join", "update_subquery": "--update-subquery",
            "delete_row": "--delete-row", "delete_join": "--delete-join",
            "replace_row": "--replace-row",
            "select_row": "--select-row", "select_all": "--select-all",
            "set_session": "--set-session", "set_global": "--set-global",
        }
        for key, flag in key_map.items():
            val = config.get(key)
            if val is not None and val != "" and val != 0:
                parts.append(f"{flag} {val}")

        if config.get("exact_initial_records"):
            parts.append("--exact-initial-records")

        return " ".join(parts)

    def _generate_repro_script(self, bug_dir: str, config: dict, step_log_dir: str):
        """Generate a shell script that attempts to reproduce the crash."""
        script_file = os.path.join(bug_dir, "reproduce.sh")
        try:
            with open(script_file, "w") as f:
                f.write("#!/bin/bash\n")
                f.write("# Auto-generated crash reproduction script\n")
                f.write(f"# Bug #{self.bug_count}\n")
                f.write(f"# Generated: {datetime.now().isoformat()}\n\n")

                f.write("# === METHOD 1: Exact re-run (same seed) ===\n")
                if config:
                    cmd = self._build_repro_command(config)
                    f.write(f"echo 'Attempting full reproduction with same seed...'\n")
                    f.write(f"{cmd}\n\n")

                    # Fast reproduction: skip to the crash step
                    step_num = config.get("_current_step", 0)
                    if step_num > 1:
                        f.write(f"# === METHOD 1b: Run all steps up to crash step ===\n")
                        f.write(f"echo 'Running steps 1..{step_num} with full workload...'\n")
                        f.write(f"{cmd} --till-step {step_num}\n\n")

                        f.write(f"# === METHOD 1c: Skip directly to crash step (fast) ===\n")
                        f.write(f"echo 'Fast reproduction — skipping to step {step_num}...'\n")
                        f.write(f"{cmd} --only-step {step_num}\n\n")

                f.write("# === METHOD 2: Single-thread SQL replay ===\n")
                f.write("# For each thread's crash log, replay the SQL sequentially:\n")
                if step_log_dir and os.path.exists(step_log_dir):
                    for fn in sorted(os.listdir(step_log_dir)):
                        if fn.startswith("crash-thread-"):
                            f.write(f"# mysql -h $HOST -P $PORT -u root < {fn}\n")

                f.write("\n# === METHOD 3: Core file analysis ===\n")
                f.write("# If a core file exists in the datadir:\n")
                f.write("# gdb /path/to/mysqld /path/to/core -ex 'bt full' -ex 'info threads' -ex 'thread apply all bt' -ex 'quit'\n\n")

                f.write("# === METHOD 4: Check MySQL error log ===\n")
                f.write("# The error log often contains the crash stack trace:\n")
                f.write("# grep -A 50 'Signal' /path/to/error.log\n")
                f.write("# grep -A 50 'Assertion' /path/to/error.log\n")

            os.chmod(script_file, 0o755)
        except Exception:
            pass

    # ──────────────────────────────────────────────────────────────────────
    #  Crash reproduction bundle (general log based)
    # ──────────────────────────────────────────────────────────────────────

    def generate_crash_bundle(self, bug_dir: str, general_log_file: str,
                               server_info: dict, metadata, config: dict,
                               step_variables: list, conn_config: dict) -> str:
        """Generate a self-contained crash reproduction bundle.

        Creates:
          repro_bundle/
            repro_setup.sql           — CREATE TABLE + INSERT data
            repro_variables.sql       — SET GLOBAL/SESSION from the run
            thread_NN_tidNNN.sql      — per-thread SQL from general log
            repro1_from_datadir.sh    — start server from saved datadir, replay
            repro2_full_setup.sh      — create tables fresh, replay
            README.txt                — usage instructions
        """
        bundle_dir = os.path.join(bug_dir, "repro_bundle")
        os.makedirs(bundle_dir, exist_ok=True)

        db_name = conn_config.get("database", "rampage_db")
        host = conn_config.get("host", "127.0.0.1")
        port = conn_config.get("port", 3306)
        user = conn_config.get("user", "root")
        mysqld_binary = (config.get("mysqld")
                         or server_info.get("mysqld_binary", ""))
        basedir = server_info.get("basedir", "")
        datadir_server = server_info.get("datadir", "")

        # --- 1. Parse general log → per-thread SQL files ---
        thread_sql_files = {}
        if general_log_file and os.path.exists(general_log_file):
            thread_sql_files = self._parse_general_log(
                general_log_file, bundle_dir, db_name)
            logger.info(f"General log parsed: {len(thread_sql_files)} client threads extracted")
        else:
            logger.warning("General log not available — using crash trail files as fallback")
            thread_logs_dir = os.path.join(bug_dir, "thread_logs")
            if os.path.exists(thread_logs_dir):
                idx = 0
                for fn in sorted(os.listdir(thread_logs_dir)):
                    if (fn.startswith("crash_trail_") or fn.startswith("crash-")) \
                            and fn.endswith(".log"):
                        dest_name = f"thread_{idx:02d}_from_trail.sql"
                        src = os.path.join(thread_logs_dir, fn)
                        dest = os.path.join(bundle_dir, dest_name)
                        # Convert trail format to plain SQL
                        self._trail_to_sql(src, dest, db_name)
                        thread_sql_files[dest_name] = dest
                        idx += 1

        # --- 2. repro_setup.sql ---
        setup_file = os.path.join(bundle_dir, "repro_setup.sql")
        self._generate_setup_sql(setup_file, metadata, db_name)

        # --- 3. repro_variables.sql ---
        vars_file = os.path.join(bundle_dir, "repro_variables.sql")
        self._generate_variables_sql(vars_file, step_variables, server_info)

        # --- 4. repro1_from_datadir.sh ---
        repro1 = os.path.join(bundle_dir, "repro1_from_datadir.sh")
        self._generate_repro1(repro1, bug_dir, thread_sql_files,
                              mysqld_binary, basedir, host, port, user, db_name)

        # --- 5. repro2_full_setup.sh ---
        repro2 = os.path.join(bundle_dir, "repro2_full_setup.sh")
        self._generate_repro2(repro2, thread_sql_files,
                              host, port, user, db_name)

        # --- 6. README ---
        self._generate_bundle_readme(bundle_dir, thread_sql_files, config)

        logger.info(f"Crash reproduction bundle: {bundle_dir}")
        return bundle_dir

    # ── general-log parser ────────────────────────────────────────────────

    def _parse_general_log(self, log_file: str, output_dir: str,
                           db_name: str) -> dict:
        """Parse MySQL general log → per-connection SQL files.

        General log FILE format (tab-separated):
          2024-01-15T10:30:00.123456Z\t  123\tQuery\tSELECT 1
          2024-01-15T10:30:01.000000Z\t  123\tQuery\tINSERT INTO ...
          \t\t  123\tQuery\tUPDATE ...  (continuation, timestamp may be empty)
        Fields: timestamp \t thread_id \t command \t argument
        """
        conn_sqls = {}  # connection_id -> [(timestamp, sql)]

        try:
            with open(log_file, "r", errors="replace") as f:
                for line in f:
                    line = line.rstrip("\n\r")
                    if not line:
                        continue
                    parts = line.split("\t")
                    # Need at least: timestamp, thread_id, command
                    # But timestamp can be empty on continuation lines
                    # Strategy: find the thread_id field (purely numeric after strip)
                    # then command field, then argument field
                    ts = ""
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
                            # SQL is everything after the command field
                            sql = "\t".join(parts[i + 1:]).strip() if i + 1 < len(parts) else ""
                            break
                        if conn_id is None:
                            # This is probably the timestamp field
                            ts = stripped

                    if conn_id is None or command is None:
                        continue

                    if command == "Init DB":
                        # Connection selected a database — convert to USE statement
                        if sql:
                            conn_sqls.setdefault(conn_id, []).append(
                                (ts, f"USE `{sql.strip()}`"))
                        continue

                    if command != "Query":
                        continue
                    if not sql:
                        continue

                    # Skip internal noise
                    sql_up = sql.strip().upper()
                    if any(sql_up.startswith(s) for s in (
                        "SET NAMES", "SELECT @@VERSION_COMMENT",
                        "SHOW WARNINGS",
                    )):
                        continue

                    conn_sqls.setdefault(conn_id, []).append((ts, sql))

        except Exception as e:
            logger.warning(f"Error parsing general log: {e}")
            return {}

        # Write per-connection SQL files
        thread_files = {}
        for idx, (cid, entries) in enumerate(sorted(conn_sqls.items())):
            if not entries:
                continue
            fname = f"thread_{idx:02d}_tid{cid}.sql"
            fpath = os.path.join(output_dir, fname)
            try:
                with open(fpath, "w") as f:
                    f.write(f"-- Connection ID: {cid}\n")
                    f.write(f"-- Queries: {len(entries)}\n")
                    f.write(f"-- Source: MySQL general log\n\n")
                    # Ensure database is selected at the start
                    # Check if the first few entries already have a USE statement
                    has_use = any(e[1].strip().upper().startswith("USE ")
                                  for e in entries[:5])
                    if not has_use and db_name:
                        f.write(f"USE `{db_name}`;\n\n")
                    for ts, sql in entries:
                        sql = sql.rstrip("; \t")
                        if sql:
                            if ts:
                                f.write(f"-- {ts}\n")
                            f.write(f"{sql};\n")
                thread_files[fname] = fpath
            except Exception:
                pass

        return thread_files

    def _trail_to_sql(self, trail_path: str, sql_path: str, db_name: str = ""):
        """Convert a crash_trail log into a plain .sql replay file."""
        try:
            with open(trail_path, "r") as src, open(sql_path, "w") as dst:
                dst.write(f"-- Converted from {os.path.basename(trail_path)}\n\n")
                if db_name:
                    dst.write(f"USE `{db_name}`;\n\n")
                for line in src:
                    line = line.rstrip("\n")
                    if line.startswith("--"):
                        dst.write(f"{line}\n")
                        continue
                    if line and not line.startswith("--"):
                        # Strip trailing status comments like /* OK */ or /* FAIL: ... */
                        stripped = line
                        if "/*" in stripped:
                            stripped = stripped[:stripped.rfind("/*")].rstrip()
                        if stripped:
                            if not stripped.endswith(";"):
                                stripped += ";"
                            dst.write(f"{stripped}\n")
        except Exception:
            pass

    # ── repro_setup.sql ───────────────────────────────────────────────────

    def _generate_setup_sql(self, filepath: str, metadata, db_name: str):
        """CREATE TABLE + INSERT sample data for all tables."""
        try:
            from .models import random_value_for_column
            with open(filepath, "w") as f:
                f.write("-- Crash reproduction: table + data setup\n")
                f.write(f"-- Generated: {datetime.now().isoformat()}\n\n")
                f.write(f"CREATE DATABASE IF NOT EXISTS `{db_name}`;\n")
                f.write(f"USE `{db_name}`;\n\n")

                for tname in metadata.table_names():
                    table = metadata.get_table(tname)
                    if not table:
                        continue
                    f.write(f"-- Table: {tname}\n")
                    f.write(f"DROP TABLE IF EXISTS `{tname}`;\n")
                    f.write(f"{table.get_create_sql()};\n\n")

                    non_gen = table.all_non_generated()
                    if not non_gen:
                        continue
                    col_names = ", ".join(f"`{c.name}`" for c in non_gen)
                    batch = 50
                    total = 100
                    for start in range(0, total, batch):
                        rows = []
                        for _ in range(batch):
                            try:
                                vals = [random_value_for_column(c) for c in non_gen]
                                rows.append(f"  ({', '.join(vals)})")
                            except Exception:
                                pass
                        if rows:
                            f.write(f"INSERT IGNORE INTO `{tname}` ({col_names}) VALUES\n")
                            f.write(",\n".join(rows))
                            f.write(";\n")
                    f.write("\n")

            logger.info(f"Setup SQL: {filepath}")
        except Exception as e:
            logger.warning(f"Failed to generate setup SQL: {e}")

    # ── repro_variables.sql ───────────────────────────────────────────────

    def _generate_variables_sql(self, filepath: str, step_variables: list,
                                server_info: dict):
        """SET GLOBAL statements that were active at crash time."""
        try:
            with open(filepath, "w") as f:
                f.write("-- Crash reproduction: server variables\n")
                f.write(f"-- Generated: {datetime.now().isoformat()}\n")
                ver = server_info.get("version", "unknown")
                f.write(f"-- Server: {ver}\n\n")

                # Workload-engine pre-settings
                f.write("-- Pre-workload dirty-page settings:\n")
                f.write("SET GLOBAL innodb_flush_log_at_trx_commit = 0;\n")
                f.write("SET GLOBAL innodb_max_dirty_pages_pct = 99;\n")
                f.write("SET GLOBAL innodb_max_dirty_pages_pct_lwm = 0;\n")
                f.write("SET GLOBAL innodb_io_capacity = 50;\n")
                f.write("SET GLOBAL innodb_io_capacity_max = 100;\n")
                f.write("SET GLOBAL innodb_adaptive_flushing = OFF;\n\n")

                if step_variables:
                    f.write("-- Step-level variables applied before crash:\n")
                    for sql in step_variables:
                        sql = sql.rstrip("; ")
                        f.write(f"{sql};\n")
                    f.write("\n")

            logger.info(f"Variables SQL: {filepath}")
        except Exception as e:
            logger.warning(f"Failed to generate variables SQL: {e}")

    # ── repro1_from_datadir.sh ────────────────────────────────────────────

    def _generate_repro1(self, filepath: str, bug_dir: str,
                         thread_files: dict, mysqld_binary: str,
                         basedir: str, host: str, port: int,
                         user: str, db_name: str):
        """Script: start server from saved datadir, replay per-thread SQLs."""
        datadir_snap = os.path.join(bug_dir, "datadir_snapshot")
        try:
            with open(filepath, "w") as f:
                f.write("#!/bin/bash\n")
                f.write("# ═══════════════════════════════════════════════════════\n")
                f.write("# Crash reproduction — Method 1: from saved datadir\n")
                f.write("# Starts mysqld on the saved datadir, sets variables,\n")
                f.write("# then replays per-thread SQL in parallel.\n")
                f.write(f"# Generated: {datetime.now().isoformat()}\n")
                f.write("# ═══════════════════════════════════════════════════════\n\n")
                f.write("set -e\n\n")

                f.write("# ── Configuration (update if needed) ──\n")
                f.write(f'MYSQLD="{mysqld_binary}"     # mysqld binary\n')
                if basedir:
                    f.write(f'BASEDIR="{basedir}"\n')
                f.write(f'MYSQL="mysql"                # mysql client\n')
                f.write(f'DATADIR="{datadir_snap}"\n')
                f.write(f'PORT={port}\n')
                f.write(f'SOCK="/tmp/rampage_repro.sock"\n')
                f.write(f'USER="{user}"\n')
                f.write(f'DB="{db_name}"\n')
                f.write(f'BUNDLE="$(cd "$(dirname "$0")" && pwd)"\n\n')

                # Kill existing mysqld using same datadir or port
                self._write_kill_existing_mysqld(f)

                # Start server
                f.write("# ── Step 1: Start server from saved datadir ──\n")
                f.write('echo "Starting mysqld from saved datadir..."\n')
                f.write('$MYSQLD --no-defaults \\\n')
                if basedir:
                    f.write('  --basedir="$BASEDIR" \\\n')
                f.write('  --datadir="$DATADIR" \\\n')
                f.write('  --port=$PORT \\\n')
                f.write('  --socket=$SOCK \\\n')
                f.write('  --log-error="$DATADIR/repro_error.log" \\\n')
                f.write('  --core-file \\\n')
                f.write('  &\n')
                f.write('MYSQLD_PID=$!\n')
                f.write('echo "mysqld PID=$MYSQLD_PID"\n\n')

                # Wait ready
                f.write('echo "Waiting for server..."\n')
                f.write('for i in $(seq 1 60); do\n')
                f.write('  $MYSQL -h 127.0.0.1 -P $PORT -u $USER -e "SELECT 1" '
                        '&>/dev/null && break\n')
                f.write('  sleep 1\n')
                f.write('done\n')
                f.write('$MYSQL -h 127.0.0.1 -P $PORT -u $USER -e "SELECT 1" || '
                        '{ echo "Server failed to start"; exit 1; }\n\n')

                # Set variables
                f.write("# ── Step 2: Set server variables ──\n")
                f.write('echo "Setting server variables..."\n')
                f.write('$MYSQL -h 127.0.0.1 -P $PORT -u $USER < '
                        '"$BUNDLE/repro_variables.sql"\n\n')

                # Verify database is accessible (it should exist in the saved datadir)
                f.write("# ── Step 2b: Verify database is accessible ──\n")
                f.write('echo "Verifying database..."\n')
                f.write('$MYSQL -h 127.0.0.1 -P $PORT -u $USER -e "USE \\`$DB\\`" 2>/dev/null\n')
                f.write('if [ $? -ne 0 ]; then\n')
                f.write('  echo "WARNING: Database $DB not found in saved datadir."\n')
                f.write('  echo "Attempting to create it from repro_setup.sql..."\n')
                f.write('  $MYSQL -h 127.0.0.1 -P $PORT -u $USER -f < '
                        '"$BUNDLE/repro_setup.sql" 2>/dev/null || true\n')
                f.write('fi\n\n')

                # Replay threads
                self._write_parallel_replay(f, thread_files, port, user, db_name)

                # Check alive
                f.write('echo ""\n')
                f.write('$MYSQL -h 127.0.0.1 -P $PORT -u $USER -e "SELECT 1" '
                        '&>/dev/null\n')
                f.write('RC=$?\n')
                f.write('if [ $RC -eq 0 ]; then\n')
                f.write('  echo "Server is still alive — crash did NOT reproduce."\n')
                f.write('  echo "Shutting down..."\n')
                f.write('  $MYSQL -h 127.0.0.1 -P $PORT -u $USER -e "SHUTDOWN" '
                        '2>/dev/null || kill $MYSQLD_PID 2>/dev/null\n')
                f.write('else\n')
                f.write('  echo "*** SERVER CRASHED — reproduction successful! ***"\n')
                f.write('  echo "Check $DATADIR/repro_error.log for crash details"\n')
                f.write('  echo "Core file: $(ls -la $DATADIR/core* 2>/dev/null)"\n')
                f.write('fi\n')

            os.chmod(filepath, 0o755)
        except Exception as e:
            logger.warning(f"Failed to generate repro1: {e}")

    # ── repro2_full_setup.sh ──────────────────────────────────────────────

    def _generate_repro2(self, filepath: str, thread_files: dict,
                         host: str, port: int, user: str, db_name: str):
        """Script: create tables from scratch on a running server, replay SQLs."""
        try:
            with open(filepath, "w") as f:
                f.write("#!/bin/bash\n")
                f.write("# ═══════════════════════════════════════════════════════\n")
                f.write("# Crash reproduction — Method 2: full setup from scratch\n")
                f.write("# Assumes a running MySQL server. Creates tables, loads\n")
                f.write("# data, sets variables, then replays per-thread SQL.\n")
                f.write(f"# Generated: {datetime.now().isoformat()}\n")
                f.write("# ═══════════════════════════════════════════════════════\n\n")
                f.write("set -e\n\n")

                f.write("# ── Configuration ──\n")
                f.write(f'MYSQL="mysql"\n')
                f.write(f'HOST="{host}"\n')
                f.write(f'PORT={port}\n')
                f.write(f'USER="{user}"\n')
                f.write(f'DB="{db_name}"\n')
                f.write(f'BUNDLE="$(cd "$(dirname "$0")" && pwd)"\n')
                f.write('CONN="$MYSQL -h $HOST -P $PORT -u $USER"\n\n')

                # Check server
                f.write('echo "Checking server connectivity..."\n')
                f.write('$CONN -e "SELECT 1" || { echo "Cannot connect to server"; exit 1; }\n\n')

                # Setup
                f.write("# ── Step 1: Create tables and load data ──\n")
                f.write('echo "Creating tables and loading data..."\n')
                f.write('$CONN < "$BUNDLE/repro_setup.sql"\n\n')

                # Variables
                f.write("# ── Step 2: Set server variables ──\n")
                f.write('echo "Setting server variables..."\n')
                f.write('$CONN < "$BUNDLE/repro_variables.sql"\n\n')

                # Replay
                self._write_parallel_replay(f, thread_files, port, user, db_name)

                # Check
                f.write('echo ""\n')
                f.write('$CONN -e "SELECT 1" &>/dev/null\n')
                f.write('RC=$?\n')
                f.write('if [ $RC -eq 0 ]; then\n')
                f.write('  echo "Server is still alive — crash did NOT reproduce."\n')
                f.write('else\n')
                f.write('  echo "*** SERVER CRASHED — reproduction successful! ***"\n')
                f.write('fi\n')

            os.chmod(filepath, 0o755)
        except Exception as e:
            logger.warning(f"Failed to generate repro2: {e}")

    def _write_kill_existing_mysqld(self, f):
        """Write bash stanza that finds and kills any mysqld using the same datadir or port."""
        f.write("# ── Kill any existing mysqld using this datadir or port ──\n")
        f.write('echo "Checking for existing mysqld processes..."\n\n')

        # Check by datadir (most reliable — matches the exact instance)
        f.write("# Check by datadir\n")
        f.write('EXISTING_PIDS=$(ps aux 2>/dev/null | grep "[m]ysqld" | '
                'grep -- "$DATADIR" | awk \'{print $2}\')\n')
        f.write('if [ -n "$EXISTING_PIDS" ]; then\n')
        f.write('  echo "Found mysqld process(es) using datadir $DATADIR: $EXISTING_PIDS"\n')
        f.write('  for pid in $EXISTING_PIDS; do\n')
        f.write('    echo "  Killing PID $pid..."\n')
        f.write('    kill $pid 2>/dev/null\n')
        f.write('  done\n')
        f.write('  sleep 2\n')
        f.write('  # Force kill if still alive\n')
        f.write('  for pid in $EXISTING_PIDS; do\n')
        f.write('    kill -0 $pid 2>/dev/null && { echo "  Force killing PID $pid..."; '
                'kill -9 $pid 2>/dev/null; } || true\n')
        f.write('  done\n')
        f.write('  sleep 1\n')
        f.write('fi\n\n')

        # Also check by port (catches instances started with different datadir path but same port)
        f.write("# Check by port\n")
        f.write('PORT_PIDS=$(lsof -ti :$PORT 2>/dev/null || ss -tlnp 2>/dev/null | '
                'grep ":$PORT " | grep -oP "pid=\\K[0-9]+" || true)\n')
        f.write('if [ -n "$PORT_PIDS" ]; then\n')
        f.write('  echo "Found process(es) listening on port $PORT: $PORT_PIDS"\n')
        f.write('  for pid in $PORT_PIDS; do\n')
        f.write('    PNAME=$(ps -p $pid -o comm= 2>/dev/null || true)\n')
        f.write('    if [[ "$PNAME" == *"mysqld"* ]]; then\n')
        f.write('      echo "  Killing mysqld PID $pid on port $PORT..."\n')
        f.write('      kill $pid 2>/dev/null\n')
        f.write('      sleep 2\n')
        f.write('      kill -0 $pid 2>/dev/null && kill -9 $pid 2>/dev/null || true\n')
        f.write('    fi\n')
        f.write('  done\n')
        f.write('  sleep 1\n')
        f.write('fi\n\n')

        # Clean stale socket file
        f.write("# Clean stale socket file\n")
        f.write('rm -f $SOCK 2>/dev/null\n\n')

    def _write_parallel_replay(self, f, thread_files: dict,
                               port: int, user: str, db_name: str):
        """Write the bash stanza that replays all thread SQL files in parallel."""
        sorted_files = sorted(thread_files.keys())
        f.write(f"# ── Step 3: Replay {len(sorted_files)} threads in parallel ──\n")
        f.write('echo "Replaying SQL from all threads in parallel..."\n')
        f.write('PIDS=()\n')
        for fn in sorted_files:
            # Don't pass $DB on the command line — each SQL file has
            # CREATE DATABASE IF NOT EXISTS + USE at the top
            f.write(f'$MYSQL -h 127.0.0.1 -P $PORT -u $USER '
                    f'-f < "$BUNDLE/{fn}" &\n')
            f.write('PIDS+=($!)\n')
        f.write('\n')
        f.write(f'echo "Launched ${{#PIDS[@]}} mysql clients..."\n')
        f.write('for pid in "${PIDS[@]}"; do\n')
        f.write('  wait $pid 2>/dev/null || true\n')
        f.write('done\n')
        f.write('echo "All threads finished."\n\n')

    # ── README ────────────────────────────────────────────────────────────

    def _generate_bundle_readme(self, bundle_dir: str, thread_files: dict,
                                config: dict):
        """Write a README explaining the reproduction bundle."""
        try:
            with open(os.path.join(bundle_dir, "README.txt"), "w") as f:
                f.write("=" * 65 + "\n")
                f.write("  RAMPAGE CRASH REPRODUCTION BUNDLE\n")
                f.write("=" * 65 + "\n\n")

                f.write("This bundle contains everything needed to reproduce a\n")
                f.write("server crash found by rampage.\n\n")

                f.write("FILES:\n")
                f.write("  repro_setup.sql          CREATE TABLE + INSERT data\n")
                f.write("  repro_variables.sql      SET GLOBAL variables\n")
                for fn in sorted(thread_files.keys()):
                    f.write(f"  {fn:<27s}per-thread SQL\n")
                f.write("  repro1_from_datadir.sh   Method 1: use saved datadir\n")
                f.write("  repro2_full_setup.sh     Method 2: fresh setup\n\n")

                f.write("USAGE:\n\n")
                f.write("  Method 1 — Use the saved datadir (fastest):\n")
                f.write("    Edit repro1_from_datadir.sh to set MYSQLD path\n")
                f.write("    $ bash repro1_from_datadir.sh\n\n")

                f.write("  Method 2 — Full setup on a running server:\n")
                f.write("    Start your MySQL server, then:\n")
                f.write("    $ bash repro2_full_setup.sh\n\n")

                f.write("NOTES:\n")
                f.write("  - Both scripts use -f (force) so mysql continues on errors\n")
                f.write("  - Thread SQL files are launched in parallel to simulate\n")
                f.write("    concurrent access\n")
                f.write("  - If crash does not reproduce, try multiple runs\n")
                f.write("  - The saved datadir preserves the exact InnoDB state at crash\n")
                if config.get("seed"):
                    f.write(f"\n  Original seed: {config['seed']}\n")

        except Exception:
            pass


class StressDriver:
    """
    Main driver that orchestrates multi-step stress testing.
    Each step:
      1. Start/verify server
      2. Create/load tables (step 1) or reload metadata
      3. Run workload for configured duration
      4. Kill server (crash simulation)
      5. Restart and verify crash recovery
      6. Check for errors/bugs
    """

    def __init__(self, config: dict):
        self.config = config
        self.workdir = config.get("workdir", "/tmp/rampage")
        self.log_dir = os.path.join(self.workdir, "logs")
        self.bug_dir = os.path.join(self.workdir, "bugs")
        self.metadata_file = os.path.join(self.workdir, "metadata.json")

        os.makedirs(self.workdir, exist_ok=True)
        os.makedirs(self.log_dir, exist_ok=True)

        # Connection config
        self.conn_config = {
            "host": config.get("host", "127.0.0.1"),
            "port": config.get("port", 3306),
            "user": config.get("user", "root"),
            "password": config.get("password", ""),
            "database": config.get("database", "rampage_db"),
        }
        if config.get("socket"):
            self.conn_config["unix_socket"] = config["socket"]
            self.conn_config.pop("host", None)
            self.conn_config.pop("port", None)
        elif config.get("mysqld") and not config.get("socket"):
            # Managed mode without explicit socket — use a socket in the workdir
            sock_path = os.path.join(self.log_dir, "rampage.sock")
            self.conn_config["unix_socket"] = sock_path
            # Keep host/port as fallback for connection attempts
            logger.info(f"Managed mode: using socket {sock_path}")

        # Server manager
        # Default datadir when running in managed mode without explicit --datadir
        mysqld_path = config.get("mysqld")
        datadir = config.get("datadir")
        if mysqld_path and not datadir:
            datadir = os.path.join(self.log_dir, "data")
            logger.info(f"No --datadir specified, using: {datadir}")
        self.server = ServerManager(
            conn_config=self.conn_config,
            mysqld_path=mysqld_path,
            datadir=datadir,
            server_options=config.get("server_options", []),
        )

        self.bug_collector = BugCollector(self.bug_dir)
        self.metadata = MetadataManager()

        # Read replica monitor
        self.replica_monitor = ReplicaMonitor(config)

        # Test parameters
        self.num_tables = config.get("tables", 10)
        self.num_columns = config.get("columns", 10)
        self.num_indexes = config.get("indexes", 5)
        self.num_threads = config.get("threads", 4)
        self.records = config.get("records", 100)
        self.duration = config.get("seconds", 60)
        self.steps = config.get("steps", 3)
        self.seed = config.get("seed")
        if self.seed is None:
            import random as _rng
            self.seed = _rng.randint(1, 999999999)
            config["seed"] = self.seed

    def _ensure_database(self):
        """Create the test database if it doesn't exist."""
        db_name = self.conn_config.get("database", "rampage_db")
        cfg = {k: v for k, v in self.conn_config.items() if k != "database"}
        try:
            conn = mysql.connector.connect(**cfg)
            cursor = conn.cursor()
            cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{db_name}`")
            conn.close()
            logger.info(f"Database '{db_name}' ensured.")
        except MySQLError as e:
            logger.error(f"Failed to create database: {e}")
            raise

    def _enable_general_log(self):
        """Enable the general log to capture all SQL for crash reproduction.
        Works for both managed and external server modes."""
        # For managed mode, place general log in the workdir (not datadir, since
        # datadir may be snapshotted). For external mode, also use workdir.
        general_log_file = os.path.join(self.workdir, "general.log")
        self._general_log_file = general_log_file
        try:
            cfg = {k: v for k, v in self.conn_config.items() if k != "database"}
            cfg["connection_timeout"] = 10
            conn = mysql.connector.connect(**cfg)
            cursor = conn.cursor()
            cursor.execute(f"SET GLOBAL general_log_file = '{general_log_file}'")
            cursor.execute("SET GLOBAL log_output = 'FILE'")
            cursor.execute("SET GLOBAL general_log = 'ON'")
            cursor.close()
            conn.close()
            logger.info(f"General log enabled: {general_log_file}")
        except MySQLError as e:
            logger.warning(f"Could not enable general log: {e}")
            self._general_log_file = None

    def _disable_general_log(self):
        """Disable the general log."""
        try:
            cfg = {k: v for k, v in self.conn_config.items() if k != "database"}
            cfg["connection_timeout"] = 10
            conn = mysql.connector.connect(**cfg)
            cursor = conn.cursor()
            cursor.execute("SET GLOBAL general_log = 'OFF'")
            cursor.close()
            conn.close()
        except Exception:
            pass

    def _capture_server_info(self) -> dict:
        """Capture server variables and paths for crash reproduction.
        Works for both managed and external server modes."""
        info = {}

        # If managed mode, we already know the mysqld binary
        if self.server.is_managed() and self.server.mysqld_path:
            info["mysqld_binary"] = self.server.mysqld_path
        if self.config.get("datadir"):
            info["datadir"] = self.config["datadir"]

        try:
            cfg = {k: v for k, v in self.conn_config.items() if k != "database"}
            cfg["connection_timeout"] = 10
            conn = mysql.connector.connect(**cfg)
            cursor = conn.cursor()
            # Get key server variables
            for var in ["basedir", "datadir", "version", "version_comment",
                        "general_log_file", "log_error",
                        "innodb_buffer_pool_size", "innodb_log_file_size",
                        "innodb_flush_log_at_trx_commit",
                        "innodb_max_dirty_pages_pct",
                        "innodb_redo_log_capacity",
                        "core_file"]:
                try:
                    cursor.execute(f"SELECT @@{var}")
                    row = cursor.fetchone()
                    if row:
                        val = str(row[0])
                        # Don't override values already set from config
                        if var not in info or not info[var]:
                            info[var] = val
                except MySQLError:
                    pass
            # Find mysqld binary from basedir if not already known
            if "mysqld_binary" not in info and "basedir" in info:
                for subpath in ["bin/mysqld", "sbin/mysqld", "libexec/mysqld"]:
                    candidate = os.path.join(info["basedir"], subpath)
                    if os.path.exists(candidate):
                        info["mysqld_binary"] = candidate
                        break
            cursor.close()
            conn.close()
        except Exception as e:
            logger.debug(f"Could not capture server info: {e}")
        return info

    def _create_grant_databases(self):
        """Create sample databases with tables for GRANT/REVOKE testing.
        Creates a production-like multi-database environment."""
        grant_db_count = self.config.get("grant_db_count", 0)
        grant_tables_per_db = self.config.get("grant_tables_per_db", 20)
        grant_rows_per_table = self.config.get("grant_rows_per_table", 100)

        if grant_db_count <= 0:
            return

        cfg = {k: v for k, v in self.conn_config.items() if k != "database"}
        grant_db_names = [f"pstress_grant_{i}" for i in range(grant_db_count)]
        grant_table_map = {}  # db_name -> [table_names]

        from .models import random_string
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _create_one_grant_db(db_name):
            """Create one grant database with tables and data (runs in a thread)."""
            local_tables = []
            try:
                conn = mysql.connector.connect(**cfg)
                cursor = conn.cursor()
                cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{db_name}`")
                cursor.execute(f"USE `{db_name}`")
            except MySQLError as e:
                logger.error(f"Failed to create grant database {db_name}: {e}")
                return (db_name, [])

            for tbl_idx in range(grant_tables_per_db):
                tbl_name = f"gt{tbl_idx}"
                schema_type = tbl_idx % 5
                if schema_type == 0:
                    ddl = (f"CREATE TABLE IF NOT EXISTS `{tbl_name}` ("
                           f"  `id` INT AUTO_INCREMENT PRIMARY KEY,"
                           f"  `username` VARCHAR(64) NOT NULL,"
                           f"  `email` VARCHAR(128),"
                           f"  `status` TINYINT DEFAULT 1,"
                           f"  `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP,"
                           f"  INDEX `idx_user` (`username`),"
                           f"  INDEX `idx_email` (`email`)"
                           f") ENGINE=InnoDB")
                elif schema_type == 1:
                    ddl = (f"CREATE TABLE IF NOT EXISTS `{tbl_name}` ("
                           f"  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,"
                           f"  `user_id` INT NOT NULL,"
                           f"  `amount` DECIMAL(12,2),"
                           f"  `currency` CHAR(3) DEFAULT 'USD',"
                           f"  `status` ENUM('pending','completed','failed') DEFAULT 'pending',"
                           f"  `note` TEXT,"
                           f"  `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP,"
                           f"  INDEX `idx_user` (`user_id`),"
                           f"  INDEX `idx_status` (`status`)"
                           f") ENGINE=InnoDB")
                elif schema_type == 2:
                    ddl = (f"CREATE TABLE IF NOT EXISTS `{tbl_name}` ("
                           f"  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,"
                           f"  `event_type` VARCHAR(50) NOT NULL,"
                           f"  `payload` JSON,"
                           f"  `severity` TINYINT DEFAULT 0,"
                           f"  `ts` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
                           f"  INDEX `idx_type` (`event_type`),"
                           f"  INDEX `idx_ts` (`ts`)"
                           f") ENGINE=InnoDB")
                elif schema_type == 3:
                    ddl = (f"CREATE TABLE IF NOT EXISTS `{tbl_name}` ("
                           f"  `id` INT AUTO_INCREMENT PRIMARY KEY,"
                           f"  `key_name` VARCHAR(128) NOT NULL,"
                           f"  `value` VARCHAR(512),"
                           f"  `description` TEXT,"
                           f"  `updated_at` DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
                           f"  UNIQUE INDEX `idx_key` (`key_name`)"
                           f") ENGINE=InnoDB")
                else:
                    ddl = (f"CREATE TABLE IF NOT EXISTS `{tbl_name}` ("
                           f"  `id` INT AUTO_INCREMENT PRIMARY KEY,"
                           f"  `name` VARCHAR(200) NOT NULL,"
                           f"  `sku` VARCHAR(50),"
                           f"  `price` DECIMAL(10,2),"
                           f"  `quantity` INT DEFAULT 0,"
                           f"  `category` VARCHAR(100),"
                           f"  `active` BOOLEAN DEFAULT TRUE,"
                           f"  INDEX `idx_sku` (`sku`),"
                           f"  INDEX `idx_cat` (`category`)"
                           f") ENGINE=InnoDB")

                try:
                    cursor.execute(ddl)
                    local_tables.append(tbl_name)
                except MySQLError as e:
                    logger.warning(f"Failed to create {db_name}.{tbl_name}: {e}")
                    continue

                # Batch insert sample rows
                for batch_start in range(0, grant_rows_per_table, 50):
                    batch_end = min(batch_start + 50, grant_rows_per_table)
                    rows = []
                    for _ in range(batch_end - batch_start):
                        if schema_type == 0:
                            rows.append(f"('{random_string(8)}', '{random_string(6)}@test.com', {random.randint(0, 2)})")
                        elif schema_type == 1:
                            rows.append(f"({random.randint(1, 10000)}, {random.uniform(1, 9999):.2f}, "
                                        f"'{random.choice(['USD', 'EUR', 'GBP', 'JPY'])}', "
                                        f"'{random.choice(['pending', 'completed', 'failed'])}')")
                        elif schema_type == 2:
                            rows.append(f"('{random.choice(['login', 'logout', 'error', 'purchase', 'signup'])}', "
                                        f"{random.randint(0, 5)})")
                        elif schema_type == 3:
                            rows.append(f"('cfg_{random_string(10)}', '{random_string(20)}')")
                        else:
                            rows.append(f"('{random_string(12)}', 'SKU-{random_string(6)}', "
                                        f"{random.uniform(1, 999):.2f}, {random.randint(0, 1000)}, "
                                        f"'{random.choice(['electronics', 'clothing', 'food', 'books', 'tools'])}')")
                    try:
                        if schema_type == 0:
                            cursor.execute(f"INSERT INTO `{tbl_name}` (`username`, `email`, `status`) VALUES {', '.join(rows)}")
                        elif schema_type == 1:
                            cursor.execute(f"INSERT INTO `{tbl_name}` (`user_id`, `amount`, `currency`, `status`) VALUES {', '.join(rows)}")
                        elif schema_type == 2:
                            cursor.execute(f"INSERT INTO `{tbl_name}` (`event_type`, `severity`) VALUES {', '.join(rows)}")
                        elif schema_type == 3:
                            cursor.execute(f"INSERT IGNORE INTO `{tbl_name}` (`key_name`, `value`) VALUES {', '.join(rows)}")
                        else:
                            cursor.execute(f"INSERT INTO `{tbl_name}` (`name`, `sku`, `price`, `quantity`, `category`) VALUES {', '.join(rows)}")
                    except MySQLError:
                        pass

                try:
                    conn.commit()
                except MySQLError:
                    pass

            cursor.close()
            conn.close()
            return (db_name, local_tables)

        load_threads = min(self.num_threads, grant_db_count)
        load_threads = max(1, load_threads)
        logger.info(f"Creating {grant_db_count} grant databases using {load_threads} threads...")

        try:
            with ThreadPoolExecutor(max_workers=load_threads) as executor:
                futures = {executor.submit(_create_one_grant_db, db): db for db in grant_db_names}
                for future in as_completed(futures):
                    db_name, local_tables = future.result()
                    grant_table_map[db_name] = local_tables
                    logger.info(f"  Grant DB '{db_name}': {len(local_tables)} tables, "
                                 f"~{grant_rows_per_table} rows each")

            logger.info(f"Created {len(grant_db_names)} grant databases "
                         f"with {grant_tables_per_db} tables each.")

        except MySQLError as e:
            logger.error(f"Failed to create grant databases: {e}")
            return

        # Store in config so SQLGenerator can use them
        self.config["_grant_db_names"] = grant_db_names
        self.config["_grant_table_map"] = grant_table_map

    def _create_tables(self):
        """Generate and create random tables in parallel."""
        logger.info(f"Generating {self.num_tables} tables...")
        tables = generate_tables(
            self.num_tables,
            num_columns=self.num_columns,
            num_indexes=self.num_indexes,
            no_blob=self.config.get("no_blob", False),
            no_virtual=self.config.get("no_virtual", False),
            no_json=self.config.get("no_json", False),
            no_auto_inc=self.config.get("no_auto_inc", False),
            no_desc_index=self.config.get("no_desc_index", False),
            no_column_compression=self.config.get("no_column_compression", True),
            no_table_compression=self.config.get("no_table_compression", False),
            no_encryption=self.config.get("no_encryption", True),
            no_tbs=self.config.get("no_tbs", False),
            engine=self.config.get("engine", "InnoDB"),
            row_format=self.config.get("row_format", "DEFAULT"),
            partition_types=self.config.get("partition_types"),
            partition_probability=self.config.get("partition_probability", 100),
            max_partitions=self.config.get("max_partitions", 25),
            temp_ratio=self.config.get("temp_ratio", 0),
            pk_prob=self.config.get("pk_prob", 50),
            index_columns=self.config.get("index_columns", 10),
            tbs_count=self.config.get("tbs_count", 0),
            encryption_type=self.config.get("encryption_type", "Y/N"),
            col_type_distribution=self.config.get("col_type_distribution"),
            seed=self.seed,
        )

        from concurrent.futures import ThreadPoolExecutor, as_completed
        from .models import Column, ColumnType

        # Phase 1: CREATE TABLE in parallel
        create_threads = min(self.num_threads, len(tables))
        create_threads = max(1, create_threads)
        logger.info(f"Creating {len(tables)} tables using {create_threads} threads...")

        def _create_one_table(table):
            """Create a single table (runs in a thread)."""
            tconn = mysql.connector.connect(**self.conn_config)
            tcur = tconn.cursor()
            try:
                sql = table.get_create_sql()
                tcur.execute(sql)
                tconn.commit()
                tcur.close()
                tconn.close()
                return (table, None)
            except MySQLError as e:
                tcur.close()
                tconn.close()
                return (table, str(e))

        created_tables = []
        with ThreadPoolExecutor(max_workers=create_threads) as executor:
            futures = {executor.submit(_create_one_table, t): t for t in tables}
            for future in as_completed(futures):
                table, error = future.result()
                if error:
                    logger.error(f"Failed to create table {table.name}: {error}")
                else:
                    self.metadata.add_table(table)
                    created_tables.append(table)

        logger.info(f"Created {len(created_tables)}/{len(tables)} tables.")

        # Phase 2: Refresh metadata from DB in parallel
        # MySQL may silently drop generated columns or change types,
        # so our in-memory metadata must match what actually got created.
        logger.info("Refreshing table metadata from database...")

        def _refresh_one_table(tname):
            """Refresh column metadata for a single table."""
            tconn = mysql.connector.connect(**self.conn_config)
            tcur = tconn.cursor()
            try:
                tcur.execute(f"SHOW COLUMNS FROM `{tname}`")
                db_columns = tcur.fetchall()
                tcur.close()
                tconn.close()
                return (tname, db_columns, None)
            except MySQLError as e:
                tcur.close()
                tconn.close()
                return (tname, None, str(e))

        with ThreadPoolExecutor(max_workers=create_threads) as executor:
            futures = {executor.submit(_refresh_one_table, t.name): t
                       for t in created_tables}
            for future in as_completed(futures):
                tname, db_columns, error = future.result()
                if error:
                    logger.warning(f"Could not refresh columns for {tname}: {error}")
                    continue
                if not db_columns:
                    continue

                real_cols = []
                for row in db_columns:
                    col_name = row[0]
                    col_type_str = row[1].upper()
                    is_nullable = row[2] == "YES"
                    extra = row[5] if len(row) > 5 else ""
                    is_auto = "auto_increment" in str(extra).lower()

                    ct = ColumnType.VARCHAR
                    length = 0
                    if col_type_str.startswith("BIGINT"):
                        ct = ColumnType.BIGINT
                    elif col_type_str.startswith("MEDIUMINT"):
                        ct = ColumnType.MEDIUMINT
                    elif col_type_str.startswith("SMALLINT"):
                        ct = ColumnType.SMALLINT
                    elif col_type_str.startswith("TINYINT(1)"):
                        ct = ColumnType.BOOLEAN
                    elif col_type_str.startswith("TINYINT"):
                        ct = ColumnType.TINYINT
                    elif col_type_str.startswith("INT"):
                        ct = ColumnType.INT
                    elif col_type_str.startswith("FLOAT"):
                        ct = ColumnType.FLOAT
                    elif col_type_str.startswith("DOUBLE"):
                        ct = ColumnType.DOUBLE
                    elif col_type_str.startswith("DECIMAL"):
                        ct = ColumnType.DECIMAL
                    elif col_type_str.startswith("VARCHAR"):
                        ct = ColumnType.VARCHAR
                        try:
                            length = int(col_type_str.split("(")[1].rstrip(")"))
                        except (IndexError, ValueError):
                            length = 255
                    elif col_type_str.startswith("CHAR"):
                        ct = ColumnType.CHAR
                        try:
                            length = int(col_type_str.split("(")[1].rstrip(")"))
                        except (IndexError, ValueError):
                            length = 50
                    elif col_type_str == "LONGTEXT":
                        ct = ColumnType.LONGTEXT
                    elif col_type_str == "MEDIUMTEXT":
                        ct = ColumnType.MEDIUMTEXT
                    elif col_type_str == "TEXT":
                        ct = ColumnType.TEXT
                    elif col_type_str == "LONGBLOB":
                        ct = ColumnType.LONGBLOB
                    elif col_type_str == "MEDIUMBLOB":
                        ct = ColumnType.MEDIUMBLOB
                    elif col_type_str == "BLOB":
                        ct = ColumnType.BLOB
                    elif col_type_str.startswith("DATETIME"):
                        ct = ColumnType.DATETIME
                    elif col_type_str.startswith("TIMESTAMP"):
                        ct = ColumnType.TIMESTAMP
                    elif col_type_str == "DATE":
                        ct = ColumnType.DATE
                    elif col_type_str == "YEAR":
                        ct = ColumnType.YEAR
                    elif col_type_str == "JSON":
                        ct = ColumnType.JSON
                    elif col_type_str.startswith("ENUM"):
                        ct = ColumnType.ENUM
                    elif col_type_str.startswith("BIT"):
                        ct = ColumnType.BIT
                        try:
                            length = int(col_type_str.split("(")[1].rstrip(")"))
                        except (IndexError, ValueError):
                            length = 1
                    elif col_type_str == "POINT":
                        ct = ColumnType.POINT
                    elif col_type_str == "GEOMETRY":
                        ct = ColumnType.GEOMETRY

                    is_gen = "GENERATED" in str(extra).upper() or \
                             "VIRTUAL" in str(extra).upper() or \
                             "STORED" in str(extra).upper()

                    real_cols.append(Column(
                        name=col_name,
                        col_type=ct,
                        length=length,
                        nullable=is_nullable,
                        auto_increment=is_auto,
                        is_generated=is_gen,
                    ))

                table_obj = self.metadata.get_table(tname)
                if table_obj:
                    table_obj.columns = real_cols
                    logger.debug(f"  {tname}: {len(real_cols)} columns from DB")

        # Load initial data — parallelized across threads
        exact = self.config.get("exact_initial_records", False)
        load_threads = min(self.num_threads, len(tables))
        load_threads = max(1, load_threads)
        tables_to_load = [t for t in tables if t.name in self.metadata.table_names()]
        logger.info(f"Loading {self.records} records per table using {load_threads} threads...")

        from .models import random_value_for_column
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _load_table(table):
            """Load initial data for a single table (runs in a thread)."""
            tconn = mysql.connector.connect(**self.conn_config)
            tcur = tconn.cursor()
            cols = [c for c in table.all_non_generated() if not c.auto_increment]
            if not cols:
                tconn.close()
                return (table.name, 0, 0)

            col_names = ", ".join(f"`{c.name}`" for c in cols)
            inserted = 0
            failed = 0
            target = self.records
            first_error_logged = False

            # Check existing row count — only insert the difference
            existing_count = 0
            try:
                tcur.execute(f"SELECT COUNT(*) FROM `{table.name}`")
                existing_count = tcur.fetchone()[0]
            except MySQLError:
                pass

            if existing_count >= target:
                if existing_count > target:
                    logger.info(f"  Table {table.name}: {existing_count} rows (already exceeds target {target})")
                tcur.close()
                tconn.close()
                return (table.name, existing_count, 0)

            rows_needed = target - existing_count
            if existing_count > 0:
                logger.info(f"  Table {table.name}: {existing_count} rows exist, inserting {rows_needed} more")

            # Batch inserts: build multi-row INSERT IGNORE for performance
            # IGNORE skips rows that cause errors (overflow, bad datetime, etc.)
            batch_size = 100
            for batch_start in range(0, rows_needed, batch_size):
                batch_end = min(batch_start + batch_size, rows_needed)
                rows = []
                for _ in range(batch_end - batch_start):
                    vals = ", ".join(random_value_for_column(c) for c in cols)
                    rows.append(f"({vals})")
                try:
                    tcur.execute(f"INSERT IGNORE INTO `{table.name}` ({col_names}) VALUES {', '.join(rows)}")
                    inserted += tcur.rowcount
                except MySQLError as e:
                    if not first_error_logged:
                        logger.warning(f"Table {table.name}: batch insert error: {e}")
                        first_error_logged = True
                    failed += (batch_end - batch_start)

                if (batch_start // batch_size + 1) % 5 == 0:
                    try:
                        tconn.commit()
                    except MySQLError:
                        pass

            try:
                tconn.commit()
            except MySQLError:
                pass

            # Verify actual count
            actual_count = 0
            try:
                tcur.execute(f"SELECT COUNT(*) FROM `{table.name}`")
                actual_count = tcur.fetchone()[0]
            except MySQLError:
                pass

            # Exact mode retry — use batch INSERT IGNORE to fill remaining rows
            if exact and actual_count < target:
                remaining = target - actual_count
                logger.info(f"Table {table.name}: {actual_count}/{target} rows. "
                            f"Filling {remaining} more...")
                max_rounds = 5  # limit retry rounds to avoid infinite loop
                for round_num in range(max_rounds):
                    if actual_count >= target:
                        break
                    remaining = target - actual_count
                    # Generate extra rows (overshoot by 20% to account for IGNORE skips)
                    gen_count = min(remaining + max(remaining // 5, 10), remaining * 2)
                    for batch_start in range(0, gen_count, batch_size):
                        batch_end = min(batch_start + batch_size, gen_count)
                        rows = []
                        for _ in range(batch_end - batch_start):
                            vals = ", ".join(random_value_for_column(c) for c in cols)
                            rows.append(f"({vals})")
                        try:
                            tcur.execute(f"INSERT IGNORE INTO `{table.name}` "
                                         f"({col_names}) VALUES {', '.join(rows)}")
                        except MySQLError:
                            pass
                    try:
                        tconn.commit()
                        tcur.execute(f"SELECT COUNT(*) FROM `{table.name}`")
                        actual_count = tcur.fetchone()[0]
                    except MySQLError:
                        pass

            tcur.close()
            tconn.close()
            return (table.name, actual_count, failed)

        with ThreadPoolExecutor(max_workers=load_threads) as executor:
            futures = {executor.submit(_load_table, t): t for t in tables_to_load}
            for future in as_completed(futures):
                tbl_name, actual_count, failed = future.result()
                target = self.records
                if actual_count == 0:
                    logger.warning(f"  Table {tbl_name}: 0 rows — all inserts failed!")
                elif actual_count < target:
                    logger.info(f"  Table {tbl_name}: {actual_count}/{target} rows (failed: {failed})")
                elif actual_count > target:
                    logger.warning(f"  Table {tbl_name}: {actual_count} rows (exceeds target {target})")

        logger.info(f"Created {self.metadata.table_count()} tables with initial data.")

    def _create_tablespaces(self):
        """Create general tablespaces if --tbs-count > 0."""
        tbs_count = self.config.get("tbs_count", 0)
        if tbs_count <= 0 or self.config.get("no_tbs", False):
            return
        cfg = {k: v for k, v in self.conn_config.items() if k != "database"}
        try:
            conn = mysql.connector.connect(**cfg)
            cursor = conn.cursor()
            for i in range(tbs_count):
                ts_name = f"ts{i}"
                try:
                    cursor.execute(f"CREATE TABLESPACE `{ts_name}` ADD DATAFILE '{ts_name}.ibd' ENGINE=InnoDB")
                    logger.info(f"Created tablespace: {ts_name}")
                except MySQLError as e:
                    logger.debug(f"Tablespace {ts_name} already exists or error: {e}")
            conn.close()
        except MySQLError as e:
            logger.warning(f"Failed to create tablespaces: {e}")

    def prepare_only(self):
        """Create tables and insert initial records, then exit (--prepare / --jlddl)."""
        if not self.server.check_health():
            logger.error("Server is not reachable.")
            return
        self._ensure_database()
        self._create_tablespaces()
        self._create_tables()
        self.metadata.save_to_file(os.path.join(self.workdir, "metadata.json"))
        logger.info("Prepare complete. Tables created with initial data.")

    def _refresh_metadata_from_db(self):
        """Refresh metadata from actual database state after recovery."""
        try:
            conn = mysql.connector.connect(**self.conn_config)
            cursor = conn.cursor()
            cursor.execute("SHOW TABLES")
            db_tables = [row[0] for row in cursor.fetchall()]
            # Remove tables from metadata that no longer exist
            for name in list(self.metadata.table_names()):
                if name not in db_tables:
                    self.metadata.remove_table(name)
            cursor.close()
            conn.close()
        except MySQLError as e:
            logger.warning(f"Could not refresh metadata: {e}")

    def _run_sanity_check(self) -> list[str]:
        """Run basic sanity checks after crash recovery."""
        issues = []
        try:
            conn = mysql.connector.connect(**self.conn_config)
            cursor = conn.cursor()

            # Check each table
            for name in self.metadata.table_names():
                try:
                    cursor.execute(f"CHECK TABLE `{name}`")
                    results = cursor.fetchall()
                    for row in results:
                        if len(row) >= 4 and row[3] and "error" in str(row[3]).lower():
                            issues.append(f"CHECK TABLE {name}: {row[3]}")
                except MySQLError as e:
                    issues.append(f"Cannot check table {name}: {e}")

            # Verify we can select from tables
            for name in self.metadata.table_names():
                try:
                    cursor.execute(f"SELECT COUNT(*) FROM `{name}`")
                    cursor.fetchone()
                except MySQLError as e:
                    issues.append(f"Cannot read table {name}: {e}")

            cursor.close()
            conn.close()
        except MySQLError as e:
            issues.append(f"Connection failed during sanity check: {e}")

        return issues

    def _apply_dirty_page_settings(self):
        """Apply aggressive InnoDB settings to maximize dirty page accumulation.
        Called before every step's workload to ensure dirty pages build up."""
        # Order matters: set io_capacity_max BEFORE io_capacity,
        # and set dirty_pct BEFORE dirty_pct_lwm.
        # MySQL rejects io_capacity > io_capacity_max.
        settings = [
            # Disable redo log flushing on commit
            "SET GLOBAL innodb_flush_log_at_trx_commit = 0",
            # Disable adaptive flushing first (before changing capacity)
            "SET GLOBAL innodb_adaptive_flushing = OFF",
            # Set io_capacity_max FIRST, then io_capacity
            "SET GLOBAL innodb_io_capacity_max = 100",
            "SET GLOBAL innodb_io_capacity = 50",
            # Allow up to 99% dirty pages
            "SET GLOBAL innodb_max_dirty_pages_pct = 99",
            "SET GLOBAL innodb_max_dirty_pages_pct_lwm = 0",
        ]
        try:
            conn = mysql.connector.connect(**self.conn_config)
            cursor = conn.cursor()
            for sql in settings:
                try:
                    cursor.execute(sql)
                    logger.debug(f"  OK: {sql}")
                except MySQLError as e:
                    logger.warning(f"  FAILED: {sql} — {e}")
            # Verify the settings actually took effect
            cursor.execute("SELECT @@innodb_flush_log_at_trx_commit, "
                           "@@innodb_max_dirty_pages_pct, "
                           "@@innodb_io_capacity, "
                           "@@innodb_io_capacity_max, "
                           "@@innodb_adaptive_flushing")
            row = cursor.fetchone()
            logger.info(f"Dirty-page settings: flush_log={row[0]}, "
                        f"dirty_pct={row[1]}, io_cap={row[2]}, "
                        f"io_cap_max={row[3]}, adaptive_flush={row[4]}")
            cursor.close()
            conn.close()
        except MySQLError as e:
            logger.warning(f"Could not apply dirty page settings: {e}")

    def _vary_server_variables(self, step_num: int = 0):
        """Change some server variables between steps to increase test coverage.
        NOTE: Dirty-page settings (flush_log, dirty_pct, io_capacity) are handled
        by _apply_dirty_page_settings() and NOT varied here to ensure dirty pages
        always accumulate."""
        import random
        _rng = random.Random(self.seed + step_num)  # deterministic per step+seed
        variable_changes = [
            f"SET GLOBAL innodb_adaptive_hash_index = {_rng.choice(['ON', 'OFF'])}",
            f"SET GLOBAL innodb_change_buffering = {_rng.choice(['none', 'inserts', 'all'])}",
            f"SET GLOBAL innodb_purge_threads = {_rng.choice([1, 4])}",
        ]
        applied = []
        try:
            conn = mysql.connector.connect(**self.conn_config)
            cursor = conn.cursor()
            for sql in variable_changes:
                try:
                    cursor.execute(sql)
                    logger.info(f"Set variable: {sql}")
                    applied.append(sql)
                except MySQLError:
                    pass
            conn.close()
        except MySQLError:
            pass

        # Save to file for crash reproduction
        self._last_step_variables = applied
        try:
            var_file = os.path.join(self.log_dir, "step_variables.sql")
            with open(var_file, "a") as f:
                f.write(f"-- Step variables applied at {datetime.now().isoformat()}\n")
                for sql in applied:
                    f.write(f"{sql};\n")
                f.write("\n")
        except Exception:
            pass

    def run_step(self, step_num: int, is_first: bool = False) -> dict:
        """Run a single step of the stress test."""
        step_log_dir = os.path.join(self.log_dir, f"step_{step_num}")
        os.makedirs(step_log_dir, exist_ok=True)

        step_result = {
            "step": step_num,
            "status": "unknown",
            "stats": {},
            "issues": [],
            "bugs": [],
        }

        # 1. Ensure server is running
        if not self.server.check_health():
            if self.server.is_managed():
                if not self.server.start_server():
                    step_result["status"] = "server_start_failed"
                    return step_result
            else:
                step_result["status"] = "server_unreachable"
                conn_info = f"{self.conn_config.get('host', 'N/A')}:{self.conn_config.get('port', 'N/A')}"
                if 'unix_socket' in self.conn_config:
                    conn_info = f"socket={self.conn_config['unix_socket']}"
                step_result["issues"].append(f"Cannot connect to MySQL server at {conn_info}")
                logger.error(f"Cannot connect to server at {conn_info}. "
                             f"Check the error above for details. "
                             f"Verify with: mysql -h {self.conn_config.get('host', '127.0.0.1')} "
                             f"-P {self.conn_config.get('port', 3306)} "
                             f"-u {self.conn_config.get('user', 'root')} -e 'SELECT 1'")
                return step_result

        # 2. Create tables or reload metadata
        try:
            if is_first:
                skip_main_db = self.config.get("_skip_rampage_db", False)
                if not skip_main_db:
                    self._ensure_database()
                    self._create_tablespaces()
                    self._create_tables()
                else:
                    logger.info("ACL-only mode — skipping rampage_db creation.")
                self._create_grant_databases()
            else:
                skip_main_db = self.config.get("_skip_rampage_db", False)
                if not skip_main_db:
                    self._refresh_metadata_from_db()
                    if self.metadata.table_count() == 0:
                        logger.warning("No tables found after recovery, recreating...")
                        self._create_tables()
        except Exception as e:
            logger.error(f"Server crashed during table creation/data loading: {e}")
            step_result["status"] = "crash_during_setup"
            step_result["issues"].append(f"Server crash during setup: {e}")
            # Preserve datadir for investigation
            if self.server.is_managed() and self.server.datadir:
                preserved = os.path.join(step_log_dir, "preserved_datadir")
                self.server.preserve_datadir(preserved)
                bug_dir = self.bug_collector.create_bug_report(
                    step=step_num,
                    error_type="crash_during_data_loading",
                    details={"error": str(e)},
                    datadir=self.server.datadir,
                    error_log=os.path.join(self.server.datadir, "*.err") if self.server.datadir else None,
                    mysqld_path=self.server.mysqld_path,
                    step_log_dir=step_log_dir,
                    config=self.config,
                )
                step_result["bugs"].append(bug_dir)
            return step_result

        # 3. Vary server variables
        no_kill = self.config.get("no_kill", False)
        if not is_first and not no_kill:
            self._vary_server_variables(step_num)

        # Apply aggressive dirty-page settings before every step's workload.
        # This ensures dirty pages accumulate even on step 1 (where
        # _vary_server_variables is skipped) and overrides any flush
        # that happened during table creation or crash recovery.
        # Skip in --no-kill mode: those settings are crash-recovery oriented
        # and interfere with clean query-stress testing.
        if not no_kill:
            self._apply_dirty_page_settings()

        # Save metadata before workload
        self.metadata.save_to_file(self.metadata_file)

        # 3.5 Pre-workload verification
        if is_first and not self.config.get("_skip_rampage_db", False):
            logger.info("Verifying initial data load before starting workload...")
            try:
                conn = mysql.connector.connect(**self.conn_config)
                cursor = conn.cursor()
                all_ready = True
                for name in self.metadata.table_names():
                    try:
                        cursor.execute(f"SELECT COUNT(*) FROM `{name}`")
                        count = cursor.fetchone()[0]
                        if count == 0:
                            logger.warning(f"  Table {name} has 0 rows — workload may fail for DML")
                            all_ready = False
                    except MySQLError as e:
                        logger.warning(f"  Cannot read table {name}: {e}")
                        all_ready = False

                # Optional CHECK TABLE before load (--check-preload)
                if self.config.get("check_preload", 0) > 0:
                    logger.info("Running CHECK TABLE on all tables before workload...")
                    for name in self.metadata.table_names():
                        try:
                            cursor.execute(f"CHECK TABLE `{name}`")
                            results = cursor.fetchall()
                            for row in results:
                                if len(row) >= 4 and row[3] and "error" in str(row[3]).lower():
                                    logger.warning(f"  CHECK TABLE {name}: {row[3]}")
                        except MySQLError:
                            pass

                cursor.close()
                conn.close()
                if all_ready:
                    logger.info("All tables verified — starting workload.")
                else:
                    logger.warning("Some tables have issues — starting workload anyway.")
            except MySQLError as e:
                logger.warning(f"Pre-workload verification failed: {e}")

        # 4. Run workload
        logger.info(f"=== Step {step_num}: Running workload for {self.duration}s "
                     f"with {self.num_threads} threads ===")

        # Enable general log if requested (for crash reproduction)
        if self.config.get("general_log"):
            self._enable_general_log()

        # Capture server info (basedir, mysqld path, etc.) for crash bundle
        if not hasattr(self, '_server_info') or not self._server_info:
            self._server_info = self._capture_server_info()

        # Build options dict for SQL generator from config
        sql_options = {}
        # Transfer all SQL probability weights from config
        sql_weight_keys = [
            "insert_row", "update_row", "update_with_cond",
            "delete_row", "delete_with_cond", "delete_all_row",
            "select_row", "select_all", "replace_row",
            "select_join", "insert_select",
            # Advanced SELECT types
            "select_distinct", "select_orderby", "select_groupby",
            "select_subquery", "select_derived", "select_union",
            "select_cte", "select_window", "select_for_update",
            "select_expr", "select_nested_func", "select_multi_join", "select_index_hint",
            # Multi-table UPDATE/DELETE
            "update_join", "update_subquery",
            "delete_join", "delete_subquery",
            # DDL
            "truncate", "optimize", "analyze", "check_table", "recreate_table",
            "add_index", "drop_index", "rename_index", "alter_index_visibility",
            "add_column", "drop_column", "rename_column", "modify_column",
            "rename_table", "alter_engine", "create_like",
            "add_drop_partition",
            "alter_table_encrypt", "alter_table_compress",
            "alt_discard_tbs", "alt_tbs_enc", "alt_tbs_rename", "alt_db_enc",
            "alter_redo_log", "rotate_master_key", "rotate_redo_log_key",
            "undo_tbs_sql",
            "set_global", "set_session",
            "create_user", "alter_user", "drop_user",
            "grant_user", "revoke_user",
        ]
        for key in sql_weight_keys:
            if key in self.config:
                sql_options[key] = self.config[key]

        # Transfer non-weight options
        sql_options["log_all_queries"] = self.config.get("log_all_queries", False)
        sql_options["log_failed_queries"] = self.config.get("log_failed_queries", True)
        sql_options["commit_ratio"] = self.config.get("commit_ratio", 5)
        sql_options["savepoint"] = self.config.get("savepoint", 10)
        sql_options["alter_algorithm"] = self.config.get("alter_algorithm", "all")
        sql_options["alter_lock"] = self.config.get("alter_lock", "all")
        sql_options["trx_size"] = self.config.get("trx_size", 100)
        sql_options["trx_prb_k"] = self.config.get("trx_prb_k", 10)
        sql_options["nested_func_depth"] = self.config.get("nested_func_depth", 3)
        # Pass seed and step number for per-thread deterministic RNG
        sql_options["seed"] = self.seed
        sql_options["_step_num"] = step_num
        # Pass grant database info for GRANT/REVOKE generators
        sql_options["_grant_db_names"] = self.config.get("_grant_db_names", [])
        sql_options["_grant_table_map"] = self.config.get("_grant_table_map", {})
        sql_options["user_threads"] = self.config.get("user_threads", 0)

        engine = WorkloadEngine(self.conn_config, self.metadata, sql_options, step_log_dir,
                                replica_crash_event=self.replica_monitor.crash_event
                                if self.replica_monitor.enabled else None)

        # Start replica monitor if configured
        if self.replica_monitor.enabled and not self.replica_monitor.crashed:
            self.replica_monitor.start()

        # Determine if we should kill the server mid-workload (managed mode)
        kill_after = self.config.get("kill_after", 0)
        if kill_after > 0 and self.server.is_managed():
            # Start workload, kill server after kill_after seconds, then stop workload
            logger.info(f"Workload will run for {self.duration}s; "
                        f"server will be killed after {kill_after}s")
            # Reset crash state and start threads
            WorkerThread.reset_crash_state()
            engine.start(self.num_threads)

            # Wait kill_after seconds, checking replica health
            logger.info(f"Waiting {kill_after}s before killing server...")
            replica_crashed_during_wait = False
            for _sec in range(kill_after):
                time.sleep(1)
                if self.replica_monitor.crashed:
                    logger.error("Replica crashed during workload — stopping immediately!")
                    replica_crashed_during_wait = True
                    break

            if replica_crashed_during_wait:
                # Stop workload, don't kill primary (replica is what crashed)
                engine.stop()
                stats = engine.stats.summary()
                stats["_replica_crash"] = True
            else:
                logger.info(f"Killing server after {kill_after}s of workload...")
                if self.config.get("general_log"):
                    self._disable_general_log()
                self.server.kill_server()

                # Stop workload threads (they'll notice connection loss quickly)
                engine.stop()
                stats = engine.stats.summary()
                stats["_crash_detected"] = True
                stats["_kill_after"] = kill_after
                stats["_intentional_kill"] = True  # Not a real crash
        else:
            stats = engine.run(self.num_threads, self.duration)
        step_result["stats"] = stats

        # Stop replica monitor for this step
        if self.replica_monitor.enabled:
            self.replica_monitor.stop()

        # Check for replica crash
        if self.replica_monitor.crashed:
            logger.error("READ REPLICA CRASH detected during step!")
            step_result["issues"].append("Read replica crashed during workload!")
            general_log = getattr(self, '_general_log_file', None)
            bug_dir = self.replica_monitor.create_crash_report(
                self.bug_collector, step_num, step_log_dir, self.config,
                general_log_file=general_log,
                primary_conn_config=self.conn_config)
            if bug_dir:
                step_result["bugs"].append(bug_dir)
                logger.error(f"Replica crash bug report: {bug_dir}")
                logger.error(f"Repro: bash {bug_dir}/repro_bundle/repro_rr_crash.sh")
            if self.replica_monitor.stop_on_crash:
                step_result["status"] = "replica_crash"
                return step_result

        # 5. Post-workload health check
        # If workload already detected a crash, skip the health check
        crash_from_workload = stats.get("_crash_detected", False)
        intentional_kill = stats.get("_intentional_kill", False)
        if crash_from_workload and not intentional_kill:
            server_alive = False
            logger.error("Workload engine detected server crash during execution!")
        elif intentional_kill:
            server_alive = False  # Server is dead, but we killed it on purpose
            logger.info("Server killed intentionally by --kill-after, skipping crash diagnostics.")
        else:
            server_alive = self.server.check_health()
            # Disable general log if server is alive (no crash)
            if self.config.get("general_log"):
                self._disable_general_log()

        # Resolve datadir: config may have it (managed mode), or query from server_info
        effective_datadir = self.config.get("datadir")
        if not effective_datadir:
            effective_datadir = getattr(self, '_server_info', {}).get("datadir")

        # Resolve error log: config may have it, or derive from server_info
        effective_error_log = self.config.get("error_log")
        if not effective_error_log:
            effective_error_log = getattr(self, '_server_info', {}).get("log_error")

        # Resolve mysqld binary: config or auto-detected from basedir
        effective_mysqld = self.config.get("mysqld")
        if not effective_mysqld:
            effective_mysqld = getattr(self, '_server_info', {}).get("mysqld_binary")

        if not server_alive and not intentional_kill:
            step_result["issues"].append("Server died during workload!")
            bug_dir = self.bug_collector.create_bug_report(
                step=step_num,
                error_type="server_crash_during_workload",
                details={"stats": stats},
                datadir=effective_datadir,
                error_log=effective_error_log,
                mysqld_path=effective_mysqld,
                step_log_dir=step_log_dir,
                config=self.config,
            )
            step_result["bugs"].append(bug_dir)

            # Generate crash reproduction bundle (general log + datadir + scripts)
            step_variables = getattr(self, '_last_step_variables', [])
            server_info = getattr(self, '_server_info', {})
            general_log = getattr(self, '_general_log_file', None)
            bundle_dir = self.bug_collector.generate_crash_bundle(
                bug_dir=bug_dir,
                general_log_file=general_log,
                server_info=server_info,
                metadata=self.metadata,
                config=self.config,
                step_variables=step_variables,
                conn_config=self.conn_config,
            )

            # Log the reproduction command prominently
            repro_cmd = self.bug_collector._build_repro_command(self.config)
            logger.error(f"SERVER CRASH detected at step {step_num}!")
            logger.error(f"Bug report saved: {bug_dir}")
            logger.error(f"Reproduction command: {repro_cmd}")
            logger.error(f"Reproduce (run all steps up to crash): "
                         f"{repro_cmd} --till-step {step_num}")
            logger.error(f"Reproduce (skip to crash step only):   "
                         f"{repro_cmd} --only-step {step_num}")
            if bundle_dir:
                logger.error(f"Crash reproduction bundle: {bundle_dir}")
                logger.error(f"  Method 1 (from datadir): bash {bundle_dir}/repro1_from_datadir.sh")
                logger.error(f"  Method 2 (full setup):   bash {bundle_dir}/repro2_full_setup.sh")
            logger.error(f"Check {step_log_dir} for per-thread crash logs")

        # 6. If managed server, simulate crash for crash recovery testing
        # Skip entirely when --no-kill is set (continuous query-stress mode)
        no_kill = self.config.get("no_kill", False)
        server_killed_by_kill_after = (kill_after > 0 and self.server.is_managed()
                                        and stats.get("_kill_after"))
        if self.server.is_managed() and not no_kill and (server_alive or server_killed_by_kill_after):
            if not server_killed_by_kill_after:
                # Normal path: kill server after workload completes
                # Disable general log before kill (so it's cleanly flushed)
                if self.config.get("general_log"):
                    self._disable_general_log()

                # Save datadir snapshot before kill
                snapshot_dir = os.path.join(step_log_dir, "datadir_snapshot")
                if effective_datadir:
                    try:
                        shutil.copytree(effective_datadir, snapshot_dir, dirs_exist_ok=True)
                    except Exception:
                        pass

                # Kill server (crash simulation)
                self.server.kill_server()
                time.sleep(2)
            else:
                # kill_after path: server already killed mid-workload
                logger.info("Server already killed by --kill-after, proceeding to recovery...")
                time.sleep(2)

            # Determine if this step should crash during recovery
            crash_recovery_steps = self.config.get("crash_during_recovery", 0)
            total_steps = self.config.get("steps", 3)
            do_crash_during_recovery = False
            if crash_recovery_steps > 0 and step_num > 1:
                # Spread recovery crashes evenly across steps 2..N
                # E.g., steps=10, crash_during_recovery=5 → crash on steps 2,4,6,8,10
                interval = max(1, (total_steps - 1) // crash_recovery_steps)
                do_crash_during_recovery = ((step_num - 1) % interval == 0 and
                    sum(1 for s in range(2, step_num + 1) if (s - 1) % interval == 0)
                    <= crash_recovery_steps)

            if do_crash_during_recovery:
                # ── Crash during recovery ──
                logger.warning(f"=== Step {step_num}: CRASH DURING RECOVERY mode ===")
                # Start mysqld but kill it during crash recovery (before it becomes connectable)

                cmd = [
                    self.server.mysqld_path,
                    "--no-defaults",
                    f"--datadir={self.server.datadir}",
                    f"--socket={self.server.conn_config.get('unix_socket', '/tmp/rampage.sock')}",
                    f"--port={self.server.conn_config.get('port', 3306)}",
                    "--core-file",
                ] + self.server.server_options
                logger.info(f"Starting mysqld for recovery: {' '.join(cmd[:5])}...")
                self.server.process = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=self.server.datadir)

                # Wait a random 1-10 seconds during recovery, then kill
                recovery_kill_delay = random.uniform(1.0, 10.0)
                logger.info(f"Waiting {recovery_kill_delay:.1f}s during recovery, then killing...")
                time.sleep(recovery_kill_delay)

                # Check if server is still running (might have finished recovery already)
                if self.server.process and self.server.process.poll() is None:
                    logger.warning("KILLING mysqld during crash recovery!")
                    self.server.process.send_signal(signal.SIGKILL)
                    try:
                        self.server.process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        self.server.process.kill()
                    self.server.process = None
                    time.sleep(2)

                    # Now do a real restart and let recovery complete
                    logger.info("Restarting mysqld for real recovery after recovery-crash...")
                    if self.server.start_server():
                        if self.config.get("general_log"):
                            self._enable_general_log()
                        issues = self._run_sanity_check()
                        if issues:
                            step_result["issues"].extend(issues)
                            bug_dir = self.bug_collector.create_bug_report(
                                step=step_num,
                                error_type="crash_during_recovery_issues",
                                details={"issues": issues, "stats": stats,
                                         "recovery_kill_delay": recovery_kill_delay},
                                datadir=effective_datadir,
                                error_log=effective_error_log,
                                mysqld_path=effective_mysqld,
                                step_log_dir=step_log_dir,
                                config=self.config,
                            )
                            step_result["bugs"].append(bug_dir)
                    else:
                        step_result["issues"].append(
                            "Server failed to restart after crash-during-recovery!")
                        bug_dir = self.bug_collector.create_bug_report(
                            step=step_num,
                            error_type="recovery_after_recovery_crash_failure",
                            details={"stats": stats,
                                     "recovery_kill_delay": recovery_kill_delay},
                            datadir=effective_datadir,
                            error_log=effective_error_log,
                            mysqld_path=effective_mysqld,
                            step_log_dir=step_log_dir,
                            config=self.config,
                        )
                        step_result["bugs"].append(bug_dir)
                else:
                    logger.info("Server finished recovery before kill delay elapsed, "
                                "treating as normal recovery.")
                    # Server already started — do sanity check
                    if self.server.check_health():
                        issues = self._run_sanity_check()
                        if issues:
                            step_result["issues"].extend(issues)
            else:
                # ── Normal recovery ──
                # Restart for crash recovery
                if self.server.start_server():
                    # Re-enable general log after restart
                    if self.config.get("general_log"):
                        self._enable_general_log()

                    # Sanity check after recovery
                    issues = self._run_sanity_check()
                    if issues:
                        step_result["issues"].extend(issues)
                        bug_dir = self.bug_collector.create_bug_report(
                            step=step_num,
                            error_type="crash_recovery_issues",
                            details={"issues": issues, "stats": stats},
                            datadir=effective_datadir,
                            error_log=effective_error_log,
                            mysqld_path=effective_mysqld,
                            step_log_dir=step_log_dir,
                            config=self.config,
                        )
                        step_result["bugs"].append(bug_dir)

                    # ── Post-recovery workload ──
                    post_recovery_secs = self.config.get("post_recovery_seconds", 0)
                    if post_recovery_secs > 0:
                        logger.info(f"=== Step {step_num}: Post-recovery workload "
                                    f"for {post_recovery_secs}s ===")
                        self._apply_dirty_page_settings()

                        engine2 = WorkloadEngine(
                            conn_config=self.conn_config,
                            metadata=self.metadata,
                            options=sql_options,
                            log_dir=step_log_dir,
                        )
                        engine2.start(self.num_threads)
                        engine2.wait(post_recovery_secs)
                        engine2.stop()
                        pr_stats = engine2.stats.summary()
                        logger.info(f"Post-recovery workload: {pr_stats['total_queries']} queries, "
                                    f"{pr_stats['success_rate']} success")
                        step_result["post_recovery_stats"] = pr_stats

                        # Kill again after post-recovery workload
                        logger.info("Killing server after post-recovery workload...")
                        if self.config.get("general_log"):
                            self._disable_general_log()
                        self.server.kill_server()
                        time.sleep(2)

                        # Final restart and sanity check
                        if self.server.start_server():
                            if self.config.get("general_log"):
                                self._enable_general_log()
                            issues2 = self._run_sanity_check()
                            if issues2:
                                step_result["issues"].extend(
                                    [f"post-recovery: {i}" for i in issues2])
                                bug_dir = self.bug_collector.create_bug_report(
                                    step=step_num,
                                    error_type="post_recovery_crash_issues",
                                    details={"issues": issues2, "stats": pr_stats},
                                    datadir=effective_datadir,
                                    error_log=effective_error_log,
                                    mysqld_path=effective_mysqld,
                                    step_log_dir=step_log_dir,
                                    config=self.config,
                                )
                                step_result["bugs"].append(bug_dir)
                        else:
                            step_result["issues"].append(
                                "Server failed to restart after post-recovery crash!")
                else:
                    step_result["issues"].append("Server failed to restart after crash!")
                    bug_dir = self.bug_collector.create_bug_report(
                        step=step_num,
                        error_type="recovery_failure",
                        details={"stats": stats},
                        datadir=effective_datadir,
                        error_log=effective_error_log,
                        mysqld_path=effective_mysqld,
                        step_log_dir=step_log_dir,
                        config=self.config,
                    )
                    step_result["bugs"].append(bug_dir)

        # Check error log
        if effective_error_log and os.path.exists(effective_error_log):
            log_issues = self.server.check_error_log(effective_error_log)
            if log_issues:
                step_result["issues"].extend(log_issues)

        step_result["status"] = "completed" if not step_result["issues"] else "completed_with_issues"
        # Save metadata after step
        self.metadata.save_to_file(self.metadata_file)

        return step_result

    def run(self) -> dict:
        """Run the full stress test across all configured steps."""
        start_time = time.time()
        start_step = self.config.get("start_step", 1)
        results = {
            "start_time": datetime.now().isoformat(),
            "seed": self.seed,
            "config": {k: v for k, v in self.config.items() if k != "password"},
            "steps": [],
            "total_bugs": 0,
        }

        logger.info(f"╔══════════════════════════════════════════════════╗")
        logger.info(f"║  Rampage - MySQL Stress Testing Tool            ║")
        logger.info(f"║  Mode: {self.config.get('mode', 'all'):<43s} ║")
        logger.info(f"║  Tables: {self.num_tables:4d} | Threads: {self.num_threads:4d}              ║")
        logger.info(f"║  Duration: {self.duration:4d}s | Steps: {self.steps:4d}               ║")
        logger.info(f"║  Seed: {self.seed:<42d} ║")
        if start_step > 1:
            logger.info(f"║  Start step: {start_step:<37d} ║")
        logger.info(f"╚══════════════════════════════════════════════════╝")

        # Log server options if any
        server_opts = self.config.get("server_options", [])
        if server_opts:
            logger.info(f"Server options: {' '.join(server_opts)}")

        # Log replica monitor status
        if self.replica_monitor.enabled:
            conn_desc = self.replica_monitor.conn_config.get("unix_socket") or \
                f"{self.replica_monitor.conn_config.get('host')}:{self.replica_monitor.conn_config.get('port')}"
            logger.info(f"Read replica monitor: {conn_desc} "
                        f"(check every {self.replica_monitor.check_interval}s, "
                        f"{'stop' if self.replica_monitor.stop_on_crash else 'continue'} on crash)")

        # Log full reproduction command for crash analysis
        repro_cmd = self.bug_collector._build_repro_command(self.config)
        logger.info(f"Reproduction command: {repro_cmd}")

        # In managed mode, start with a fresh datadir.
        # In --no-kill mode we still start the server but skip force_fresh
        # so the datadir can be pre-existing (or we init it once cleanly).
        if self.server.is_managed():
            no_kill = self.config.get("no_kill", False)
            if no_kill:
                # Just ensure server is running — no wipe
                if not self.server.check_health():
                    if not self.server.initialize_datadir(force_fresh=False):
                        logger.error("Failed to initialize datadir!")
                        return results
                    if not self.server.start_server():
                        logger.error("Failed to start server!")
                        return results
                logger.info("--no-kill mode: server running continuously, no kill/restart cycle.")
            else:
                if not self.server.initialize_datadir(force_fresh=True):
                    logger.error("Failed to initialize fresh datadir!")
                    return results
                if not self.server.start_server():
                    logger.error("Failed to start server after initialization!")
                    return results

        # Fast-forward through steps before start_step
        if start_step > 1:
            logger.info(f"Fast-forwarding through steps 1..{start_step - 1} "
                        f"(setup + variable replay, no workload)...")
            self._fast_forward_to_step(start_step)

        force_first = False  # Set to True after datadir reinit
        self._last_completed_step = 0
        self._run_results = results

        for step in range(start_step, self.steps + 1):
            logger.info(f"\n{'='*60}")
            logger.info(f"  STEP {step}/{self.steps}")
            logger.info(f"{'='*60}")

            step_result = self.run_step(step, is_first=(step == start_step or force_first))
            force_first = False  # Reset after use
            results["steps"].append(step_result)
            self._last_completed_step = step

            if step_result.get("bugs"):
                results["total_bugs"] += len(step_result["bugs"])

            logger.info(f"Step {step} result: {step_result['status']}")
            if step_result.get("stats"):
                s = step_result["stats"]
                logger.info(f"  Queries: {s.get('total_queries', 0)} | "
                            f"Success: {s.get('success_rate', 'N/A')} | "
                            f"Errors: {s.get('unique_errors', 0)}")

            # In managed mode: if there were crash issues, preserve datadir
            # and reinitialize a fresh one for the next step
            if self.server.is_managed() and step_result.get("bugs"):
                step_log_dir = os.path.join(self.log_dir, f"step_{step}")
                preserved_dir = os.path.join(step_log_dir, "preserved_datadir")
                self.server.preserve_datadir(preserved_dir)
                logger.info(f"Crashed datadir preserved at: {preserved_dir}")

                no_kill = self.config.get("no_kill", False)
                if no_kill:
                    # In --no-kill mode a crash is a real query-induced bug.
                    # Stop the run immediately so the datadir is intact for analysis.
                    logger.error("--no-kill mode: genuine server crash detected — stopping run. "
                                 f"Crashed datadir preserved at: {preserved_dir}")
                    break
                else:
                    # Reinitialize fresh datadir for next step
                    if step < self.steps:
                        logger.info("Reinitializing fresh datadir for next step...")
                        # Make sure server is stopped
                        try:
                            self.server.kill_server()
                            time.sleep(2)
                        except Exception:
                            pass
                        if not self.server.reset_datadir():
                            logger.error("Failed to reinitialize datadir, stopping run.")
                            break
                        if not self.server.start_server():
                            logger.error("Failed to start server with fresh datadir, stopping run.")
                            break
                        # Clear metadata since tables don't exist in fresh datadir
                        self.metadata = MetadataManager()
                        force_first = True  # Next step must create database and tables

        elapsed = time.time() - start_time
        results["elapsed_seconds"] = round(elapsed, 1)
        results["end_time"] = datetime.now().isoformat()

        # Generate final report
        report_path = os.path.join(self.workdir, "report.json")
        with open(report_path, "w") as f:
            json.dump(results, f, indent=2, default=str)

        logger.info(f"\n{'='*60}")
        logger.info(f"  FINAL REPORT")
        logger.info(f"{'='*60}")
        logger.info(f"  Seed: {self.seed}")
        logger.info(f"  Total time: {elapsed:.1f}s")
        logger.info(f"  Steps completed: {len(results['steps'])}")
        logger.info(f"  Bugs found: {results['total_bugs']}")
        logger.info(f"  Report saved: {report_path}")
        logger.info(f"  Logs: {self.log_dir}")
        logger.info(f"  Reproduce: rampage --seed {self.seed} ...")
        if results["total_bugs"]:
            logger.info(f"  Bug reports: {self.bug_dir}")

        return results

    def _fast_forward_to_step(self, target_step: int):
        """Fast-forward setup to reach a specific step.

        This replays the deterministic parts of steps 1..target_step-1:
        - Step 1: creates tables, loads data, creates grant databases
        - Steps 2..N-1: replays SET GLOBAL variable randomization (deterministic via seed+step)
        No workload is actually executed during fast-forward.
        """
        # Step 1 setup: create tables and load data
        logger.info("[Fast-forward] Step 1: Creating tables and loading data...")
        if not self.server.check_health():
            logger.error("[Fast-forward] Server not reachable, cannot fast-forward.")
            return

        skip_main_db = self.config.get("_skip_rampage_db", False)
        if not skip_main_db:
            self._ensure_database()
            self._create_tablespaces()
            self._create_tables()
        else:
            logger.info("[Fast-forward] ACL-only mode — skipping main database creation.")
        self._create_grant_databases()
        self.metadata.save_to_file(self.metadata_file)

        # Steps 2..target_step-1: replay SET GLOBAL variable changes
        for step in range(2, target_step):
            logger.info(f"[Fast-forward] Step {step}: Replaying SET GLOBAL variables "
                        f"(seed={self.seed} + step={step})...")
            self._vary_server_variables(step)
            # In the real run, the workload would modify tables here.
            # Since we skip that, refresh metadata from what's currently in the DB.
            if not skip_main_db:
                self._refresh_metadata_from_db()

        logger.info(f"[Fast-forward] Complete. Ready to execute step {target_step}.")
