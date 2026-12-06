"""How each drift between an environment and the specs would be made good: in place with one of
`operations`, through a schema update of the table resource, or by a rebuild.

    drifts = DriftCheck(client, environment, DATASETS).run()
    for change in Planner(environment, DATASETS).plan(drifts):
        print(change)

A plan is advice for writing the next revision, not a revision: it names the operation, never runs it.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, override

from pydantic import BaseModel, ConfigDict

from bqmigrate.drift import Drift, DriftKind
from bqmigrate.operations import widens_in_place
from bqmigrate.types import ColumnType, Mode

if TYPE_CHECKING:
    from collections.abc import Sequence

    from bqmigrate.environment import Environment
    from bqmigrate.spec import Column, Dataset, Table


class Way(StrEnum):
    """How a change is made."""

    # One `ALTER` or `CREATE` statement from `operations`.
    IN_PLACE = "in place"
    # An update of the table resource through the client, which no DDL statement makes.
    SCHEMA_UPDATE = "schema update"
    # `TableRebuild`, which rewrites every row.
    REBUILD = "rebuild"


class PlannedChange(BaseModel):
    """One drift and how to make it good. `operation` names the function in `operations` for an in-place change."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    drift: Drift
    way: Way
    operation: str | None = None
    note: str | None = None

    @override
    def __str__(self) -> str:
        how = str(self.way) if self.operation is None else f"{self.way} with operations.{self.operation}"
        return f"{self.drift} -> {how}" if self.note is None else f"{self.drift} -> {how}; {self.note}"


class Planner:
    """Plans the drift found in `environment` against the specs of `datasets`."""

    def __init__(self, environment: Environment, datasets: Sequence[Dataset]) -> None:
        self._tables: dict[str, Table] = {
            environment.dataset(dataset).table(table).qualified: table
            for dataset in datasets
            for table in dataset.tables
        }

    def plan(self, drifts: Sequence[Drift]) -> list[PlannedChange]:
        """One planned change per drift, in the order given.

        :raises KeyError: a drift names a table none of the specs declares
        """
        return [self._planned(drift) for drift in drifts]

    @staticmethod
    def tables_to_rebuild(changes: Sequence[PlannedChange]) -> list[str]:
        """The tables any change needs rebuilt, each once, in plan order."""
        return list(dict.fromkeys(change.drift.table for change in changes if change.way is Way.REBUILD))

    def _planned(self, drift: Drift) -> PlannedChange:
        by_kind = {
            DriftKind.TABLE_MISSING: lambda: PlannedChange(drift=drift, way=Way.IN_PLACE, operation="create_table"),
            DriftKind.TABLE_DESCRIPTION: lambda: PlannedChange(
                drift=drift, way=Way.IN_PLACE, operation="set_table_description"
            ),
            DriftKind.PARTITIONING: lambda: PlannedChange(drift=drift, way=Way.REBUILD),
            DriftKind.CLUSTERING: lambda: PlannedChange(
                drift=drift,
                way=Way.SCHEMA_UPDATE,
                note="only rows written afterwards are clustered; rebuild to recluster the rest",
            ),
            DriftKind.COLUMN_MISSING: lambda: self._missing_column(drift),
            DriftKind.COLUMN_NOT_DECLARED: lambda: self._undeclared_column(drift),
            DriftKind.COLUMN_TYPE: lambda: self._type_change(drift),
            DriftKind.COLUMN_MODE: lambda: self._mode_change(drift),
            DriftKind.COLUMN_DEFAULT: lambda: self._default_change(drift),
            DriftKind.COLUMN_DESCRIPTION: lambda: self._description_change(drift),
        }
        return by_kind[drift.kind]()

    def _missing_column(self, drift: Drift) -> PlannedChange:
        column = self._declared_column(drift)
        if column.mode is Mode.REQUIRED:
            note = "add it NULLABLE and backfill it first, or rebuild with a value for it"
            return PlannedChange(drift=drift, way=Way.REBUILD, note=note)
        if _is_nested(drift):
            return PlannedChange(drift=drift, way=Way.SCHEMA_UPDATE)
        return PlannedChange(drift=drift, way=Way.IN_PLACE, operation="add_column")

    @staticmethod
    def _undeclared_column(drift: Drift) -> PlannedChange:
        if _is_nested(drift):
            return PlannedChange(drift=drift, way=Way.REBUILD, note="a nested field is dropped only by a rebuild")
        note = "ship it a release after the code stops writing the column"
        return PlannedChange(drift=drift, way=Way.IN_PLACE, operation="drop_column", note=note)

    @staticmethod
    def _type_change(drift: Drift) -> PlannedChange:
        if drift.declared is None or drift.found is None:
            return PlannedChange(drift=drift, way=Way.REBUILD)
        if not _is_nested(drift) and widens_in_place(ColumnType(drift.found), ColumnType(drift.declared)):
            return PlannedChange(drift=drift, way=Way.IN_PLACE, operation="widen_type")
        return PlannedChange(drift=drift, way=Way.REBUILD)

    @staticmethod
    def _mode_change(drift: Drift) -> PlannedChange:
        relaxes = drift.found == Mode.REQUIRED.value and drift.declared == Mode.NULLABLE.value
        if not relaxes:
            return PlannedChange(drift=drift, way=Way.REBUILD)
        if _is_nested(drift):
            return PlannedChange(drift=drift, way=Way.SCHEMA_UPDATE)
        return PlannedChange(drift=drift, way=Way.IN_PLACE, operation="drop_not_null")

    @staticmethod
    def _default_change(drift: Drift) -> PlannedChange:
        if _is_nested(drift):
            return PlannedChange(drift=drift, way=Way.REBUILD)
        operation = "drop_default" if drift.declared is None else "set_default"
        return PlannedChange(drift=drift, way=Way.IN_PLACE, operation=operation)

    @staticmethod
    def _description_change(drift: Drift) -> PlannedChange:
        if _is_nested(drift):
            return PlannedChange(drift=drift, way=Way.SCHEMA_UPDATE)
        return PlannedChange(drift=drift, way=Way.IN_PLACE, operation="set_column_description")

    def _declared_column(self, drift: Drift) -> Column:
        """The spec's column a drift names, by its dotted path."""
        table = self._tables[drift.table]
        names = (drift.column or "").split(".")
        column = table.column(names[0])
        for name in names[1:]:
            column = (
                None
                if column is None
                else next((field for field in column.fields if field.name.casefold() == name.casefold()), None)
            )
        if column is None:
            raise KeyError(f"{drift.table} declares no column {drift.column}")
        return column


def _is_nested(drift: Drift) -> bool:
    """Whether the drift is about a field inside a STRUCT, which DDL reaches less of than a top-level column."""
    return drift.column is not None and "." in drift.column
