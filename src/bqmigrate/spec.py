"""The declared shape of a dataset and its tables, the single source of truth for their schemas.

A spec is checked where it is declared: a spec BigQuery would refuse, such as a clustering column
that does not exist or a partitioning column of the wrong type, fails on import rather than in the
migration that first tries to build it.
"""

from __future__ import annotations

from enum import StrEnum
from typing import ClassVar, Self, cast, override

from google.cloud import bigquery
from pydantic import BaseModel, ConfigDict, Field, model_validator

from bqmigrate.types import ColumnType, Mode


def live_fields(table: bigquery.Table) -> list[bigquery.SchemaField]:
    """A live table's top-level schema fields."""
    return cast("list[bigquery.SchemaField]", table.schema)


def _duplicate_names(names: list[str]) -> list[str]:
    """The names that appear more than once, compared without case, as BigQuery compares column names."""
    seen: set[str] = set()
    duplicates: list[str] = []
    for name in names:
        folded = name.casefold()
        if folded in seen:
            duplicates.append(name)
        seen.add(folded)
    return duplicates


class Column(BaseModel):
    """One column. A `STRUCT` column holds its nested columns in `fields`, and only a `STRUCT` does."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    type: ColumnType
    mode: Mode = Mode.NULLABLE
    description: str | None = None
    # A GoogleSQL expression BigQuery fills the column with when a write omits it, such as `FALSE`.
    default: str | None = Field(default=None, min_length=1)
    fields: tuple[Column, ...] = ()

    @model_validator(mode="after")
    def nests_only_in_a_struct(self) -> Self:
        """The column, refused when a `STRUCT` has no nested columns, another type has some, or two
        nested columns share a name.

        :raises ValueError: the nesting is one BigQuery refuses
        """
        if self.type.is_struct and len(self.fields) == 0:
            raise ValueError(f"{self.name} is a STRUCT with no fields")
        if not self.type.is_struct and len(self.fields) > 0:
            raise ValueError(f"{self.name} is a {self.type} and cannot hold fields")
        duplicates = _duplicate_names([field.name for field in self.fields])
        if len(duplicates) > 0:
            raise ValueError(f"{self.name} has fields named more than once: {', '.join(duplicates)}")
        return self

    @property
    def schema_field(self) -> bigquery.SchemaField:
        """The column as the BigQuery client declares it."""
        return bigquery.SchemaField.from_api_repr(self.api_repr)

    @property
    def api_repr(self) -> dict[str, object]:
        """The column in the REST API's field shape, leaving out what it does not set."""
        representation: dict[str, object] = {"name": self.name, "type": self.type.value, "mode": self.mode.value}
        if self.description is not None:
            representation["description"] = self.description
        if self.default is not None:
            representation["defaultValueExpression"] = self.default
        if len(self.fields) > 0:
            representation["fields"] = [field.api_repr for field in self.fields]
        return representation

    @classmethod
    def from_schema_field(cls, field: bigquery.SchemaField) -> Self:
        """The column a live table's field declares, with its type in the spec's spelling.

        :raises ValueError: the field's type is not one a column can declare
        """
        return cls(
            name=field.name,
            type=ColumnType.parse(field.field_type),
            mode=Mode(field.mode),
            description=field.description,
            default=field.default_value_expression,
            fields=tuple(cls.from_schema_field(nested) for nested in field.fields),
        )


class Granularity(StrEnum):
    """How much time one partition of a time-partitioned table covers."""

    HOUR = "HOUR"
    DAY = "DAY"
    MONTH = "MONTH"
    YEAR = "YEAR"


class TimePartitioning(BaseModel):
    """Partitions by a `DATE`, `DATETIME` or `TIMESTAMP` column, or by ingestion time when `column` is None."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    column: str | None = None
    granularity: Granularity = Granularity.DAY

    @override
    def __str__(self) -> str:
        return f"{self.column or 'ingestion time'} by {self.granularity}"

    @classmethod
    def from_table(cls, table: bigquery.Table) -> Self | None:
        """The time partitioning a live table has, None when it has none or is range partitioned."""
        partitioning = table.time_partitioning
        if partitioning is None:
            return None
        return cls(column=partitioning.field, granularity=Granularity(partitioning.type_))


class Table(BaseModel):
    """One table: its columns in order, and how it is partitioned and clustered."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    CLUSTERABLE: ClassVar[frozenset[ColumnType]] = frozenset(
        {
            ColumnType.STRING,
            ColumnType.INT64,
            ColumnType.NUMERIC,
            ColumnType.BIGNUMERIC,
            ColumnType.BOOL,
            ColumnType.DATE,
            ColumnType.DATETIME,
            ColumnType.TIMESTAMP,
            ColumnType.GEOGRAPHY,
        }
    )
    MAX_CLUSTERING_COLUMNS: ClassVar[int] = 4

    name: str = Field(min_length=1)
    columns: tuple[Column, ...] = Field(min_length=1)
    description: str | None = None
    partitioning: TimePartitioning | None = None
    clustering: tuple[str, ...] = ()

    @model_validator(mode="after")
    def is_one_bigquery_accepts(self) -> Self:
        """The table, refused for a duplicated column name, a clustering or partitioning column that
        does not exist or cannot be used, or more clustering columns than BigQuery allows.

        :raises ValueError: naming every problem found
        """
        problems: list[str] = []
        duplicates = _duplicate_names([column.name for column in self.columns])
        if len(duplicates) > 0:
            problems.append(f"columns named more than once: {', '.join(duplicates)}")
        problems.extend(self._clustering_problems())
        problems.extend(self._partitioning_problems())
        if len(problems) > 0:
            raise ValueError(f"table {self.name}: {'; '.join(problems)}")
        return self

    def column(self, name: str) -> Column | None:
        """The top-level column named `name`, compared without case, or None when there is none."""
        for column in self.columns:
            if column.name.casefold() == name.casefold():
                return column
        return None

    @property
    def schema_fields(self) -> list[bigquery.SchemaField]:
        """The columns as the BigQuery client declares a table's schema."""
        return [column.schema_field for column in self.columns]

    @property
    def select_list(self) -> str:
        """Every column for a `SELECT`, in order and backtick-quoted, so a reserved word needs no special case."""
        return ", ".join(f"`{column.name}`" for column in self.columns)

    def _clustering_problems(self) -> list[str]:
        problems: list[str] = []
        if len(self.clustering) > self.MAX_CLUSTERING_COLUMNS:
            problems.append(f"clustered on {len(self.clustering)} columns, at most {self.MAX_CLUSTERING_COLUMNS}")
        repeated = _duplicate_names(list(self.clustering))
        if len(repeated) > 0:
            problems.append(f"clustered on a column more than once: {', '.join(repeated)}")
        for name in self.clustering:
            column = self.column(name)
            if column is None:
                problems.append(f"clustering column {name} does not exist")
            elif column.mode is Mode.REPEATED or column.type not in self.CLUSTERABLE:
                problems.append(f"cannot cluster on {name}, a {column.mode} {column.type}")
        return problems

    def _partitioning_problems(self) -> list[str]:
        if self.partitioning is None or self.partitioning.column is None:
            return []
        name = self.partitioning.column
        column = self.column(name)
        if column is None:
            return [f"partitioning column {name} does not exist"]
        time_types = {ColumnType.DATE, ColumnType.DATETIME, ColumnType.TIMESTAMP}
        if column.mode is Mode.REPEATED or column.type not in time_types:
            return [f"cannot partition on {name}, a {column.mode} {column.type}"]
        if column.type is ColumnType.DATE and self.partitioning.granularity is Granularity.HOUR:
            return [f"cannot partition the DATE column {name} by HOUR"]
        return []


class Dataset(BaseModel):
    """A dataset and the tables it holds. `name` carries no environment prefix."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    tables: tuple[Table, ...]

    @model_validator(mode="after")
    def names_each_table_once(self) -> Self:
        """The dataset, refused when two of its tables share a name.

        :raises ValueError: naming the duplicated tables
        """
        seen: set[str] = set()
        duplicates: list[str] = []
        for table in self.tables:
            if table.name in seen:
                duplicates.append(table.name)
            seen.add(table.name)
        if len(duplicates) > 0:
            raise ValueError(f"dataset {self.name} has tables named more than once: {', '.join(duplicates)}")
        return self

    def table(self, name: str) -> Table:
        """The table named `name`.

        :raises KeyError: the dataset declares no such table
        """
        for table in self.tables:
            if table.name == name:
                return table
        raise KeyError(f"dataset {self.name} declares no table {name}")
