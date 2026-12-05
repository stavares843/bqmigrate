"""Column types and modes, each with one spelling.

BigQuery accepts two names for several types (`INTEGER` and `INT64`, `BOOLEAN` and `BOOL`) and reports a
live column in the legacy one whichever created it. A spec names a type once, in its GoogleSQL
spelling, and `ColumnType.parse` reads either spelling, so a spec and a live table compare equal.
"""

from __future__ import annotations

from enum import StrEnum


class ColumnType(StrEnum):
    """A type a column can declare by name, in its GoogleSQL spelling."""

    STRING = "STRING"
    BYTES = "BYTES"
    INT64 = "INT64"
    FLOAT64 = "FLOAT64"
    NUMERIC = "NUMERIC"
    BIGNUMERIC = "BIGNUMERIC"
    BOOL = "BOOL"
    TIMESTAMP = "TIMESTAMP"
    DATE = "DATE"
    TIME = "TIME"
    DATETIME = "DATETIME"
    INTERVAL = "INTERVAL"
    GEOGRAPHY = "GEOGRAPHY"
    JSON = "JSON"
    STRUCT = "STRUCT"

    @classmethod
    def parse(cls, spelling: str) -> ColumnType:
        """The type a name stands for, in either spelling and any case.

        :raises ValueError: the name is not a type a column can declare
        """
        legacy_names = {
            "INTEGER": cls.INT64,
            "FLOAT": cls.FLOAT64,
            "BOOLEAN": cls.BOOL,
            "RECORD": cls.STRUCT,
            "DECIMAL": cls.NUMERIC,
            "BIGDECIMAL": cls.BIGNUMERIC,
        }
        upper = spelling.upper()
        if upper in legacy_names:
            return legacy_names[upper]
        return cls(upper)

    @property
    def is_struct(self) -> bool:
        """Whether a column of this type holds nested columns."""
        return self is ColumnType.STRUCT


class Mode(StrEnum):
    """Whether a column may be null, must hold a value, or holds a list."""

    NULLABLE = "NULLABLE"
    REQUIRED = "REQUIRED"
    REPEATED = "REPEATED"
