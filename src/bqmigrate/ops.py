"""The schema changes BigQuery makes in place, each one `ALTER` or `CREATE` statement.

A revision runs them with Alembic's `execute`:

    from alembic.op import execute
    from bqmigrate import ops
    from bqmigrate.run import MigrationRun

    events = MigrationRun.current().environment.dataset(ANALYTICS).table(EVENTS)
    execute(ops.add_column(events, EVENTS.column("country")))

Every statement survives a rerun (`IF EXISTS`, `IF NOT EXISTS`), since BigQuery runs DDL outside any
transaction and a revision that fails partway keeps what ran. A change BigQuery cannot make in place,
such as adding a REQUIRED column or narrowing a type, is refused here and is a rebuild instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from bqmigrate.ddl import column_definition, create_table, identifier, sql_string
from bqmigrate.types import ColumnType, Mode

if TYPE_CHECKING:
    from bqmigrate.environment import TableRef
    from bqmigrate.spec import Column

__all__ = [
    "add_column",
    "create_table",
    "drop_column",
    "drop_default",
    "drop_not_null",
    "drop_table",
    "rename_column",
    "set_column_description",
    "set_default",
    "set_table_description",
    "widen_type",
]

# The types each type widens to in place: every value converts exactly, or to the nearest value.
_WIDENINGS: dict[ColumnType, frozenset[ColumnType]] = {
    ColumnType.INT64: frozenset({ColumnType.NUMERIC, ColumnType.BIGNUMERIC, ColumnType.FLOAT64}),
    ColumnType.NUMERIC: frozenset({ColumnType.BIGNUMERIC, ColumnType.FLOAT64}),
}


def _holds_a_required_field(column: Column) -> bool:
    return column.mode is Mode.REQUIRED or any(_holds_a_required_field(field) for field in column.fields)


def add_column(ref: TableRef, column: Column | None) -> str:
    """`ADD COLUMN IF NOT EXISTS`, refused for a column that is, or nests, a REQUIRED field.

    :param column: the spec's column, typically `TABLE.column(name)`; None is refused so a misspelt name
        fails here rather than in BigQuery
    :raises ValueError: the column is missing or BigQuery cannot add it in place
    """
    if column is None:
        raise ValueError(f"no such column to add to {ref.qualified}")
    if _holds_a_required_field(column):
        raise ValueError(
            f"{column.name} cannot be added as REQUIRED; add it NULLABLE, backfill it, then require it in a rebuild"
        )
    return f"ALTER TABLE {ref.sql} ADD COLUMN IF NOT EXISTS {column_definition(column)}"


def drop_column(ref: TableRef, name: str) -> str:
    """`DROP COLUMN IF EXISTS`. Ship it a release after the code stops writing the column."""
    return f"ALTER TABLE {ref.sql} DROP COLUMN IF EXISTS {identifier(name)}"


def rename_column(ref: TableRef, old: str, new: str) -> str:
    """`RENAME COLUMN IF EXISTS`, a no-op on a rerun once the old name is gone."""
    return f"ALTER TABLE {ref.sql} RENAME COLUMN IF EXISTS {identifier(old)} TO {identifier(new)}"


def widen_type(ref: TableRef, name: str, *, current: ColumnType, target: ColumnType) -> str:
    """`SET DATA TYPE` for a widening BigQuery makes in place.

    :raises ValueError: `current` does not widen to `target` in place, which makes it a rebuild
    """
    if target not in _WIDENINGS.get(current, frozenset()):
        raise ValueError(f"{name} cannot widen from {current} to {target} in place; rebuild the table instead")
    return f"ALTER TABLE {ref.sql} ALTER COLUMN {identifier(name)} SET DATA TYPE {target.value}"


def drop_not_null(ref: TableRef, name: str) -> str:
    """`DROP NOT NULL`: a REQUIRED column becomes NULLABLE. The reverse is a rebuild."""
    return f"ALTER TABLE {ref.sql} ALTER COLUMN {identifier(name)} DROP NOT NULL"


def set_default(ref: TableRef, name: str, expression: str) -> str:
    """`SET DEFAULT`: what later writes that omit the column get. Existing rows keep their values."""
    return f"ALTER TABLE {ref.sql} ALTER COLUMN {identifier(name)} SET DEFAULT {expression}"


def drop_default(ref: TableRef, name: str) -> str:
    """`DROP DEFAULT`."""
    return f"ALTER TABLE {ref.sql} ALTER COLUMN {identifier(name)} DROP DEFAULT"


def set_column_description(ref: TableRef, name: str, description: str) -> str:
    """The column's description, as its options."""
    return f"ALTER TABLE {ref.sql} ALTER COLUMN {identifier(name)} SET OPTIONS(description={sql_string(description)})"


def set_table_description(ref: TableRef, description: str) -> str:
    """The table's description, as its options."""
    return f"ALTER TABLE {ref.sql} SET OPTIONS(description={sql_string(description)})"


def drop_table(ref: TableRef) -> str:
    """`DROP TABLE IF EXISTS`. Ship it a release after the code stops reading and writing the table."""
    return f"DROP TABLE IF EXISTS {ref.sql}"
