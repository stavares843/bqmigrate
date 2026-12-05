"""Where a migration runs: one environment's copy of the declared datasets, in one project.

Environments share one set of specs and revisions, and tell their datasets apart by a prefix on
the dataset name: `staging_analytics` and `analytics` are two environments' copies of the dataset
`analytics`. Every table a revision touches is addressed through the environment, so a revision
written once runs against each copy.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from bqmigrate.spec import Dataset, Table


class TableAddress(BaseModel):
    """One table's address. It may name a table no spec declares, such as a dropped one or a snapshot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    project: str = Field(min_length=1)
    dataset: str = Field(min_length=1)
    name: str = Field(min_length=1)

    @property
    def qualified(self) -> str:
        """`project.dataset.table`, as the BigQuery client takes a table id."""
        return f"{self.project}.{self.dataset}.{self.name}"

    @property
    def sql(self) -> str:
        """The table id backtick-quoted for a statement."""
        return f"`{self.qualified}`"


class DatasetAddress(BaseModel):
    """One environment's copy of a dataset."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    project: str = Field(min_length=1)
    name: str = Field(min_length=1)

    @property
    def qualified(self) -> str:
        """`project.dataset`, as the BigQuery client takes a dataset id."""
        return f"{self.project}.{self.name}"

    def table(self, table: Table | str) -> TableAddress:
        """The address of `table` in this dataset, by its spec or by name."""
        name = table if isinstance(table, str) else table.name
        return TableAddress(project=self.project, dataset=self.name, name=name)


class Environment(BaseModel):
    """One environment: the project its datasets live in, the prefix they carry, and where jobs run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    project: str = Field(min_length=1)
    # Prepended to every dataset name; empty for an environment whose datasets carry none.
    dataset_prefix: str = Field(default="", pattern=re.compile(r"^[A-Za-z0-9_]*$"))
    location: str = Field(default="US", min_length=1)

    def dataset(self, dataset: Dataset | str) -> DatasetAddress:
        """The environment's copy of `dataset`, by its spec or by its unprefixed name."""
        name = dataset if isinstance(dataset, str) else dataset.name
        return DatasetAddress(project=self.project, name=f"{self.dataset_prefix}{name}")
