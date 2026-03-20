# Rampage - MySQL Stress Testing Tool

A probability-based database concurrency and crash recovery testing tool for MySQL and its different forks. Currently supports and is documented for:

- **[VillageSQL Server](https://github.com/villagesql/villagesql-server)** — open-source tracking fork of MySQL 8.4.6 LTS with the VillageSQL Extension Framework (VEF)
- **[AliSQL](https://github.com/alibaba/AliSQL)** — Alibaba Group's MySQL branch (based on MySQL 8.0) with enterprise-grade performance and security enhancements

Any MySQL 5.7+ / 8.0+ compatible server works out of the box.

> **Note:** The code for this tool was generated with the assistance of [Claude AI](https://claude.ai) (by Anthropic). The ideas, design decisions, and testing methodology behind Rampage are entirely the work of the repo owner — Claude was just the keyboard. 😄

---

## Table of Contents

- [Installing Rampage](#installing-rampage)
- [Setting Up VillageSQL](#setting-up-villagesql)
- [Setting Up AliSQL](#setting-up-alisql)
- [Running Rampage](#running-rampage)
- [Crash Recovery Testing (Managed Mode)](#crash-recovery-testing-managed-mode)
- [Crash Reproduction](#crash-reproduction)
- [Understanding the Output](#understanding-the-output)
- [CLI Reference](#cli-reference)
- [Example Workflows](#example-workflows)
- [Troubleshooting](#troubleshooting)

---

## Installing Rampage

```bash
# Install the Python MySQL driver
pip install mysql-connector-python

# Clone / unzip Rampage and install
cd rampage
pip install -e .
```

Or run without installing:
```bash
python -m rampage --help
```

---

## Setting Up VillageSQL

VillageSQL is currently in alpha and must be built from source.

### 1. Install Build Dependencies

**Ubuntu / Debian:**
```bash
sudo apt update
sudo apt install -y cmake libssl-dev libncurses5-dev pkg-config bison \
    libtirpc-dev rpcsvc-proto build-essential zlib1g-dev git
```

**macOS (Homebrew):**
```bash
brew install cmake openssl ncurses bison pkg-config zlib
```

### 2. Clone and Build

```bash
# Clone the VillageSQL source
git clone https://github.com/villagesql/villagesql-server.git

# Create a build directory
mkdir -p ~/build/villagesql
cd ~/build/villagesql

# Configure (standard build)
cmake $HOME/villagesql-server -DWITH_SSL=system

# Or for a debug build (recommended — enables asserts that Rampage can catch)
# cmake $HOME/villagesql-server -DWITH_DEBUG=1 -DWITH_SSL=system

# Build
make -j$(nproc)
```

After the build the server binary is at `~/build/villagesql/bin/mysqld` and the client at `~/build/villagesql/bin/mysql`.

### 3. Initialise and Start

```bash
# Create the data directory
mkdir -p ~/villagesql-data/data

# Initialise (insecure mode — no root password, fine for local testing)
~/build/villagesql/bin/mysqld \
    --initialize-insecure \
    --datadir=$HOME/villagesql-data/data \
    --basedir=$HOME/build/villagesql

# Start the server (foreground — open a dedicated terminal)
~/build/villagesql/bin/mysqld \
    --datadir=$HOME/villagesql-data/data \
    --basedir=$HOME/build/villagesql \
    --port=3306 \
    --gdb
```

> **Tip:** The `--gdb` flag installs a signal handler so you can Ctrl-C to stop the server cleanly.

Verify it is running:
```bash
~/build/villagesql/bin/mysql -u root -e "SELECT VERSION()"
# Expected output: 8.4.6-villagesql-...
```

### 4. (Optional) Create a Dedicated Test User

```bash
~/build/villagesql/bin/mysql -u root <<'SQL'
CREATE USER 'rampage'@'localhost' IDENTIFIED BY 'rampage';
GRANT ALL PRIVILEGES ON *.* TO 'rampage'@'localhost';
FLUSH PRIVILEGES;
SQL
```

### 5. Run Rampage

```bash
rampage \
    --host 127.0.0.1 --port 3306 --user root \
    --database rampage_db \
    --tables 20 --threads 10 --seconds 120
```

---

## Setting Up AliSQL

AliSQL is Alibaba Group's MySQL 8.0 branch with enterprise optimisations including improved InnoDB
performance (up to 45% higher TpmC), Transparent Data Encryption with SM4 support, and extended
SQL performance monitoring (table_stats, etc.). It must be built from source.

### 1. Install Build Dependencies

**Ubuntu / Debian:**
```bash
sudo apt update
sudo apt install -y cmake libssl-dev libncurses5-dev pkg-config bison \
    libtirpc-dev rpcsvc-proto build-essential zlib1g-dev git \
    libldap2-dev libnuma-dev libsasl2-dev
```

**CentOS / RHEL:**
```bash
sudo yum install -y cmake gcc gcc-c++ openssl-devel ncurses-devel bison \
    zlib-devel git libtirpc-devel rpcgen numactl-devel \
    openldap-devel cyrus-sasl-devel
```

**macOS (Homebrew):**
```bash
brew install cmake openssl ncurses bison pkg-config zlib
```

### 2. Clone and Build

```bash
# Clone the AliSQL source
git clone https://github.com/alibaba/AliSQL.git
cd AliSQL

# Create a build directory
mkdir -p ~/build/alisql
cd ~/build/alisql

# Configure (standard build)
cmake $HOME/AliSQL \
    -DWITH_SSL=system \
    -DWITH_BOOST=$HOME/AliSQL/boost \
    -DDOWNLOAD_BOOST=1

# Or for a debug build (recommended for stress testing)
# cmake $HOME/AliSQL \
#     -DWITH_SSL=system \
#     -DWITH_DEBUG=1 \
#     -DWITH_BOOST=$HOME/AliSQL/boost \
#     -DDOWNLOAD_BOOST=1

# Build
make -j$(nproc)
```

> **Note:** AliSQL (MySQL 8.0) requires Boost. The `-DDOWNLOAD_BOOST=1` flag tells cmake to download it automatically. If your network restricts downloads during build, download Boost manually and point `-DWITH_BOOST=` to its location.

After the build the server binary is at `~/build/alisql/bin/mysqld` and the client at `~/build/alisql/bin/mysql`.

### 3. Initialise and Start

```bash
# Create the data directory
mkdir -p ~/alisql-data/data

# Initialise (insecure mode for testing)
~/build/alisql/bin/mysqld \
    --initialize-insecure \
    --datadir=$HOME/alisql-data/data \
    --basedir=$HOME/build/alisql

# Start the server
~/build/alisql/bin/mysqld \
    --datadir=$HOME/alisql-data/data \
    --basedir=$HOME/build/alisql \
    --port=3306
```

Verify it is running:
```bash
~/build/alisql/bin/mysql -u root -e "SELECT VERSION()"
# Expected output: 8.0.xx-AliSQL-...
```

### 4. Create a Test User

AliSQL (MySQL 8.0) defaults to `caching_sha2_password` authentication. For maximum compatibility with `mysql-connector-python`, create the test user with `mysql_native_password`:

```bash
~/build/alisql/bin/mysql -u root <<'SQL'
CREATE USER 'rampage'@'localhost' IDENTIFIED WITH mysql_native_password BY 'rampage';
GRANT ALL PRIVILEGES ON *.* TO 'rampage'@'localhost';
FLUSH PRIVILEGES;
SQL
```

Alternatively, if you want to use root directly and encounter authentication errors, connect with:
```bash
rampage --host 127.0.0.1 --user root --password '' \
    --database rampage_db --tables 10 --threads 4 --seconds 60
```

Or add `auth_plugin='mysql_native_password'` by updating the `conn_config` in your config file.

### 5. Run Rampage

```bash
rampage \
    --host 127.0.0.1 --port 3306 \
    --user rampage --password rampage \
    --database rampage_db \
    --tables 20 --threads 10 --seconds 120
```

---

## Running Rampage

The commands below work identically against VillageSQL, AliSQL, or any MySQL-compatible server — just make sure the server is running on the target host/port.

### Quick Smoke Test

```bash
rampage \
    --host 127.0.0.1 --port 3306 --user root \
    --tables 5 --threads 4 --seconds 30
```

### Heavy DML + DDL Workload

```bash
rampage \
    --host 127.0.0.1 --user root \
    --tables 20 --records 10000 --exact-initial-records \
    --threads 16 --seconds 300 --steps 10 \
    --insert-row 200 --update-row 100 --update-with-cond 80 \
    --update-join 50 --update-subquery 30 \
    --replace-row 50 --delete-row 5 --delete-join 5 \
    --select-row 5 --select-all 2 \
    --trx-size 5 --trx-prb-k 100 --commit-ratio 100 \
    --set-session 5 --set-global 2 \
    --seed 897319123
```

### ACL / User Management Workload

```bash
rampage \
    --host 127.0.0.1 --user root \
    --mode acl \
    --threads 8 --seconds 120 \
    --create-user 10 --alter-user 5 --drop-user 3 \
    --grant-user 20 --revoke-user 12
```

### Mixed DML + ACL Workload

```bash
rampage \
    --host 127.0.0.1 --user root \
    --mode dml-acl \
    --tables 10 --threads 16 --seconds 180 \
    --user-threads 4
```

---

## Crash Recovery Testing (Managed Mode)

In managed mode, Rampage starts and stops the MySQL server itself, killing it with SIGKILL between steps to test InnoDB crash recovery.

```bash
# VillageSQL crash recovery soak test
rampage \
    --mysqld $HOME/build/villagesql/bin/mysqld \
    --datadir $HOME/villagesql-data/data \
    --error-log $HOME/villagesql-data/data/error.log \
    --server-option "--basedir=$HOME/build/villagesql" \
    --user root \
    --tables 10 --threads 8 --seconds 30 --steps 20 \
    --insert-row 200 --update-row 100 --truncate 5 \
    --general-log
```

Each step: create/verify tables → run workload → SIGKILL → restart → verify recovery.

---

## Crash Reproduction

When Rampage detects a server crash, it automatically generates a self-contained reproduction bundle.

### Enabling Full Reproduction

Use `--general-log` to enable the MySQL general log during workload. This captures every SQL from every thread with connection IDs and timestamps:

```bash
rampage --host 127.0.0.1 --user root \
    --tables 20 --threads 16 --seconds 300 \
    --general-log --seed 897319123
```

### What Gets Generated on Crash

```
bugs/bug_1_20260227_131323/
├── bug_info.json              # metadata, repro command, seed
├── stacktrace.txt             # GDB stack trace (if core file found)
├── error.log                  # MySQL error log
├── datadir_snapshot/          # saved datadir (InnoDB state at crash)
├── thread_logs/               # per-thread crash trails (last 200 queries)
│   ├── crash_trail_thread-0.log
│   ├── crash_trail_thread-1.log
│   └── CRASH_SUMMARY.log
└── repro_bundle/
    ├── README.txt             # usage instructions
    ├── repro_setup.sql        # CREATE TABLE + INSERT data
    ├── repro_variables.sql    # SET GLOBAL variables at crash time
    ├── thread_00_tid45.sql    # per-connection SQL from general log
    ├── thread_01_tid46.sql
    ├── repro1_from_datadir.sh # Method 1: start from saved datadir
    └── repro2_full_setup.sh   # Method 2: create tables fresh
```

### Reproducing the Crash

**Method 1 — From saved datadir** (most likely to reproduce):
```bash
# Edit MYSQLD path in the script if needed, then:
bash bugs/bug_1_.../repro_bundle/repro1_from_datadir.sh
```
Starts mysqld on the saved datadir, sets variables, then replays all thread SQL files in parallel.

**Method 2 — Full setup on a running server**:
```bash
bash bugs/bug_1_.../repro_bundle/repro2_full_setup.sh
```
Creates tables from scratch, sets variables, then replays thread SQL in parallel.

**Method 3 — Re-run with same seed**:
```bash
# Full re-run
rampage ... --seed 897319123

# Run all steps up to the crash step
rampage ... --seed 897319123 --till-step 4

# Skip directly to crash step (fast, but may miss table state changes)
rampage ... --seed 897319123 --only-step 4
```

### Step Control Options

| Option | Description |
|--------|-------------|
| `--till-step N` | Run steps 1..N with full workload, then stop |
| `--only-step N` | Fast-forward setup for steps 1..N-1, run only step N |
| `--start-step N` | Fast-forward to step N, then run all remaining steps |

---

## Understanding the Output

Rampage creates a `report.json` in the working directory with per-step stats:

```bash
cat /tmp/rampage/report.json | python3 -m json.tool
```

Key fields per step: `total_queries`, `success_rate`, `committed`, `rolled_back`, `unique_errors`.

Log files are in `<workdir>/logs/step_N/`:
- `thread-N.log` — per-thread query log (failed queries by default, all queries with `--log-all-queries`)
- `crash_trail_thread-N.log` — last 200 queries before crash (only written on crash)
- `CRASH_SUMMARY.log` — combined crash summary with per-thread state

Bug reports are in `<workdir>/bugs/`.

---

## CLI Reference

### Connection Options
| Option | Default | Description |
|--------|---------|-------------|
| `--host` | 127.0.0.1 | Server host |
| `--port` | 3306 | Server port |
| `--socket` | — | Unix socket path (overrides host/port) |
| `--user` | root | Database user |
| `--password` | — | Database password |
| `--database` | rampage_db | Test database name (created automatically) |

### Table Generation
| Option | Default | Description |
|--------|---------|-------------|
| `--tables` | 10 | Number of tables to create |
| `--columns` | 10 | Columns per table |
| `--indexes` | 5 | Indexes per table |
| `--records` | 100 | Initial rows per table |
| `--exact-initial-records` | off | Load exactly N rows (not random up-to-N) |
| `--no-blob` | off | Disable BLOB columns |
| `--no-virtual` | off | Disable generated/virtual columns |
| `--no-json` | off | Disable JSON columns |
| `--engine` | InnoDB | Storage engine (InnoDB, MyISAM, MEMORY) |
| `--row-format` | DEFAULT | Row format (DEFAULT, DYNAMIC, COMPRESSED, REDUNDANT, COMPACT) |
| `--partition-types` | — | Comma-separated: HASH,KEY,RANGE,LIST or "all" |
| `--temp-ratio` | 0 | Ratio of temporary tables (e.g. 10 = 1 in 10) |

### Workload
| Option | Default | Description |
|--------|---------|-------------|
| `--threads` | 4 | Concurrent worker threads |
| `--seconds` | 60 | Duration per step in seconds |
| `--steps` | 3 | Number of test steps |
| `--seed` | random | Random seed for reproducibility |
| `--mode` | all | Workload mode: dml, acl, select-only, dml-acl, all |
| `--till-step` | — | Run steps 1..N normally, then stop |
| `--only-step` | — | Fast-forward to step N, run only that step |
| `--start-step` | 1 | Skip to this step, run remaining |

### SQL Probability Weights
Higher values mean that SQL type is generated more often relative to others.

| Option | Default | Description |
|--------|---------|-------------|
| `--insert-row` | 100 | INSERT statements |
| `--update-row` | 50 | UPDATE (no WHERE) |
| `--update-with-cond` | 30 | UPDATE with WHERE clause |
| `--update-join` | 5 | Multi-table UPDATE with JOIN |
| `--update-subquery` | 3 | UPDATE with subquery |
| `--delete-row` | 10 | DELETE statements |
| `--delete-join` | 3 | Multi-table DELETE with JOIN |
| `--no-delete` | off | Disable all DELETE statements |
| `--select-row` | 50 | SELECT with conditions |
| `--select-all` | 10 | SELECT * |
| `--select-distinct` | 3 | SELECT DISTINCT |
| `--select-orderby` | 5 | SELECT ... ORDER BY |
| `--select-groupby` | 5 | SELECT ... GROUP BY |
| `--select-subquery` | 5 | SELECT with subqueries |
| `--select-cte` | 3 | WITH / WITH RECURSIVE |
| `--select-window` | 3 | Window functions (ROW_NUMBER, RANK, etc.) |
| `--select-for-update` | 3 | SELECT ... FOR UPDATE / FOR SHARE |
| `--select-union` | 3 | UNION / INTERSECT / EXCEPT |
| `--select-multi-join` | 3 | Multi-table JOINs |
| `--select-index-hint` | 2 | USE/FORCE/IGNORE INDEX hints |
| `--replace-row` | 10 | REPLACE statements |
| `--truncate` | 2 | TRUNCATE TABLE |
| `--optimize` | 1 | OPTIMIZE TABLE |
| `--analyze` | 1 | ANALYZE TABLE |
| `--check-table` | 1 | CHECK TABLE |
| `--add-index` | 5 | ALTER TABLE ADD INDEX |
| `--drop-index` | 5 | ALTER TABLE DROP INDEX |
| `--alter-index-visibility` | 2 | ALTER INDEX VISIBLE/INVISIBLE |
| `--add-column` | 3 | ALTER TABLE ADD COLUMN |
| `--drop-column` | 2 | ALTER TABLE DROP COLUMN |
| `--rename-column` | 1 | ALTER TABLE RENAME COLUMN |
| `--rename-table` | 0 | RENAME TABLE |
| `--alter-engine` | 0 | ALTER TABLE ENGINE= |
| `--set-global` | 2 | SET GLOBAL variable |
| `--set-session` | 5 | SET SESSION variable |
| `--select-join` | 5 | SELECT ... JOIN |
| `--insert-select` | 5 | INSERT ... SELECT |
| `--create-like` | 1 | CREATE TABLE ... LIKE |

### ACL / User Management
| Option | Default | Description |
|--------|---------|-------------|
| `--create-user` | 0 | CREATE USER weight |
| `--alter-user` | 0 | ALTER USER weight |
| `--drop-user` | 0 | DROP USER weight |
| `--grant-user` | 0 | GRANT weight |
| `--revoke-user` | 0 | REVOKE weight |
| `--user-threads` | auto | Number of threads for user management |

### Transaction Control
| Option | Default | Description |
|--------|---------|-------------|
| `--trx-size` | 100 | Average queries per transaction |
| `--trx-prb-k` | 10 | Probability/1000 of grouping into transaction |
| `--commit-ratio` | 5 | N commits per 1 rollback (0 = all rollback) |
| `--savepoint` | 10 | Probability (%) of using savepoints |

### Logging & Crash Forensics
| Option | Default | Description |
|--------|---------|-------------|
| `--workdir` | /tmp/rampage | Working directory for all output |
| `--logdir` | \<workdir\>/logs | Log directory |
| `--log-all-queries` | off | Log every query per thread |
| `--log-failed-queries` | on | Log failed queries per thread |
| `--general-log` | off | Enable MySQL general log for crash reproduction |
| `--verbose` | off | Debug-level output |

### Server Management (Managed / Crash Recovery Mode)
| Option | Default | Description |
|--------|---------|-------------|
| `--mysqld` | — | Path to `mysqld` binary (enables managed mode) |
| `--datadir` | — | Server data directory |
| `--error-log` | — | Path to server error log |
| `--server-option` | — | Extra `mysqld` flags (repeatable) |

### Grammar / pquery Mode
| Option | Default | Description |
|--------|---------|-------------|
| `--infile` | — | SQL grammar file (one statement per line) |

---

## Example Workflows

### Workflow 1: Nightly Regression Test

Run a broad workload with default probabilities to catch regressions:

```bash
rampage \
    --host 127.0.0.1 --user root \
    --tables 30 --columns 15 --indexes 8 --records 500 \
    --threads 16 --seconds 600 --steps 5 \
    --seed 42 --general-log \
    --workdir /var/log/rampage/nightly
```

Check results:
```bash
cat /var/log/rampage/nightly/report.json | python3 -m json.tool
```

### Workflow 2: Crash Recovery Soak Test

Repeatedly crash and recover to find InnoDB recovery bugs:

```bash
# For VillageSQL:
rampage \
    --mysqld $HOME/build/villagesql/bin/mysqld \
    --datadir $HOME/villagesql-data/data \
    --error-log $HOME/villagesql-data/data/error.log \
    --server-option "--basedir=$HOME/build/villagesql" \
    --user root \
    --tables 10 --threads 8 --seconds 30 --steps 20 \
    --insert-row 200 --update-row 100 --truncate 5 \
    --general-log \
    --workdir /var/log/rampage/crash-soak

# For AliSQL:
rampage \
    --mysqld $HOME/build/alisql/bin/mysqld \
    --datadir $HOME/alisql-data/data \
    --error-log $HOME/alisql-data/data/error.log \
    --server-option "--basedir=$HOME/build/alisql" \
    --user root \
    --tables 10 --threads 8 --seconds 30 --steps 20 \
    --insert-row 200 --update-row 100 --truncate 5 \
    --general-log \
    --workdir /var/log/rampage/crash-soak
```

### Workflow 3: AliSQL InnoDB Performance Stress

AliSQL includes InnoDB optimisations for high-concurrency TPC-C-like workloads. Stress it with
heavy DML and concurrent transactions:

```bash
rampage \
    --host 127.0.0.1 --user rampage --password rampage \
    --database rampage_db \
    --tables 50 --columns 15 --records 1000 \
    --threads 32 --seconds 600 --steps 3 \
    --insert-row 200 --update-with-cond 150 --select-row 100 \
    --replace-row 30 --delete-row 20 --select-join 20 \
    --commit-ratio 10 --savepoint 5 \
    --workdir /var/log/rampage/alisql-perf
```

### Workflow 4: VillageSQL Extension Framework Testing

Use a grammar file with custom SQL to stress-test VillageSQL-specific features:

```bash
cat > villagesql_grammar.sql <<'EOF'
SELECT VERSION()
SHOW PLUGINS
SHOW ENGINES
SELECT * FROM information_schema.ENGINES WHERE ENGINE = 'InnoDB'
SELECT * FROM performance_schema.global_status LIMIT 10
SET GLOBAL innodb_flush_log_at_trx_commit = 1
EOF

rampage \
    --host 127.0.0.1 --user root \
    --tables 10 --threads 4 --seconds 60 \
    --infile villagesql_grammar.sql
```

### Workflow 5: Compare VillageSQL vs AliSQL

Run the same deterministic workload against both servers and compare results:

```bash
# Start VillageSQL on port 3306, AliSQL on port 3307, then:

# VillageSQL run
rampage \
    --host 127.0.0.1 --port 3306 --user root \
    --tables 20 --threads 10 --seconds 120 --steps 3 --seed 2025 \
    --workdir /var/log/rampage/compare-villagesql

# AliSQL run (same seed for identical table structures)
rampage \
    --host 127.0.0.1 --port 3307 --user root \
    --tables 20 --threads 10 --seconds 120 --steps 3 --seed 2025 \
    --workdir /var/log/rampage/compare-alisql

# Compare reports
diff <(python3 -m json.tool /var/log/rampage/compare-villagesql/report.json) \
     <(python3 -m json.tool /var/log/rampage/compare-alisql/report.json)
```

---

## Troubleshooting

### "Can't connect to MySQL server"
Make sure the server is running and the host/port/socket match:
```bash
# VillageSQL
~/build/villagesql/bin/mysql -u root -h 127.0.0.1 -P 3306 -e "SELECT 1"

# AliSQL
~/build/alisql/bin/mysql -u root -h 127.0.0.1 -P 3306 -e "SELECT 1"
```

### "Access denied"
Verify the user has sufficient privileges:
```bash
mysql -u root -e "SHOW GRANTS FOR 'rampage'@'localhost'"
```

### "Authentication plugin 'caching_sha2_password' is not supported" (AliSQL)
AliSQL defaults to `caching_sha2_password`. Either upgrade `mysql-connector-python` to the latest version, or create the test user with `mysql_native_password`:
```sql
CREATE USER 'rampage'@'localhost' IDENTIFIED WITH mysql_native_password BY 'rampage';
GRANT ALL PRIVILEGES ON *.* TO 'rampage'@'localhost';
```

### "mysql-connector-python not found"
```bash
pip install mysql-connector-python
```

### Rampage hangs on startup
The server may be slow to respond. Reduce `--records` for faster initial data loading.

### High failure rate in report
Some failures are expected and normal (e.g., dropping a column that another thread is using, duplicate key on random insert). A success rate above 70-80% is typical for a heavy DDL+DML mixed workload. Investigate only if you see server crashes, assertion failures, or corruption messages in the error log.

---

## Requirements

- Python 3.10+
- One of the following MySQL-compatible servers:
  - [VillageSQL Server](https://github.com/villagesql/villagesql-server) (MySQL 8.4.6 LTS fork)
  - [AliSQL](https://github.com/alibaba/AliSQL) (MySQL 8.0 fork by Alibaba)
  - Any other MySQL 5.7+ / 8.0+ compatible server
- `mysql-connector-python` package

## License

Apache 2.0
