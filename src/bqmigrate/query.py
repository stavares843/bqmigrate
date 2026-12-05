"""A statement and its parameters, carried together so neither drifts from the other."""

from __future__ import annotations

from typing import NamedTuple

from google.cloud import bigquery


class ParameterizedQuery(NamedTuple):
    """A statement and the parameters it binds. Identifiers are written into `sql`; values bind."""

    sql: str
    parameters: list[bigquery.ScalarQueryParameter]

    @property
    def job_config(self) -> bigquery.QueryJobConfig:
        """A job configuration binding the parameters, which the client merges over its default."""
        return bigquery.QueryJobConfig(query_parameters=self.parameters)
