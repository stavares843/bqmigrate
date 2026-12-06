import pytest

from bqmigrate.drift import Drift, DriftKind
from bqmigrate.environment import Environment
from bqmigrate.plan import Planner, Way
from bqmigrate.spec import Column, Dataset, Table
from bqmigrate.types import ColumnType, Mode

ENVIRONMENT = Environment(name="staging", project="acme", dataset_prefix="staging_")
EVENTS = Table(
    name="events",
    columns=(
        Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),
        Column(name="country", type=ColumnType.STRING),
        Column(
            name="address",
            type=ColumnType.STRUCT,
            fields=(
                Column(name="city", type=ColumnType.STRING),
                Column(name="zip", type=ColumnType.STRING, mode=Mode.REQUIRED),
            ),
        ),
    ),
)
PLANNER = Planner(ENVIRONMENT, [Dataset(name="analytics", tables=(EVENTS,))])
TABLE = "acme.staging_analytics.events"


def drift(kind: DriftKind, column: str | None = None, declared: str | None = None, found: str | None = None) -> Drift:
    return Drift(table=TABLE, kind=kind, column=column, declared=declared, found=found)


@pytest.mark.parametrize(
    ("found", "way", "operation"),
    [
        (drift(DriftKind.TABLE_MISSING), Way.IN_PLACE, "create_table"),
        (drift(DriftKind.TABLE_DESCRIPTION, declared="events"), Way.IN_PLACE, "set_table_description"),
        (drift(DriftKind.PARTITIONING, declared="created_at by DAY"), Way.REBUILD, None),
        (drift(DriftKind.CLUSTERING, declared="id"), Way.SCHEMA_UPDATE, None),
        (drift(DriftKind.COLUMN_MISSING, "country", "STRING"), Way.IN_PLACE, "add_column"),
        (drift(DriftKind.COLUMN_MISSING, "id", "STRING"), Way.REBUILD, None),
        (drift(DriftKind.COLUMN_MISSING, "address.city", "STRING"), Way.SCHEMA_UPDATE, None),
        (drift(DriftKind.COLUMN_MISSING, "address.zip", "STRING"), Way.REBUILD, None),
        (drift(DriftKind.COLUMN_NOT_DECLARED, "hotfix", found="INT64"), Way.IN_PLACE, "drop_column"),
        (drift(DriftKind.COLUMN_NOT_DECLARED, "address.street", found="STRING"), Way.REBUILD, None),
        (drift(DriftKind.COLUMN_TYPE, "country", "NUMERIC", "INT64"), Way.IN_PLACE, "widen_type"),
        (drift(DriftKind.COLUMN_TYPE, "country", "STRING", "INT64"), Way.REBUILD, None),
        (drift(DriftKind.COLUMN_TYPE, "address.city", "NUMERIC", "INT64"), Way.REBUILD, None),
        (drift(DriftKind.COLUMN_MODE, "country", "NULLABLE", "REQUIRED"), Way.IN_PLACE, "drop_not_null"),
        (drift(DriftKind.COLUMN_MODE, "address.city", "NULLABLE", "REQUIRED"), Way.SCHEMA_UPDATE, None),
        (drift(DriftKind.COLUMN_MODE, "id", "REQUIRED", "NULLABLE"), Way.REBUILD, None),
        (drift(DriftKind.COLUMN_DEFAULT, "country", "'XX'"), Way.IN_PLACE, "set_default"),
        (drift(DriftKind.COLUMN_DEFAULT, "country", found="'XX'"), Way.IN_PLACE, "drop_default"),
        (drift(DriftKind.COLUMN_DESCRIPTION, "country", "where"), Way.IN_PLACE, "set_column_description"),
        (drift(DriftKind.COLUMN_DESCRIPTION, "address.city", "town"), Way.SCHEMA_UPDATE, None),
    ],
)
def test_each_drift_is_planned_the_way_bigquery_can_make_it(found: Drift, way: Way, operation: str | None) -> None:
    [change] = PLANNER.plan([found])

    assert (change.way, change.operation) == (way, operation)


def test_a_change_reads_as_its_drift_and_how_to_make_it() -> None:
    [change] = PLANNER.plan([drift(DriftKind.COLUMN_NOT_DECLARED, "hotfix", found="INT64")])

    assert str(change) == (
        f"{TABLE}.hotfix: column_not_declared, declared None, found INT64 -> in place with operations.drop_column; "
        "ship it a release after the code stops writing the column"
    )


def test_the_tables_to_rebuild_are_named_once() -> None:
    changes = PLANNER.plan(
        [drift(DriftKind.PARTITIONING), drift(DriftKind.COLUMN_MISSING, "id", "STRING"), drift(DriftKind.TABLE_MISSING)]
    )

    assert Planner.tables_to_rebuild(changes) == [TABLE]


def test_a_drift_on_an_undeclared_table_is_refused() -> None:
    with pytest.raises(KeyError):
        PLANNER.plan([Drift(table="acme.staging_analytics.other", kind=DriftKind.COLUMN_MISSING, column="x")])
