"""Stand-ins for BigQuery and for a project's files, so tests run without a network."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from google.api_core.exceptions import NotFound
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery

from bqmigrate.config import ProjectConfig

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from bqmigrate.environment import TableAddress
    from bqmigrate.spec import Table


def bound_values(job_config: bigquery.QueryJobConfig | None) -> dict[str, object]:
    """The values a query bound, by parameter name."""
    assert job_config is not None
    values: dict[str, object] = {}
    for param in job_config.query_parameters:
        assert isinstance(param, bigquery.ScalarQueryParameter)
        values[str(param.name)] = param.value
    return values


def write_project(directory: Path, module: str, specs: str, *, attribute: str = "DATASETS") -> Path:
    """A project in `directory`: the specs module `module` holding `specs`, and a `bqmigrate.toml` naming
    `module:attribute`, with a staging and a production environment. Returns the config's path.
    """
    (directory / f"{module}.py").write_text(specs)
    path = directory / ProjectConfig.FILE_NAME
    path.write_text(
        f'revisions = "migrations"\ndatasets = "{module}:{attribute}"\n\n'
        '[environments.staging]\nproject = "acme"\ndataset_prefix = "staging_"\nknown_drift = "drift/staging.json"\n\n'
        '[environments.production]\nproject = "acme-prod"\n'
    )
    return path


def write_revision(directory: Path, revision: str, down_revision: str | None, body: str = "pass") -> Path:
    """An Alembic revision file in `directory`'s `versions/`, whose upgrade runs `body`."""
    path = directory / "versions" / f"{revision}_step.py"
    path.parent.mkdir(exist_ok=True)
    down = "None" if down_revision is None else repr(down_revision)
    path.write_text(f"revision = {revision!r}\ndown_revision = {down}\n\ndef upgrade():\n    {body}\n")
    return path


def table_resource(address: TableAddress, table: Table, **extra: object) -> dict[str, object]:
    """The API resource of a live table shaped as `table` declares, with `extra` keys on top."""
    representation: dict[str, object] = {
        "tableReference": {"projectId": address.project, "datasetId": address.dataset, "tableId": address.name},
        "schema": {"fields": [column.api_repr for column in table.columns]},
    }
    if table.description is not None:
        representation["description"] = table.description
    if table.partitioning is not None:
        representation["timePartitioning"] = {
            "type": table.partitioning.granularity.value,
            "field": table.partitioning.column,
        }
    if len(table.clustering) > 0:
        representation["clustering"] = {"fields": list(table.clustering)}
    return representation | extra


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


class LiveTables(RecordingClient):
    """A client whose tables are the given API resources, by qualified id."""

    def __init__(self, resources: Mapping[str, Mapping[str, object]]) -> None:
        super().__init__()
        self.resources = resources

    @override
    def get_table(self, table: Any, *args: Any, **kwargs: Any) -> bigquery.Table:
        if table not in self.resources:
            raise NotFound(table)
        return bigquery.Table.from_api_repr(dict(self.resources[table]))
