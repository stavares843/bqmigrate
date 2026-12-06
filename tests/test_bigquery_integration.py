"""The statements bqmigrate renders, run against a real BigQuery project.

Set `BQMIGRATE_TEST_PROJECT` to a project the default credentials may create datasets in; without it
these tests are skipped. Each run works in datasets of its own and deletes them afterwards. The upgrade
tests write the ledger with DML, so the project needs billing enabled.
"""

from __future__ import annotations

import os
import uuid
from typing import TYPE_CHECKING, cast

import pytest
from google.api_core.exceptions import BadRequest
from google.cloud import bigquery

from bqmigrate import operations
from bqmigrate.drift import Drift, DriftCheck, DriftKind
from bqmigrate.environment import Environment, TableAddress
from bqmigrate.errors import RevisionEditedError
from bqmigrate.ledger import LEDGER_TABLE
from bqmigrate.rebuild import TableRebuild
from bqmigrate.run import MigrationRun
from bqmigrate.spec import Column, Dataset, Granularity, Table, TimePartitioning
from bqmigrate.types import ColumnType, Mode

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

PROJECT = os.environ.get("BQMIGRATE_TEST_PROJECT")

pytestmark = [
    pytest.mark.skipif(PROJECT is None, reason="BQMIGRATE_TEST_PROJECT is not set"),
    pytest.mark.filterwarnings("ignore:Your application has authenticated using end user credentials"),
]

SEEDED = Table(
    name="events",
    columns=(
        Column(name="id", type=ColumnType.STRING),
        Column(name="country", type=ColumnType.STRING),
        Column(name="created_on", type=ColumnType.DATE),
        Column(name="legacy", type=ColumnType.INT64),
    ),
    clustering=("id",),
)
SEED_ROWS = """
SELECT * FROM UNNEST([
  STRUCT('a' AS id, 'PT' AS country, CURRENT_DATE() AS created_on, 1 AS legacy),
  STRUCT('b', NULL, CURRENT_DATE(), 2),
  STRUCT('c', 'ES', DATE_SUB(CURRENT_DATE(), INTERVAL 1 DAY), NULL)
])"""


@pytest.fixture(scope="module")
def client() -> bigquery.Client:
    return bigquery.Client(project=PROJECT, location="US")


@pytest.fixture
def environment(client: bigquery.Client) -> Generator[Environment, None, None]:
    prefix = f"bqmigrate_it_{uuid.uuid4().hex[:8]}_"
    environment = Environment(name="integration", project=client.project, dataset_prefix=prefix, location="US")
    dataset = bigquery.Dataset(environment.dataset("analytics").qualified)
    dataset.location = "US"
    client.create_dataset(dataset)
    yield environment
    client.delete_dataset(dataset.reference, delete_contents=True, not_found_ok=True)
    client.delete_dataset(environment.dataset("migrations").qualified, delete_contents=True, not_found_ok=True)


def seed(client: bigquery.Client, address: TableAddress) -> None:
    client.query_and_wait(operations.create_table(address, SEEDED).replace("IF NOT EXISTS ", "") + f"\nAS{SEED_ROWS}")


def drift(client: bigquery.Client, environment: Environment, table: Table) -> list[Drift]:
    return DriftCheck(client, environment, [Dataset(name="analytics", tables=(table,))]).run()


def test_each_in_place_operation_leaves_the_table_as_its_spec(
    client: bigquery.Client, environment: Environment
) -> None:
    created = Table(
        name="orders",
        columns=(
            Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),
            Column(name="amount", type=ColumnType.INT64),
            Column(name="old_note", type=ColumnType.STRING),
            Column(name="obsolete", type=ColumnType.BOOL),
        ),
    )
    final = Table(
        name="orders",
        description="one row per order",
        columns=(
            Column(name="id", type=ColumnType.STRING, description="order id"),
            Column(name="amount", type=ColumnType.NUMERIC),
            Column(name="note", type=ColumnType.STRING, default="'none'"),
            Column(name="paid", type=ColumnType.BOOL),
        ),
    )
    orders = environment.dataset("analytics").table(created)
    statements = [
        operations.create_table(orders, created),
        operations.add_column(orders, column=final.column("paid")),
        operations.rename_column(orders, old="old_note", new="note"),
        operations.widen_type(orders, name="amount", current=ColumnType.INT64, target=ColumnType.NUMERIC),
        operations.drop_not_null(orders, name="id"),
        operations.set_default(orders, name="note", expression="'none'"),
        operations.set_column_description(orders, name="id", description="order id"),
        operations.set_table_description(orders, description="one row per order"),
        operations.drop_column(orders, name="obsolete"),
    ]

    for statement in statements:
        client.query_and_wait(statement)
    for statement in statements[1:]:
        client.query_and_wait(statement)

    assert drift(client, environment, final) == []


def test_drift_finds_a_missing_table_and_an_undeclared_column(
    client: bigquery.Client, environment: Environment
) -> None:
    events = environment.dataset("analytics").table(SEEDED)
    seed(client, events)
    declared = SEEDED.model_copy(update={"columns": SEEDED.columns[:3]})
    missing = Table(name="users", columns=(Column(name="id", type=ColumnType.STRING),))

    found = DriftCheck(client, environment, [Dataset(name="analytics", tables=(declared, missing))]).run()

    assert [(entry.kind, entry.column) for entry in found] == [
        (DriftKind.COLUMN_NOT_DECLARED, "legacy"),
        (DriftKind.TABLE_MISSING, None),
    ]


def test_a_rebuild_requires_columns_repartitions_and_reclusters_keeping_every_row(
    client: bigquery.Client, environment: Environment
) -> None:
    events = environment.dataset("analytics").table(SEEDED)
    seed(client, events)
    target = Table(
        name="events",
        description="one row per event",
        columns=(
            Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),
            Column(name="country", type=ColumnType.STRING, mode=Mode.REQUIRED),
            Column(name="created_on", type=ColumnType.DATE),
        ),
        partitioning=TimePartitioning(column="created_on", granularity=Granularity.MONTH),
        clustering=("country",),
    )

    report = TableRebuild(
        client, events, target=target, revision="0002", values={"country": "IFNULL(source.`country`, 'XX')"}
    ).run()

    assert report.row_count == 3
    assert drift(client, environment, target) == []
    rows = cast("list[bigquery.Row]", list(client.query_and_wait(f"SELECT country FROM {events.sql} ORDER BY id")))  # noqa: S608  reads the test's own table
    assert [row["country"] for row in rows] == ["PT", "XX", "ES"]
    assert client.get_table(report.snapshot.qualified).num_rows == 3


def test_a_null_for_a_required_column_fails_the_copy_and_leaves_the_table(
    client: bigquery.Client, environment: Environment
) -> None:
    events = environment.dataset("analytics").table(SEEDED)
    seed(client, events)
    target = SEEDED.model_copy(
        update={
            "columns": (
                SEEDED.columns[0],
                Column(name="country", type=ColumnType.STRING, mode=Mode.REQUIRED),
                *SEEDED.columns[2:],
            )
        }
    )

    with pytest.raises(BadRequest):
        TableRebuild(client, events, target=target, revision="0003").run()

    assert drift(client, environment, SEEDED) == []
    assert client.get_table(events.qualified).num_rows == 3


REVISION = """from alembic.op import execute

from bqmigrate import operations
from bqmigrate.run import MigrationRun
from bqmigrate.spec import Column, Table
from bqmigrate.types import ColumnType, Mode

revision = {revision!r}
down_revision = {down_revision!r}
ORDERS = Table(name="orders", columns=(Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),))


def upgrade() -> None:
    orders = MigrationRun.current().environment.dataset("analytics").table(ORDERS)
    execute({statement})
"""
UPGRADED = Table(
    name="orders",
    columns=(
        Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),
        Column(name="paid", type=ColumnType.BOOL),
    ),
)


def write_revisions(directory: Path) -> None:
    (directory / "env.py").write_text(
        "from bqmigrate.run import MigrationRun\n\nMigrationRun.current().run_migrations()\n"
    )
    versions = directory / "versions"
    versions.mkdir()
    statements = {
        "0001": (None, "operations.create_table(orders, ORDERS)"),
        "0002": ("0001", 'operations.add_column(orders, column=Column(name="paid", type=ColumnType.BOOL))'),
    }
    for revision, (down_revision, statement) in statements.items():
        text = REVISION.format(revision=revision, down_revision=down_revision, statement=statement)
        (versions / f"{revision}_step.py").write_text(text)


def test_upgrade_applies_each_revision_once_and_records_it(
    client: bigquery.Client, environment: Environment, tmp_path: Path
) -> None:
    write_revisions(tmp_path)

    with MigrationRun.open(environment, release="it") as run:
        assert run.pending(tmp_path) == ["0001", "0002"]
        run.upgrade(tmp_path)
        assert run.applied_revisions == ["0001", "0002"]
    with MigrationRun.open(environment, release="it") as rerun:
        assert rerun.pending(tmp_path) == []
        rerun.upgrade(tmp_path)
        assert rerun.applied_revisions == []

    assert drift(client, environment, UPGRADED) == []
    ledger = environment.dataset("migrations").table(LEDGER_TABLE).sql
    query = f"SELECT revision FROM {ledger} WHERE file_sha256 IS NOT NULL ORDER BY revision"  # noqa: S608  reads the test's own table
    rows = cast("list[bigquery.Row]", list(client.query_and_wait(query)))
    assert [row["revision"] for row in rows] == ["0001", "0002"]


def test_upgrade_refuses_a_revision_edited_after_it_applied(environment: Environment, tmp_path: Path) -> None:
    write_revisions(tmp_path)
    with MigrationRun.open(environment) as run:
        run.upgrade(tmp_path)
    first = tmp_path / "versions" / "0001_step.py"
    first.write_text(first.read_text() + "\n# edited\n")

    with MigrationRun.open(environment) as rerun, pytest.raises(RevisionEditedError):
        rerun.upgrade(tmp_path)
