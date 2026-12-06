from __future__ import annotations

from typing import Any, override

import pytest
from google.api_core.exceptions import NotFound
from google.cloud import bigquery

from bqmigrate.drift import Drift, DriftCheck, DriftKind
from bqmigrate.environment import Environment
from bqmigrate.errors import DriftError
from bqmigrate.spec import Column, Dataset, Granularity, Table, TimePartitioning
from bqmigrate.types import ColumnType, Mode
from tests.fakes import RecordingClient

ENVIRONMENT = Environment(name="staging", project="acme", dataset_prefix="staging_")
EVENTS = Table(
    name="events",
    description="one row per event",
    columns=(
        Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),
        Column(name="created_at", type=ColumnType.TIMESTAMP),
        Column(
            name="address",
            type=ColumnType.STRUCT,
            fields=(Column(name="city", type=ColumnType.STRING), Column(name="zip", type=ColumnType.STRING)),
        ),
    ),
    partitioning=TimePartitioning(column="created_at"),
    clustering=("id",),
)
USERS = Table(name="users", columns=(Column(name="id", type=ColumnType.STRING),))
ANALYTICS = Dataset(name="analytics", tables=(EVENTS, USERS))
EVENTS_ID = "acme.staging_analytics.events"


def resource(table: Table) -> dict[str, Any]:
    representation: dict[str, Any] = {
        "tableReference": {"projectId": "acme", "datasetId": "staging_analytics", "tableId": table.name},
        "schema": {"fields": [column.api_repr for column in table.columns]},
    }
    if table.description is not None:
        representation["description"] = table.description
    if table.partitioning is not None:
        representation["timePartitioning"] = {
            "type": table.partitioning.granularity.value,
            "field": table.partitioning.column,
        }
    if len(table.clustering) > 0:
        representation["clustering"] = {"fields": list(table.clustering)}
    return representation


class LiveTables(RecordingClient):
    def __init__(self, resources: dict[str, dict[str, Any]]) -> None:
        super().__init__()
        self.resources = resources

    @override
    def get_table(self, table: Any, *args: Any, **kwargs: Any) -> bigquery.Table:
        if table not in self.resources:
            raise NotFound(table)
        return bigquery.Table.from_api_repr(self.resources[table])


def check(*tables: Table) -> DriftCheck:
    resources = {f"acme.staging_analytics.{table.name}": resource(table) for table in tables}
    return DriftCheck(LiveTables(resources), ENVIRONMENT, [ANALYTICS])


def test_tables_as_declared_have_no_drift() -> None:
    assert check(EVENTS, USERS).run() == []


def test_a_missing_table_is_one_drift() -> None:
    assert check(EVENTS).run() == [Drift(table="acme.staging_analytics.users", kind=DriftKind.TABLE_MISSING)]


def test_column_drift_is_found_at_every_depth() -> None:
    address = Column(
        name="address",
        type=ColumnType.STRUCT,
        fields=(
            Column(name="city", type=ColumnType.STRING, description="town"),
            Column(name="country", type=ColumnType.STRING),
        ),
    )
    live = EVENTS.model_copy(
        update={
            "columns": (
                Column(name="ID", type=ColumnType.STRING, default="GENERATE_UUID()"),
                address,
                Column(name="hotfix", type=ColumnType.INT64),
            ),
            "partitioning": None,
            "clustering": (),
        }
    )

    drifts = check(live, USERS).run()

    assert [(drift.kind, drift.column, drift.declared, drift.found) for drift in drifts] == [
        (DriftKind.COLUMN_MODE, "id", "REQUIRED", "NULLABLE"),
        (DriftKind.COLUMN_DEFAULT, "id", None, "GENERATE_UUID()"),
        (DriftKind.COLUMN_MISSING, "created_at", "TIMESTAMP", None),
        (DriftKind.COLUMN_DESCRIPTION, "address.city", None, "town"),
        (DriftKind.COLUMN_MISSING, "address.zip", "STRING", None),
        (DriftKind.COLUMN_NOT_DECLARED, "address.country", None, "STRING"),
        (DriftKind.COLUMN_NOT_DECLARED, "hotfix", None, "INT64"),
        (DriftKind.PARTITIONING, None, "created_at by DAY", None),
        (DriftKind.CLUSTERING, None, "id", None),
    ]


def test_table_drift_names_both_sides() -> None:
    live = EVENTS.model_copy(
        update={
            "description": None,
            "partitioning": TimePartitioning(column="created_at", granularity=Granularity.HOUR),
            "clustering": ("created_at",),
        }
    )

    drifts = check(live, USERS).run()

    assert [str(drift) for drift in drifts] == [
        f"{EVENTS_ID}: table_description, declared one row per event, found None",
        f"{EVENTS_ID}: partitioning, declared created_at by DAY, found created_at by HOUR",
        f"{EVENTS_ID}: clustering, declared id, found created_at",
    ]


def test_known_drift_is_accepted_and_gone_drift_is_not() -> None:
    hotfix = Drift(table=EVENTS_ID, kind=DriftKind.COLUMN_NOT_DECLARED, column="hotfix", found="INT64")
    gone = Drift(table=EVENTS_ID, kind=DriftKind.COLUMN_NOT_DECLARED, column="old", found="STRING")
    live = EVENTS.model_copy(update={"columns": (*EVENTS.columns, Column(name="hotfix", type=ColumnType.INT64))})

    check(live, USERS).raise_on_unknown([hotfix])
    with pytest.raises(DriftError) as failed:
        check(live, USERS).raise_on_unknown([hotfix, gone])

    assert failed.value.unknown == []
    assert failed.value.gone == [gone]


def test_unknown_drift_fails_naming_it() -> None:
    with pytest.raises(DriftError, match=r"unknown drift: acme\.staging_analytics\.users: table_missing"):
        check(EVENTS).raise_on_unknown([])
