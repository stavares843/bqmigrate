"""The schema changes BigQuery makes in place, each one `ALTER` or `CREATE` statement.

A revision runs them with Alembic's `execute`:

    from alembic.op import execute
    from bqmigrate import operations
    from bqmigrate.run import MigrationRun

    events = MigrationRun.current().environment.dataset(ANALYTICS).table(EVENTS)
    execute(operations.add_column(events, column=EVENTS.column("country")))

Every statement survives a rerun (`IF EXISTS`, `IF NOT EXISTS`), since BigQuery runs DDL outside any
transaction and a revision that fails partway keeps what ran. A change BigQuery cannot make in place,
such as adding a REQUIRED column or narrowing a type, is refused here and is a rebuild instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from bqmigrate.ddl import column_definition, create_table, identifier, sql_string
from bqmigrate.errors import NotInPlaceError, UndeclaredColumnError
from bqmigrate.types import ColumnType, Mode

if TYPE_CHECKING:
    from bqmigrate.environment import TableAddress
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
    "widens_in_place",
]


def _holds_a_required_field(column: Column) -> bool:
    return column.mode is Mode.REQUIRED or any(_holds_a_required_field(field) for field in column.fields)


def add_column(address: TableAddress, *, column: Column | None) -> str:
    """`ADD COLUMN IF NOT EXISTS`, refused for a column that is, or nests, a REQUIRED field.

    :param column: the spec's column, typically `TABLE.column(name)`; None is refused so a misspelt name
        fails here rather than in BigQuery
    :raises UndeclaredColumnError: `column` is None
    :raises NotInPlaceError: the column is or nests a REQUIRED field
    """
    if column is None:
        raise UndeclaredColumnError(address.qualified)
    if _holds_a_required_field(column):
        raise NotInPlaceError(
            f"{column.name} cannot be added as REQUIRED; add it NULLABLE, backfill it, then require it in a rebuild"
        )
    return f"ALTER TABLE {address.sql} ADD COLUMN IF NOT EXISTS {column_definition(column)}"


def drop_column(address: TableAddress, *, name: str) -> str:
    """`DROP COLUMN IF EXISTS`. Ship it a release after the code stops writing the column."""
    return f"ALTER TABLE {address.sql} DROP COLUMN IF EXISTS {identifier(name)}"


def _while_column(address: TableAddress, name: str, statement: str, *, condition: str | None = None) -> str:
    """`statement` as a script that runs only while the table has column `name`, meeting `condition`, a
    predicate over its `INFORMATION_SCHEMA.COLUMNS` row, so a rerun after it ran is a no-op.
    """
    columns = f"`{address.project}.{address.dataset}`.INFORMATION_SCHEMA.COLUMNS"
    predicates = [f"table_name = {sql_string(address.name)}", f"column_name = {sql_string(name)}"]
    if condition is not None:
        predicates.append(condition)
    lookup = f"SELECT 1 FROM {columns} WHERE {' AND '.join(predicates)}"  # noqa: S608  the names are escaped literals; a DDL script binds no parameters here
    return f"IF EXISTS ({lookup}) THEN\n  {statement};\nEND IF"


def rename_column(address: TableAddress, *, old: str, new: str) -> str:
    """`RENAME COLUMN`, run only while the table still has `old`.

    `IF EXISTS` alone does not make a rerun a no-op: BigQuery refuses it because `new` exists before it
    finds `old` gone.
    """
    rename = f"ALTER TABLE {address.sql} RENAME COLUMN {identifier(old)} TO {identifier(new)}"
    return _while_column(address, old, rename)


def widens_in_place(current: ColumnType, target: ColumnType) -> bool:
    """Whether BigQuery changes a column from `current` to `target` with `SET DATA TYPE`."""
    widenings = {
        ColumnType.INT64: {ColumnType.NUMERIC, ColumnType.BIGNUMERIC, ColumnType.FLOAT64},
        ColumnType.NUMERIC: {ColumnType.BIGNUMERIC, ColumnType.FLOAT64},
    }
    return target in widenings.get(current, set())


def widen_type(address: TableAddress, *, name: str, current: ColumnType, target: ColumnType) -> str:
    """`SET DATA TYPE` for a widening BigQuery makes in place: INT64 to NUMERIC, BIGNUMERIC or FLOAT64, and
    NUMERIC to BIGNUMERIC or FLOAT64.

    :raises NotInPlaceError: `current` does not widen to `target` in place, which makes it a rebuild
    """
    if not widens_in_place(current, target):
        raise NotInPlaceError(f"{name} cannot widen from {current} to {target} in place; rebuild the table instead")
    return f"ALTER TABLE {address.sql} ALTER COLUMN {identifier(name)} SET DATA TYPE {target.value}"


def drop_not_null(address: TableAddress, *, name: str) -> str:
    """`DROP NOT NULL`, run only while the column is still REQUIRED, since BigQuery refuses it on a
    NULLABLE one. The reverse is a rebuild.
    """
    drop = f"ALTER TABLE {address.sql} ALTER COLUMN {identifier(name)} DROP NOT NULL"
    return _while_column(address, name, drop, condition="is_nullable = 'NO'")


def set_default(address: TableAddress, *, name: str, expression: str) -> str:
    """`SET DEFAULT`: what later writes that omit the column get. Existing rows keep their values."""
    return f"ALTER TABLE {address.sql} ALTER COLUMN {identifier(name)} SET DEFAULT {expression}"


def drop_default(address: TableAddress, *, name: str) -> str:
    """`DROP DEFAULT`."""
    return f"ALTER TABLE {address.sql} ALTER COLUMN {identifier(name)} DROP DEFAULT"


def set_column_description(address: TableAddress, *, name: str, description: str) -> str:
    """The column's description, as its options."""
    options = f"OPTIONS(description={sql_string(description)})"
    return f"ALTER TABLE {address.sql} ALTER COLUMN {identifier(name)} SET {options}"


def set_table_description(address: TableAddress, *, description: str) -> str:
    """The table's description, as its options."""
    return f"ALTER TABLE {address.sql} SET OPTIONS(description={sql_string(description)})"


def drop_table(address: TableAddress) -> str:
    """`DROP TABLE IF EXISTS`. Ship it a release after the code stops reading and writing the table."""
    return f"DROP TABLE IF EXISTS {address.sql}"
