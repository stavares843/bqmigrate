"""The migration ledger: one row per revision step, stamp or failed run.

Alembic's version table holds only where an environment is now. The ledger holds how it got there:
each step, the run that applied it, the account it ran as, the release it shipped in, and the hash of
the revision file, which is how an applied revision edited afterwards is caught.
"""

from __future__ import annotations

import logging
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Self, cast
from uuid import UUID

from alembic.script import Script
from google.api_core.exceptions import NotFound
from google.cloud import bigquery
from pydantic import BaseModel, ConfigDict, Field

from bqmigrate.query import ParameterizedQuery
from bqmigrate.revisions import RevisionMarker, file_sha256
from bqmigrate.spec import Column, Table
from bqmigrate.types import ColumnType, Mode

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from alembic.runtime.migration import MigrationInfo

    from bqmigrate.environment import TableAddress

logger = logging.getLogger(__name__)


def _required(name: str, column_type: ColumnType = ColumnType.STRING) -> Column:
    return Column(name=name, type=column_type, mode=Mode.REQUIRED)


LEDGER_TABLE = Table(
    name="bqmigrate_history",
    description="One row per migration step, stamp or failed run, written by bqmigrate.",
    columns=(
        _required("run_id"),
        _required("action"),
        _required("revision"),
        Column(name="file_sha256", type=ColumnType.STRING),
        Column(name="release", type=ColumnType.STRING, description="Null when applied outside a release."),
        _required("applied_by"),
        _required("result"),
        _required("recorded_at", ColumnType.TIMESTAMP),
    ),
)


class LedgerAction(StrEnum):
    """What a ledger row records: a revision run forward or back, or the version table moved by hand."""

    UPGRADE = "upgrade"
    DOWNGRADE = "downgrade"
    STAMP = "stamp"


class MigrationResult(StrEnum):
    """Whether the step or run a ledger row records went through."""

    APPLIED = "applied"
    FAILED = "failed"


class LedgerEntry(BaseModel):
    """One ledger row. `revision` is where the step left the version table, `base` when empty; a failed
    run records the revision it was heading for. Who applied it is read from the session on insert.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: UUID
    action: LedgerAction
    revision: str = Field(min_length=1)
    file_sha256: str | None
    release: str | None
    result: MigrationResult

    @classmethod
    def from_step(cls, step: MigrationInfo, *, run_id: UUID, release: str | None) -> Self:
        """The row for a step Alembic has just applied. A stamp runs no revision, so it carries no hash."""
        if step.is_stamp:
            action = LedgerAction.STAMP
        elif step.is_upgrade:
            action = LedgerAction.UPGRADE
        else:
            action = LedgerAction.DOWNGRADE
        revision = ",".join(step.destination_revision_ids) or RevisionMarker.BASE.value
        revision_hash = None
        script = step.up_revision
        if not step.is_stamp and isinstance(script, Script):
            revision_hash = file_sha256(Path(script.path))
        return cls(
            run_id=run_id,
            action=action,
            revision=revision,
            file_sha256=revision_hash,
            release=release,
            result=MigrationResult.APPLIED,
        )


class Ledger:
    """Appends ledger rows by DML, so each is queryable the moment its step finishes."""

    def __init__(self, client: bigquery.Client, table: TableAddress) -> None:
        self._client = client
        self._table = table

    def prepare(self) -> None:
        """Create the ledger's dataset and table on an environment's first run; leave existing ones as
        they are. The dataset also holds Alembic's version table, so it must exist before Alembic runs.
        """
        try:
            _ = self._client.get_table(self._table.qualified)
        except NotFound:
            dataset = bigquery.Dataset(f"{self._table.project}.{self._table.dataset}")
            dataset.location = self._client.location
            _ = self._client.create_dataset(dataset, exists_ok=True)
            ledger = bigquery.Table(self._table.qualified, schema=LEDGER_TABLE.schema_fields)
            ledger.description = LEDGER_TABLE.description
            _ = self._client.create_table(ledger, exists_ok=False)
            logger.info("migration ledger created in %s", self._table.qualified)

    def applied_file_hashes(self) -> dict[str, str]:
        """The file hash each revision carried at its latest applied upgrade, by revision.

        Counting only the latest apply means a revision replayed after a deliberate change is not taken
        for an edit.
        """
        query = self.applied_file_hashes_query()
        # The client types its rows loosely; each is read by column name.
        rows = cast(
            "Iterable[Mapping[str, object]]", self._client.query_and_wait(query.sql, job_config=query.job_config)
        )
        hashes: dict[str, str] = {}
        for row in rows:
            hashes[str(row["revision"])] = str(row["file_sha256"])
        return hashes

    def record(self, entry: LedgerEntry) -> None:
        """Append `entry`, stamped with BigQuery's clock and the account the job runs as."""
        statement = self.insert_statement(entry)
        _ = self._client.query_and_wait(statement.sql, job_config=statement.job_config)
        logger.info("ledger: %s %s %s", entry.action.value, entry.revision, entry.result.value)

    def applied_file_hashes_query(self) -> ParameterizedQuery:
        """Each revision's file hash at its latest applied upgrade, one row per revision."""
        sql = f"""
            SELECT
                revision,
                ARRAY_AGG(file_sha256 ORDER BY recorded_at DESC LIMIT 1)[OFFSET(0)] AS file_sha256
            FROM {self._table.sql}
            WHERE action = @action
            AND result = @result
            AND file_sha256 IS NOT NULL
            GROUP BY revision
        """  # noqa: S608  the table id is an identifier, every value binds
        parameters = [
            bigquery.ScalarQueryParameter("action", ColumnType.STRING.value, LedgerAction.UPGRADE.value),
            bigquery.ScalarQueryParameter("result", ColumnType.STRING.value, MigrationResult.APPLIED.value),
        ]
        return ParameterizedQuery(sql=sql, parameters=parameters)

    def insert_statement(self, entry: LedgerEntry) -> ParameterizedQuery:
        """The `INSERT` appending `entry`, attributed to `SESSION_USER()` and timed by BigQuery."""
        columns = "run_id, action, revision, file_sha256, release, applied_by, result, recorded_at"
        values = "@run_id, @action, @revision, @file_sha256, @release, SESSION_USER(), @result, CURRENT_TIMESTAMP()"
        sql = f"INSERT INTO {self._table.sql} ({columns}) VALUES ({values})"  # noqa: S608  as above
        parameters = [
            bigquery.ScalarQueryParameter("run_id", ColumnType.STRING.value, entry.run_id.hex),
            bigquery.ScalarQueryParameter("action", ColumnType.STRING.value, entry.action.value),
            bigquery.ScalarQueryParameter("revision", ColumnType.STRING.value, entry.revision),
            bigquery.ScalarQueryParameter("file_sha256", ColumnType.STRING.value, entry.file_sha256),
            bigquery.ScalarQueryParameter("release", ColumnType.STRING.value, entry.release),
            bigquery.ScalarQueryParameter("result", ColumnType.STRING.value, entry.result.value),
        ]
        return ParameterizedQuery(sql=sql, parameters=parameters)
