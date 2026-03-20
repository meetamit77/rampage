from __future__ import annotations
"""
SQL generator: produces random SQL statements based on probability options.
Each SQL type has a probability weight. The generator picks random tables and
generates DML/DDL against them for concurrent stress testing.
"""

import random
from .models import (
    Table, Column, ColumnType, Index, IndexType, MetadataManager,
    random_value_for_column, random_string, random_int,
)


class SQLGenerator:
    """Generates random SQL statements based on probability weights.
    
    Accepts an optional `rng` (random.Random instance) for deterministic
    per-thread reproducibility. If not provided, uses the global random module.
    """

    def __init__(self, metadata: MetadataManager, options: dict,
                 rng: random.Random = None):
        self.metadata = metadata
        self.opts = options
        self.rng = rng or random.Random()
        self.alter_algorithm = options.get("alter_algorithm", "all").upper()
        self.alter_lock = options.get("alter_lock", "all").upper()
        # Track created stress-test users for alter/drop
        self._created_users: list[str] = []
        self._user_counter = 0
        # Grant database info (populated by driver when --grant-db-count > 0)
        self._grant_db_names: list[str] = options.get("_grant_db_names", [])
        self._grant_table_map: dict = options.get("_grant_table_map", {})
        self._actions = self._build_action_weights()

    def _build_action_weights(self) -> list[tuple]:
        """Build (weight, method_name) list from options."""
        mapping = [
            # DML
            ("insert_row", self.gen_insert),
            ("update_row", self.gen_update),
            ("update_with_cond", self.gen_update_with_condition),
            ("delete_row", self.gen_delete),
            ("delete_with_cond", self.gen_delete_with_condition),
            ("delete_all_row", self.gen_delete_all),
            ("select_row", self.gen_select),
            ("select_all", self.gen_select_all),
            ("replace_row", self.gen_replace),
            ("select_join", self.gen_select_join),
            ("insert_select", self.gen_insert_select),
            # Advanced SELECT
            ("select_distinct", self.gen_select_distinct),
            ("select_orderby", self.gen_select_orderby),
            ("select_groupby", self.gen_select_groupby),
            ("select_subquery", self.gen_select_subquery),
            ("select_derived", self.gen_select_derived),
            ("select_union", self.gen_select_union),
            ("select_cte", self.gen_select_cte),
            ("select_window", self.gen_select_window),
            ("select_for_update", self.gen_select_for_update),
            ("select_expr", self.gen_select_expr),
            ("select_nested_func", self.gen_select_nested_func),
            ("select_multi_join", self.gen_select_multi_join),
            ("select_index_hint", self.gen_select_index_hint),
            # Multi-table UPDATE/DELETE
            ("update_join", self.gen_update_join),
            ("update_subquery", self.gen_update_subquery),
            ("delete_join", self.gen_delete_join),
            ("delete_subquery", self.gen_delete_subquery),
            # DDL - table maintenance
            ("truncate", self.gen_truncate),
            ("optimize", self.gen_optimize),
            ("analyze", self.gen_analyze),
            ("check_table", self.gen_check_table),
            ("recreate_table", self.gen_recreate_table),
            # DDL - index
            ("add_index", self.gen_add_index),
            ("drop_index", self.gen_drop_index),
            ("rename_index", self.gen_rename_index),
            ("alter_index_visibility", self.gen_alter_index_visibility),
            # DDL - column
            ("add_column", self.gen_add_column),
            ("drop_column", self.gen_drop_column),
            ("rename_column", self.gen_rename_column),
            ("modify_column", self.gen_modify_column),
            # DDL - table
            ("rename_table", self.gen_rename_table),
            ("alter_engine", self.gen_alter_engine),
            ("create_like", self.gen_create_like),
            # DDL - partition
            ("add_drop_partition", self.gen_add_drop_partition),
            # DDL - encryption & compression
            ("alter_table_encrypt", self.gen_alter_table_encrypt),
            ("alter_table_compress", self.gen_alter_table_compress),
            ("alt_discard_tbs", self.gen_alter_discard_tablespace),
            ("alt_tbs_enc", self.gen_alter_tablespace_encrypt),
            ("alt_tbs_rename", self.gen_alter_tablespace_rename),
            ("alt_db_enc", self.gen_alter_database_encryption),
            ("alter_redo_log", self.gen_alter_redo_log),
            ("rotate_master_key", self.gen_rotate_master_key),
            ("rotate_redo_log_key", self.gen_rotate_redo_log_key),
            ("undo_tbs_sql", self.gen_undo_tablespace),
            # SET variables
            ("set_global", self.gen_set_global_variable),
            ("set_session", self.gen_set_session_variable),
            # User management
            ("create_user", self.gen_create_user),
            ("alter_user", self.gen_alter_user),
            ("drop_user", self.gen_drop_user),
            ("grant_user", self.gen_grant),
            ("revoke_user", self.gen_revoke),
        ]
        actions = []
        for key, func in mapping:
            weight = self.opts.get(key, 0)
            if weight > 0:
                actions.append((weight, func))
        if not actions:
            actions = [
                (100, self.gen_insert),
                (50, self.gen_select),
                (30, self.gen_update),
                (10, self.gen_delete),
            ]
        return actions

    def _alter_suffix(self) -> str:
        """Generate optional ALGORITHM/LOCK clause for ALTER TABLE."""
        parts = []
        if self.alter_algorithm != "ALL":
            parts.append(f", ALGORITHM={self.alter_algorithm}")
        elif self.rng.random() < 0.3:
            # Prefer DEFAULT to avoid INPLACE/INSTANT incompatibility with virtual columns
            parts.append(f", ALGORITHM={self.rng.choice(['DEFAULT', 'DEFAULT', 'COPY', 'INPLACE'])}")

        if self.alter_lock != "ALL":
            parts.append(f", LOCK={self.alter_lock}")
        elif self.rng.random() < 0.2:
            parts.append(f", LOCK={self.rng.choice(['NONE', 'SHARED', 'EXCLUSIVE', 'DEFAULT'])}")

        return "".join(parts)

    def generate(self) -> str | None:
        """Generate a single random SQL statement."""
        table = self.metadata.get_random_table(rng=self.rng)
        if table is None:
            return None

        total = sum(w for w, _ in self._actions)
        r = self.rng.uniform(0, total)
        cumulative = 0
        for weight, func in self._actions:
            cumulative += weight
            if r <= cumulative:
                try:
                    result = func(table)
                    # Guard against empty or whitespace-only SQL
                    if result and result.strip():
                        return result
                    return None
                except Exception:
                    return None
        return None

    def generate_batch(self, count: int) -> list[str]:
        """Generate multiple SQL statements."""
        sqls = []
        for _ in range(count):
            sql = self.generate()
            if sql:
                sqls.append(sql)
        return sqls

    # ──────── DML generators ────────

    def gen_insert(self, table: Table) -> str:
        cols = table.all_non_generated()
        non_auto = [c for c in cols if not c.auto_increment]
        if not non_auto:
            return f"INSERT INTO `{table.name}` VALUES ()"
        col_names = ", ".join(f"`{c.name}`" for c in non_auto)
        values = ", ".join(random_value_for_column(c, rng=self.rng) for c in non_auto)
        return f"INSERT INTO `{table.name}` ({col_names}) VALUES ({values})"

    def gen_replace(self, table: Table) -> str:
        cols = table.all_non_generated()
        non_auto = [c for c in cols if not c.auto_increment]
        if not non_auto:
            return None
        col_names = ", ".join(f"`{c.name}`" for c in non_auto)
        values = ", ".join(random_value_for_column(c, rng=self.rng) for c in non_auto)
        return f"REPLACE INTO `{table.name}` ({col_names}) VALUES ({values})"

    def gen_update(self, table: Table) -> str:
        cols = [c for c in table.all_non_generated() if not c.auto_increment]
        if not cols:
            return None
        col = self.rng.choice(cols)
        val = random_value_for_column(col, rng=self.rng)
        limit = self.rng.randint(1, 10)
        return f"UPDATE `{table.name}` SET `{col.name}` = {val} LIMIT {limit}"

    def gen_update_with_condition(self, table: Table) -> str:
        cols = [c for c in table.all_non_generated() if not c.auto_increment]
        if not cols:
            return None
        set_col = self.rng.choice(cols)
        set_val = random_value_for_column(set_col, rng=self.rng)

        int_cols = table.int_columns()
        if int_cols:
            where_col = self.rng.choice(int_cols)
            op = self.rng.choice(["=", ">", "<", ">=", "<=", "!="])
            where_val = self.rng.randint(-100, 100)
            return (f"UPDATE `{table.name}` SET `{set_col.name}` = {set_val} "
                    f"WHERE `{where_col.name}` {op} {where_val}")
        return self.gen_update(table)

    def gen_delete(self, table: Table) -> str:
        int_cols = table.int_columns()
        if int_cols:
            col = self.rng.choice(int_cols)
            op = self.rng.choice(["=", ">", "<"])
            val = self.rng.randint(-100, 100)
            return f"DELETE FROM `{table.name}` WHERE `{col.name}` {op} {val} LIMIT {self.rng.randint(1, 5)}"
        return f"DELETE FROM `{table.name}` LIMIT {self.rng.randint(1, 5)}"

    def gen_delete_with_condition(self, table: Table) -> str:
        """Delete rows matching a WHERE condition (no LIMIT)."""
        int_cols = table.int_columns()
        if int_cols:
            col = self.rng.choice(int_cols)
            op = self.rng.choice(["=", ">", "<", ">=", "<=", "!=", "BETWEEN"])
            if op == "BETWEEN":
                a, b = sorted([self.rng.randint(-1000, 1000), self.rng.randint(-1000, 1000)])
                return f"DELETE FROM `{table.name}` WHERE `{col.name}` BETWEEN {a} AND {b}"
            val = self.rng.randint(-1000, 1000)
            return f"DELETE FROM `{table.name}` WHERE `{col.name}` {op} {val}"
        return f"DELETE FROM `{table.name}` LIMIT {self.rng.randint(1, 5)}"

    def gen_delete_all(self, table: Table) -> str:
        """Delete all rows from a table."""
        return f"DELETE FROM `{table.name}`"

    def gen_select(self, table: Table) -> str:
        if not table.columns:
            return f"SELECT * FROM `{table.name}` LIMIT 1"
        ncols = self.rng.randint(1, min(5, len(table.columns)))
        cols = self.rng.sample(table.columns, ncols)
        col_str = ", ".join(f"`{c.name}`" for c in cols)
        limit = self.rng.randint(1, 100)

        int_cols = table.int_columns()
        if int_cols and self.rng.random() > 0.3:
            wc = self.rng.choice(int_cols)
            op = self.rng.choice(["=", ">", "<", ">=", "<=", "BETWEEN"])
            if op == "BETWEEN":
                a, b = sorted([self.rng.randint(-1000, 1000), self.rng.randint(-1000, 1000)])
                where = f" WHERE `{wc.name}` BETWEEN {a} AND {b}"
            else:
                where = f" WHERE `{wc.name}` {op} {self.rng.randint(-1000, 1000)}"
        else:
            where = ""
        return f"SELECT {col_str} FROM `{table.name}`{where} LIMIT {limit}"

    def gen_select_all(self, table: Table) -> str:
        limit = self.rng.randint(1, 100)
        return f"SELECT * FROM `{table.name}` LIMIT {limit}"

    def gen_select_join(self, table: Table) -> str:
        other = self.metadata.get_random_table(rng=self.rng)
        if other is None or other.name == table.name:
            return self.gen_select(table)

        t1_int = table.int_columns()
        t2_int = other.int_columns()
        if not t1_int or not t2_int:
            return self.gen_select(table)

        c1 = self.rng.choice(t1_int)
        c2 = self.rng.choice(t2_int)
        limit = self.rng.randint(1, 50)
        join_type = self.rng.choice(["JOIN", "LEFT JOIN", "RIGHT JOIN"])
        return (f"SELECT a.`{c1.name}`, b.`{c2.name}` "
                f"FROM `{table.name}` a {join_type} `{other.name}` b "
                f"ON a.`{c1.name}` = b.`{c2.name}` LIMIT {limit}")

    def gen_insert_select(self, table: Table) -> str:
        other = self.metadata.get_random_table(rng=self.rng)
        if other is None or other.name == table.name:
            return self.gen_insert(table)
        cols = [c for c in table.all_non_generated() if not c.auto_increment]
        if not cols:
            return self.gen_insert(table)
        col_names = ", ".join(f"`{c.name}`" for c in cols)
        src_exprs = []
        for c in cols:
            matching = [oc for oc in other.columns if oc.col_type == c.col_type and not oc.is_generated]
            if matching:
                src_exprs.append(f"`{self.rng.choice(matching).name}`")
            else:
                src_exprs.append(random_value_for_column(c, rng=self.rng))
        src_str = ", ".join(src_exprs)
        return (f"INSERT IGNORE INTO `{table.name}` ({col_names}) "
                f"SELECT {src_str} FROM `{other.name}` LIMIT {self.rng.randint(1, 20)}")

    # ──────── Advanced SELECT generators ────────

    def _random_where(self, table: Table, alias: str = "") -> str:
        """Generate a random WHERE clause or empty string."""
        int_cols = table.int_columns()
        prefix = f"{alias}." if alias else ""
        if not int_cols or self.rng.random() < 0.2:
            return ""
        col = self.rng.choice(int_cols)
        op = self.rng.choice(["=", ">", "<", ">=", "<=", "!=", "BETWEEN",
                            "IN", "IS NULL", "IS NOT NULL"])
        if op == "BETWEEN":
            a, b = sorted([self.rng.randint(-1000, 1000), self.rng.randint(-1000, 1000)])
            return f" WHERE {prefix}`{col.name}` BETWEEN {a} AND {b}"
        if op == "IN":
            vals = ", ".join(str(self.rng.randint(-1000, 1000)) for _ in range(self.rng.randint(2, 8)))
            return f" WHERE {prefix}`{col.name}` IN ({vals})"
        if op == "IS NULL":
            return f" WHERE {prefix}`{col.name}` IS NULL"
        if op == "IS NOT NULL":
            return f" WHERE {prefix}`{col.name}` IS NOT NULL"
        return f" WHERE {prefix}`{col.name}` {op} {self.rng.randint(-1000, 1000)}"

    def _random_compound_where(self, table: Table, alias: str = "") -> str:
        """Generate a compound WHERE with AND/OR."""
        int_cols = table.int_columns()
        prefix = f"{alias}." if alias else ""
        if len(int_cols) < 2:
            return self._random_where(table, alias)
        c1, c2 = self.rng.sample(int_cols, 2)
        logic = self.rng.choice(["AND", "OR"])
        op1, op2 = self.rng.choice(["=", ">", "<", ">=", "<="]), self.rng.choice(["=", ">", "<", ">=", "<="])
        return (f" WHERE {prefix}`{c1.name}` {op1} {self.rng.randint(-1000, 1000)} "
                f"{logic} {prefix}`{c2.name}` {op2} {self.rng.randint(-1000, 1000)}")

    def _random_agg_expr(self, col: Column, alias: str = "") -> str:
        """Generate a random aggregate expression for a column."""
        prefix = f"{alias}." if alias else ""
        func = self.rng.choice(["COUNT", "SUM", "AVG", "MIN", "MAX"])
        if func == "COUNT" and self.rng.random() < 0.3:
            return f"COUNT(DISTINCT {prefix}`{col.name}`)"
        return f"{func}({prefix}`{col.name}`)"

    def gen_select_distinct(self, table: Table) -> str:
        """SELECT DISTINCT ... FROM t [WHERE ...] LIMIT n"""
        if not table.columns:
            return f"SELECT DISTINCT * FROM `{table.name}` LIMIT 10"
        ncols = self.rng.randint(1, min(3, len(table.columns)))
        cols = self.rng.sample(table.columns, ncols)
        col_str = ", ".join(f"`{c.name}`" for c in cols)
        where = self._random_where(table)
        limit = self.rng.randint(1, 100)
        return f"SELECT DISTINCT {col_str} FROM `{table.name}`{where} LIMIT {limit}"

    def gen_select_orderby(self, table: Table) -> str:
        """SELECT ... FROM t ORDER BY col [ASC|DESC] LIMIT n [OFFSET m]"""
        if not table.columns:
            return f"SELECT * FROM `{table.name}` ORDER BY 1 LIMIT 10"
        ncols = self.rng.randint(1, min(4, len(table.columns)))
        sel_cols = self.rng.sample(table.columns, ncols)
        col_str = ", ".join(f"`{c.name}`" for c in sel_cols)

        # ORDER BY clause with 1-3 columns
        order_count = self.rng.randint(1, min(3, len(table.columns)))
        order_cols = self.rng.sample(table.columns, order_count)
        order_str = ", ".join(
            f"`{c.name}` {self.rng.choice(['ASC', 'DESC'])}" for c in order_cols
        )
        where = self._random_where(table)
        limit = self.rng.randint(1, 100)
        offset = f" OFFSET {self.rng.randint(0, 50)}" if self.rng.random() < 0.4 else ""
        return f"SELECT {col_str} FROM `{table.name}`{where} ORDER BY {order_str} LIMIT {limit}{offset}"

    def gen_select_groupby(self, table: Table) -> str:
        """SELECT col, COUNT(*)/SUM()/AVG() ... GROUP BY col [HAVING ...]"""
        int_cols = table.int_columns()
        all_cols = [c for c in table.columns if not c.is_generated]
        if not all_cols:
            return self.gen_select(table)

        # Pick a GROUP BY column (prefer non-integer for grouping diversity)
        group_col = self.rng.choice(all_cols)

        # Pick aggregate columns (prefer int)
        if int_cols:
            agg_col = self.rng.choice(int_cols)
            agg_expr = self._random_agg_expr(agg_col)
        else:
            agg_expr = "COUNT(*)"

        having = ""
        if self.rng.random() < 0.4 and int_cols:
            hav_func = self.rng.choice(["COUNT(*)", f"SUM(`{self.rng.choice(int_cols).name}`)",
                                       f"AVG(`{self.rng.choice(int_cols).name}`)"])
            hav_op = self.rng.choice([">", "<", ">=", "<="])
            having = f" HAVING {hav_func} {hav_op} {self.rng.randint(1, 100)}"

        where = self._random_where(table)
        limit = self.rng.randint(1, 50)
        return (f"SELECT `{group_col.name}`, {agg_expr} AS agg_val "
                f"FROM `{table.name}`{where} "
                f"GROUP BY `{group_col.name}`{having} LIMIT {limit}")

    def gen_select_subquery(self, table: Table) -> str:
        """SELECT with subquery in WHERE (IN, EXISTS, scalar comparison)."""
        other = self.metadata.get_random_table(rng=self.rng)
        if other is None:
            return self.gen_select(table)

        int_cols_t = table.int_columns()
        int_cols_o = other.int_columns()

        pattern = self.rng.choice(["in", "exists", "not_exists", "scalar_cmp",
                                  "not_in", "any", "all"])

        # MySQL does not support LIMIT inside IN/NOT IN/ANY/ALL subqueries
        if pattern == "in" and int_cols_t and int_cols_o:
            c1 = self.rng.choice(int_cols_t)
            c2 = self.rng.choice(int_cols_o)
            return (f"SELECT * FROM `{table.name}` "
                    f"WHERE `{c1.name}` IN "
                    f"(SELECT `{c2.name}` FROM `{other.name}`) "
                    f"LIMIT {self.rng.randint(1, 50)}")

        if pattern == "not_in" and int_cols_t and int_cols_o:
            c1 = self.rng.choice(int_cols_t)
            c2 = self.rng.choice(int_cols_o)
            return (f"SELECT * FROM `{table.name}` "
                    f"WHERE `{c1.name}` NOT IN "
                    f"(SELECT `{c2.name}` FROM `{other.name}`) "
                    f"LIMIT {self.rng.randint(1, 50)}")

        if pattern in ("exists", "not_exists") and int_cols_t and int_cols_o:
            c1 = self.rng.choice(int_cols_t)
            c2 = self.rng.choice(int_cols_o)
            neg = "NOT " if pattern == "not_exists" else ""
            return (f"SELECT * FROM `{table.name}` a "
                    f"WHERE {neg}EXISTS "
                    f"(SELECT 1 FROM `{other.name}` b WHERE a.`{c1.name}` = b.`{c2.name}`) "
                    f"LIMIT {self.rng.randint(1, 50)}")

        if pattern == "scalar_cmp" and int_cols_t and int_cols_o:
            c1 = self.rng.choice(int_cols_t)
            c2 = self.rng.choice(int_cols_o)
            func = self.rng.choice(["MAX", "MIN", "AVG"])
            op = self.rng.choice([">", "<", ">=", "<=", "="])
            return (f"SELECT * FROM `{table.name}` "
                    f"WHERE `{c1.name}` {op} "
                    f"(SELECT {func}(`{c2.name}`) FROM `{other.name}`) "
                    f"LIMIT {self.rng.randint(1, 50)}")

        if pattern == "any" and int_cols_t and int_cols_o:
            c1 = self.rng.choice(int_cols_t)
            c2 = self.rng.choice(int_cols_o)
            op = self.rng.choice([">", "<", ">=", "<=", "="])
            return (f"SELECT * FROM `{table.name}` "
                    f"WHERE `{c1.name}` {op} ANY "
                    f"(SELECT `{c2.name}` FROM `{other.name}`) "
                    f"LIMIT {self.rng.randint(1, 50)}")

        if pattern == "all" and int_cols_t and int_cols_o:
            c1 = self.rng.choice(int_cols_t)
            c2 = self.rng.choice(int_cols_o)
            op = self.rng.choice([">", "<", ">=", "<="])
            return (f"SELECT * FROM `{table.name}` "
                    f"WHERE `{c1.name}` {op} ALL "
                    f"(SELECT `{c2.name}` FROM `{other.name}`) "
                    f"LIMIT {self.rng.randint(1, 50)}")

        return self.gen_select(table)

    def gen_select_derived(self, table: Table) -> str:
        """SELECT from a derived table (subquery in FROM)."""
        int_cols = table.int_columns()
        if not int_cols:
            return self.gen_select(table)
        col = self.rng.choice(int_cols)
        limit_inner = self.rng.randint(10, 50)
        return (f"SELECT dt.`{col.name}`, COUNT(*) AS cnt "
                f"FROM (SELECT `{col.name}` FROM `{table.name}` LIMIT {limit_inner}) AS dt "
                f"GROUP BY dt.`{col.name}` "
                f"ORDER BY cnt DESC LIMIT {self.rng.randint(1, 20)}")

    def gen_select_union(self, table: Table) -> str:
        """SELECT ... UNION [ALL] SELECT ... [INTERSECT|EXCEPT SELECT ...]"""
        other = self.metadata.get_random_table(rng=self.rng)
        if other is None:
            return self.gen_select(table)

        int_cols_t = table.int_columns()
        int_cols_o = other.int_columns()
        if not int_cols_t or not int_cols_o:
            return self.gen_select(table)

        c1 = self.rng.choice(int_cols_t)
        c2 = self.rng.choice(int_cols_o)
        set_op = self.rng.choice(["UNION", "UNION ALL", "UNION DISTINCT",
                                 "INTERSECT", "EXCEPT"])
        limit = self.rng.randint(1, 50)
        return (f"(SELECT `{c1.name}` FROM `{table.name}` LIMIT 20) "
                f"{set_op} "
                f"(SELECT `{c2.name}` FROM `{other.name}` LIMIT 20) "
                f"LIMIT {limit}")

    def gen_select_cte(self, table: Table) -> str:
        """WITH cte AS (...) SELECT ... FROM cte"""
        int_cols = table.int_columns()
        if not int_cols:
            return self.gen_select(table)
        col = self.rng.choice(int_cols)

        pattern = self.rng.choice(["simple", "multi_cte", "recursive"])

        if pattern == "simple":
            return (f"WITH cte AS (SELECT `{col.name}`, COUNT(*) AS cnt "
                    f"FROM `{table.name}` GROUP BY `{col.name}`) "
                    f"SELECT * FROM cte ORDER BY cnt DESC LIMIT {self.rng.randint(1, 20)}")

        if pattern == "multi_cte":
            other = self.metadata.get_random_table(rng=self.rng)
            if other and other.int_columns():
                c2 = self.rng.choice(other.int_columns())
                return (f"WITH cte1 AS (SELECT `{col.name}` AS v FROM `{table.name}` LIMIT 20), "
                        f"cte2 AS (SELECT `{c2.name}` AS v FROM `{other.name}` LIMIT 20) "
                        f"SELECT cte1.v, cte2.v FROM cte1 JOIN cte2 ON cte1.v = cte2.v "
                        f"LIMIT {self.rng.randint(1, 20)}")

        if pattern == "recursive":
            max_depth = self.rng.randint(5, 20)
            return (f"WITH RECURSIVE cte AS ("
                    f"SELECT 1 AS n "
                    f"UNION ALL "
                    f"SELECT n + 1 FROM cte WHERE n < {max_depth}"
                    f") SELECT n FROM cte")

        return self.gen_select(table)

    def gen_select_window(self, table: Table) -> str:
        """SELECT with window functions (ROW_NUMBER, RANK, SUM OVER, etc.)"""
        int_cols = table.int_columns()
        all_cols = [c for c in table.columns if not c.is_generated]
        if not int_cols or len(all_cols) < 2:
            return self.gen_select(table)

        val_col = self.rng.choice(int_cols)
        part_col = self.rng.choice(all_cols)

        func = self.rng.choice([
            f"ROW_NUMBER() OVER (ORDER BY `{val_col.name}`)",
            f"ROW_NUMBER() OVER (PARTITION BY `{part_col.name}` ORDER BY `{val_col.name}`)",
            f"RANK() OVER (ORDER BY `{val_col.name}` DESC)",
            f"DENSE_RANK() OVER (PARTITION BY `{part_col.name}` ORDER BY `{val_col.name}`)",
            f"NTILE({self.rng.randint(2, 10)}) OVER (ORDER BY `{val_col.name}`)",
            f"SUM(`{val_col.name}`) OVER (ORDER BY `{val_col.name}` ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
            f"AVG(`{val_col.name}`) OVER (PARTITION BY `{part_col.name}`)",
            f"LAG(`{val_col.name}`, {self.rng.randint(1, 3)}) OVER (ORDER BY `{val_col.name}`)",
            f"LEAD(`{val_col.name}`, {self.rng.randint(1, 3)}) OVER (ORDER BY `{val_col.name}`)",
            f"FIRST_VALUE(`{val_col.name}`) OVER (PARTITION BY `{part_col.name}` ORDER BY `{val_col.name}`)",
            f"NTH_VALUE(`{val_col.name}`, 2) OVER (ORDER BY `{val_col.name}`)",
        ])
        limit = self.rng.randint(1, 50)
        where = self._random_where(table)
        return (f"SELECT `{part_col.name}`, `{val_col.name}`, {func} AS wf "
                f"FROM `{table.name}`{where} LIMIT {limit}")

    def gen_select_for_update(self, table: Table) -> str:
        """SELECT ... FOR UPDATE / FOR SHARE / LOCK IN SHARE MODE"""
        lock = self.rng.choice(["FOR UPDATE", "FOR SHARE", "LOCK IN SHARE MODE",
                               "FOR UPDATE NOWAIT", "FOR UPDATE SKIP LOCKED",
                               "FOR SHARE NOWAIT", "FOR SHARE SKIP LOCKED"])
        where = self._random_where(table)
        limit = self.rng.randint(1, 10)
        return f"SELECT * FROM `{table.name}`{where} LIMIT {limit} {lock}"

    def gen_select_expr(self, table: Table) -> str:
        """SELECT with expressions, CASE WHEN, functions, aliases."""
        int_cols = table.int_columns()
        if not int_cols:
            return self.gen_select(table)
        col = self.rng.choice(int_cols)

        pattern = self.rng.choice(["arithmetic", "case_when", "functions", "if_expr",
                                  "coalesce", "nullif", "concat_expr"])

        if pattern == "arithmetic":
            expr = self.rng.choice([
                f"`{col.name}` * {self.rng.randint(1, 10)}",
                f"`{col.name}` + {self.rng.randint(1, 100)}",
                f"`{col.name}` MOD {self.rng.randint(2, 20)}",
                f"ABS(`{col.name}` - {self.rng.randint(0, 500)})",
                f"POWER(`{col.name}`, 2)",
            ])
            return (f"SELECT `{col.name}`, {expr} AS calc "
                    f"FROM `{table.name}` LIMIT {self.rng.randint(1, 50)}")

        if pattern == "case_when":
            return (f"SELECT `{col.name}`, "
                    f"CASE WHEN `{col.name}` > 0 THEN 'positive' "
                    f"WHEN `{col.name}` < 0 THEN 'negative' "
                    f"ELSE 'zero' END AS sign_label "
                    f"FROM `{table.name}` LIMIT {self.rng.randint(1, 50)}")

        if pattern == "functions":
            func = self.rng.choice([
                f"GREATEST(`{col.name}`, 0)",
                f"LEAST(`{col.name}`, 100)",
                f"FLOOR(`{col.name}` / 10) * 10",
                f"CEIL(`{col.name}` / 7.0)",
                f"IF(`{col.name}` > 50, 'high', 'low')",
            ])
            return (f"SELECT `{col.name}`, {func} AS result "
                    f"FROM `{table.name}` LIMIT {self.rng.randint(1, 50)}")

        if pattern == "if_expr":
            return (f"SELECT `{col.name}`, "
                    f"IF(`{col.name}` IS NULL, 0, `{col.name}`) AS safe_val "
                    f"FROM `{table.name}` LIMIT {self.rng.randint(1, 50)}")

        if pattern == "coalesce":
            return (f"SELECT COALESCE(`{col.name}`, 0) AS val "
                    f"FROM `{table.name}` LIMIT {self.rng.randint(1, 50)}")

        if pattern == "nullif":
            return (f"SELECT NULLIF(`{col.name}`, 0) AS val "
                    f"FROM `{table.name}` LIMIT {self.rng.randint(1, 50)}")

        # concat_expr - use a varchar column if available
        all_cols = [c for c in table.columns if not c.is_generated]
        return (f"SELECT CONCAT('val=', `{col.name}`) AS label "
                f"FROM `{table.name}` LIMIT {self.rng.randint(1, 50)}")

    # ──────── Nested function call generator ────────

    # Each entry: (return_type, template, [accepted_arg_types])
    # return_type is what this function produces (used to match nested arg slots)
    # template uses {0} … {n} as argument placeholders
    # accepted_arg_types lists what each slot accepts; None = any scalar
    _NESTED_FUNCS = {
        # --- String functions (return: str) ---
        "str": [
            ("str",  "UPPER({0})",                  ["str"]),
            ("str",  "LOWER({0})",                  ["str"]),
            ("str",  "REVERSE({0})",                ["str"]),
            ("str",  "TRIM({0})",                   ["str"]),
            ("str",  "LTRIM({0})",                  ["str"]),
            ("str",  "RTRIM({0})",                  ["str"]),
            ("str",  "MD5({0})",                    ["str"]),
            ("str",  "SHA1({0})",                   ["str"]),
            ("str",  "HEX({0})",                    ["str"]),
            ("str",  "QUOTE({0})",                  ["str"]),
            ("str",  "BIN({0})",                    ["num"]),
            ("str",  "CONCAT({0}, {1})",            ["str", "str"]),
            ("str",  "CONCAT_WS('-', {0}, {1})",    ["str", "str"]),
            ("str",  "REPEAT({0}, {1})",            ["str", "num"]),
            ("str",  "LPAD({0}, {1}, '0')",         ["str", "num"]),
            ("str",  "RPAD({0}, {1}, '0')",         ["str", "num"]),
            ("str",  "REPLACE({0}, 'a', 'b')",      ["str"]),
            ("str",  "SUBSTRING({0}, 1, {1})",      ["str", "num"]),
            ("str",  "LEFT({0}, {1})",              ["str", "num"]),
            ("str",  "RIGHT({0}, {1})",             ["str", "num"]),
            ("str",  "INSERT({0}, 1, 1, 'X')",      ["str"]),
            ("str",  "DATE_FORMAT({0}, '%Y-%m-%d')", ["dt"]),
            ("str",  "TIME_FORMAT({0}, '%H:%i:%s')", ["dt"]),
            ("str",  "EXPORT_SET({0}, 'Y', 'N')",   ["num"]),
            ("str",  "ELT({0}, 'a', 'b', 'c')",     ["num"]),
            ("str",  "MAKE_SET({0}, 'a', 'b', 'c')", ["num"]),
            ("str",  "CHAR({0} USING utf8mb4)",      ["num"]),
            ("str",  "FORMAT({0}, 2)",               ["num"]),
            ("str",  "SPACE({0})",                   ["num"]),
            ("str",  "UUID()",                       []),
            ("str",  "VERSION()",                    []),
            ("str",  "DATABASE()",                   []),
            ("str",  "USER()",                       []),
        ],
        # --- Numeric functions (return: num) ---
        "num": [
            ("num",  "ABS({0})",                    ["num"]),
            ("num",  "CEIL({0})",                   ["num"]),
            ("num",  "FLOOR({0})",                  ["num"]),
            ("num",  "ROUND({0}, 2)",               ["num"]),
            ("num",  "TRUNCATE({0}, 2)",            ["num"]),
            ("num",  "SIGN({0})",                   ["num"]),
            ("num",  "SQRT({0})",                   ["num"]),
            ("num",  "EXP({0})",                    ["num"]),
            ("num",  "LN({0})",                     ["num"]),
            ("num",  "LOG2({0})",                   ["num"]),
            ("num",  "LOG10({0})",                  ["num"]),
            ("num",  "POW({0}, 2)",                 ["num"]),
            ("num",  "MOD({0}, {1})",               ["num", "num"]),
            ("num",  "GREATEST({0}, {1})",          ["num", "num"]),
            ("num",  "LEAST({0}, {1})",             ["num", "num"]),
            ("num",  "RAND()",                      []),
            ("num",  "PI()",                        []),
            ("num",  "CRC32({0})",                  ["str"]),
            ("num",  "LENGTH({0})",                 ["str"]),
            ("num",  "CHAR_LENGTH({0})",            ["str"]),
            ("num",  "BIT_LENGTH({0})",             ["str"]),
            ("num",  "LOCATE('a', {0})",            ["str"]),
            ("num",  "INSTR({0}, 'e')",             ["str"]),
            ("num",  "ASCII({0})",                  ["str"]),
            ("num",  "ORD({0})",                    ["str"]),
            ("num",  "STRCMP({0}, {1})",            ["str", "str"]),
            ("num",  "YEAR({0})",                   ["dt"]),
            ("num",  "MONTH({0})",                  ["dt"]),
            ("num",  "DAY({0})",                    ["dt"]),
            ("num",  "HOUR({0})",                   ["dt"]),
            ("num",  "MINUTE({0})",                 ["dt"]),
            ("num",  "SECOND({0})",                 ["dt"]),
            ("num",  "DAYOFWEEK({0})",              ["dt"]),
            ("num",  "DAYOFYEAR({0})",              ["dt"]),
            ("num",  "WEEK({0})",                   ["dt"]),
            ("num",  "QUARTER({0})",                ["dt"]),
            ("num",  "TO_DAYS({0})",                ["dt"]),
            ("num",  "UNIX_TIMESTAMP({0})",         ["dt"]),
            ("num",  "DATEDIFF({0}, {1})",          ["dt", "dt"]),
            ("num",  "TIMESTAMPDIFF(SECOND, {0}, {1})", ["dt", "dt"]),
            ("num",  "ISNULL({0})",                 ["str"]),
            ("num",  "INET_ATON('192.168.1.1')",    []),
            ("num",  "CONNECTION_ID()",             []),
            ("num",  "BIT_COUNT({0})",              ["num"]),
        ],
        # --- Datetime functions (return: dt) ---
        "dt": [
            ("dt",   "NOW()",                       []),
            ("dt",   "CURDATE()",                   []),
            ("dt",   "CURTIME()",                   []),
            ("dt",   "SYSDATE()",                   []),
            ("dt",   "UTC_DATE()",                  []),
            ("dt",   "UTC_TIME()",                  []),
            ("dt",   "UTC_TIMESTAMP()",             []),
            ("dt",   "DATE({0})",                   ["dt"]),
            ("dt",   "TIME({0})",                   ["dt"]),
            ("dt",   "TIMESTAMP({0})",              ["dt"]),
            ("dt",   "DATE_ADD({0}, INTERVAL {1} DAY)",    ["dt", "num"]),
            ("dt",   "DATE_SUB({0}, INTERVAL {1} DAY)",    ["dt", "num"]),
            ("dt",   "DATE_ADD({0}, INTERVAL {1} MONTH)",  ["dt", "num"]),
            ("dt",   "DATE_ADD({0}, INTERVAL {1} YEAR)",   ["dt", "num"]),
            ("dt",   "DATE_ADD({0}, INTERVAL {1} HOUR)",   ["dt", "num"]),
            ("dt",   "ADDDATE({0}, {1})",           ["dt", "num"]),
            ("dt",   "SUBDATE({0}, {1})",           ["dt", "num"]),
            ("dt",   "FROM_DAYS({0})",              ["num"]),
            ("dt",   "FROM_UNIXTIME({0})",          ["num"]),
            ("dt",   "CONVERT_TZ({0}, '+00:00', '+05:30')", ["dt"]),
            ("dt",   "LAST_DAY({0})",               ["dt"]),
            ("dt",   "MAKEDATE({0}, {1})",          ["num", "num"]),
            ("dt",   "MAKETIME({0}, {1}, 0)",       ["num", "num"]),
        ],
    }

    # Leaf literals for each type (when depth budget is exhausted)
    def _nested_leaf(self, typ: str) -> str:
        if typ == "str":
            words = ["hello", "world", "mysql", "rampage", "test", "data"]
            return f"'{self.rng.choice(words)}'"
        if typ == "num":
            return str(self.rng.randint(1, 100))
        if typ == "dt":
            y = self.rng.randint(2000, 2025)
            m = self.rng.randint(1, 12)
            d = self.rng.randint(1, 28)
            return f"'{y}-{m:02d}-{d:02d} 12:00:00'"
        return "NULL"

    def _build_nested_expr(self, want_type: str, depth: int, max_depth: int) -> str:
        """Recursively build a nested function expression.

        At each level pick a random function whose return type matches
        *want_type*, then recursively fill its argument slots.  Once
        *depth* reaches *max_depth* (or a 0-arg function is chosen),
        fall back to a leaf literal.
        """
        candidates = self._NESTED_FUNCS.get(want_type, [])
        if not candidates or depth >= max_depth:
            return self._nested_leaf(want_type)

        ret_type, template, arg_types = self.rng.choice(candidates)

        if not arg_types:
            # Zero-arg function — just return it
            return template

        args = [
            self._build_nested_expr(at, depth + 1, max_depth)
            for at in arg_types
        ]
        return template.format(*args)

    def gen_select_nested_func(self, table: Table) -> str:
        """SELECT with deeply-nested MySQL function calls up to --nested-func-depth levels.

        Generates expressions like:
            SELECT ABS(FLOOR(LENGTH(UPPER('hello')))) AS expr FROM `t` LIMIT 1;
        The root type is chosen randomly across str / num / dt so all function
        categories are exercised.  The result is always aliased and wrapped in
        a table scan to keep it a valid DML statement.
        """
        max_depth = self.opts.get("nested_func_depth", 3)
        root_type = self.rng.choice(["str", "num", "dt"])
        expr = self._build_nested_expr(root_type, 0, max_depth)
        limit = self.rng.randint(1, 10)
        return f"SELECT {expr} AS nested_result FROM `{table.name}` LIMIT {limit}"

    # ──────────────────────────────────────────────

    def gen_select_multi_join(self, table: Table) -> str:
        """SELECT with 3+ table joins, CROSS JOIN, NATURAL JOIN, self-join."""
        tables = [self.metadata.get_random_table(rng=self.rng) for _ in range(3)]
        tables = [t for t in tables if t is not None]
        if len(tables) < 2:
            return self.gen_select_join(table)

        pattern = self.rng.choice(["three_table", "self_join", "cross_join", "natural_join"])

        if pattern == "self_join":
            int_cols = table.int_columns()
            if int_cols:
                col = self.rng.choice(int_cols)
                return (f"SELECT a.`{col.name}`, b.`{col.name}` "
                        f"FROM `{table.name}` a JOIN `{table.name}` b "
                        f"ON a.`{col.name}` = b.`{col.name}` "
                        f"LIMIT {self.rng.randint(1, 20)}")

        if pattern == "cross_join":
            other = tables[0]
            return (f"SELECT * FROM `{table.name}` CROSS JOIN `{other.name}` "
                    f"LIMIT {self.rng.randint(1, 20)}")

        if pattern == "natural_join":
            other = tables[0]
            return (f"SELECT * FROM `{table.name}` NATURAL JOIN `{other.name}` "
                    f"LIMIT {self.rng.randint(1, 20)}")

        # three_table join
        t1, t2 = tables[0], tables[1]
        t1_int = t1.int_columns()
        t2_int = t2.int_columns()
        t0_int = table.int_columns()
        if t0_int and t1_int and t2_int:
            c0 = self.rng.choice(t0_int)
            c1 = self.rng.choice(t1_int)
            c2 = self.rng.choice(t2_int)
            jt1 = self.rng.choice(["JOIN", "LEFT JOIN", "RIGHT JOIN"])
            jt2 = self.rng.choice(["JOIN", "LEFT JOIN"])
            return (f"SELECT a.`{c0.name}`, b.`{c1.name}`, c.`{c2.name}` "
                    f"FROM `{table.name}` a "
                    f"{jt1} `{t1.name}` b ON a.`{c0.name}` = b.`{c1.name}` "
                    f"{jt2} `{t2.name}` c ON b.`{c1.name}` = c.`{c2.name}` "
                    f"LIMIT {self.rng.randint(1, 20)}")

        return self.gen_select_join(table)

    def gen_select_index_hint(self, table: Table) -> str:
        """SELECT with USE INDEX / FORCE INDEX / IGNORE INDEX."""
        indexes = table.indexes
        if not indexes:
            return self.gen_select(table)
        idx = self.rng.choice(indexes)
        hint = self.rng.choice([
            f"USE INDEX (`{idx.name}`)",
            f"FORCE INDEX (`{idx.name}`)",
            f"IGNORE INDEX (`{idx.name}`)",
            f"USE INDEX FOR ORDER BY (`{idx.name}`)",
            f"USE INDEX FOR GROUP BY (`{idx.name}`)",
        ])
        where = self._random_where(table)
        limit = self.rng.randint(1, 50)
        return f"SELECT * FROM `{table.name}` {hint}{where} LIMIT {limit}"

    # ──────── Multi-table UPDATE generators ────────

    def gen_update_join(self, table: Table) -> str:
        """UPDATE t1 JOIN t2 ON ... SET t1.col = expr [WHERE ...]"""
        other = self.metadata.get_random_table(rng=self.rng)
        if other is None or other.name == table.name:
            return self.gen_update(table)

        t1_int = table.int_columns()
        t2_int = other.int_columns()
        # Use int columns for SET to avoid type mismatches
        t1_settable = [c for c in t1_int if not c.auto_increment]
        if not t1_int or not t2_int or not t1_settable:
            return self.gen_update(table)

        join_c1 = self.rng.choice(t1_int)
        join_c2 = self.rng.choice(t2_int)
        set_col = self.rng.choice(t1_settable)
        join_type = self.rng.choice(["INNER JOIN", "LEFT JOIN"])

        # SET value: either from other table int column or a constant
        if self.rng.random() < 0.5 and t2_int:
            set_val = f"b.`{self.rng.choice(t2_int).name}`"
        else:
            set_val = random_value_for_column(set_col, rng=self.rng)

        where = ""
        if self.rng.random() < 0.6:
            where = f" WHERE a.`{join_c1.name}` > {self.rng.randint(-100, 100)}"

        return (f"UPDATE `{table.name}` a {join_type} `{other.name}` b "
                f"ON a.`{join_c1.name}` = b.`{join_c2.name}` "
                f"SET a.`{set_col.name}` = {set_val}{where}")

    def gen_update_subquery(self, table: Table) -> str:
        """UPDATE t SET col = (SELECT ...) WHERE ..."""
        other = self.metadata.get_random_table(rng=self.rng)
        if other is None or other.name == table.name:
            return self.gen_update(table)

        # Use only int columns for SET to avoid type mismatches (numeric subquery -> datetime col)
        t1_int = [c for c in table.int_columns() if not c.auto_increment]
        int_cols_o = other.int_columns()
        if not t1_int or not int_cols_o:
            return self.gen_update(table)

        set_col = self.rng.choice(t1_int)
        src_col = self.rng.choice(int_cols_o)
        func = self.rng.choice(["MAX", "MIN", "AVG"])

        where = self._random_where(table)
        return (f"UPDATE `{table.name}` "
                f"SET `{set_col.name}` = "
                f"(SELECT {func}(`{src_col.name}`) FROM `{other.name}`)"
                f"{where}")

    # ──────── Multi-table DELETE generators ────────

    def gen_delete_join(self, table: Table) -> str:
        """DELETE t1 FROM t1 JOIN t2 ON ... [WHERE ...]"""
        other = self.metadata.get_random_table(rng=self.rng)
        if other is None or other.name == table.name:
            return self.gen_delete(table)

        t1_int = table.int_columns()
        t2_int = other.int_columns()
        if not t1_int or not t2_int:
            return self.gen_delete(table)

        c1 = self.rng.choice(t1_int)
        c2 = self.rng.choice(t2_int)
        join_type = self.rng.choice(["INNER JOIN", "LEFT JOIN"])

        if join_type == "LEFT JOIN":
            # Delete orphan rows: t1 rows with no match in t2
            return (f"DELETE a FROM `{table.name}` a "
                    f"LEFT JOIN `{other.name}` b ON a.`{c1.name}` = b.`{c2.name}` "
                    f"WHERE b.`{c2.name}` IS NULL "
                    f"LIMIT {self.rng.randint(1, 10)}")
        else:
            where = f" WHERE a.`{c1.name}` > {self.rng.randint(-100, 100)}" if self.rng.random() < 0.6 else ""
            return (f"DELETE a FROM `{table.name}` a "
                    f"INNER JOIN `{other.name}` b ON a.`{c1.name}` = b.`{c2.name}`"
                    f"{where}")

    def gen_delete_subquery(self, table: Table) -> str:
        """DELETE FROM t WHERE col [NOT] IN (SELECT ...)"""
        other = self.metadata.get_random_table(rng=self.rng)
        if other is None or other.name == table.name:
            return self.gen_delete(table)

        t1_int = table.int_columns()
        t2_int = other.int_columns()
        if not t1_int or not t2_int:
            return self.gen_delete(table)

        c1 = self.rng.choice(t1_int)
        c2 = self.rng.choice(t2_int)
        neg = "NOT " if self.rng.random() < 0.3 else ""
        # No LIMIT inside IN subquery — MySQL doesn't support it
        return (f"DELETE FROM `{table.name}` "
                f"WHERE `{c1.name}` {neg}IN "
                f"(SELECT `{c2.name}` FROM `{other.name}`) "
                f"LIMIT {self.rng.randint(1, 10)}")

    # ──────── DDL generators ────────

    def gen_truncate(self, table: Table) -> str:
        return f"TRUNCATE TABLE `{table.name}`"

    def gen_optimize(self, table: Table) -> str:
        if table.partition_type != "NONE" and table.partition_count > 0 and self.rng.random() < 0.3:
            p = self.rng.randint(0, max(0, table.partition_count - 1))
            return f"ALTER TABLE `{table.name}` OPTIMIZE PARTITION p{p}"
        return f"OPTIMIZE TABLE `{table.name}`"

    def gen_analyze(self, table: Table) -> str:
        if table.partition_type != "NONE" and table.partition_count > 0 and self.rng.random() < 0.3:
            p = self.rng.randint(0, max(0, table.partition_count - 1))
            return f"ALTER TABLE `{table.name}` ANALYZE PARTITION p{p}"
        return f"ANALYZE TABLE `{table.name}`"

    def gen_check_table(self, table: Table) -> str:
        if table.partition_type != "NONE" and table.partition_count > 0 and self.rng.random() < 0.3:
            p = self.rng.randint(0, max(0, table.partition_count - 1))
            return f"ALTER TABLE `{table.name}` CHECK PARTITION p{p}"
        return f"CHECK TABLE `{table.name}`"

    def gen_recreate_table(self, table: Table) -> str:
        """DROP and recreate a table."""
        return f"DROP TABLE IF EXISTS `{table.name}`"

    def gen_add_index(self, table: Table) -> str:
        eligible = [c for c in table.columns if not c.is_generated and c.col_type in INDEXABLE_TYPES_SET]
        int_cols = [c for c in eligible if c.col_type in (
            ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT,
            ColumnType.TINYINT, ColumnType.MEDIUMINT)]
        text_cols = [c for c in eligible if c.col_type in (
            ColumnType.TEXT, ColumnType.VARCHAR, ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT)]
        # Deduplicate text_cols (VARCHAR can appear in both eligible and text_cols)
        seen_text = set()
        text_cols = [c for c in text_cols if c.name not in seen_text and not seen_text.add(c.name)]
        varchar_cols = [c for c in eligible if c.col_type in (ColumnType.VARCHAR, ColumnType.CHAR)]
        gen_cols = [c for c in table.columns if c.is_generated and c.col_type in (
            ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT,
            ColumnType.TINYINT, ColumnType.MEDIUMINT)]
        spatial_cols = [c for c in table.columns if c.col_type in (
            ColumnType.POINT, ColumnType.GEOMETRY)]

        if not eligible and not gen_cols and not spatial_cols:
            return None

        idx_name = f"idx_{random_string(6, rng=self.rng)}"
        suffix = self._alter_suffix()
        pattern = self.rng.choice([
            "standard", "wide", "functional", "fulltext",
            "invisible", "generated", "spatial", "desc_mixed",
            "prefix", "unique_composite", "foreign_key",
        ])

        # --- SPATIAL ---
        if pattern == "spatial" and spatial_cols:
            col = self.rng.choice(spatial_cols)
            return f"ALTER TABLE `{table.name}` ADD SPATIAL INDEX `{idx_name}` (`{col.name}`){suffix}"

        # --- FULLTEXT ---
        if pattern == "fulltext" and text_cols:
            ncols = self.rng.randint(1, min(4, len(text_cols)))
            chosen = self.rng.sample(text_cols, ncols)
            cols_str = ", ".join(f"`{c.name}`" for c in chosen)
            return f"ALTER TABLE `{table.name}` ADD FULLTEXT INDEX `{idx_name}` ({cols_str}){suffix}"

        # --- Functional index ---
        if pattern == "functional" and int_cols:
            col = self.rng.choice(int_cols)
            expr = self.rng.choice([
                f"((`{col.name}` * 2))", f"(ABS(`{col.name}`))",
                f"((`{col.name}` DIV 10))", f"((`{col.name}` MOD 100))",
            ])
            # Sometimes add a second expression
            if self.rng.random() < 0.3 and varchar_cols:
                vc = self.rng.choice(varchar_cols)
                expr2 = self.rng.choice([
                    f"(UPPER(`{vc.name}`))", f"(LENGTH(`{vc.name}`))",
                ])
                return f"ALTER TABLE `{table.name}` ADD INDEX `{idx_name}` ({expr}, {expr2}){suffix}"
            return f"ALTER TABLE `{table.name}` ADD INDEX `{idx_name}` ({expr}){suffix}"

        # --- Index on generated column ---
        if pattern == "generated" and gen_cols:
            col = self.rng.choice(gen_cols)
            # Optionally combine with regular columns
            extra = ""
            if eligible and self.rng.random() < 0.4:
                ec = self.rng.choice(eligible)
                if ec.name != col.name:
                    extra = f", `{ec.name}`"
            return f"ALTER TABLE `{table.name}` ADD INDEX `{idx_name}` (`{col.name}`{extra}){suffix}"

        # --- Prefix index ---
        if pattern == "prefix" and (varchar_cols or text_cols):
            pool = list({c.name: c for c in (varchar_cols + text_cols)}.values())
            ncols = self.rng.randint(1, min(3, len(pool)))
            chosen = self.rng.sample(pool, ncols)
            col_refs = []
            for col in chosen:
                if col.col_type in (ColumnType.TEXT, ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT):
                    pfx = self.rng.choice([10, 20, 50, 100])
                    col_refs.append(f"`{col.name}`({pfx})")
                elif col.col_type in (ColumnType.VARCHAR, ColumnType.CHAR):
                    max_pfx = min(col.length or 255, 191)
                    pfx = self.rng.randint(5, max(5, max_pfx))
                    col_refs.append(f"`{col.name}`({pfx})")
                else:
                    col_refs.append(f"`{col.name}`")
            return f"ALTER TABLE `{table.name}` ADD INDEX `{idx_name}` ({', '.join(col_refs)}){suffix}"

        # --- Unique composite ---
        if pattern == "unique_composite" and len(eligible) >= 2:
            # Pick 2-4 columns for a unique composite index
            ncols = self.rng.randint(2, min(4, len(eligible)))
            chosen = self.rng.sample(eligible, ncols)
            col_refs = []
            for col in chosen:
                ref = f"`{col.name}`"
                if col.col_type in (ColumnType.TEXT, ColumnType.MEDIUMTEXT,
                                     ColumnType.LONGTEXT, ColumnType.BLOB):
                    ref = f"`{col.name}`(50)"
                elif col.col_type in (ColumnType.VARCHAR, ColumnType.CHAR) and (col.length or 255) > 191:
                    ref = f"`{col.name}`(191)"
                col_refs.append(ref)
            return f"ALTER TABLE `{table.name}` ADD UNIQUE INDEX `{idx_name}` ({', '.join(col_refs)}){suffix}"

        # --- Foreign key ---
        if pattern == "foreign_key" and int_cols:
            # Pick a random other table to reference
            other = self.metadata.get_random_table(rng=self.rng)
            if other and other.name != table.name:
                # Find an auto_increment or PK int column in the other table
                other_pk = [c for c in other.columns if c.auto_increment]
                other_int = [c for c in other.columns if c.col_type in (
                    ColumnType.INT, ColumnType.BIGINT) and not c.is_generated]
                ref_col = (other_pk[0] if other_pk else
                           (other_int[0] if other_int else None))
                if ref_col:
                    # Pick a compatible int column in our table
                    our_col = self.rng.choice(int_cols)
                    fk_name = f"fk_{random_string(6, rng=self.rng)}"
                    on_delete = self.rng.choice([
                        "CASCADE", "SET NULL", "RESTRICT", "NO ACTION",
                    ])
                    on_update = self.rng.choice([
                        "CASCADE", "SET NULL", "RESTRICT", "NO ACTION",
                    ])
                    # Need to ensure the column is indexed first
                    return (f"ALTER TABLE `{table.name}` "
                            f"ADD INDEX `{idx_name}` (`{our_col.name}`), "
                            f"ADD CONSTRAINT `{fk_name}` FOREIGN KEY (`{our_col.name}`) "
                            f"REFERENCES `{other.name}` (`{ref_col.name}`) "
                            f"ON DELETE {on_delete} ON UPDATE {on_update}")

        # --- Invisible index ---
        if pattern == "invisible" and eligible:
            col = self.rng.choice(eligible)
            ref = f"`{col.name}`"
            if col.col_type in (ColumnType.TEXT, ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT):
                ref = f"`{col.name}`(50)"
            return f"ALTER TABLE `{table.name}` ADD INDEX `{idx_name}` ({ref}) INVISIBLE{suffix}"

        # --- Wide composite (4-16 cols) ---
        if pattern == "wide" and len(eligible) >= 4:
            ncols = self.rng.randint(4, min(16, len(eligible)))
            chosen = self.rng.sample(eligible, ncols)
            col_refs = []
            for col in chosen:
                ref = f"`{col.name}`"
                if col.col_type in (ColumnType.TEXT, ColumnType.MEDIUMTEXT,
                                     ColumnType.LONGTEXT, ColumnType.BLOB):
                    ref = f"`{col.name}`(50)"
                if self.rng.random() < 0.2:
                    ref += " DESC"
                col_refs.append(ref)
            return f"ALTER TABLE `{table.name}` ADD INDEX `{idx_name}` ({', '.join(col_refs)}){suffix}"

        # --- DESC mixed ---
        if pattern == "desc_mixed" and eligible:
            ncols = self.rng.randint(2, min(5, len(eligible)))
            chosen = self.rng.sample(eligible, ncols)
            col_refs = []
            for col in chosen:
                ref = f"`{col.name}`"
                if col.col_type in (ColumnType.TEXT, ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT):
                    ref = f"`{col.name}`(50)"
                direction = self.rng.choice(["ASC", "DESC"])
                col_refs.append(f"{ref} {direction}")
            return f"ALTER TABLE `{table.name}` ADD INDEX `{idx_name}` ({', '.join(col_refs)}){suffix}"

        # --- Standard (fallback) ---
        if not eligible:
            return None
        ncols = self.rng.randint(1, min(3, len(eligible)))
        chosen = self.rng.sample(eligible, ncols)
        col_refs = []
        for col in chosen:
            ref = f"`{col.name}`"
            if col.col_type in (ColumnType.VARCHAR, ColumnType.CHAR) and col.length and col.length > 100:
                ref = f"`{col.name}`(50)"
            elif col.col_type in (ColumnType.TEXT, ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT):
                ref = f"`{col.name}`(50)"
            col_refs.append(ref)
        prefix = "UNIQUE " if self.rng.random() < 0.1 and ncols == 1 else ""
        return f"ALTER TABLE `{table.name}` ADD {prefix}INDEX `{idx_name}` ({', '.join(col_refs)}){suffix}"

    def gen_alter_index_visibility(self, table: Table) -> str:
        """ALTER TABLE ... ALTER INDEX idx VISIBLE/INVISIBLE (MySQL 8.0+)."""
        if not table.indexes:
            return None
        idx = self.rng.choice(table.indexes)
        vis = self.rng.choice(["VISIBLE", "INVISIBLE"])
        return f"ALTER TABLE `{table.name}` ALTER INDEX `{idx.name}` {vis}"

    def gen_drop_index(self, table: Table) -> str:
        if not table.indexes:
            return None
        idx = self.rng.choice(table.indexes)
        suffix = self._alter_suffix()
        return f"ALTER TABLE `{table.name}` DROP INDEX `{idx.name}`{suffix}"

    def gen_rename_index(self, table: Table) -> str:
        """ALTER TABLE RENAME INDEX (MySQL 5.7+)."""
        if not table.indexes:
            return None
        idx = self.rng.choice(table.indexes)
        new_name = f"idx_r_{random_string(5, rng=self.rng)}"
        return f"ALTER TABLE `{table.name}` RENAME INDEX `{idx.name}` TO `{new_name}`"

    def gen_add_column(self, table: Table) -> str:
        """ADD COLUMN with all MySQL data types, generated columns, and optional immediate data fill + index."""
        col_name = f"col_new_{random_string(4, rng=self.rng)}"

        # All MySQL column types with proper definitions
        col_type = self.rng.choice([
            # Integer types
            "INT", "BIGINT", "SMALLINT", "TINYINT", "MEDIUMINT",
            # String types
            "VARCHAR(100)", "VARCHAR(255)", "CHAR(50)", "TEXT", "MEDIUMTEXT", "LONGTEXT",
            # Binary types
            "BLOB", "MEDIUMBLOB", "LONGBLOB",
            # Numeric types
            "FLOAT", "DOUBLE", "DECIMAL(10,2)", "DECIMAL(15,4)",
            # Date/Time types
            "DATE", "DATETIME", "TIMESTAMP NULL", "YEAR", "TIME",
            # Other types
            "BOOLEAN", "BIT(1)", "BIT(8)",
            "JSON",
            "ENUM('a','b','c','d','e')",
            "POINT",
            "GEOMETRY",
        ])

        suffix = self._alter_suffix()

        # 15% chance: add a STORED generated column instead
        int_cols = [c for c in table.columns if c.col_type in (
            ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT,
            ColumnType.TINYINT, ColumnType.MEDIUMINT) and not c.is_generated]
        if self.rng.random() < 0.15 and int_cols:
            ref = self.rng.choice(int_cols)
            expr = self.rng.choice([
                f"`{ref.name}` * 2", f"ABS(`{ref.name}`)",
                f"`{ref.name}` + 1", f"`{ref.name}` MOD 100",
            ])
            return (f"ALTER TABLE `{table.name}` ADD COLUMN `{col_name}` INT "
                    f"GENERATED ALWAYS AS ({expr}) STORED{suffix}")

        # Build ADD COLUMN statement
        nullable = "" if "POINT" in col_type or "GEOMETRY" in col_type else " NULL"
        if "TIMESTAMP" in col_type:
            nullable = ""  # already has NULL

        # Build ALTER TABLE with ADD COLUMN, optionally combined with ADD INDEX
        alter_ops = [f"ADD COLUMN `{col_name}` {col_type}{nullable}"]

        # 20% chance: add an index on the new column in the same ALTER
        if self.rng.random() < 0.20:
            idx_name = f"idx_{random_string(6, rng=self.rng)}"
            base_type = col_type.split("(")[0].upper().replace(" NULL", "")
            if base_type in ("TEXT", "MEDIUMTEXT", "LONGTEXT", "BLOB", "MEDIUMBLOB", "LONGBLOB"):
                alter_ops.append(f"ADD INDEX `{idx_name}` (`{col_name}`(50))")
            elif base_type in ("POINT", "GEOMETRY"):
                alter_ops.append(f"ADD SPATIAL INDEX `{idx_name}` (`{col_name}`)")
            elif base_type in ("VARCHAR", "CHAR"):
                if self.rng.random() < 0.5:
                    alter_ops.append(f"ADD FULLTEXT INDEX `{idx_name}` (`{col_name}`)")
                else:
                    alter_ops.append(f"ADD INDEX `{idx_name}` (`{col_name}`)")
            elif base_type not in ("JSON", "ENUM", "BIT", "BOOLEAN"):
                alter_ops.append(f"ADD INDEX `{idx_name}` (`{col_name}`)")

        return f"ALTER TABLE `{table.name}` {', '.join(alter_ops)}{suffix}"

    def _random_value_for_type(self, base_type: str) -> str:
        """Generate a random SQL value for a given type name string."""
        if base_type in ("INT", "BIGINT", "SMALLINT", "TINYINT", "MEDIUMINT"):
            return str(self.rng.randint(-1000, 1000))
        elif base_type in ("FLOAT", "DOUBLE", "DECIMAL"):
            return f"{self.rng.uniform(-1000, 1000):.2f}"
        elif base_type in ("VARCHAR", "CHAR", "TEXT", "MEDIUMTEXT", "LONGTEXT"):
            return f"'{random_string(self.rng.randint(5, 30), rng=self.rng)}'"
        elif base_type in ("BLOB", "MEDIUMBLOB", "LONGBLOB"):
            return f"'{random_string(self.rng.randint(5, 20), rng=self.rng)}'"
        elif base_type == "DATE":
            return f"'{self.rng.randint(2000, 2025)}-{self.rng.randint(1,12):02d}-{self.rng.randint(1,28):02d}'"
        elif base_type in ("DATETIME", "TIMESTAMP"):
            return f"'{self.rng.randint(2000, 2025)}-{self.rng.randint(1,12):02d}-{self.rng.randint(1,28):02d} {self.rng.randint(3,23):02d}:{self.rng.randint(0,59):02d}:{self.rng.randint(0,59):02d}'"
        elif base_type == "YEAR":
            return str(self.rng.randint(1901, 2155))
        elif base_type == "BOOLEAN":
            return str(self.rng.randint(0, 1))
        elif base_type == "BIT":
            return "b'1'"
        elif base_type == "JSON":
            return f"'{{\"k\": \"{random_string(5, rng=self.rng)}\"}}'"
        elif base_type == "ENUM":
            return f"'{self.rng.choice(['a','b','c','d','e'])}'"
        return None

    def gen_drop_column(self, table: Table) -> str:
        """DROP COLUMN — prefers columns with indexes for maximum stress."""
        droppable = [c for c in table.columns if not c.auto_increment and len(table.columns) > 2]
        if not droppable:
            return None

        # 50% chance: prefer dropping a column that has an index on it
        # This tests the cascading index drop behavior
        if self.rng.random() < 0.5 and table.indexes:
            indexed_cols = set()
            for idx in table.indexes:
                for col_name in idx.columns:
                    indexed_cols.add(col_name)
            indexed_droppable = [c for c in droppable if c.name in indexed_cols]
            if indexed_droppable:
                col = self.rng.choice(indexed_droppable)
                suffix = self._alter_suffix()
                return f"ALTER TABLE `{table.name}` DROP COLUMN `{col.name}`{suffix}"

        col = self.rng.choice(droppable)
        suffix = self._alter_suffix()
        return f"ALTER TABLE `{table.name}` DROP COLUMN `{col.name}`{suffix}"

    def gen_rename_column(self, table: Table) -> str:
        renamable = [c for c in table.columns if not c.auto_increment]
        if not renamable:
            return None
        col = self.rng.choice(renamable)
        new_name = f"col_r_{random_string(4, rng=self.rng)}"
        col_def = col.to_sql().split("`")[-1].strip() if "`" in col.to_sql() else col.col_type.value
        return f"ALTER TABLE `{table.name}` CHANGE `{col.name}` `{new_name}` {col_def}"

    def gen_modify_column(self, table: Table) -> str:
        """ALTER TABLE MODIFY COLUMN — change type or nullability."""
        modifiable = [c for c in table.columns if not c.auto_increment and not c.is_generated]
        if not modifiable:
            return None
        col = self.rng.choice(modifiable)
        # Pick a compatible new type
        new_types = {
            ColumnType.INT: ["INT", "BIGINT", "MEDIUMINT"],
            ColumnType.SMALLINT: ["SMALLINT", "INT", "MEDIUMINT"],
            ColumnType.TINYINT: ["TINYINT", "SMALLINT", "INT"],
            ColumnType.MEDIUMINT: ["MEDIUMINT", "INT", "BIGINT"],
            ColumnType.BIGINT: ["BIGINT", "INT"],
            ColumnType.VARCHAR: [f"VARCHAR({self.rng.choice([100, 200, 255])})"],
            ColumnType.CHAR: [f"CHAR({self.rng.choice([20, 50, 100])})"],
            ColumnType.FLOAT: ["FLOAT", "DOUBLE"],
            ColumnType.DOUBLE: ["DOUBLE", "FLOAT"],
        }
        type_options = new_types.get(col.col_type, [col.col_type.value])
        new_type = self.rng.choice(type_options)
        nullable = self.rng.choice(["NULL", "NOT NULL"])
        suffix = self._alter_suffix()
        return f"ALTER TABLE `{table.name}` MODIFY COLUMN `{col.name}` {new_type} {nullable}{suffix}"

    def gen_rename_table(self, table: Table) -> str:
        new_name = f"t_renamed_{random_string(5, rng=self.rng)}"
        return f"RENAME TABLE `{table.name}` TO `{new_name}`"

    def gen_alter_engine(self, table: Table) -> str:
        engine = self.rng.choice(["InnoDB", "MyISAM"])
        return f"ALTER TABLE `{table.name}` ENGINE={engine}"

    def gen_create_like(self, table: Table) -> str:
        new_name = f"t_like_{random_string(5, rng=self.rng)}"
        return f"CREATE TABLE IF NOT EXISTS `{new_name}` LIKE `{table.name}`"

    # ──────── Partition DDL ────────

    def gen_add_drop_partition(self, table: Table) -> str:
        """Randomly add or drop a partition on partitioned tables."""
        if table.partition_type == PartitionType.NONE:
            return self.gen_analyze(table)  # fallback
        action = self.rng.choice(["ADD", "DROP"])
        if action == "ADD":
            p_name = f"p_new_{random_string(4, rng=self.rng)}"
            if table.partition_type == PartitionType.HASH or table.partition_type == PartitionType.KEY:
                return f"ALTER TABLE `{table.name}` ADD PARTITION PARTITIONS 1"
            elif table.partition_type == PartitionType.RANGE:
                return f"ALTER TABLE `{table.name}` ADD PARTITION (PARTITION {p_name} VALUES LESS THAN MAXVALUE)"
            elif table.partition_type == PartitionType.LIST:
                vals = ", ".join(str(self.rng.randint(100, 200)) for _ in range(3))
                return f"ALTER TABLE `{table.name}` ADD PARTITION (PARTITION {p_name} VALUES IN ({vals}))"
        else:
            if table.partition_count > 1:
                p = self.rng.randint(0, max(0, table.partition_count - 1))
                return f"ALTER TABLE `{table.name}` DROP PARTITION p{p}"
        return self.gen_analyze(table)

    # ──────── Encryption & Compression DDL ────────

    def gen_alter_table_encrypt(self, table: Table) -> str:
        enc = self.rng.choice(["Y", "N"])
        return f"ALTER TABLE `{table.name}` ENCRYPTION='{enc}'"

    def gen_alter_table_compress(self, table: Table) -> str:
        comp = self.rng.choice(["zlib", "lz4", "none"])
        return f"ALTER TABLE `{table.name}` COMPRESSION='{comp}'"

    def gen_alter_discard_tablespace(self, table: Table) -> str:
        return f"ALTER TABLE `{table.name}` DISCARD TABLESPACE"

    def gen_alter_tablespace_encrypt(self, table: Table) -> str:
        enc = self.rng.choice(["Y", "N"])
        ts = f"ts{self.rng.randint(0, 3)}"
        return f"ALTER TABLESPACE `{ts}` ENCRYPTION='{enc}'"

    def gen_alter_tablespace_rename(self, table: Table) -> str:
        old_ts = f"ts{self.rng.randint(0, 3)}"
        new_ts = f"ts_r_{random_string(4, rng=self.rng)}"
        return f"ALTER TABLESPACE `{old_ts}` RENAME TO `{new_ts}`"

    def gen_alter_database_encryption(self, table: Table) -> str:
        enc = self.rng.choice(["Y", "N"])
        return f"ALTER DATABASE ENCRYPTION='{enc}'"

    def gen_alter_redo_log(self, table: Table) -> str:
        action = self.rng.choice(["ENABLE", "DISABLE"])
        return f"ALTER INSTANCE {action} INNODB REDO_LOG"

    def gen_rotate_master_key(self, table: Table) -> str:
        return "ALTER INSTANCE ROTATE INNODB MASTER KEY"

    def gen_rotate_redo_log_key(self, table: Table) -> str:
        return "ALTER INSTANCE ROTATE INNODB REDO_LOG KEY"

    def gen_undo_tablespace(self, table: Table) -> str:
        """CREATE, ALTER, or DROP an undo tablespace."""
        action = self.rng.choice(["CREATE", "ALTER", "DROP"])
        ts_name = f"undo_ts_{random_string(4, rng=self.rng)}"
        if action == "CREATE":
            return f"CREATE UNDO TABLESPACE `{ts_name}` ADD DATAFILE '{ts_name}.ibu'"
        elif action == "ALTER":
            state = self.rng.choice(["ACTIVE", "INACTIVE"])
            return f"ALTER UNDO TABLESPACE `{ts_name}` SET {state}"
        else:
            return f"DROP UNDO TABLESPACE `{ts_name}`"

    # ──────── SET variable generators ────────

    GLOBAL_VARIABLES = [
        ("innodb_buffer_pool_size", ["134217728", "268435456"]),
        # NOTE: innodb_io_capacity/max controlled by _apply_dirty_page_settings, not random
        ("innodb_thread_concurrency", ["0", "4", "8", "16"]),
        # NOTE: innodb_flush_log_at_trx_commit controlled by _apply_dirty_page_settings
        ("innodb_change_buffering", ["'none'", "'inserts'", "'all'"]),
        ("innodb_adaptive_hash_index", ["ON", "OFF"]),
        ("innodb_stats_auto_recalc", ["ON", "OFF"]),
        ("table_open_cache", ["400", "1000", "2000"]),
        # NOTE: innodb_max_dirty_pages_pct controlled by _apply_dirty_page_settings
        ("innodb_purge_threads", ["1", "4"]),
        ("innodb_read_io_threads", ["1", "4", "8"]),
        ("innodb_write_io_threads", ["1", "4", "8"]),
    ]

    SESSION_VARIABLES = [
        ("sort_buffer_size", ["262144", "524288", "1048576"]),
        ("join_buffer_size", ["262144", "524288"]),
        ("tmp_table_size", ["16777216", "33554432"]),
        ("max_heap_table_size", ["16777216", "33554432"]),
        ("optimizer_switch", [
            "'index_merge=on'", "'index_merge=off'",
            "'mrr=on'", "'mrr=off'",
            "'batched_key_access=on'", "'batched_key_access=off'",
        ]),
        ("transaction_isolation", [
            "'READ-COMMITTED'", "'REPEATABLE-READ'",
            "'READ-UNCOMMITTED'", "'SERIALIZABLE'",
        ]),
        # NOTE: autocommit intentionally excluded — controlled by thread type
        ("foreign_key_checks", ["ON", "OFF"]),
        ("unique_checks", ["ON", "OFF"]),
    ]

    def gen_set_global_variable(self, table: Table) -> str:
        var, vals = self.rng.choice(self.GLOBAL_VARIABLES)
        val = self.rng.choice(vals)
        return f"SET GLOBAL {var} = {val}"

    def gen_set_session_variable(self, table: Table) -> str:
        var, vals = self.rng.choice(self.SESSION_VARIABLES)
        val = self.rng.choice(vals)
        return f"SET SESSION {var} = {val}"

    # ──────── User management generators ────────

    # Authentication plugins available in MySQL 8.4
    AUTH_PLUGINS = [
        "caching_sha2_password",
        "mysql_native_password",
    ]

    # Hosts for user creation
    USER_HOSTS = ["'localhost'", "'127.0.0.1'", "'%'", "'10.0.0.%'", "'192.168.%'"]

    # SSL/TLS options
    SSL_OPTIONS = [
        "REQUIRE NONE",
        "REQUIRE SSL",
        "REQUIRE X509",
        "REQUIRE CIPHER 'EDH-RSA-DES-CBC3-SHA'",
        "REQUIRE ISSUER '/C=US/ST=CA/O=Stress' AND SUBJECT '/C=US/ST=CA/O=Stress'",
    ]

    # Resource limit options
    RESOURCE_OPTIONS = [
        "MAX_QUERIES_PER_HOUR",
        "MAX_UPDATES_PER_HOUR",
        "MAX_CONNECTIONS_PER_HOUR",
        "MAX_USER_CONNECTIONS",
    ]

    def _gen_username(self) -> str:
        """Generate a unique stress-test username."""
        self._user_counter += 1
        return f"pstress_u{self._user_counter}_{random_string(4, rng=self.rng)}"

    def _gen_password(self) -> str:
        """Generate a random password."""
        return random_string(self.rng.randint(8, 20, rng=self.rng))

    def _gen_auth_clause(self) -> str:
        """Generate an authentication clause for CREATE/ALTER USER."""
        plugin = self.rng.choice(self.AUTH_PLUGINS)
        pwd = self._gen_password()
        style = self.rng.choice(["identified_by", "identified_with_by", "identified_with"])
        if style == "identified_by":
            return f"IDENTIFIED BY '{pwd}'"
        elif style == "identified_with_by":
            return f"IDENTIFIED WITH {plugin} BY '{pwd}'"
        else:
            # IDENTIFIED WITH plugin (no password — plugin default)
            return f"IDENTIFIED WITH {plugin}"

    def _gen_ssl_clause(self) -> str:
        """Generate a random SSL/TLS requirement."""
        if self.rng.random() < 0.6:
            return ""  # No SSL clause most of the time
        return " " + self.rng.choice(self.SSL_OPTIONS)

    def _gen_resource_clause(self) -> str:
        """Generate random resource limit options."""
        if self.rng.random() < 0.7:
            return ""
        nclauses = self.rng.randint(1, 3)
        chosen = self.rng.sample(self.RESOURCE_OPTIONS, min(nclauses, len(self.RESOURCE_OPTIONS)))
        parts = []
        for opt in chosen:
            val = self.rng.choice([0, 5, 10, 50, 100, 500, 1000])
            parts.append(f"{opt} {val}")
        return " WITH " + " ".join(parts)

    def _gen_password_mgmt_clause(self) -> str:
        """Generate random password management options."""
        if self.rng.random() < 0.6:
            return ""
        options = []
        # PASSWORD EXPIRE
        expire = self.rng.choice([
            "PASSWORD EXPIRE",
            "PASSWORD EXPIRE DEFAULT",
            "PASSWORD EXPIRE NEVER",
            f"PASSWORD EXPIRE INTERVAL {self.rng.choice([30, 60, 90, 180, 365])} DAY",
        ])
        if self.rng.random() < 0.5:
            options.append(expire)
        # PASSWORD HISTORY
        if self.rng.random() < 0.3:
            options.append(self.rng.choice([
                "PASSWORD HISTORY DEFAULT",
                f"PASSWORD HISTORY {self.rng.choice([0, 3, 5, 10])}",
            ]))
        # PASSWORD REUSE INTERVAL
        if self.rng.random() < 0.3:
            options.append(self.rng.choice([
                "PASSWORD REUSE INTERVAL DEFAULT",
                f"PASSWORD REUSE INTERVAL {self.rng.choice([0, 90, 180, 365])} DAY",
            ]))
        # PASSWORD REQUIRE CURRENT
        if self.rng.random() < 0.3:
            options.append(self.rng.choice([
                "PASSWORD REQUIRE CURRENT",
                "PASSWORD REQUIRE CURRENT DEFAULT",
                "PASSWORD REQUIRE CURRENT OPTIONAL",
            ]))
        # FAILED_LOGIN_ATTEMPTS / PASSWORD_LOCK_TIME
        if self.rng.random() < 0.3:
            options.append(f"FAILED_LOGIN_ATTEMPTS {self.rng.choice([3, 5, 10])}")
            options.append(self.rng.choice([
                f"PASSWORD_LOCK_TIME {self.rng.choice([1, 2, 5])}",
                "PASSWORD_LOCK_TIME UNBOUNDED",
            ]))
        return " " + " ".join(options) if options else ""

    def _gen_lock_clause(self) -> str:
        """Generate ACCOUNT LOCK/UNLOCK."""
        if self.rng.random() < 0.8:
            return " ACCOUNT UNLOCK"
        return " ACCOUNT LOCK"

    def _gen_comment_clause(self) -> str:
        """Generate optional COMMENT or ATTRIBUTE."""
        if self.rng.random() < 0.8:
            return ""
        if self.rng.random() < 0.5:
            return f" COMMENT 'stress test user {random_string(6, rng=self.rng)}'"
        attr_key = random_string(4, rng=self.rng)
        attr_val = random_string(6, rng=self.rng)
        return f""" ATTRIBUTE '{{"team": "{attr_val}", "role": "{attr_key}"}}'"""

    def gen_create_user(self, table: Table) -> str:
        """Generate a random CREATE USER statement with various MySQL 8.4 options."""
        username = self._gen_username()
        host = self.rng.choice(self.USER_HOSTS)
        user_spec = f"'{username}'@{host}"

        parts = [f"CREATE USER IF NOT EXISTS {user_spec}"]
        parts.append(self._gen_auth_clause())
        parts.append(self._gen_ssl_clause())
        parts.append(self._gen_resource_clause())
        parts.append(self._gen_password_mgmt_clause())
        parts.append(self._gen_lock_clause())
        parts.append(self._gen_comment_clause())

        # Track the user for later alter/drop
        self._created_users.append(f"'{username}'@{host}")

        # Cap tracked users to prevent unbounded growth
        if len(self._created_users) > 200:
            self._created_users = self._created_users[-100:]

        return " ".join(p for p in parts if p)

    def gen_alter_user(self, table: Table) -> str:
        """Generate a random ALTER USER statement."""
        if not self._created_users:
            # No users created yet, create one instead
            return self.gen_create_user(table)

        user_spec = self.rng.choice(self._created_users)

        action = self.rng.choice([
            "change_password", "change_auth", "ssl", "resource",
            "password_mgmt", "lock_unlock", "comment",
            "rename", "default_role",
        ])

        if action == "change_password":
            pwd = self._gen_password()
            return f"ALTER USER IF EXISTS {user_spec} IDENTIFIED BY '{pwd}'"

        elif action == "change_auth":
            auth = self._gen_auth_clause()
            return f"ALTER USER IF EXISTS {user_spec} {auth}"

        elif action == "ssl":
            ssl = self.rng.choice(self.SSL_OPTIONS)
            return f"ALTER USER IF EXISTS {user_spec} {ssl}"

        elif action == "resource":
            opt = self.rng.choice(self.RESOURCE_OPTIONS)
            val = self.rng.choice([0, 10, 50, 100, 500])
            return f"ALTER USER IF EXISTS {user_spec} WITH {opt} {val}"

        elif action == "password_mgmt":
            mgmt = self.rng.choice([
                "PASSWORD EXPIRE",
                "PASSWORD EXPIRE DEFAULT",
                "PASSWORD EXPIRE NEVER",
                f"PASSWORD EXPIRE INTERVAL {self.rng.choice([30, 90, 180])} DAY",
                f"PASSWORD HISTORY {self.rng.choice([0, 3, 5])}",
                "PASSWORD REUSE INTERVAL DEFAULT",
                f"PASSWORD REUSE INTERVAL {self.rng.choice([90, 180, 365])} DAY",
                "PASSWORD REQUIRE CURRENT OPTIONAL",
                f"FAILED_LOGIN_ATTEMPTS {self.rng.choice([3, 5, 10])}",
                f"PASSWORD_LOCK_TIME {self.rng.choice([1, 2, 5])}",
                "PASSWORD_LOCK_TIME UNBOUNDED",
            ])
            return f"ALTER USER IF EXISTS {user_spec} {mgmt}"

        elif action == "lock_unlock":
            lock = self.rng.choice(["ACCOUNT LOCK", "ACCOUNT UNLOCK"])
            return f"ALTER USER IF EXISTS {user_spec} {lock}"

        elif action == "comment":
            comment = self._gen_comment_clause()
            if not comment:
                comment = f" COMMENT 'altered {random_string(4, rng=self.rng)}'"
            return f"ALTER USER IF EXISTS {user_spec}{comment}"

        elif action == "rename":
            new_name = self._gen_username()
            host = self.rng.choice(self.USER_HOSTS)
            new_spec = f"'{new_name}'@{host}"
            # Update tracking
            try:
                self._created_users.remove(user_spec)
            except ValueError:
                pass
            self._created_users.append(new_spec)
            return f"RENAME USER {user_spec} TO {new_spec}"

        elif action == "default_role":
            return f"ALTER USER IF EXISTS {user_spec} DEFAULT ROLE ALL"

        return f"ALTER USER IF EXISTS {user_spec} ACCOUNT UNLOCK"

    def gen_drop_user(self, table: Table) -> str:
        """Generate a random DROP USER statement."""
        if not self._created_users:
            return self.gen_create_user(table)

        user_spec = self.rng.choice(self._created_users)

        # Remove from tracking
        try:
            self._created_users.remove(user_spec)
        except ValueError:
            pass

        return f"DROP USER IF EXISTS {user_spec}"

    # ──────── Privilege constants for GRANT/REVOKE ────────

    # Static privileges that can be granted at various levels
    GLOBAL_PRIVILEGES = [
        "ALL PRIVILEGES",
        "SELECT", "INSERT", "UPDATE", "DELETE",
        "CREATE", "DROP", "RELOAD", "PROCESS",
        "REFERENCES", "INDEX", "ALTER",
        "SHOW DATABASES", "CREATE TEMPORARY TABLES",
        "LOCK TABLES", "EXECUTE", "REPLICATION CLIENT",
        "REPLICATION SLAVE", "CREATE VIEW", "SHOW VIEW",
        "CREATE ROUTINE", "ALTER ROUTINE", "CREATE USER",
        "EVENT", "TRIGGER", "CREATE TABLESPACE",
    ]

    # Privileges that apply at database level
    DB_PRIVILEGES = [
        "ALL PRIVILEGES",
        "SELECT", "INSERT", "UPDATE", "DELETE",
        "CREATE", "DROP", "REFERENCES", "INDEX", "ALTER",
        "CREATE TEMPORARY TABLES", "LOCK TABLES",
        "EXECUTE", "CREATE VIEW", "SHOW VIEW",
        "CREATE ROUTINE", "ALTER ROUTINE", "EVENT", "TRIGGER",
    ]

    # Privileges that apply at table level
    TABLE_PRIVILEGES = [
        "ALL PRIVILEGES",
        "SELECT", "INSERT", "UPDATE", "DELETE",
        "CREATE", "DROP", "REFERENCES", "INDEX", "ALTER",
        "CREATE VIEW", "SHOW VIEW", "TRIGGER",
    ]

    # Dynamic privileges (MySQL 8.0+)
    DYNAMIC_PRIVILEGES = [
        "APPLICATION_PASSWORD_ADMIN",
        "AUDIT_ABORT_EXEMPT",
        "CONNECTION_ADMIN",
        "ENCRYPTION_KEY_ADMIN",
        "FLUSH_OPTIMIZER_COSTS",
        "FLUSH_STATUS",
        "FLUSH_TABLES",
        "FLUSH_USER_RESOURCES",
        "INNODB_REDO_LOG_ARCHIVE",
        "INNODB_REDO_LOG_ENABLE",
        "PASSWORDLESS_USER_ADMIN",
        "PERSIST_RO_VARIABLES_ADMIN",
        "REPLICATION_APPLIER",
        "RESOURCE_GROUP_ADMIN",
        "RESOURCE_GROUP_USER",
        "ROLE_ADMIN",
        "SESSION_VARIABLES_ADMIN",
        "SET_USER_ID",
        "SHOW_ROUTINE",
        "SYSTEM_VARIABLES_ADMIN",
        "TABLE_ENCRYPTION_ADMIN",
        "XA_RECOVER_ADMIN",
    ]

    def _pick_grant_db(self) -> str:
        """Pick a random database name from grant databases or fall back to rampage_db."""
        if self._grant_db_names:
            return self.rng.choice(self._grant_db_names)
        return "rampage_db"

    def _pick_grant_db_table(self) -> tuple:
        """Pick a random (db_name, table_name) from grant databases or fall back."""
        if self._grant_table_map:
            db_name = self.rng.choice(self._grant_db_names)
            tables = self._grant_table_map.get(db_name, [])
            if tables:
                return db_name, self.rng.choice(tables)
        # Fall back to main rampage tables
        tbl = self.metadata.get_random_table(rng=self.rng)
        if tbl:
            return "rampage_db", tbl.name
        return "rampage_db", "t0"

    def _pick_grant_columns(self) -> tuple:
        """Pick a random (db_name, table_name, [col_names]) from grant databases."""
        db_name, tbl_name = self._pick_grant_db_table()
        # Use known column patterns based on table schema types
        if db_name.startswith("pstress_grant_"):
            tbl_num = int(tbl_name.replace("gt", "")) if tbl_name.startswith("gt") else 0
            schema_type = tbl_num % 5
            if schema_type == 0:
                all_cols = ["id", "username", "email", "status", "created_at"]
            elif schema_type == 1:
                all_cols = ["id", "user_id", "amount", "currency", "status", "note", "created_at"]
            elif schema_type == 2:
                all_cols = ["id", "event_type", "payload", "severity", "ts"]
            elif schema_type == 3:
                all_cols = ["id", "key_name", "value", "description", "updated_at"]
            else:
                all_cols = ["id", "name", "sku", "price", "quantity", "category", "active"]
            ncols = self.rng.randint(1, min(3, len(all_cols)))
            cols = self.rng.sample(all_cols, ncols)
            return db_name, tbl_name, cols
        # Fall back to main table columns
        tbl = self.metadata.get_random_table(rng=self.rng)
        if tbl and tbl.columns:
            ncols = min(self.rng.randint(1, 3), len(tbl.columns))
            cols = [c.name for c in self.rng.sample(tbl.columns, ncols)]
            return "rampage_db", tbl.name, cols
        return "rampage_db", "t0", ["id"]

    def gen_grant(self, table: Table) -> str:
        """Generate a random GRANT statement at various privilege levels."""
        if not self._created_users:
            return self.gen_create_user(table)

        user_spec = self.rng.choice(self._created_users)

        grant_level = self.rng.choice([
            "global", "database", "table", "column", "dynamic",
            "database", "table", "table", "column",  # weight toward db/table
        ])

        if grant_level == "global":
            npriv = self.rng.randint(1, 4)
            if self.rng.random() < 0.15:
                privs = "ALL PRIVILEGES"
            else:
                chosen = self.rng.sample(
                    [p for p in self.GLOBAL_PRIVILEGES if p != "ALL PRIVILEGES"],
                    min(npriv, len(self.GLOBAL_PRIVILEGES) - 1),
                )
                privs = ", ".join(chosen)
            grant_option = " WITH GRANT OPTION" if self.rng.random() < 0.1 else ""
            return f"GRANT {privs} ON *.* TO {user_spec}{grant_option}"

        elif grant_level == "database":
            db_name = self._pick_grant_db()
            npriv = self.rng.randint(1, 4)
            if self.rng.random() < 0.15:
                privs = "ALL PRIVILEGES"
            else:
                chosen = self.rng.sample(
                    [p for p in self.DB_PRIVILEGES if p != "ALL PRIVILEGES"],
                    min(npriv, len(self.DB_PRIVILEGES) - 1),
                )
                privs = ", ".join(chosen)
            grant_option = " WITH GRANT OPTION" if self.rng.random() < 0.1 else ""
            return f"GRANT {privs} ON `{db_name}`.* TO {user_spec}{grant_option}"

        elif grant_level == "table":
            db_name, tbl_name = self._pick_grant_db_table()
            npriv = self.rng.randint(1, 3)
            if self.rng.random() < 0.15:
                privs = "ALL PRIVILEGES"
            else:
                chosen = self.rng.sample(
                    [p for p in self.TABLE_PRIVILEGES if p != "ALL PRIVILEGES"],
                    min(npriv, len(self.TABLE_PRIVILEGES) - 1),
                )
                privs = ", ".join(chosen)
            grant_option = " WITH GRANT OPTION" if self.rng.random() < 0.1 else ""
            return f"GRANT {privs} ON `{db_name}`.`{tbl_name}` TO {user_spec}{grant_option}"

        elif grant_level == "column":
            db_name, tbl_name, cols = self._pick_grant_columns()
            col_list = ", ".join(f"`{c}`" for c in cols)
            priv_type = self.rng.choice(["SELECT", "INSERT", "UPDATE", "REFERENCES"])
            return f"GRANT {priv_type} ({col_list}) ON `{db_name}`.`{tbl_name}` TO {user_spec}"

        elif grant_level == "dynamic":
            npriv = self.rng.randint(1, 3)
            chosen = self.rng.sample(self.DYNAMIC_PRIVILEGES, min(npriv, len(self.DYNAMIC_PRIVILEGES)))
            privs = ", ".join(chosen)
            return f"GRANT {privs} ON *.* TO {user_spec}"

        return f"GRANT USAGE ON *.* TO {user_spec}"

    def gen_revoke(self, table: Table) -> str:
        """Generate a random REVOKE statement at various privilege levels."""
        if not self._created_users:
            return self.gen_create_user(table)

        user_spec = self.rng.choice(self._created_users)

        revoke_type = self.rng.choice([
            "all_global", "specific_global", "database",
            "table", "column", "dynamic", "all_all",
            "database", "table", "table", "column",  # weight toward db/table
        ])

        if revoke_type == "all_global":
            return f"REVOKE IF EXISTS ALL PRIVILEGES, GRANT OPTION FROM {user_spec}"

        elif revoke_type == "all_all":
            return f"REVOKE IF EXISTS ALL PRIVILEGES ON *.* FROM {user_spec}"

        elif revoke_type == "specific_global":
            npriv = self.rng.randint(1, 3)
            chosen = self.rng.sample(
                [p for p in self.GLOBAL_PRIVILEGES if p != "ALL PRIVILEGES"],
                min(npriv, len(self.GLOBAL_PRIVILEGES) - 1),
            )
            privs = ", ".join(chosen)
            return f"REVOKE IF EXISTS {privs} ON *.* FROM {user_spec}"

        elif revoke_type == "database":
            db_name = self._pick_grant_db()
            npriv = self.rng.randint(1, 3)
            chosen = self.rng.sample(
                [p for p in self.DB_PRIVILEGES if p != "ALL PRIVILEGES"],
                min(npriv, len(self.DB_PRIVILEGES) - 1),
            )
            privs = ", ".join(chosen)
            return f"REVOKE IF EXISTS {privs} ON `{db_name}`.* FROM {user_spec}"

        elif revoke_type == "table":
            db_name, tbl_name = self._pick_grant_db_table()
            npriv = self.rng.randint(1, 3)
            chosen = self.rng.sample(
                [p for p in self.TABLE_PRIVILEGES if p != "ALL PRIVILEGES"],
                min(npriv, len(self.TABLE_PRIVILEGES) - 1),
            )
            privs = ", ".join(chosen)
            return f"REVOKE IF EXISTS {privs} ON `{db_name}`.`{tbl_name}` FROM {user_spec}"

        elif revoke_type == "column":
            db_name, tbl_name, cols = self._pick_grant_columns()
            col_list = ", ".join(f"`{c}`" for c in cols)
            priv_type = self.rng.choice(["SELECT", "INSERT", "UPDATE", "REFERENCES"])
            return f"REVOKE IF EXISTS {priv_type} ({col_list}) ON `{db_name}`.`{tbl_name}` FROM {user_spec}"

        elif revoke_type == "dynamic":
            npriv = self.rng.randint(1, 3)
            chosen = self.rng.sample(self.DYNAMIC_PRIVILEGES, min(npriv, len(self.DYNAMIC_PRIVILEGES)))
            privs = ", ".join(chosen)
            return f"REVOKE IF EXISTS {privs} ON *.* FROM {user_spec}"

        return f"REVOKE IF EXISTS ALL PRIVILEGES ON *.* FROM {user_spec}"


# Import PartitionType for use in gen_add_drop_partition
from .models import PartitionType  # noqa: E402

# Set of indexable types used by gen_add_index
INDEXABLE_TYPES_SET = {
    ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT, ColumnType.TINYINT,
    ColumnType.MEDIUMINT, ColumnType.VARCHAR, ColumnType.CHAR,
    ColumnType.DATE, ColumnType.DATETIME, ColumnType.TIMESTAMP,
    ColumnType.BOOLEAN, ColumnType.FLOAT, ColumnType.DOUBLE, ColumnType.DECIMAL,
    ColumnType.YEAR,
}
