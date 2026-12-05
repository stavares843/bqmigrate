"""A BigQuery client that records what it is asked and answers from canned data, without a network."""

from __future__ import annotations

from typing import Any, override

from google.api_core.exceptions import NotFound
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery


class RecordingClient(bigquery.Client):
    def __init__(self, *, tables: set[str] | None = None, rows: list[dict[str, object]] | None = None) -> None:
        super().__init__(project="test-project", credentials=AnonymousCredentials())
        self.tables = set() if tables is None else tables
        self.rows = [] if rows is None else rows
        self.queries: list[tuple[str, bigquery.QueryJobConfig | None]] = []
        self.created: list[bigquery.Table] = []

    @override
    def get_table(self, table: Any, *args: Any, **kwargs: Any) -> bigquery.Table:
        table_id = str(table)
        if table_id not in self.tables:
            raise NotFound(table_id)
        return bigquery.Table(table_id)

    @override
    def create_table(self, table: Any, *args: Any, **kwargs: Any) -> bigquery.Table:
        self.created.append(table)
        return table

    @override
    def query_and_wait(self, query: str, *args: Any, job_config: Any = None, **kwargs: Any) -> Any:
        self.queries.append((query, job_config))
        return self.rows
