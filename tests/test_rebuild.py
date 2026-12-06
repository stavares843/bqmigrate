"""The rebuild against an in-memory BigQuery that runs its statements on table resources."""

from __future__ import annotations

import copy
import re
from typing import TYPE_CHECKING, Any, override

import pytest
from google.api_core.exceptions import BadRequest, NotFound
from google.cloud import bigquery

from bqmigrate.environment import TableAddress
from bqmigrate.errors import RebuildMismatchError, RebuildRefusedError, RebuildSwapError
from bqmigrate.rebuild import TableRebuild
from bqmigrate.spec import Column, Table
from bqmigrate.types import ColumnType, Mode
from tests.fakes import RecordingClient

if TYPE_CHECKING:
    from collections.abc import Mapping

ADDRESS = TableAddress(project="acme", dataset="analytics", name="events")
LIVE = Table(
    name="events",
    columns=(
        Column(name="id", type=ColumnType.STRING),
        Column(name="country", type=ColumnType.STRING),
        Column(name="legacy", type=ColumnType.INT64),
    ),
)
TARGET = Table(
    name="events",
    columns=(
        Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),
        Column(name="country", type=ColumnType.STRING, mode=Mode.REQUIRED),
    ),
    clustering=("country",),
)
COUNTRY = {"country": "IFNULL(source.`country`, @fallback)"}


def resource(address: TableAddress, table: Table, *, rows: int, **extra: object) -> dict[str, object]:
    representation: dict[str, object] = {
        "tableReference": {"projectId": address.project, "datasetId": address.dataset, "tableId": address.name},
        "schema": {"fields": [column.api_repr for column in table.columns]},
        "numRows": str(rows),
        "lastModifiedTime": "1000",
    }
    if len(table.clustering) > 0:
        representation["clustering"] = {"fields": list(table.clustering)}
    return representation | extra


class InMemoryBigQuery(RecordingClient):
    """Runs the rebuild's statements on table resources: a snapshot clones, a CREATE AS builds the spec."""

    def __init__(self, live: Mapping[str, object], *, built: Table, built_rows: int | None = None) -> None:
        super().__init__()
        self.resources: dict[str, dict[str, Any]] = {ADDRESS.qualified: dict(live)}
        self.built = built
        self.built_rows = built_rows
        self.written_during_rebuild = False
        self.rename_fails = False
        self.updated: list[tuple[bigquery.Table, list[str]]] = []

    @override
    def get_table(self, table: Any, *args: Any, **kwargs: Any) -> bigquery.Table:
        if table not in self.resources:
            raise NotFound(table)
        return bigquery.Table.from_api_repr(copy.deepcopy(self.resources[table]))

    @override
    def update_table(self, table: Any, fields: Any, *args: Any, **kwargs: Any) -> bigquery.Table:
        self.updated.append((table, fields))
        return table

    @override
    def query_and_wait(self, query: str, *args: Any, job_config: Any = None, **kwargs: Any) -> Any:
        self.queries.append((query, job_config))
        names = re.findall(r"`([^`]+)`", query)
        if query.startswith("CREATE SNAPSHOT TABLE"):
            self.resources[names[0]] = copy.deepcopy(self.resources[names[1]])
        elif query.startswith("CREATE OR REPLACE TABLE"):
            source_rows = int(self.resources[names[-1]]["numRows"])
            rows = source_rows if self.built_rows is None else self.built_rows
            project, dataset, name = names[0].split(".")
            self.resources[names[0]] = resource(
                TableAddress(project=project, dataset=dataset, name=name), self.built, rows=rows
            )
            if self.written_during_rebuild:
                self.resources[ADDRESS.qualified]["lastModifiedTime"] = "2000"
        elif query.startswith("DROP TABLE"):
            del self.resources[names[0]]
        elif query.startswith("ALTER TABLE") and "RENAME TO" in query:
            if self.rename_fails:
                raise BadRequest("rename refused")
            renamed = self.resources.pop(names[0])
            self.resources[f"{ADDRESS.project}.{ADDRESS.dataset}.{names[1]}"] = renamed
        return self

    total_bytes_processed = 4096

    def statements(self) -> list[str]:
        return [query.split(" `")[0] for query, _ in self.queries]


def rebuild(client: InMemoryBigQuery, values: Mapping[str, str] = COUNTRY) -> TableRebuild:
    fallback = bigquery.ScalarQueryParameter("fallback", "STRING", "XX")
    return TableRebuild(client, ADDRESS, target=TARGET, revision="0007", values=values, parameters=[fallback])


def test_a_rebuild_replaces_the_table_through_a_checked_copy() -> None:
    client = InMemoryBigQuery(resource(ADDRESS, LIVE, rows=3, labels={"team": "data"}), built=TARGET)

    report = rebuild(client).run()

    assert client.statements() == ["CREATE SNAPSHOT TABLE", "CREATE OR REPLACE TABLE", "DROP TABLE", "ALTER TABLE"]
    assert re.fullmatch(r"events__0007_\d{14}", report.snapshot.name)
    assert report.row_count == 3
    assert report.bytes_processed == 4096
    assert set(client.resources) == {ADDRESS.qualified, report.snapshot.qualified}
    rebuilt = client.get_table(ADDRESS.qualified)
    assert rebuilt.schema == TARGET.schema_fields
    updated, fields = client.updated[0]
    assert updated.labels == {"team": "data"}
    assert fields == ["labels", "expires"]


def test_the_copy_reads_each_column_from_its_value_or_its_namesake_in_the_snapshot() -> None:
    client = InMemoryBigQuery(resource(ADDRESS, LIVE, rows=3), built=TARGET)

    query = rebuild(client).select_into_copy(ADDRESS.model_copy(update={"name": "events__snap"}))

    assert "CREATE OR REPLACE TABLE `acme.analytics.events__rebuild_0007`" in query.sql
    assert "  source.`id` AS `id`,\n  IFNULL(source.`country`, @fallback) AS `country`\n" in query.sql
    assert query.sql.endswith("FROM `acme.analytics.events__snap` AS source")
    assert "legacy" not in query.sql
    assert [parameter.name for parameter in query.parameters] == ["fallback"]


def test_the_preflight_names_every_reason_and_writes_nothing() -> None:
    tagged = {"name": "zip", "type": "STRING", "policyTags": {"names": ["projects/p/taxonomies/1/policyTags/2"]}}
    live = resource(ADDRESS, LIVE, rows=3, streamingBuffer={"estimatedRows": "1"})
    live["schema"] = {"fields": [LIVE.columns[0].api_repr, {"name": "home", "type": "RECORD", "fields": [tagged]}]}
    client = InMemoryBigQuery(live, built=TARGET)

    with pytest.raises(RebuildRefusedError) as refused:
        rebuild(client, values={"region": "'EU'"}).run()

    assert refused.value.reasons == [
        "country is new; give it a value",
        "a value is given for region, which the spec does not declare",
        "it has a streaming buffer; rebuild it once nothing has streamed in for 90 minutes",
        "home.zip declares policyTags, which the copy would not",
    ]
    assert client.queries == []


@pytest.mark.parametrize(
    ("attribute", "expected"),
    [
        ({"encryptionConfiguration": {"kmsKeyName": "key"}}, "customer-managed key"),
        ({"rangePartitioning": {"field": "id", "range": {"start": "0", "end": "9", "interval": "1"}}}, "range"),
        ({"timePartitioning": {"type": "DAY"}}, "ingestion time"),
        ({"timePartitioning": {"type": "DAY", "field": "day", "expirationMs": "1000"}}, "partitions expire"),
        ({"requirePartitionFilter": True}, "partition filter"),
        ({"defaultCollation": "und:ci"}, "default collation"),
        ({"tableConstraints": {"primaryKey": {"columns": ["id"]}}}, "primary or foreign keys"),
    ],
)
def test_a_table_attribute_the_copy_would_lose_is_refused(attribute: dict[str, object], expected: str) -> None:
    client = InMemoryBigQuery(resource(ADDRESS, LIVE, rows=3, **attribute), built=TARGET)

    with pytest.raises(RebuildRefusedError, match=expected):
        rebuild(client).run()

    assert client.queries == []


def test_a_revision_id_that_cannot_name_a_table_is_refused() -> None:
    client = InMemoryBigQuery(resource(ADDRESS, LIVE, rows=3), built=TARGET)

    with pytest.raises(RebuildRefusedError, match="revision id 'add-country'"):
        TableRebuild(client, ADDRESS, target=TARGET, revision="add-country", values=COUNTRY).run()


def test_a_copy_that_differs_from_the_spec_leaves_the_table_alone() -> None:
    client = InMemoryBigQuery(resource(ADDRESS, LIVE, rows=3), built=LIVE, built_rows=2)

    with pytest.raises(RebuildMismatchError) as mismatch:
        rebuild(client).run()

    copy = "acme.analytics.events__rebuild_0007"
    assert mismatch.value.differences[:2] == [
        f"{copy}.id: column_mode, declared REQUIRED, found NULLABLE",
        f"{copy}.country: column_mode, declared REQUIRED, found NULLABLE",
    ]
    assert mismatch.value.differences[-1].startswith("it holds 2 rows, and the snapshot acme.analytics.events__0007_")
    assert "DROP TABLE" not in client.statements()


def test_a_copy_with_the_spec_columns_in_another_order_leaves_the_table_alone() -> None:
    reordered = TARGET.model_copy(update={"columns": tuple(reversed(TARGET.columns))})
    client = InMemoryBigQuery(resource(ADDRESS, LIVE, rows=3), built=reordered)

    with pytest.raises(RebuildMismatchError) as mismatch:
        rebuild(client).run()

    assert mismatch.value.differences == ["its columns are in the order country, id, not the spec's"]
    assert "DROP TABLE" not in client.statements()
    assert ADDRESS.qualified in client.resources


def test_a_table_written_during_the_rebuild_is_not_dropped() -> None:
    client = InMemoryBigQuery(resource(ADDRESS, LIVE, rows=3), built=TARGET)
    client.written_during_rebuild = True

    with pytest.raises(RebuildRefusedError, match="written during the rebuild"):
        rebuild(client).run()

    assert "DROP TABLE" not in client.statements()


def test_a_failed_rename_says_how_to_finish_and_where_the_rows_are() -> None:
    client = InMemoryBigQuery(resource(ADDRESS, LIVE, rows=3), built=TARGET)
    client.rename_fails = True

    with pytest.raises(RebuildSwapError) as failed:
        rebuild(client).run()

    message = str(failed.value)
    assert "ALTER TABLE `acme.analytics.events__rebuild_0007` RENAME TO `events`" in message
    assert failed.value.snapshot in message
