from __future__ import annotations
"""
Table generator: creates random table schemas based on user-provided options.
Table schema generation for stress testing.
"""

import random
from .models import (
    Column, ColumnType, Index, IndexType, Table, RowFormat,
    PartitionType, EngineType, random_string,
)


# Column types eligible for indexing
INDEXABLE_TYPES = {
    ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT, ColumnType.TINYINT,
    ColumnType.MEDIUMINT, ColumnType.VARCHAR, ColumnType.CHAR,
    ColumnType.DATE, ColumnType.DATETIME, ColumnType.TIMESTAMP,
    ColumnType.BOOLEAN, ColumnType.FLOAT, ColumnType.DOUBLE, ColumnType.DECIMAL,
    ColumnType.YEAR,
}


def generate_column(idx: int, *, no_blob: bool = False, no_virtual: bool = False,
                     no_json: bool = False, no_column_compression: bool = True,
                     col_type_distribution: dict = None) -> Column:
    """Generate a random column definition.
    
    col_type_distribution: dict with keys 'numeric', 'string', 'temporal', 'binary', 'json', 'spatial'
                           values are percentages (0-100). None = default heavy mix.
    """
    # Type pools by category
    NUMERIC_TYPES = [
        ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT, ColumnType.TINYINT,
        ColumnType.MEDIUMINT, ColumnType.FLOAT, ColumnType.DOUBLE, ColumnType.DECIMAL,
        ColumnType.BOOLEAN, ColumnType.BIT,
    ]
    STRING_TYPES = [
        ColumnType.VARCHAR, ColumnType.CHAR, ColumnType.TEXT, ColumnType.ENUM,
    ]
    if not no_blob:
        STRING_TYPES.extend([ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT])
    TEMPORAL_TYPES = [
        ColumnType.DATE, ColumnType.DATETIME, ColumnType.TIMESTAMP, ColumnType.YEAR,
    ]
    BINARY_TYPES = []
    if not no_blob:
        BINARY_TYPES = [ColumnType.BLOB, ColumnType.MEDIUMBLOB, ColumnType.LONGBLOB]
    JSON_TYPES = []
    if not no_json:
        JSON_TYPES = [ColumnType.JSON]
    SPATIAL_TYPES = [ColumnType.POINT, ColumnType.GEOMETRY]

    # Default distribution: string/temporal/numeric heavy
    if col_type_distribution is None:
        dist = {"numeric": 35, "string": 30, "temporal": 20,
                "binary": 5, "json": 5, "spatial": 5}
    else:
        dist = col_type_distribution

    # Build weighted type pool based on distribution
    # Each category contributes proportional entries to the pool
    type_pool = []
    category_map = {
        "numeric": NUMERIC_TYPES,
        "string": STRING_TYPES,
        "temporal": TEMPORAL_TYPES,
        "binary": BINARY_TYPES,
        "json": JSON_TYPES,
        "spatial": SPATIAL_TYPES,
    }
    for cat, pct in dist.items():
        types = category_map.get(cat, [])
        if not types or pct <= 0:
            continue
        # Add 'pct' copies of a random type from this category
        # More entries = higher probability of being selected
        for _ in range(pct):
            type_pool.append(random.choice(types))

    # Fallback: if pool is empty (all categories disabled/empty), use basics
    if not type_pool:
        type_pool = [ColumnType.INT, ColumnType.VARCHAR, ColumnType.DATE]

    col_type = random.choice(type_pool)

    # Determine length
    length = 0
    if col_type == ColumnType.VARCHAR:
        length = random.choice([50, 100, 150, 255])
    elif col_type == ColumnType.CHAR:
        length = random.choice([10, 20, 50, 100])
    elif col_type == ColumnType.BIT:
        length = random.choice([1, 8, 16, 32, 64])

    nullable = random.random() > 0.3
    # POINT/GEOMETRY must be NOT NULL for SPATIAL indexes
    if col_type in (ColumnType.POINT, ColumnType.GEOMETRY):
        nullable = False

    col = Column(
        name=f"col{idx}",
        col_type=col_type,
        length=length,
        nullable=nullable,
    )

    # Small chance of generated column (stored)
    # Deferred: the expression is set in generate_table() after all columns are known
    if not no_virtual and col_type == ColumnType.INT and random.random() < 0.1:
        col._wants_generated = True
        col.nullable = True

    # Column compression — disabled by default, only works on servers that support it
    if (not no_column_compression and col_type in (
            ColumnType.TEXT, ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT,
            ColumnType.BLOB, ColumnType.MEDIUMBLOB, ColumnType.LONGBLOB,
            ColumnType.VARCHAR, ColumnType.JSON)
            and random.random() < 0.05):
        col.is_compressed = True

    return col


def _col_key_bytes(col: Column, prefix_len: int = None) -> int:
    """Estimate the key length in bytes for a column in an index.
    InnoDB max key length = 3072 bytes. utf8mb4 = 4 bytes/char."""
    if prefix_len:
        return prefix_len * 4  # prefix on char types, assume utf8mb4
    t = col.col_type
    if t == ColumnType.TINYINT or t == ColumnType.BOOLEAN:
        return 1
    elif t == ColumnType.SMALLINT:
        return 2
    elif t == ColumnType.MEDIUMINT:
        return 3
    elif t == ColumnType.INT:
        return 4
    elif t == ColumnType.BIGINT:
        return 8
    elif t == ColumnType.FLOAT:
        return 4
    elif t == ColumnType.DOUBLE:
        return 8
    elif t == ColumnType.DECIMAL:
        return 12  # DECIMAL(10,2) ~ 5 bytes, but overestimate for safety
    elif t == ColumnType.DATE:
        return 3
    elif t == ColumnType.DATETIME or t == ColumnType.TIMESTAMP:
        return 8
    elif t == ColumnType.YEAR:
        return 1
    elif t == ColumnType.BIT:
        return max(1, (col.length or 1 + 7) // 8)
    elif t in (ColumnType.VARCHAR, ColumnType.CHAR):
        return (col.length or 255) * 4  # utf8mb4
    elif t == ColumnType.ENUM:
        return 2
    elif t in (ColumnType.TEXT, ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT,
               ColumnType.BLOB, ColumnType.MEDIUMBLOB, ColumnType.LONGBLOB):
        return 200  # TEXT/BLOB require prefix, default 50 * 4
    elif t in (ColumnType.JSON,):
        return 3072  # Can't index JSON directly
    elif t in (ColumnType.POINT, ColumnType.GEOMETRY):
        return 25  # spatial index uses separate mechanism
    return 768  # safe default


def _fit_columns_to_key_limit(chosen: list, prefix_lengths: dict,
                               max_key_bytes: int = 3072) -> list:
    """Trim a list of columns so the total index key length stays under max_key_bytes."""
    result = []
    total = 0
    for col in chosen:
        pfx = prefix_lengths.get(col.name)
        col_bytes = _col_key_bytes(col, pfx)
        if total + col_bytes > max_key_bytes:
            break
        result.append(col)
        total += col_bytes
    return result


def generate_index(table_columns: list[Column], idx: int, *,
                    allow_unique: bool = True, max_index_columns: int = 10,
                    no_desc_index: bool = False) -> Index:
    """Generate a random index on eligible columns.

    Supports: BTREE, FULLTEXT, SPATIAL, functional, prefix, invisible,
    composite (up to 16 columns), indexes on generated columns, mixed ASC/DESC.
    """
    all_cols = [c for c in table_columns if not c.auto_increment]
    eligible = [c for c in all_cols if c.col_type in INDEXABLE_TYPES and not c.is_generated]
    generated_int_cols = [c for c in all_cols if c.is_generated and c.col_type in (
        ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT,
        ColumnType.TINYINT, ColumnType.MEDIUMINT)]
    text_cols = [c for c in all_cols if c.col_type in (
        ColumnType.TEXT, ColumnType.VARCHAR, ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT)
        and not c.is_generated]
    int_cols = [c for c in eligible if c.col_type in (
        ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT,
        ColumnType.TINYINT, ColumnType.MEDIUMINT)]
    spatial_cols = [c for c in all_cols if c.col_type in (ColumnType.POINT, ColumnType.GEOMETRY)]
    varchar_cols = [c for c in eligible if c.col_type in (ColumnType.VARCHAR, ColumnType.CHAR)]

    if not eligible and not generated_int_cols and not spatial_cols:
        return None

    # Pick index type by weighted random
    # Weights: btree_normal=40, btree_wide=10, btree_generated=8, fulltext=5,
    #          functional=8, prefix=8, spatial=5, invisible=8, composite_pk_style=8
    r = random.randint(1, 100)

    # --- SPATIAL index (on POINT/GEOMETRY columns) ---
    if r <= 5 and spatial_cols:
        col = random.choice(spatial_cols)
        return Index(
            name=f"sidx{idx}_{random_string(4)}",
            columns=[col.name],
            index_type=IndexType.BTREE,
            is_spatial=True,
            invisible=random.random() < 0.1,
        )

    # --- FULLTEXT index ---
    if r <= 10 and text_cols:
        ncols = random.randint(1, min(4, len(text_cols)))
        chosen = random.sample(text_cols, ncols)
        # Deduplicate column names
        seen = set()
        unique_chosen = [c for c in chosen if c.name not in seen and not seen.add(c.name)]
        if unique_chosen:
            return Index(
                name=f"ftidx{idx}_{random_string(4)}",
                columns=[c.name for c in unique_chosen],
                index_type=IndexType.FULLTEXT,
                invisible=random.random() < 0.1,
            )

    # --- Functional index (expression-based, MySQL 8.0.13+) ---
    if r <= 18 and int_cols:
        col = random.choice(int_cols)
        expr = random.choice([
            f"((`{col.name}` * 2))",
            f"(ABS(`{col.name}`))",
            f"((`{col.name}` DIV 10))",
            f"((`{col.name}` MOD 100))",
        ])
        # Add a second functional expr sometimes
        func_exprs = [expr]
        if random.random() < 0.3 and varchar_cols:
            vc = random.choice(varchar_cols)
            func_exprs.append(random.choice([
                f"(UPPER(`{vc.name}`))" if vc.col_type == ColumnType.VARCHAR else f"(LEFT(`{vc.name}`, 10))",
                f"(LENGTH(`{vc.name}`))",
            ]))
        return Index(
            name=f"fidx{idx}_{random_string(4)}",
            columns=[],
            functional_exprs=func_exprs,
            invisible=random.random() < 0.1,
        )

    # --- Index on generated column ---
    if r <= 26 and generated_int_cols:
        col = random.choice(generated_int_cols)
        # Can combine with regular columns
        extra_cols = []
        if eligible and random.random() < 0.4:
            extra_cols = [random.choice(eligible).name]
        return Index(
            name=f"gidx{idx}_{random_string(4)}",
            columns=[col.name] + extra_cols,
            index_type=IndexType.BTREE,
            unique=random.random() < 0.1,
            invisible=random.random() < 0.1,
        )

    # --- Prefix index (on VARCHAR/TEXT columns) ---
    if r <= 34 and (varchar_cols or text_cols):
        # Deduplicate pool: VARCHAR columns can appear in both varchar_cols and text_cols
        pool_seen = set()
        pool = []
        for c in varchar_cols + text_cols:
            if c.name not in pool_seen:
                pool.append(c)
                pool_seen.add(c.name)
        ncols = random.randint(1, min(3, len(pool)))
        chosen = random.sample(pool, ncols)
        prefix_lengths = {}
        for c in chosen:
            if c.col_type in (ColumnType.TEXT, ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT):
                prefix_lengths[c.name] = random.choice([10, 20, 50, 100])
            elif c.col_type == ColumnType.VARCHAR and random.random() < 0.5:
                max_pfx = min(c.length or 255, 191)
                prefix_lengths[c.name] = random.randint(5, max(5, max_pfx))
        return Index(
            name=f"pidx{idx}_{random_string(4)}",
            columns=[c.name for c in chosen],
            index_type=IndexType.BTREE,
            prefix_lengths=prefix_lengths,
            unique=False,  # prefix indexes can't be unique on TEXT
            invisible=random.random() < 0.1,
        )

    # --- Wide composite index (4-16 columns) ---
    if r <= 44 and len(eligible) >= 4:
        ncols = random.randint(4, min(16, len(eligible)))
        chosen = random.sample(eligible, ncols)
        # Add prefix lengths for any TEXT/BLOB columns
        prefix_lengths = {}
        for c in chosen:
            if c.col_type in (ColumnType.TEXT, ColumnType.MEDIUMTEXT,
                              ColumnType.LONGTEXT, ColumnType.BLOB,
                              ColumnType.MEDIUMBLOB, ColumnType.LONGBLOB):
                prefix_lengths[c.name] = random.choice([10, 20, 50])
        # Trim to fit 3072 byte key limit
        chosen = _fit_columns_to_key_limit(chosen, prefix_lengths)
        if len(chosen) < 2:
            chosen = chosen[:1] if chosen else []
        if not chosen:
            return None
        col_names = [c.name for c in chosen]
        desc_columns = []
        if not no_desc_index:
            for c in col_names:
                if random.random() < 0.3:  # higher chance of DESC in wide indexes
                    desc_columns.append(c)
        return Index(
            name=f"widx{idx}_{random_string(4)}",
            columns=col_names,
            index_type=IndexType.BTREE,
            unique=False,  # wide indexes rarely unique
            desc_columns=desc_columns,
            prefix_lengths=prefix_lengths,
            invisible=random.random() < 0.15,
        )

    # --- Invisible index (regular BTREE but INVISIBLE) ---
    if r <= 52 and eligible:
        ncols = random.randint(1, min(3, len(eligible)))
        chosen = random.sample(eligible, ncols)
        return Index(
            name=f"iidx{idx}_{random_string(4)}",
            columns=[c.name for c in chosen],
            index_type=IndexType.BTREE,
            unique=allow_unique and random.random() < 0.1,
            invisible=True,
        )

    # --- Standard BTREE index (original behavior, enhanced) ---
    if not eligible:
        eligible = [c for c in all_cols if not c.is_generated][:1]
    if not eligible:
        return None

    ncols = random.randint(1, min(max_index_columns, min(5, len(eligible))))
    chosen = random.sample(eligible, ncols)

    # Add prefix lengths for TEXT/BLOB columns in standard indexes too
    prefix_lengths = {}
    for c in chosen:
        if c.col_type in (ColumnType.TEXT, ColumnType.MEDIUMTEXT,
                          ColumnType.LONGTEXT, ColumnType.BLOB,
                          ColumnType.MEDIUMBLOB, ColumnType.LONGBLOB):
            prefix_lengths[c.name] = random.choice([10, 20, 50])

    # Trim to fit 3072 byte key limit
    chosen = _fit_columns_to_key_limit(chosen, prefix_lengths)
    if not chosen:
        return None
    col_names = [c.name for c in chosen]

    unique = allow_unique and random.random() < 0.15
    if any(c.name in prefix_lengths for c in chosen):
        unique = False  # can't have unique on prefix

    desc_columns = []
    if not no_desc_index:
        for c in col_names:
            if random.random() < 0.15:
                desc_columns.append(c)

    return Index(
        name=f"idx{idx}_{random_string(4)}",
        columns=col_names,
        index_type=IndexType.BTREE,
        unique=unique,
        desc_columns=desc_columns,
        prefix_lengths=prefix_lengths,
        invisible=random.random() < 0.08,
    )


def _generate_range_partition_defs(partition_count: int, use_expr: bool = False) -> list[str]:
    """Generate RANGE partition definitions."""
    defs = []
    step = 1000000 // partition_count
    for i in range(partition_count - 1):
        val = step * (i + 1)
        defs.append(f"PARTITION p{i} VALUES LESS THAN ({val})")
    defs.append(f"PARTITION p{partition_count - 1} VALUES LESS THAN MAXVALUE")
    return defs


def _generate_range_columns_defs(partition_count: int, num_cols: int = 1) -> list[str]:
    """Generate RANGE COLUMNS partition definitions (supports multi-column)."""
    defs = []
    step = 1000000 // partition_count
    for i in range(partition_count - 1):
        if num_cols == 1:
            val = str(step * (i + 1))
        else:
            # Multi-column: generate tuples
            vals = ", ".join(str(step * (i + 1) + j * 100) for j in range(num_cols))
            val = vals
        defs.append(f"PARTITION p{i} VALUES LESS THAN ({val})")
    defs.append(f"PARTITION p{partition_count - 1} VALUES LESS THAN (MAXVALUE" +
                (", MAXVALUE" * (num_cols - 1)) + ")")
    return defs


def _generate_range_columns_date_defs(partition_count: int) -> list[str]:
    """Generate RANGE COLUMNS partition defs for DATE/DATETIME columns."""
    defs = []
    base_year = 2000
    years_per_part = max(1, 25 // partition_count)
    for i in range(partition_count - 1):
        y = base_year + years_per_part * (i + 1)
        defs.append(f"PARTITION p{i} VALUES LESS THAN ('{y}-01-01')")
    defs.append(f"PARTITION p{partition_count - 1} VALUES LESS THAN (MAXVALUE)")
    return defs


def _generate_list_partition_defs(partition_count: int) -> list[str]:
    """Generate LIST partition definitions."""
    defs = []
    values_per_part = max(1, 100 // partition_count)
    for i in range(partition_count):
        start = i * values_per_part
        end = start + values_per_part
        if i == partition_count - 1:
            end = 100
        vals = ", ".join(str(v) for v in range(start, end))
        if vals:
            defs.append(f"PARTITION p{i} VALUES IN ({vals})")
    return defs


def _generate_list_columns_defs(partition_count: int, col_type: str = "int") -> list[str]:
    """Generate LIST COLUMNS partition definitions."""
    defs = []
    if col_type == "varchar":
        # String-based LIST COLUMNS
        groups = [
            "'a','b','c','d','e'", "'f','g','h','i','j'", "'k','l','m','n','o'",
            "'p','q','r','s','t'", "'u','v','w','x','y'", "'z'",
        ]
        for i in range(min(partition_count, len(groups))):
            defs.append(f"PARTITION p{i} VALUES IN ({groups[i]})")
    else:
        # Integer LIST COLUMNS (same as LIST but used with COLUMNS syntax)
        defs = _generate_list_partition_defs(partition_count)
    return defs


def _generate_partition_config(columns, part_type, part_count):
    """Generate complete partition configuration for a given type.
    Returns (partition_expr, partition_columns, partition_defs, sub_type, sub_expr, sub_count)."""

    int_cols = [c for c in columns if c.col_type in (
        ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT,
        ColumnType.TINYINT, ColumnType.MEDIUMINT) and not c.is_generated and not c.auto_increment]
    date_cols = [c for c in columns if c.col_type in (
        ColumnType.DATE, ColumnType.DATETIME) and not c.is_generated]
    varchar_cols = [c for c in columns if c.col_type in (
        ColumnType.VARCHAR, ColumnType.CHAR) and not c.is_generated]
    pk_cols = [c for c in columns if c.auto_increment]
    any_int = pk_cols + int_cols

    expr = None
    part_columns = []
    part_defs = []
    sub_type = None
    sub_expr = None
    sub_count = 0

    if part_type == PartitionType.HASH:
        if any_int:
            col = random.choice(any_int)
            # Sometimes use an expression instead of plain column
            if random.random() < 0.3 and date_cols:
                dc = random.choice(date_cols)
                expr = random.choice([f"YEAR(`{dc.name}`)", f"TO_DAYS(`{dc.name}`)",
                                      f"MONTH(`{dc.name}`)"])
            else:
                expr = f"`{col.name}`"

    elif part_type == PartitionType.LINEAR_HASH:
        if any_int:
            col = random.choice(any_int)
            if random.random() < 0.3 and date_cols:
                dc = random.choice(date_cols)
                expr = f"YEAR(`{dc.name}`)"
            else:
                expr = f"`{col.name}`"

    elif part_type == PartitionType.KEY:
        # KEY() uses PK, or specify columns
        if random.random() < 0.5 and any_int:
            part_columns = [random.choice(any_int).name]
        # else empty = use PK

    elif part_type == PartitionType.LINEAR_KEY:
        if random.random() < 0.5 and any_int:
            part_columns = [random.choice(any_int).name]

    elif part_type == PartitionType.RANGE:
        if any_int:
            col = random.choice(any_int)
            # Expression-based RANGE (e.g. YEAR(date_col))
            if random.random() < 0.4 and date_cols:
                dc = random.choice(date_cols)
                expr = random.choice([f"YEAR(`{dc.name}`)", f"TO_DAYS(`{dc.name}`)"])
                if "YEAR" in expr:
                    # Year-based partitions
                    defs = []
                    base = 2000
                    step = max(1, 25 // part_count)
                    for i in range(part_count - 1):
                        defs.append(f"PARTITION p{i} VALUES LESS THAN ({base + step * (i + 1)})")
                    defs.append(f"PARTITION p{part_count - 1} VALUES LESS THAN MAXVALUE")
                    part_defs = defs
                else:
                    # TO_DAYS based
                    defs = []
                    base = 730000  # ~2000-01-01
                    step = 3650 // part_count  # ~10 years
                    for i in range(part_count - 1):
                        defs.append(f"PARTITION p{i} VALUES LESS THAN ({base + step * (i + 1)})")
                    defs.append(f"PARTITION p{part_count - 1} VALUES LESS THAN MAXVALUE")
                    part_defs = defs
            else:
                expr = f"`{col.name}`"
                part_defs = _generate_range_partition_defs(part_count)

    elif part_type == PartitionType.RANGE_COLUMNS:
        # Can use INT, DATE, DATETIME, VARCHAR columns directly
        candidates = int_cols + date_cols + varchar_cols
        if candidates:
            # Prefer date columns for single-column, int for multi-column
            if date_cols and random.random() < 0.4:
                # Single date column
                col = random.choice(date_cols)
                part_columns = [col.name]
                part_defs = _generate_range_columns_date_defs(part_count)
            elif int_cols:
                # 1-3 int columns
                ncols = random.randint(1, min(3, len(int_cols)))
                chosen = random.sample(int_cols, ncols)
                part_columns = [c.name for c in chosen]
                part_defs = _generate_range_columns_defs(part_count, num_cols=ncols)
            else:
                # Fallback: single column
                col = random.choice(candidates)
                part_columns = [col.name]
                if col.col_type in (ColumnType.DATE, ColumnType.DATETIME):
                    part_defs = _generate_range_columns_date_defs(part_count)
                else:
                    part_defs = _generate_range_columns_defs(part_count, num_cols=1)

    elif part_type == PartitionType.LIST:
        if any_int:
            col = random.choice(any_int)
            if random.random() < 0.3 and date_cols:
                dc = random.choice(date_cols)
                expr = f"YEAR(`{dc.name}`)"
                defs = []
                base = 2000
                step = max(1, 25 // part_count)
                for i in range(part_count):
                    years = ", ".join(str(base + step * i + j) for j in range(step))
                    defs.append(f"PARTITION p{i} VALUES IN ({years})")
                part_defs = defs
            else:
                expr = f"`{col.name}` MOD {part_count * 10}"
                part_defs = _generate_list_partition_defs(part_count)

    elif part_type == PartitionType.LIST_COLUMNS:
        candidates = int_cols + varchar_cols
        if candidates:
            col = random.choice(candidates)
            part_columns = [col.name]
            if col.col_type in (ColumnType.VARCHAR, ColumnType.CHAR):
                part_defs = _generate_list_columns_defs(part_count, col_type="varchar")
            else:
                part_defs = _generate_list_columns_defs(part_count, col_type="int")

    # Subpartitioning: only for RANGE/LIST types, 20% chance
    if part_type in (PartitionType.RANGE, PartitionType.RANGE_COLUMNS,
                     PartitionType.LIST, PartitionType.LIST_COLUMNS):
        if random.random() < 0.20 and any_int:
            sub_count = random.randint(2, 4)
            sub_choice = random.choice(["HASH", "LINEAR HASH", "KEY"])
            sub_type = sub_choice
            if sub_choice in ("HASH", "LINEAR HASH"):
                sc = random.choice(any_int)
                sub_expr = f"`{sc.name}`"

    return expr, part_columns, part_defs, sub_type, sub_expr, sub_count


def generate_table(table_idx: int, *, num_columns: int = 10, num_indexes: int = 5,
                    no_blob: bool = False, no_virtual: bool = False, no_json: bool = False,
                    no_auto_inc: bool = False, no_desc_index: bool = False,
                    no_column_compression: bool = True, no_table_compression: bool = False,
                    no_encryption: bool = False, no_tbs: bool = False,
                    engine: str = "InnoDB", row_format: str = "DEFAULT",
                    partition_types: list[str] = None, partition_probability: int = 100,
                    max_partitions: int = 25,
                    temp_ratio: int = 0, pk_prob: int = 50,
                    index_columns: int = 10, tbs_count: int = 0,
                    encryption_type: str = "Y/N",
                    col_type_distribution: dict = None,
                    seed: int = None) -> Table:
    """Generate a complete random table definition."""
    if seed is not None:
        random.seed(seed + table_idx)

    table_name = f"t{table_idx}"

    # Decide if temporary
    is_temporary = False
    if temp_ratio > 0 and random.randint(1, temp_ratio) == 1:
        is_temporary = True

    # Generate primary key column
    columns = []
    pk_columns = []  # for composite PKs
    has_pk = not no_auto_inc and random.randint(1, 100) <= pk_prob
    has_composite_pk = False

    if has_pk:
        # 80% auto_increment PK, 20% composite PK (2-4 columns)
        if random.random() < 0.2:
            has_composite_pk = True
            has_pk = False  # no auto_increment column
        else:
            pk_col = Column(
                name="id",
                col_type=ColumnType.INT,
                nullable=False,
                auto_increment=True,
            )
            columns.append(pk_col)

    # Generate remaining columns
    target_cols = num_columns if (has_pk and not has_composite_pk) else num_columns + 1
    for i in range(1 if (has_pk and not has_composite_pk) else 0, target_cols):
        col = generate_column(i, no_blob=no_blob, no_virtual=no_virtual,
                               no_json=no_json,
                               no_column_compression=no_column_compression,
                               col_type_distribution=col_type_distribution)
        columns.append(col)

    # Deduplicate column names — ensure every column has a unique name
    seen_names = set()
    for col in columns:
        if col.name in seen_names:
            # Append a suffix to make it unique
            suffix = 1
            while f"{col.name}_{suffix}" in seen_names:
                suffix += 1
            col.name = f"{col.name}_{suffix}"
        seen_names.add(col.name)

    # Set up composite PK from eligible columns
    if has_composite_pk:
        # Pick 2-4 non-generated, non-BLOB, non-TEXT, non-POINT columns for PK
        pk_eligible = [c for c in columns if not c.is_generated and c.col_type in (
            ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT, ColumnType.TINYINT,
            ColumnType.MEDIUMINT, ColumnType.VARCHAR, ColumnType.CHAR,
            ColumnType.DATE, ColumnType.DATETIME,
        )]
        if len(pk_eligible) >= 2:
            npk = random.randint(2, min(4, len(pk_eligible)))
            pk_chosen = random.sample(pk_eligible, npk)
            # Trim to fit 3072 byte key limit
            pk_chosen = _fit_columns_to_key_limit(pk_chosen, {})
            if len(pk_chosen) >= 2:
                for c in pk_chosen:
                    c.nullable = False  # PK columns must be NOT NULL
                pk_columns = [c.name for c in pk_chosen]
            else:
                has_composite_pk = False
        else:
            has_composite_pk = False  # fallback: no composite PK

    # Resolve generated column expressions now that all columns are known
    int_cols = [c for c in columns if c.col_type in (
        ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT,
        ColumnType.TINYINT, ColumnType.MEDIUMINT,
    ) and not getattr(c, '_wants_generated', False) and not c.is_generated]

    for col in columns:
        if getattr(col, '_wants_generated', False):
            if int_cols:
                ref_col = random.choice(int_cols)
                col.is_generated = True
                op = random.choice([
                    f"`{ref_col.name}` + 1",
                    f"`{ref_col.name}` * 2",
                    f"`{ref_col.name}` + 10",
                    f"ABS(`{ref_col.name}`)",
                    f"`{ref_col.name}` MOD 100",
                ])
                col.generation_expr = op
            # else: no suitable reference column, skip making it generated
            delattr(col, '_wants_generated')

    # Generate indexes
    indexes = []
    for i in range(num_indexes):
        idx = generate_index(columns, i, max_index_columns=index_columns,
                              no_desc_index=no_desc_index)
        if idx:
            indexes.append(idx)

    # Decide engine
    try:
        eng = EngineType[engine.upper()]
    except KeyError:
        eng = EngineType.INNODB

    # Decide row format
    if row_format.lower() == "all":
        rfmt = random.choice(list(RowFormat))
    else:
        try:
            rfmt = RowFormat[row_format.upper()]
        except KeyError:
            rfmt = RowFormat.DEFAULT

    # Decide partition
    part_type = PartitionType.NONE
    part_count = 0
    part_defs = []
    part_expr = None
    part_columns = []
    sub_type = None
    sub_expr = None
    sub_count = 0
    if partition_types and not is_temporary and random.randint(1, 100) <= partition_probability:
        chosen_part = random.choice(partition_types).upper().replace("-", "_").replace(" ", "_")
        try:
            part_type = PartitionType[chosen_part]
        except KeyError:
            # Try matching by value
            for pt in PartitionType:
                if pt.value.replace(" ", "_") == chosen_part or pt.name == chosen_part:
                    part_type = pt
                    break

        if part_type != PartitionType.NONE:
            part_count = random.randint(2, min(8, max_partitions))
            part_expr, part_columns, part_defs, sub_type, sub_expr, sub_count = \
                _generate_partition_config(columns, part_type, part_count)

            # If we couldn't generate valid partition config, fall back to NONE
            if (part_type in (PartitionType.HASH, PartitionType.LINEAR_HASH) and not part_expr):
                part_type = PartitionType.NONE
            elif (part_type in (PartitionType.RANGE, PartitionType.LIST) and not part_expr):
                part_type = PartitionType.NONE
            elif (part_type in (PartitionType.RANGE_COLUMNS, PartitionType.LIST_COLUMNS)
                  and not part_columns):
                part_type = PartitionType.NONE

    # Decide tablespace
    tablespace = None
    if not no_tbs and tbs_count > 0 and not is_temporary and eng == EngineType.INNODB:
        if random.random() < 0.3:
            tablespace = f"ts{random.randint(0, tbs_count - 1)}"

    # Decide encryption
    encryption = None
    if not no_encryption and eng == EngineType.INNODB and not is_temporary:
        if random.random() < 0.1:
            if encryption_type.lower() == "keyring":
                encryption = "Y"
            else:
                encryption = random.choice(["Y", "N"])

    # Decide compression
    compression = None
    if not no_table_compression and eng == EngineType.INNODB and not is_temporary:
        if random.random() < 0.08:
            compression = random.choice(["zlib", "lz4", "none"])

    return Table(
        name=table_name,
        columns=columns,
        indexes=indexes,
        engine=eng,
        row_format=rfmt,
        partition_type=part_type,
        partition_count=part_count,
        partition_defs=part_defs,
        partition_expr=part_expr,
        partition_columns=part_columns,
        subpartition_type=sub_type,
        subpartition_expr=sub_expr,
        subpartition_count=sub_count,
        is_temporary=is_temporary,
        tablespace=tablespace,
        encryption=encryption,
        compression=compression,
        pk_columns=pk_columns,
    )


def generate_tables(num_tables: int, **kwargs) -> list[Table]:
    """Generate a list of random tables."""
    tables = []
    for i in range(num_tables):
        t = generate_table(i, **kwargs)
        tables.append(t)
    return tables
