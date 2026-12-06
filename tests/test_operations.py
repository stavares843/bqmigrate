import pytest

from bqmigrate import operations
from bqmigrate.ddl import column_definition, create_table_as, sql_string
from bqmigrate.environment import TableAddress
from bqmigrate.errors import NotInPlaceError, UndeclaredColumnError
from bqmigrate.spec import Column, Granularity, Table, TimePartitioning
from bqmigrate.types import ColumnType, Mode

ADDRESS = TableAddress(project="acme", dataset="analytics", name="events")


def test_a_string_literal_escapes_quotes_backslashes_and_newlines() -> None:
    assert sql_string('say "hi"\\\nbye') == '"say \\"hi\\"\\\\\\nbye"'


def test_a_column_definition_carries_mode_default_and_description() -> None:
    column = Column(name="active", type=ColumnType.BOOL, mode=Mode.REQUIRED, default="FALSE", description="still live")

    assert column_definition(column) == '`active` BOOL NOT NULL DEFAULT FALSE OPTIONS(description="still live")'


def test_a_repeated_struct_is_an_array_of_struct() -> None:
    column = Column(
        name="items",
        type=ColumnType.STRUCT,
        mode=Mode.REPEATED,
        fields=(
            Column(name="sku", type=ColumnType.STRING, mode=Mode.REQUIRED),
            Column(name="qty", type=ColumnType.INT64),
        ),
    )

    assert column_definition(column) == "`items` ARRAY<STRUCT<`sku` STRING NOT NULL, `qty` INT64>>"


def test_create_table_renders_partitioning_clustering_and_description() -> None:
    table = Table(
        name="events",
        description="one row per event",
        columns=(
            Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),
            Column(name="created_at", type=ColumnType.TIMESTAMP),
        ),
        partitioning=TimePartitioning(column="created_at", granularity=Granularity.HOUR),
        clustering=("id",),
    )

    assert operations.create_table(ADDRESS, table) == (
        "CREATE TABLE IF NOT EXISTS `acme.analytics.events` (\n"
        "  `id` STRING NOT NULL,\n"
        "  `created_at` TIMESTAMP\n"
        ")\n"
        "PARTITION BY TIMESTAMP_TRUNC(`created_at`, HOUR)\n"
        "CLUSTER BY `id`\n"
        'OPTIONS(description="one row per event")'
    )


@pytest.mark.parametrize(
    ("column_type", "granularity", "expected"),
    [
        (ColumnType.DATE, Granularity.DAY, "PARTITION BY `day`"),
        (ColumnType.DATE, Granularity.MONTH, "PARTITION BY DATE_TRUNC(`day`, MONTH)"),
        (ColumnType.DATETIME, Granularity.DAY, "PARTITION BY DATETIME_TRUNC(`day`, DAY)"),
    ],
)
def test_partitioning_uses_the_function_for_the_column_type(
    column_type: ColumnType, granularity: Granularity, expected: str
) -> None:
    table = Table(
        name="t",
        columns=(Column(name="day", type=column_type),),
        partitioning=TimePartitioning(column="day", granularity=granularity),
    )

    assert expected in operations.create_table(ADDRESS, table)


def test_ingestion_time_partitioning_truncates_the_pseudo_column() -> None:
    table = Table(name="t", columns=(Column(name="id", type=ColumnType.STRING),), partitioning=TimePartitioning())

    assert "PARTITION BY TIMESTAMP_TRUNC(_PARTITIONTIME, DAY)" in operations.create_table(ADDRESS, table)


def test_add_column_is_rerunnable() -> None:
    column = Column(name="country", type=ColumnType.STRING)

    assert (
        operations.add_column(ADDRESS, column=column)
        == "ALTER TABLE `acme.analytics.events` ADD COLUMN IF NOT EXISTS `country` STRING"
    )


@pytest.mark.parametrize(
    "column",
    [
        Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),
        Column(
            name="address",
            type=ColumnType.STRUCT,
            fields=(Column(name="zip", type=ColumnType.STRING, mode=Mode.REQUIRED),),
        ),
    ],
)
def test_a_required_column_cannot_be_added_in_place(column: Column) -> None:
    with pytest.raises(NotInPlaceError, match="cannot be added as REQUIRED"):
        operations.add_column(ADDRESS, column=column)


def test_adding_a_missing_column_is_refused() -> None:
    with pytest.raises(UndeclaredColumnError, match="no such column to add"):
        operations.add_column(ADDRESS, column=None)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (ColumnType.INT64, ColumnType.NUMERIC),
        (ColumnType.INT64, ColumnType.FLOAT64),
        (ColumnType.NUMERIC, ColumnType.BIGNUMERIC),
    ],
)
def test_a_widening_runs_in_place(current: ColumnType, target: ColumnType) -> None:
    statement = operations.widen_type(ADDRESS, name="amount", current=current, target=target)

    assert statement.endswith(f"ALTER COLUMN `amount` SET DATA TYPE {target.value}")


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (ColumnType.FLOAT64, ColumnType.INT64),
        (ColumnType.STRING, ColumnType.INT64),
        (ColumnType.INT64, ColumnType.STRING),
    ],
)
def test_anything_else_is_a_rebuild(current: ColumnType, target: ColumnType) -> None:
    with pytest.raises(NotInPlaceError, match="rebuild the table instead"):
        operations.widen_type(ADDRESS, name="amount", current=current, target=target)


def test_the_other_statements_are_rerunnable_or_idempotent() -> None:
    assert (
        operations.drop_column(ADDRESS, name="old") == "ALTER TABLE `acme.analytics.events` DROP COLUMN IF EXISTS `old`"
    )
    assert operations.rename_column(ADDRESS, old="a", new="b") == (
        "IF EXISTS (SELECT 1 FROM `acme.analytics`.INFORMATION_SCHEMA.COLUMNS "
        'WHERE table_name = "events" AND column_name = "a") THEN\n'
        "  ALTER TABLE `acme.analytics.events` RENAME COLUMN `a` TO `b`;\nEND IF"
    )
    assert "AND is_nullable = 'NO') THEN\n  ALTER TABLE `acme.analytics.events` ALTER COLUMN `id` DROP NOT NULL;" in (
        operations.drop_not_null(ADDRESS, name="id")
    )
    assert operations.set_default(ADDRESS, name="active", expression="FALSE").endswith(
        "ALTER COLUMN `active` SET DEFAULT FALSE"
    )
    assert operations.drop_default(ADDRESS, name="active").endswith("ALTER COLUMN `active` DROP DEFAULT")
    assert operations.set_column_description(ADDRESS, name="id", description="key").endswith(
        'SET OPTIONS(description="key")'
    )
    assert operations.set_table_description(ADDRESS, description="events").endswith('SET OPTIONS(description="events")')
    assert operations.drop_table(ADDRESS) == "DROP TABLE IF EXISTS `acme.analytics.events`"


def test_a_windows_line_break_is_escaped_too() -> None:
    assert sql_string("a\r\nb") == '"a\\r\\nb"'


def test_create_table_as_replaces_the_table_with_the_rows_selected() -> None:
    table = Table(
        name="events", columns=(Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),), clustering=("id",)
    )

    assert create_table_as(ADDRESS, table, "SELECT `id` FROM source") == (
        "CREATE OR REPLACE TABLE `acme.analytics.events` (\n"
        "  `id` STRING NOT NULL\n"
        ")\n"
        "CLUSTER BY `id`\n"
        "AS\n"
        "SELECT `id` FROM source"
    )


@pytest.mark.parametrize(
    ("current", "target"), [(ColumnType.INT64, ColumnType.NUMERIC), (ColumnType.NUMERIC, ColumnType.FLOAT64)]
)
def test_a_widening_bigquery_makes_is_in_place(current: ColumnType, target: ColumnType) -> None:
    assert operations.widens_in_place(current, target)


@pytest.mark.parametrize(
    ("current", "target"), [(ColumnType.FLOAT64, ColumnType.INT64), (ColumnType.STRING, ColumnType.BYTES)]
)
def test_a_narrowing_or_a_cast_is_not_in_place(current: ColumnType, target: ColumnType) -> None:
    assert not operations.widens_in_place(current, target)
