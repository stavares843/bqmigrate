import pytest

from bqmigrate import ops
from bqmigrate.ddl import column_definition, sql_string
from bqmigrate.environment import TableRef
from bqmigrate.spec import Column, Granularity, Table, TimePartitioning
from bqmigrate.types import ColumnType, Mode

REF = TableRef(project="acme", dataset="analytics", name="events")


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

    assert ops.create_table(REF, table) == (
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

    assert expected in ops.create_table(REF, table)


def test_ingestion_time_partitioning_truncates_the_pseudo_column() -> None:
    table = Table(name="t", columns=(Column(name="id", type=ColumnType.STRING),), partitioning=TimePartitioning())

    assert "PARTITION BY TIMESTAMP_TRUNC(_PARTITIONTIME, DAY)" in ops.create_table(REF, table)


def test_add_column_is_rerunnable() -> None:
    column = Column(name="country", type=ColumnType.STRING)

    assert (
        ops.add_column(REF, column) == "ALTER TABLE `acme.analytics.events` ADD COLUMN IF NOT EXISTS `country` STRING"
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
    with pytest.raises(ValueError, match="cannot be added as REQUIRED"):
        ops.add_column(REF, column)


def test_adding_a_missing_column_is_refused() -> None:
    with pytest.raises(ValueError, match="no such column to add"):
        ops.add_column(REF, None)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (ColumnType.INT64, ColumnType.NUMERIC),
        (ColumnType.INT64, ColumnType.FLOAT64),
        (ColumnType.NUMERIC, ColumnType.BIGNUMERIC),
    ],
)
def test_a_widening_runs_in_place(current: ColumnType, target: ColumnType) -> None:
    statement = ops.widen_type(REF, "amount", current=current, target=target)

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
    with pytest.raises(ValueError, match="rebuild the table instead"):
        ops.widen_type(REF, "amount", current=current, target=target)


def test_the_other_statements_are_rerunnable_or_idempotent() -> None:
    assert ops.drop_column(REF, "old") == "ALTER TABLE `acme.analytics.events` DROP COLUMN IF EXISTS `old`"
    assert ops.rename_column(REF, "a", "b").endswith("RENAME COLUMN IF EXISTS `a` TO `b`")
    assert ops.drop_not_null(REF, "id").endswith("ALTER COLUMN `id` DROP NOT NULL")
    assert ops.set_default(REF, "active", "FALSE").endswith("ALTER COLUMN `active` SET DEFAULT FALSE")
    assert ops.drop_default(REF, "active").endswith("ALTER COLUMN `active` DROP DEFAULT")
    assert ops.set_column_description(REF, "id", "key").endswith('SET OPTIONS(description="key")')
    assert ops.set_table_description(REF, "events").endswith('SET OPTIONS(description="events")')
    assert ops.drop_table(REF) == "DROP TABLE IF EXISTS `acme.analytics.events`"


def test_a_windows_line_break_is_escaped_too() -> None:
    assert sql_string("a\r\nb") == '"a\\r\\nb"'
