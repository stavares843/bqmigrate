"""A BigQuery client that records what it is asked and answers from canned data, without a network."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from google.api_core.exceptions import NotFound
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class RecordingClient(bigquery.Client):
    def __init__(self, *, tables: set[str] | None = None, rows: Sequence[Mapping[str, object]] | None = None) -> None:
        super().__init__(project="test-project", credentials=AnonymousCredentials(), location="EU")
        self.tables = set() if tables is None else tables
        self.rows: Sequence[Mapping[str, object]] = [] if rows is None else rows
        self.queries: list[tuple[str, bigquery.QueryJobConfig | None]] = []
        self.created: list[bigquery.Table] = []
        self.created_datasets: list[bigquery.Dataset] = []

    @override
    def get_table(self, table: Any, *args: Any, **kwargs: Any) -> bigquery.Table:
        table_id = str(table)
        if table_id not in self.tables:
            raise NotFound(table_id)
        return bigquery.Table(table_id)

    @override
    def create_dataset(self, dataset: Any, *args: Any, **kwargs: Any) -> bigquery.Dataset:
        self.created_datasets.append(dataset)
        return dataset

    @override
    def create_table(self, table: Any, *args: Any, **kwargs: Any) -> bigquery.Table:
        self.created.append(table)
        return table

    @override
    def query_and_wait(self, query: str, *args: Any, job_config: Any = None, **kwargs: Any) -> Any:
        self.queries.append((query, job_config))
        return self.rows
