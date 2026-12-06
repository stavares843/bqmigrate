import pytest
from google.cloud import bigquery
from pydantic import ValidationError

from bqmigrate.spec import Column, Dataset, Granularity, Table, TimePartitioning
from bqmigrate.types import ColumnType, Mode


def string_column(name: str) -> Column:
    return Column(name=name, type=ColumnType.STRING)


def address() -> Column:
    return Column(
        name="address",
        type=ColumnType.STRUCT,
        fields=(string_column("city"), Column(name="zip", type=ColumnType.INT64, mode=Mode.REQUIRED)),
    )


def events(**overrides: object) -> Table:
    columns = (
        Column(name="event_id", type=ColumnType.STRING, mode=Mode.REQUIRED),
        Column(name="created_at", type=ColumnType.TIMESTAMP, mode=Mode.REQUIRED),
        Column(name="day", type=ColumnType.DATE),
        Column(name="score", type=ColumnType.FLOAT64),
        Column(name="tags", type=ColumnType.STRING, mode=Mode.REPEATED),
        address(),
    )
    return Table.model_validate({"name": "events", "columns": columns, **overrides})


def test_a_struct_needs_fields() -> None:
    with pytest.raises(ValidationError, match="is a STRUCT with no fields"):
        Column(name="address", type=ColumnType.STRUCT)


def test_only_a_struct_holds_fields() -> None:
    with pytest.raises(ValidationError, match="is a STRING and cannot hold fields"):
        Column(name="city", type=ColumnType.STRING, fields=(string_column("x"),))


def test_nested_names_are_unique_without_case() -> None:
    with pytest.raises(ValidationError, match="fields named more than once: City"):
        Column(name="address", type=ColumnType.STRUCT, fields=(string_column("city"), string_column("City")))


def test_schema_field_round_trips_through_the_client() -> None:
    column = Column(
        name="address",
        type=ColumnType.STRUCT,
        mode=Mode.REPEATED,
        description="where it happened",
        fields=(Column(name="active", type=ColumnType.BOOL, mode=Mode.REQUIRED, default="FALSE"),),
    )

    assert Column.from_schema_field(column.schema_field) == column


def test_a_live_field_in_legacy_spelling_reads_as_the_spec_type() -> None:
    live = bigquery.SchemaField("count", "INTEGER", mode="NULLABLE")

    assert Column.from_schema_field(live) == Column(name="count", type=ColumnType.INT64)


def test_table_columns_are_unique_without_case() -> None:
    with pytest.raises(ValidationError, match="columns named more than once: Event_ID"):
        Table(name="t", columns=(string_column("event_id"), string_column("Event_ID")))


def test_a_table_needs_a_column() -> None:
    with pytest.raises(ValidationError, match="at least 1 item"):
        Table(name="t", columns=())


@pytest.mark.parametrize(
    ("clustering", "problem"),
    [
        (("missing",), "clustering column missing does not exist"),
        (("score",), "cannot cluster on score, a NULLABLE FLOAT64"),
        (("tags",), "cannot cluster on tags, a REPEATED STRING"),
        (("address",), "cannot cluster on address, a NULLABLE STRUCT"),
        (("event_id", "day", "created_at", "score_id", "tags_id"), "clustered on 5 columns, at most 4"),
        (("event_id", "Event_ID"), "clustered on a column more than once: Event_ID"),
    ],
)
def test_clustering_bigquery_refuses_is_refused(clustering: tuple[str, ...], problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        events(clustering=clustering)


@pytest.mark.parametrize(
    ("partitioning", "problem"),
    [
        (TimePartitioning(column="missing"), "partitioning column missing does not exist"),
        (TimePartitioning(column="event_id"), "cannot partition on event_id, a REQUIRED STRING"),
        (TimePartitioning(column="day", granularity=Granularity.HOUR), "cannot partition the DATE column day by HOUR"),
    ],
)
def test_partitioning_bigquery_refuses_is_refused(partitioning: TimePartitioning, problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        events(partitioning=partitioning)


def test_every_problem_is_named_at_once() -> None:
    with pytest.raises(ValidationError, match="clustering column a does not exist; partitioning column b does not"):
        events(clustering=("a",), partitioning=TimePartitioning(column="b"))


def test_a_valid_table_accepts_partitioning_and_clustering_matched_without_case() -> None:
    table = events(
        partitioning=TimePartitioning(column="Created_At", granularity=Granularity.HOUR),
        clustering=("EVENT_ID", "day"),
    )

    assert table.column("Created_At") == table.columns[1]


def test_ingestion_time_partitioning_needs_no_column() -> None:
    assert events(partitioning=TimePartitioning()).partitioning == TimePartitioning()


def test_select_list_quotes_every_column_in_order() -> None:
    table = Table(name="t", columns=(string_column("range"), string_column("timestamp")))

    assert table.select_list == "`range`, `timestamp`"


def test_schema_fields_are_one_per_column() -> None:
    assert [field.name for field in events().schema_fields] == [
        "event_id",
        "created_at",
        "day",
        "score",
        "tags",
        "address",
    ]


def test_a_dataset_names_each_table_once() -> None:
    with pytest.raises(ValidationError, match="tables named more than once: events"):
        Dataset(name="analytics", tables=(events(), events()))


def test_dataset_table_finds_a_table_or_refuses() -> None:
    dataset = Dataset(name="analytics", tables=(events(),))

    assert dataset.table("events").name == "events"
    with pytest.raises(KeyError, match="declares no table sessions"):
        dataset.table("sessions")


@pytest.mark.parametrize(
    ("resource", "expected"),
    [
        ({}, None),
        (
            {"timePartitioning": {"type": "HOUR", "field": "created_at"}},
            TimePartitioning(column="created_at", granularity=Granularity.HOUR),
        ),
        ({"timePartitioning": {"type": "DAY"}}, TimePartitioning()),
    ],
)
def test_a_live_table_reads_as_its_time_partitioning(
    resource: dict[str, object], expected: TimePartitioning | None
) -> None:
    reference = {"tableReference": {"projectId": "p", "datasetId": "d", "tableId": "t"}}

    assert TimePartitioning.from_table(bigquery.Table.from_api_repr(reference | resource)) == expected


def test_partitioning_reads_as_its_column_and_granularity() -> None:
    assert str(TimePartitioning(column="created_at", granularity=Granularity.HOUR)) == "created_at by HOUR"
    assert str(TimePartitioning()) == "ingestion time by DAY"
