"""One migration run: Alembic's upgrade against one environment, recorded in the ledger.

Every BigQuery job the run starts, the revisions' own included, carries the run id as a label and is
capped at the run's scan limit, so the jobs behind a ledger row, and what each billed, can be found in
`INFORMATION_SCHEMA.JOBS`.
"""

from __future__ import annotations

import copy
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Self
from uuid import UUID, uuid4

import alembic.context
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext, MigrationInfo
from google.cloud import bigquery
from sqlalchemy import Connection, create_engine
from sqlalchemy.pool import NullPool

from bqmigrate.errors import MigrationError, RevisionEditedError, ScanLimitExceededError
from bqmigrate.ledger import LEDGER_TABLE, Ledger, LedgerAction, LedgerEntry, MigrationResult
from bqmigrate.revisions import RevisionDirectory, RevisionMarker, file_sha256
from bqmigrate.scan_limit import ScanLimit

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Mapping

    from bqmigrate.environment import Environment

logger = logging.getLogger(__name__)


@contextmanager
def bigquery_connection(client: bigquery.Client) -> Generator[Connection, None, None]:
    """A SQLAlchemy connection over `client`, which Alembic reads and writes its version table through.

    It never opens a Storage Read API client, which only speeds up large results a migration never reads.
    """
    engine = create_engine(
        f"bigquery://{client.project}?user_supplied_client=true",
        connect_args={"client": client, "prefer_bqstorage_client": False},
        poolclass=NullPool,
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


class MigrationRun:
    """One run, handed to `env.py` and to every revision through Alembic's config.

    `release` names what is being deployed, such as an image tag, and is None for a run from a laptop.
    """

    RUN_ID_LABEL: ClassVar[str] = "bqmigrate_run_id"
    _ATTRIBUTE: ClassVar[str] = "bqmigrate_run"
    # The limit every query job of a run starts under unless the caller sets another: about $6.25 a job.
    DEFAULT_SCAN_LIMIT: ClassVar[ScanLimit] = ScanLimit(tebibytes=1)

    def __init__(  # noqa: PLR0913  every argument is a part of the run its caller builds once
        self,
        *,
        environment: Environment,
        client: bigquery.Client,
        connection: Connection,
        ledger: Ledger,
        version_table_schema: str | None,
        run_id: UUID,
        default_scan_limit: ScanLimit,
        release: str | None,
    ) -> None:
        self.environment = environment
        self.client = client
        self.connection = connection
        self.ledger = ledger
        self.version_table_schema = version_table_schema
        self.run_id = run_id
        self.release = release
        self.applied_revisions: list[str] = []
        # What the caller configured every job with; the run adds its label and cap on top, never replaces it.
        self._caller_job_config = client.default_query_job_config or bigquery.QueryJobConfig()
        self._scan_limit = default_scan_limit
        self._limit_scans(default_scan_limit)

    @classmethod
    @contextmanager
    def open(
        cls,
        environment: Environment,
        *,
        ledger_dataset: str = "migrations",
        default_scan_limit: ScanLimit | None = None,
        release: str | None = None,
    ) -> Generator[Self, None, None]:
        """A new run against `environment`, with its client, its ledger and Alembic's connection.

        The ledger and Alembic's version table live in the environment's copy of `ledger_dataset`, and
        the ledger table is created on the environment's first run.
        """
        run_id = uuid4()
        client = bigquery.Client(project=environment.project, location=environment.location)
        ledger_dataset_address = environment.dataset(ledger_dataset)
        ledger = Ledger(client, ledger_dataset_address.table(LEDGER_TABLE))
        ledger.prepare()
        with bigquery_connection(client) as connection:
            yield cls(
                environment=environment,
                client=client,
                connection=connection,
                ledger=ledger,
                version_table_schema=ledger_dataset_address.name,
                run_id=run_id,
                default_scan_limit=cls.DEFAULT_SCAN_LIMIT if default_scan_limit is None else default_scan_limit,
                release=release,
            )

    @classmethod
    def current(cls) -> MigrationRun:
        """The run Alembic is executing, read from `env.py` or a revision.

        :raises MigrationError: Alembic was started without a run, as the `alembic` command line starts it
        """
        # Outside Alembic its context proxy has no `config` attribute at all.
        config: Config | None = getattr(alembic.context, "config", None)
        run = None if config is None else config.attributes.get(cls._ATTRIBUTE)
        if not isinstance(run, MigrationRun):
            raise MigrationError("revisions run only through bqmigrate, which attaches the run")
        return run

    @property
    def scan_limit(self) -> ScanLimit:
        """The limit the run's query jobs start under now."""
        return self._scan_limit

    def pending(self, directory: Path) -> list[str]:
        """The revisions in `directory` the environment has not had yet, in apply order."""
        return RevisionDirectory(directory).pending(self.connection, version_table_schema=self.version_table_schema)

    def upgrade(self, directory: Path, *, target: str = RevisionMarker.HEAD.value) -> None:
        """Apply every revision in `directory` the environment has not had, up to and including `target`,
        with a ledger row per step.

        Before anything applies, each revision the environment already has is checked against the file
        that applied it.

        :raises RevisionEditedError: an applied revision's file changed, before anything applies
        :raises ScanLimitExceededError: BigQuery refused a statement for the scan limit
        :raises Exception: whatever else stopped Alembic; each failure is recorded first as a `failed` row
            heading for `target`
        """
        config = self._alembic_config(directory)
        try:
            self._check_applied_revisions_unedited(directory)
            self._apply(config, target)
        except Exception as error:
            applied = ", ".join(self.applied_revisions) or "none"
            error.add_note(f"bqmigrate: upgrade to {target} failed; revisions applied before it: {applied}")
            self._record_run(LedgerAction.UPGRADE, target, MigrationResult.FAILED)
            raise
        logger.info("upgraded to %s, applying %d revisions", target, len(self.applied_revisions))

    @contextmanager
    def scan_limit_raised_to(self, scan_limit: ScanLimit) -> Generator[None, None, None]:
        """Cap every query job started inside at `scan_limit`, for statements that bill more than the
        default; the previous limit is restored on the way out, whether they failed or not.

        :raises ScanLimitExceededError: BigQuery refused a statement inside for `scan_limit`
        """
        previous = self._scan_limit
        self._limit_scans(scan_limit)
        logger.info("scan limit raised to %s", scan_limit)
        try:
            with self._scan_limit_refusals():
                yield
        finally:
            self._limit_scans(previous)

    def run_migrations(self) -> None:
        """Configure Alembic for BigQuery and run the command it was started with; `env.py` calls this.

        DDL runs outside a transaction, since BigQuery has none for it: a revision that fails partway
        keeps the statements that ran.
        """
        alembic.context.configure(
            connection=self.connection,
            version_table_schema=self.version_table_schema,
            transactional_ddl=False,
            on_version_apply=self._record_step,
        )
        with alembic.context.begin_transaction():
            alembic.context.run_migrations()

    def _record_step(
        self,
        ctx: MigrationContext,  # noqa: ARG002  Alembic passes all four by keyword
        step: MigrationInfo,
        heads: Collection[object],  # noqa: ARG002
        run_args: Mapping[str, object],  # noqa: ARG002
    ) -> None:
        """Alembic's `on_version_apply` hook: one ledger row per step, right after it commits."""
        entry = LedgerEntry.from_step(step, run_id=self.run_id, release=self.release)
        self.ledger.record(entry)
        self.applied_revisions.append(entry.revision)

    def _apply(self, config: Config, target: str) -> None:
        with self._scan_limit_refusals():
            command.upgrade(config, target)

    @contextmanager
    def _scan_limit_refusals(self) -> Generator[None, None, None]:
        """Raise BigQuery refusing a statement for the scan limit as `ScanLimitExceededError`."""
        try:
            yield
        except Exception as error:
            refusal = self._scan_limit_refusal(error)
            if refusal is None:
                raise
            raise refusal from error

    def _scan_limit_refusal(self, error: Exception) -> ScanLimitExceededError | None:
        """The refusal naming the limit in force, when `error` is BigQuery refusing a statement for it."""
        if isinstance(error, ScanLimitExceededError) or not ScanLimitExceededError.caused(error):
            return None
        return ScanLimitExceededError(self._scan_limit)

    def _limit_scans(self, scan_limit: ScanLimit) -> None:
        """Label and cap every query job the run's client starts from now on, over the caller's own defaults."""
        job_config = copy.deepcopy(self._caller_job_config)
        job_config.labels = {**job_config.labels, self.RUN_ID_LABEL: self.run_id.hex}
        job_config.maximum_bytes_billed = scan_limit.maximum_bytes_billed
        self.client.default_query_job_config = job_config
        self._scan_limit = scan_limit

    def _alembic_config(self, directory: Path) -> Config:
        config = Config()
        config.set_main_option("script_location", str(directory))
        config.attributes[self._ATTRIBUTE] = self
        return config

    def _check_applied_revisions_unedited(self, directory: Path) -> None:
        """Refuse when a revision the environment has applied no longer hashes to what the ledger recorded.

        Only revisions up to the current version count; one not applied yet may still change.

        :raises RevisionEditedError: naming every edited revision
        """
        scripts = RevisionDirectory(directory).scripts
        context = MigrationContext.configure(self.connection, opts={"version_table_schema": self.version_table_schema})
        recorded = self.ledger.applied_file_hashes()
        edited: list[str] = []
        for head in context.get_current_heads():
            for script in scripts.iterate_revisions(head, RevisionMarker.BASE.value):
                recorded_hash = recorded.get(script.revision)
                if recorded_hash is not None and file_sha256(Path(script.path)) != recorded_hash:
                    edited.append(script.revision)
        if len(edited) > 0:
            raise RevisionEditedError(edited)

    def _record_run(self, action: LedgerAction, revision: str, result: MigrationResult) -> None:
        """A ledger row for a whole command rather than one step, so it carries no file hash."""
        entry = LedgerEntry(
            run_id=self.run_id, action=action, revision=revision, file_sha256=None, release=self.release, result=result
        )
        self.ledger.record(entry)
