import pytest

from bqmigrate.types import ColumnType


@pytest.mark.parametrize(
    ("spelling", "expected"),
    [
        ("INTEGER", ColumnType.INT64),
        ("int64", ColumnType.INT64),
        ("FLOAT", ColumnType.FLOAT64),
        ("BOOLEAN", ColumnType.BOOL),
        ("RECORD", ColumnType.STRUCT),
        ("DECIMAL", ColumnType.NUMERIC),
        ("BIGDECIMAL", ColumnType.BIGNUMERIC),
        ("Timestamp", ColumnType.TIMESTAMP),
    ],
)
def test_parse_reads_both_spellings(spelling: str, expected: ColumnType) -> None:
    assert ColumnType.parse(spelling) is expected


@pytest.mark.parametrize("spelling", ["ARRAY", "RANGE", "VARCHAR", ""])
def test_parse_refuses_what_a_column_cannot_declare(spelling: str) -> None:
    with pytest.raises(ValueError, match="is not a valid ColumnType"):
        ColumnType.parse(spelling)
