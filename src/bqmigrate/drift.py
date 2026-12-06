"""Drift: a live table that differs from the spec declaring it, or a spec whose table is missing.

Each spec is compared with its table in one environment, in what a spec declares: columns at every
depth with their type, mode, default and description, the table's description, partitioning and
clustering. Column order is not compared, since `ADD COLUMN` can only append.

An environment may carry drift it has accepted, such as a column a hotfix added by hand; `DriftCheck`
fails only on drift that list does not hold, and on listed drift that is gone, so the list stays true.
"""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import TYPE_CHECKING, cast, override

from google.api_core.exceptions import NotFound
from pydantic import BaseModel, ConfigDict

from bqmigrate.errors import DriftError
from bqmigrate.spec import Column, TimePartitioning

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from google.cloud import bigquery

    from bqmigrate.environment import Environment
    from bqmigrate.spec import Dataset, Table

logger = logging.getLogger(__name__)


class DriftKind(StrEnum):
    """What a live table holds otherwise than its spec."""

    TABLE_MISSING = "table_missing"
    COLUMN_MISSING = "column_missing"
    COLUMN_NOT_DECLARED = "column_not_declared"
    COLUMN_TYPE = "column_type"
    COLUMN_MODE = "column_mode"
    COLUMN_DEFAULT = "column_default"
    COLUMN_DESCRIPTION = "column_description"
    TABLE_DESCRIPTION = "table_description"
    PARTITIONING = "partitioning"
    CLUSTERING = "clustering"


class Drift(BaseModel):
    """One difference between a live table and its spec.

    `column` is the column's dotted path for a column's drift and None for the table's. `declared` and
    `found` are the spec's value and the table's, None where one side has none.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    table: str
    kind: DriftKind
    column: str | None = None
    declared: str | None = None
    found: str | None = None

    @override
    def __str__(self) -> str:
        subject = self.table if self.column is None else f"{self.table}.{self.column}"
        return f"{subject}: {self.kind}, declared {self.declared}, found {self.found}"


def _schema(table: bigquery.Table) -> list[bigquery.SchemaField]:
    # The client types a table's schema loosely; each entry is a SchemaField.
    return cast("list[bigquery.SchemaField]", table.schema)


def _text(value: object) -> str | None:
    return None if value is None else str(value)


class DriftCheck:
    """Compares each table spec of `datasets` with its live table in `environment`."""

    def __init__(self, client: bigquery.Client, environment: Environment, datasets: Sequence[Dataset]) -> None:
        self._client = client
        self._environment = environment
        self._datasets = datasets

    def run(self) -> list[Drift]:
        """Every difference found, table by table in spec order."""
        drifts: list[Drift] = []
        for dataset in self._datasets:
            for table in dataset.tables:
                address = self._environment.dataset(dataset).table(table)
                try:
                    live = self._client.get_table(address.qualified)
                except NotFound:
                    drifts.append(Drift(table=address.qualified, kind=DriftKind.TABLE_MISSING))
                    continue
                drifts.extend(self._table_drift(address.qualified, table, live))
        logger.info("%d specs compared with %s, %d differences", self._table_count, self._environment.name, len(drifts))
        return drifts

    def raise_on_unknown(self, known: Collection[Drift]) -> None:
        """Run the check and fail on drift `known` does not list, or on listed drift no longer found.

        :raises DriftError: naming both lists
        """
        found = self.run()
        unknown = [drift for drift in found if drift not in known]
        gone = [drift for drift in known if drift not in found]
        if len(unknown) > 0 or len(gone) > 0:
            raise DriftError(unknown, gone)

    @property
    def _table_count(self) -> int:
        return sum(len(dataset.tables) for dataset in self._datasets)

    def _table_drift(self, qualified: str, table: Table, live: bigquery.Table) -> list[Drift]:
        found_columns = tuple(Column.from_schema_field(field) for field in _schema(live))
        drifts = [
            Drift(table=qualified, kind=kind, column=column, declared=declared, found=found)
            for kind, column, declared, found in _column_drift(table.columns, found_columns, prefix="")
        ]
        if table.description != live.description:
            drifts.append(
                Drift(
                    table=qualified,
                    kind=DriftKind.TABLE_DESCRIPTION,
                    declared=table.description,
                    found=_text(live.description),
                )
            )
        partitioning = TimePartitioning.from_table(live)
        if live.range_partitioning is not None or partitioning != table.partitioning:
            found_partitioning = "range" if live.range_partitioning is not None else _text(partitioning)
            drifts.append(
                Drift(
                    table=qualified,
                    kind=DriftKind.PARTITIONING,
                    declared=_text(table.partitioning),
                    found=found_partitioning,
                )
            )
        clustering = tuple(cast("list[str] | None", live.clustering_fields) or ())
        if clustering != table.clustering:
            drifts.append(
                Drift(
                    table=qualified,
                    kind=DriftKind.CLUSTERING,
                    declared=", ".join(table.clustering) or None,
                    found=", ".join(clustering) or None,
                )
            )
        return drifts


type _ColumnDrift = tuple[DriftKind, str, str | None, str | None]


def _column_drift(declared: Sequence[Column], found: Sequence[Column], *, prefix: str) -> list[_ColumnDrift]:
    """The differences between two lists of columns, matched by name without case, at every depth."""
    found_by_name = {column.name.casefold(): column for column in found}
    declared_names = {column.name.casefold() for column in declared}
    drifts: list[_ColumnDrift] = []
    for column in declared:
        path = f"{prefix}{column.name}"
        live = found_by_name.get(column.name.casefold())
        if live is None:
            drifts.append((DriftKind.COLUMN_MISSING, path, column.type.value, None))
            continue
        drifts.extend(_attribute_drift(column, live, path))
        if column.type.is_struct and live.type.is_struct:
            drifts.extend(_column_drift(column.fields, live.fields, prefix=f"{path}."))
    drifts.extend(
        (DriftKind.COLUMN_NOT_DECLARED, f"{prefix}{column.name}", None, column.type.value)
        for column in found
        if column.name.casefold() not in declared_names
    )
    return drifts


def _attribute_drift(declared: Column, found: Column, path: str) -> list[_ColumnDrift]:
    attributes = [
        (DriftKind.COLUMN_TYPE, declared.type.value, found.type.value),
        (DriftKind.COLUMN_MODE, declared.mode.value, found.mode.value),
        (DriftKind.COLUMN_DEFAULT, declared.default, found.default),
        (DriftKind.COLUMN_DESCRIPTION, declared.description, found.description),
    ]
    return [(kind, path, spec, live) for kind, spec, live in attributes if spec != live]
