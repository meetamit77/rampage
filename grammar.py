from __future__ import annotations
"""
Grammar file support: allows loading SQL templates from a file,
replacing placeholders with actual table/column metadata.
Grammar / pquery mode — replay SQL from a file.

Placeholders:
  T1_INT_1, T1_INT_2  -> replaced with int columns from table 1
  T1_VARCHAR_1         -> replaced with varchar columns from table 1
  T1_NAME              -> replaced with actual table name
"""

import random
import re
from pathlib import Path
from .models import MetadataManager, Table


class GrammarLoader:
    """Load and process SQL grammar files for pquery-compatible mode."""

    # Pattern to match placeholders like T1_INT_1, T2_VARCHAR_3, T1_NAME
    PLACEHOLDER_RE = re.compile(r'T(\d+)_(INT|VARCHAR|NAME|BLOB|DATE|JSON)_?(\d*)')

    def __init__(self, metadata: MetadataManager):
        self.metadata = metadata
        self.statements: list[str] = []

    def load_file(self, path: str):
        """Load SQL statements from a grammar file (one per line)."""
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"Grammar file not found: {path}")
        self.statements = [
            line.strip() for line in p.read_text().splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]

    def resolve_statement(self, sql: str) -> str | None:
        """Replace placeholders in a SQL template with actual metadata."""
        tables = self.metadata.table_names()
        if not tables:
            return None

        def replace_match(match):
            table_idx = int(match.group(1)) - 1  # T1 -> index 0
            col_type = match.group(2)
            col_num = int(match.group(3)) if match.group(3) else 1

            # Get table
            if table_idx >= len(tables):
                table_idx = table_idx % len(tables)
            table = self.metadata.get_table(tables[table_idx])
            if table is None:
                return "unknown"

            if col_type == "NAME":
                return f"`{table.name}`"

            # Get columns of matching type
            if col_type == "INT":
                cols = table.int_columns()
            elif col_type == "VARCHAR":
                cols = table.varchar_columns()
            else:
                cols = [c for c in table.columns if c.col_type.name == col_type]

            if not cols:
                return "NULL"

            idx = (col_num - 1) % len(cols)
            return f"`{cols[idx].name}`"

        resolved = self.PLACEHOLDER_RE.sub(replace_match, sql)
        return resolved

    def get_random_statement(self) -> str | None:
        """Get a random resolved SQL statement."""
        if not self.statements:
            return None
        sql = random.choice(self.statements)
        return self.resolve_statement(sql)

    def get_all_resolved(self) -> list[str]:
        """Get all statements resolved with current metadata."""
        results = []
        for sql in self.statements:
            resolved = self.resolve_statement(sql)
            if resolved:
                results.append(resolved)
        return results
