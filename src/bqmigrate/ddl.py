"""GoogleSQL DDL rendered from specs, so a revision states a change once, in the spec's terms."""

from __future__ import annotations

from typing import TYPE_CHECKING

from bqmigrate.spec import Granularity
from bqmigrate.types import ColumnType, Mode

if TYPE_CHECKING:
    from bqmigrate.environment import TableAddress
    from bqmigrate.spec import Column, Table


def sql_string(value: str) -> str:
    """`value` as a GoogleSQL string literal: backslashes, double quotes and line breaks escaped, since a
    quoted literal cannot span lines.
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'"{escaped}"'


def identifier(name: str) -> str:
    """`name` backtick-quoted, so a reserved word or a dash needs no special case."""
    return f"`{name}`"


def column_type(column: Column) -> str:
    """The column's type as DDL writes it: a STRUCT spells its fields, a REPEATED column is an ARRAY."""
    if column.type.is_struct:
        fields = ", ".join(column_definition(field) for field in column.fields)
        element = f"STRUCT<{fields}>"
    else:
        element = column.type.value
    if column.mode is Mode.REPEATED:
        return f"ARRAY<{element}>"
    return element


def column_definition(column: Column) -> str:
    """The column as a `CREATE TABLE` or `ADD COLUMN` declares it: name, type, NOT NULL, default, options."""
    parts = [identifier(column.name), column_type(column)]
    if column.mode is Mode.REQUIRED:
        parts.append("NOT NULL")
    if column.default is not None:
        parts.append(f"DEFAULT {column.default}")
    if column.description is not None:
        parts.append(f"OPTIONS(description={sql_string(column.description)})")
    return " ".join(parts)


def partition_by(table: Table) -> str | None:
    """The `PARTITION BY` expression for the table's partitioning, None when it is not partitioned.

    A daily DATE partition is the column itself; every other granularity truncates the column to it, with
    the function for the column's type.
    """
    partitioning = table.partitioning
    if partitioning is None:
        return None
    granularity = partitioning.granularity.value
    if partitioning.column is None:
        return f"TIMESTAMP_TRUNC(_PARTITIONTIME, {granularity})"
    column = table.column(partitioning.column)
    if column is None:
        raise ValueError(f"table {table.name} partitions on a column it does not declare")
    name = identifier(column.name)
    match column.type:
        case ColumnType.DATE if partitioning.granularity is Granularity.DAY:
            return name
        case ColumnType.DATE:
            return f"DATE_TRUNC({name}, {granularity})"
        case ColumnType.DATETIME:
            return f"DATETIME_TRUNC({name}, {granularity})"
        case ColumnType.TIMESTAMP:
            return f"TIMESTAMP_TRUNC({name}, {granularity})"
        case _:
            raise ValueError(f"table {table.name} partitions on the {column.type} column {column.name}")


def _table_options(table: Table) -> list[str]:
    """The clauses after a table's column list: its partitioning, clustering and description."""
    clauses: list[str] = []
    partition_expression = partition_by(table)
    if partition_expression is not None:
        clauses.append(f"PARTITION BY {partition_expression}")
    if len(table.clustering) > 0:
        clauses.append(f"CLUSTER BY {', '.join(identifier(name) for name in table.clustering)}")
    if table.description is not None:
        clauses.append(f"OPTIONS(description={sql_string(table.description)})")
    return clauses


def _column_list(table: Table) -> str:
    columns = ",\n  ".join(column_definition(column) for column in table.columns)
    return f"(\n  {columns}\n)"


def create_table(address: TableAddress, table: Table) -> str:
    """`CREATE TABLE IF NOT EXISTS` for `table` at `address`, with its partitioning, clustering and description."""
    return "\n".join([f"CREATE TABLE IF NOT EXISTS {address.sql} {_column_list(table)}", *_table_options(table)])


def create_table_as(address: TableAddress, table: Table, select: str) -> str:
    """`CREATE OR REPLACE TABLE ... AS` for `table` at `address`, holding the rows `select` reads.

    The rows match the columns by position, so `select` reads them in the spec's order. A NULL in a
    NOT NULL column fails the whole statement, which writes nothing.
    """
    statement = [f"CREATE OR REPLACE TABLE {address.sql} {_column_list(table)}", *_table_options(table), "AS", select]
    return "\n".join(statement)
