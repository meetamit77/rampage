from __future__ import annotations
"""
Metadata models for tables, columns, indexes used by Rampage.
Data models for tables, columns, indexes, and metadata management.
"""

import json
import random
import string
import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class ColumnType(Enum):
    INT = "INT"
    BIGINT = "BIGINT"
    SMALLINT = "SMALLINT"
    TINYINT = "TINYINT"
    MEDIUMINT = "MEDIUMINT"
    FLOAT = "FLOAT"
    DOUBLE = "DOUBLE"
    DECIMAL = "DECIMAL(10,2)"
    CHAR = "CHAR"
    VARCHAR = "VARCHAR"
    TEXT = "TEXT"
    MEDIUMTEXT = "MEDIUMTEXT"
    LONGTEXT = "LONGTEXT"
    BLOB = "BLOB"
    MEDIUMBLOB = "MEDIUMBLOB"
    LONGBLOB = "LONGBLOB"
    DATE = "DATE"
    DATETIME = "DATETIME"
    TIMESTAMP = "TIMESTAMP"
    YEAR = "YEAR"
    JSON = "JSON"
    ENUM = "ENUM"
    BOOLEAN = "BOOLEAN"
    BIT = "BIT"
    POINT = "POINT"
    GEOMETRY = "GEOMETRY"


class IndexType(Enum):
    BTREE = "BTREE"
    HASH = "HASH"
    FULLTEXT = "FULLTEXT"


class RowFormat(Enum):
    DEFAULT = "DEFAULT"
    DYNAMIC = "DYNAMIC"
    COMPRESSED = "COMPRESSED"
    REDUNDANT = "REDUNDANT"
    COMPACT = "COMPACT"


class PartitionType(Enum):
    NONE = "NONE"
    HASH = "HASH"
    LINEAR_HASH = "LINEAR HASH"
    KEY = "KEY"
    LINEAR_KEY = "LINEAR KEY"
    RANGE = "RANGE"
    RANGE_COLUMNS = "RANGE COLUMNS"
    LIST = "LIST"
    LIST_COLUMNS = "LIST COLUMNS"


class EngineType(Enum):
    INNODB = "InnoDB"
    MYISAM = "MyISAM"
    MEMORY = "MEMORY"


@dataclass
class Column:
    name: str
    col_type: ColumnType
    length: int = 0
    nullable: bool = True
    default: Optional[str] = None
    auto_increment: bool = False
    is_generated: bool = False
    generation_expr: Optional[str] = None
    is_compressed: bool = False          # column compression
    desc_index: bool = False             # DESC in index definition

    def to_sql(self) -> str:
        parts = [f"`{self.name}`"]
        if self.col_type == ColumnType.VARCHAR:
            parts.append(f"VARCHAR({self.length or 255})")
        elif self.col_type == ColumnType.CHAR:
            parts.append(f"CHAR({self.length or 50})")
        elif self.col_type == ColumnType.ENUM:
            parts.append("ENUM('a','b','c','d','e')")
        elif self.col_type == ColumnType.BIT:
            parts.append(f"BIT({self.length or 1})")
        elif self.col_type in (ColumnType.POINT, ColumnType.GEOMETRY):
            parts.append(self.col_type.value)
            parts.append("NOT NULL")
            parts.append("SRID 0")
            return " ".join(parts)
        else:
            parts.append(self.col_type.value)

        if self.is_generated and self.generation_expr:
            parts.append(f"GENERATED ALWAYS AS ({self.generation_expr}) STORED")
        else:
            if not self.nullable:
                parts.append("NOT NULL")
            if self.auto_increment:
                parts.append("AUTO_INCREMENT")
            elif self.default is not None:
                parts.append(f"DEFAULT {self.default}")

        if self.is_compressed:
            parts.append("COLUMN_FORMAT COMPRESSED")

        return " ".join(parts)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "col_type": self.col_type.name,
            "length": self.length,
            "nullable": self.nullable,
            "default": self.default,
            "auto_increment": self.auto_increment,
            "is_generated": self.is_generated,
            "generation_expr": self.generation_expr,
            "is_compressed": self.is_compressed,
            "desc_index": self.desc_index,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Column":
        d["col_type"] = ColumnType[d["col_type"]]
        d.setdefault("is_compressed", False)
        d.setdefault("desc_index", False)
        return cls(**d)


@dataclass
class Index:
    name: str
    columns: list[str]
    index_type: IndexType = IndexType.BTREE
    unique: bool = False
    desc_columns: list[str] = field(default_factory=list)
    prefix_lengths: dict = field(default_factory=dict)       # col_name -> prefix_len
    functional_exprs: list[str] = field(default_factory=list) # functional index expressions (replaces columns)
    invisible: bool = False
    is_spatial: bool = False

    def to_sql(self) -> str:
        # Functional index: expressions instead of column names
        if self.functional_exprs:
            cols = ", ".join(self.functional_exprs)
            invis = " INVISIBLE" if self.invisible else ""
            return f"INDEX `{self.name}` ({cols}){invis}"

        # Deduplicate columns (same column can't appear twice in an index)
        col_parts = []
        seen_cols = set()
        for c in self.columns:
            if c in seen_cols:
                continue
            seen_cols.add(c)
            part = f"`{c}`"
            if c in self.prefix_lengths:
                part = f"`{c}`({self.prefix_lengths[c]})"
            if c in self.desc_columns:
                part += " DESC"
            col_parts.append(part)
        cols = ", ".join(col_parts)
        prefix = "UNIQUE " if self.unique else ""
        invis = " INVISIBLE" if self.invisible else ""
        if self.is_spatial:
            return f"SPATIAL INDEX `{self.name}` ({cols}){invis}"
        if self.index_type == IndexType.FULLTEXT:
            return f"FULLTEXT INDEX `{self.name}` ({cols}){invis}"
        return f"{prefix}INDEX `{self.name}` ({cols}) USING {self.index_type.value}{invis}"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "columns": self.columns,
            "index_type": self.index_type.name,
            "unique": self.unique,
            "desc_columns": self.desc_columns,
            "prefix_lengths": self.prefix_lengths,
            "functional_exprs": self.functional_exprs,
            "invisible": self.invisible,
            "is_spatial": self.is_spatial,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Index":
        d["index_type"] = IndexType[d["index_type"]]
        d.setdefault("desc_columns", [])
        d.setdefault("prefix_lengths", {})
        d.setdefault("functional_exprs", [])
        d.setdefault("invisible", False)
        d.setdefault("is_spatial", False)
        return cls(**d)


@dataclass
class Table:
    name: str
    columns: list[Column] = field(default_factory=list)
    indexes: list[Index] = field(default_factory=list)
    engine: EngineType = EngineType.INNODB
    row_format: RowFormat = RowFormat.DEFAULT
    partition_type: PartitionType = PartitionType.NONE
    partition_count: int = 0
    partition_defs: list[str] = field(default_factory=list)
    partition_expr: Optional[str] = None  # Expression for HASH/RANGE (e.g. "YEAR(col)")
    partition_columns: list[str] = field(default_factory=list)  # For COLUMNS partitioning
    subpartition_type: Optional[str] = None  # "HASH" or "KEY" for subpartitions
    subpartition_expr: Optional[str] = None  # Expression for subpartition
    subpartition_count: int = 0
    is_temporary: bool = False
    auto_inc_value: int = 1
    tablespace: Optional[str] = None
    encryption: Optional[str] = None
    compression: Optional[str] = None
    pk_columns: list[str] = field(default_factory=list)  # composite PK column names
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def int_columns(self) -> list[Column]:
        return [c for c in self.columns if c.col_type in (
            ColumnType.INT, ColumnType.BIGINT, ColumnType.SMALLINT,
            ColumnType.TINYINT, ColumnType.MEDIUMINT, ColumnType.BOOLEAN
        ) and not c.is_generated]

    def varchar_columns(self) -> list[Column]:
        return [c for c in self.columns if c.col_type in (
            ColumnType.VARCHAR, ColumnType.CHAR, ColumnType.TEXT,
            ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT,
        ) and not c.is_generated]

    def all_non_generated(self) -> list[Column]:
        return [c for c in self.columns if not c.is_generated]

    def get_create_sql(self) -> str:
        parts = []
        temp = "TEMPORARY " if self.is_temporary else ""
        parts.append(f"CREATE {temp}TABLE IF NOT EXISTS `{self.name}` (")

        col_defs = [c.to_sql() for c in self.columns]
        pk_cols = [c for c in self.columns if c.auto_increment]
        if pk_cols:
            col_defs.append(f"PRIMARY KEY (`{pk_cols[0].name}`)")
        elif self.pk_columns:
            pk_str = ", ".join(f"`{c}`" for c in self.pk_columns)
            col_defs.append(f"PRIMARY KEY ({pk_str})")

        for idx in self.indexes:
            col_defs.append(idx.to_sql())

        parts.append(",\n  ".join(col_defs))
        parts.append(f") ENGINE={self.engine.value}")

        if self.row_format != RowFormat.DEFAULT:
            parts.append(f" ROW_FORMAT={self.row_format.value}")

        if self.encryption:
            parts.append(f" ENCRYPTION='{self.encryption}'")

        if self.compression:
            parts.append(f" COMPRESSION='{self.compression}'")

        if self.tablespace:
            parts.append(f" TABLESPACE `{self.tablespace}`")

        # Partition clause
        if self.partition_type != PartitionType.NONE and self.partition_count > 0:
            pk = pk_cols[0].name if pk_cols else (self.int_columns()[0].name if self.int_columns() else None)
            expr = self.partition_expr or (f"`{pk}`" if pk else None)

            if self.partition_type == PartitionType.HASH and expr:
                parts.append(f" PARTITION BY HASH({expr})")
            elif self.partition_type == PartitionType.LINEAR_HASH and expr:
                parts.append(f" PARTITION BY LINEAR HASH({expr})")
            elif self.partition_type == PartitionType.KEY:
                if self.partition_columns:
                    cols_str = ", ".join(f"`{c}`" for c in self.partition_columns)
                    parts.append(f" PARTITION BY KEY({cols_str})")
                else:
                    parts.append(f" PARTITION BY KEY()")
            elif self.partition_type == PartitionType.LINEAR_KEY:
                if self.partition_columns:
                    cols_str = ", ".join(f"`{c}`" for c in self.partition_columns)
                    parts.append(f" PARTITION BY LINEAR KEY({cols_str})")
                else:
                    parts.append(f" PARTITION BY LINEAR KEY()")
            elif self.partition_type == PartitionType.RANGE and expr and self.partition_defs:
                parts.append(f" PARTITION BY RANGE({expr})")
            elif self.partition_type == PartitionType.RANGE_COLUMNS and self.partition_columns and self.partition_defs:
                cols_str = ", ".join(f"`{c}`" for c in self.partition_columns)
                parts.append(f" PARTITION BY RANGE COLUMNS({cols_str})")
            elif self.partition_type == PartitionType.LIST and expr and self.partition_defs:
                parts.append(f" PARTITION BY LIST({expr})")
            elif self.partition_type == PartitionType.LIST_COLUMNS and self.partition_columns and self.partition_defs:
                cols_str = ", ".join(f"`{c}`" for c in self.partition_columns)
                parts.append(f" PARTITION BY LIST COLUMNS({cols_str})")
            else:
                # Fallback: skip partition if we can't generate a valid clause
                return " ".join(parts)

            # Subpartition clause (for RANGE/LIST with HASH/KEY subpartitions)
            if self.subpartition_type and self.subpartition_count > 0:
                if self.subpartition_type == "HASH" and self.subpartition_expr:
                    parts.append(f" SUBPARTITION BY HASH({self.subpartition_expr})")
                    parts.append(f" SUBPARTITIONS {self.subpartition_count}")
                elif self.subpartition_type == "LINEAR HASH" and self.subpartition_expr:
                    parts.append(f" SUBPARTITION BY LINEAR HASH({self.subpartition_expr})")
                    parts.append(f" SUBPARTITIONS {self.subpartition_count}")
                elif self.subpartition_type == "KEY":
                    parts.append(f" SUBPARTITION BY KEY()")
                    parts.append(f" SUBPARTITIONS {self.subpartition_count}")

            # Partition definitions (for RANGE/LIST types)
            if self.partition_defs:
                parts.append(f" ({', '.join(self.partition_defs)})")
            else:
                # HASH/KEY: just PARTITIONS N
                parts.append(f" PARTITIONS {self.partition_count}")

        return " ".join(parts)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "columns": [c.to_dict() for c in self.columns],
            "indexes": [i.to_dict() for i in self.indexes],
            "engine": self.engine.name,
            "row_format": self.row_format.name,
            "partition_type": self.partition_type.name,
            "partition_count": self.partition_count,
            "partition_defs": self.partition_defs,
            "is_temporary": self.is_temporary,
            "auto_inc_value": self.auto_inc_value,
            "tablespace": self.tablespace,
            "encryption": self.encryption,
            "compression": self.compression,
            "pk_columns": self.pk_columns,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Table":
        cols = [Column.from_dict(c) for c in d.pop("columns", [])]
        idxs = [Index.from_dict(i) for i in d.pop("indexes", [])]
        d["engine"] = EngineType[d["engine"]]
        d["row_format"] = RowFormat[d["row_format"]]
        d["partition_type"] = PartitionType[d["partition_type"]]
        d.setdefault("partition_defs", [])
        d.setdefault("tablespace", None)
        d.setdefault("encryption", None)
        d.setdefault("compression", None)
        d.setdefault("pk_columns", [])
        d.pop("_lock", None)
        t = cls(**d)
        t.columns = cols
        t.indexes = idxs
        return t


def random_string(length: int = 10, rng: random.Random = None) -> str:
    _r = rng or random
    return "".join(_r.choices(string.ascii_lowercase + string.digits, k=length))


def random_int(low: int = -2147483648, high: int = 2147483647, rng: random.Random = None) -> int:
    _r = rng or random
    return _r.randint(low, high)


def random_value_for_column(col: Column, rng: random.Random = None) -> str:
    """Generate a random SQL-safe value for a given column type."""
    _r = rng or random
    if col.col_type == ColumnType.TINYINT:
        return str(_r.randint(-128, 127))
    elif col.col_type == ColumnType.SMALLINT:
        return str(_r.randint(-32768, 32767))
    elif col.col_type == ColumnType.MEDIUMINT:
        return str(_r.randint(-4000000, 4000000))
    elif col.col_type == ColumnType.INT:
        # Keep range small enough that expressions like col*2 or col+col don't overflow
        return str(_r.randint(-1000000000, 1000000000))
    elif col.col_type == ColumnType.BIGINT:
        # Use a smaller range to avoid overflow in generated columns (e.g. col * 2)
        return str(_r.randint(-4000000000000000000, 4000000000000000000))
    elif col.col_type == ColumnType.BOOLEAN:
        return str(_r.randint(0, 1))
    elif col.col_type == ColumnType.BIT:
        nbits = col.length or 1
        max_val = (1 << nbits) - 1
        return f"b'{_r.randint(0, max_val):0{nbits}b}'"
    elif col.col_type in (ColumnType.FLOAT, ColumnType.DOUBLE, ColumnType.DECIMAL):
        return f"{_r.uniform(-10000, 10000):.2f}"
    elif col.col_type in (ColumnType.VARCHAR, ColumnType.CHAR):
        max_len = min(col.length or 50, 50)
        return f"'{random_string(_r.randint(1, max(1, max_len)), rng=_r)}'"
    elif col.col_type == ColumnType.TEXT:
        return f"'{random_string(_r.randint(10, 200), rng=_r)}'"
    elif col.col_type in (ColumnType.MEDIUMTEXT, ColumnType.LONGTEXT):
        return f"'{random_string(_r.randint(50, 500), rng=_r)}'"
    elif col.col_type == ColumnType.BLOB:
        return f"'{random_string(_r.randint(10, 100), rng=_r)}'"
    elif col.col_type in (ColumnType.MEDIUMBLOB, ColumnType.LONGBLOB):
        return f"'{random_string(_r.randint(50, 300), rng=_r)}'"
    elif col.col_type == ColumnType.DATE:
        y = _r.randint(2000, 2025)
        m = _r.randint(1, 12)
        d = _r.randint(1, 28)
        return f"'{y:04d}-{m:02d}-{d:02d}'"
    elif col.col_type in (ColumnType.DATETIME, ColumnType.TIMESTAMP):
        y = _r.randint(2000, 2025)
        m = _r.randint(1, 12)
        d = _r.randint(1, 28)
        # Avoid 02:00-02:59 which can fall in DST gaps and cause invalid datetime errors
        h = _r.choice([0, 1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12,
                        13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23])
        mi = _r.randint(0, 59)
        s = _r.randint(0, 59)
        return f"'{y:04d}-{m:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}'"
    elif col.col_type == ColumnType.YEAR:
        return str(_r.randint(1901, 2155))
    elif col.col_type == ColumnType.JSON:
        k = random_string(5, rng=_r)
        v = random_string(8, rng=_r)
        return """'{"%(k)s": "%(v)s"}'""" % {"k": k, "v": v}
    elif col.col_type == ColumnType.ENUM:
        return f"'{_r.choice(['a', 'b', 'c', 'd', 'e'])}'"
    elif col.col_type in (ColumnType.POINT, ColumnType.GEOMETRY):
        lat = _r.uniform(-90, 90)
        lon = _r.uniform(-180, 180)
        return f"ST_GeomFromText('POINT({lon:.6f} {lat:.6f})')"
    return "NULL"


class MetadataManager:
    """Thread-safe metadata manager for all tables used during a stress run."""

    def __init__(self):
        self.tables: dict[str, Table] = {}
        self._lock = threading.Lock()

    def add_table(self, table: Table):
        with self._lock:
            self.tables[table.name] = table

    def remove_table(self, name: str):
        with self._lock:
            self.tables.pop(name, None)

    def get_table(self, name: str) -> Optional[Table]:
        with self._lock:
            return self.tables.get(name)

    def get_random_table(self, rng: random.Random = None) -> Optional[Table]:
        _r = rng or random
        with self._lock:
            if not self.tables:
                return None
            return _r.choice(list(self.tables.values()))

    def table_names(self) -> list[str]:
        with self._lock:
            return list(self.tables.keys())

    def table_count(self) -> int:
        with self._lock:
            return len(self.tables)

    def save_to_file(self, path: str):
        with self._lock:
            data = {name: t.to_dict() for name, t in self.tables.items()}
        with open(path, "w") as f:
            json.dump(data, f, indent=2)

    def load_from_file(self, path: str):
        with open(path) as f:
            data = json.load(f)
        with self._lock:
            self.tables = {name: Table.from_dict(d) for name, d in data.items()}
