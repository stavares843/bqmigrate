"""Rebuild one table as its spec declares it, for a change BigQuery cannot make in place.

A revision rebuilds a table when `operations` refuses the change, such as requiring a column,
narrowing a type, or changing the partitioning or the clustering:

    from bqmigrate.rebuild import TableRebuild
    from bqmigrate.run import MigrationRun

    run = MigrationRun.current()
    events = run.environment.dataset(ANALYTICS).table(EVENTS)
    TableRebuild(
        run.client, events, target=EVENTS, revision=revision, values={"country": "IFNULL(source.country, 'XX')"}
    ).run()

The table is never touched until its replacement is built and checked:

1. preflight, which writes nothing, refuses a table whose rows or attributes the rebuild would lose;
2. a snapshot of the table is taken, named for the revision and the time;
3. a copy is written from the snapshot as the spec declares it, each column read from the column of the
   same name or computed by its expression in `values`; a NULL in a NOT NULL column fails it here;
4. the copy is read back and compared with the spec and with the snapshot's row count;
5. the table is checked unchanged since the snapshot, dropped, and the copy renamed into its place;
6. the table's labels and expiration are declared again.

Every writer to the table is stopped for the rebuild: a row written after the snapshot would be lost,
which step 5 refuses. The table's IAM policy and row access policies are not carried across.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar, cast

from google.api_core.exceptions import GoogleAPIError
from pydantic import BaseModel, ConfigDict

from bqmigrate.ddl import create_table_as, identifier
from bqmigrate.environment import TableAddress
from bqmigrate.errors import RebuildMismatchError, RebuildRefusedError, RebuildSwapError
from bqmigrate.query import ParameterizedQuery
from bqmigrate.spec import Column

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from google.cloud import bigquery
    from google.cloud.bigquery.table import RowIterator

    from bqmigrate.spec import Table

logger = logging.getLogger(__name__)


def _schema(table: bigquery.Table) -> list[bigquery.SchemaField]:
    # The client types a table's schema loosely; each entry is a SchemaField.
    return cast("list[bigquery.SchemaField]", table.schema)


class RebuildReport(BaseModel):
    """What a finished rebuild wrote, and where the rows as they were are kept."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table: TableAddress
    snapshot: TableAddress
    row_count: int
    bytes_processed: int | None


class TableRebuild:
    """One table rebuilt as `target` declares it.

    `values` maps a column of `target` to a GoogleSQL expression over the current row, read as `source`;
    a column it does not name is read from the current column of the same name. `parameters` are the
    query parameters those expressions bind. `revision` is the invoking revision's id, which names the
    snapshot and the copy.
    """

    SOURCE_ALIAS: ClassVar[str] = "source"
    # Field attributes the spec cannot declare, so a copy written from it would drop them.
    UNCARRIED_FIELD_ATTRIBUTES: ClassVar[tuple[str, ...]] = (
        "maxLength",
        "precision",
        "scale",
        "collation",
        "policyTags",
        "roundingMode",
    )

    def __init__(  # noqa: PLR0913  each argument is one part of the rebuild a revision states once
        self,
        client: bigquery.Client,
        address: TableAddress,
        *,
        target: Table,
        revision: str,
        values: Mapping[str, str] | None = None,
        parameters: Sequence[bigquery.ScalarQueryParameter] = (),
    ) -> None:
        self._client = client
        self._address = address
        self._target = target
        self._revision = revision
        self._values = {} if values is None else dict(values)
        self._parameters = list(parameters)

    @property
    def copy(self) -> TableAddress:
        """Where the rebuilt rows are written before they take the table's place."""
        return self._address.model_copy(update={"name": f"{self._address.name}__rebuild_{self._revision}"})

    def snapshot_at(self, started: datetime) -> TableAddress:
        """The snapshot of a rebuild started at `started`, named for the revision and the UTC time."""
        return self._address.model_copy(
            update={"name": f"{self._address.name}__{self._revision}_{started.astimezone(UTC):%Y%m%d%H%M%S}"}
        )

    def run(self) -> RebuildReport:
        """Rebuild the table.

        :raises RebuildRefusedError: the table cannot be rebuilt without losing something, before anything
            is written; or it changed after the snapshot, before it is dropped
        :raises RebuildMismatchError: the copy does not read back as the spec; the table is untouched
        :raises RebuildSwapError: the table was dropped and the copy could not take its name
        """
        live = self._client.get_table(self._address.qualified)
        self._preflight(live)
        snapshot = self.snapshot_at(datetime.now(UTC))
        self._execute(ParameterizedQuery(f"CREATE SNAPSHOT TABLE {snapshot.sql} CLONE {self._address.sql}", []))
        logger.info("snapshot of %s taken as %s", self._address.qualified, snapshot.qualified)
        written = self._execute(self.select_into_copy(snapshot))
        snapshot_rows = self._client.get_table(snapshot.qualified).num_rows or 0
        self._verify_copy(snapshot, snapshot_rows)
        self._refuse_written_since(live, snapshot)
        self._swap(snapshot)
        self._restore_attributes(live)
        logger.info("%s rebuilt from %d rows", self._address.qualified, snapshot_rows)
        return RebuildReport(
            table=self._address,
            snapshot=snapshot,
            row_count=snapshot_rows,
            bytes_processed=written.total_bytes_processed,
        )

    def select_into_copy(self, snapshot: TableAddress) -> ParameterizedQuery:
        """The statement writing the copy from `snapshot`, its columns in the spec's order."""
        columns: list[str] = []
        for column in self._target.columns:
            value = self._values.get(column.name)
            if value is None:
                value = f"{self.SOURCE_ALIAS}.{identifier(column.name)}"
            columns.append(f"  {value} AS {identifier(column.name)}")
        select = f"SELECT\n{',\n'.join(columns)}\nFROM {snapshot.sql} AS {self.SOURCE_ALIAS}"
        return ParameterizedQuery(create_table_as(self.copy, self._target, select), self._parameters)

    def _preflight(self, live: bigquery.Table) -> None:
        """Refuse, with every reason found, a rebuild that would lose rows or attributes.

        :raises RebuildRefusedError: naming each reason
        """
        reasons = [
            *self._revision_reasons(),
            *self._value_reasons(live),
            *self._table_reasons(live),
            *(reason for field in _schema(live) for reason in self._field_reasons(field, field.name)),
        ]
        if len(reasons) > 0:
            raise RebuildRefusedError(self._address.qualified, reasons)

    def _revision_reasons(self) -> list[str]:
        if re.fullmatch(r"[A-Za-z0-9_]+", self._revision) is None:
            return [f"revision id {self._revision!r} cannot name a table; use letters, digits and underscores"]
        return []

    def _value_reasons(self, live: bigquery.Table) -> list[str]:
        """A column the copy has no value for, and a value for a column the spec does not declare."""
        live_names = {field.name.casefold() for field in _schema(live)}
        reasons = [
            f"{column.name} is new; give it a value"
            for column in self._target.columns
            if column.name not in self._values and column.name.casefold() not in live_names
        ]
        reasons.extend(
            f"a value is given for {name}, which the spec does not declare"
            for name in self._values
            if self._target.column(name) is None
        )
        return reasons

    def _table_reasons(self, live: bigquery.Table) -> list[str]:
        """What the table holds that the copy would not."""
        reasons: list[str] = []
        if live.streaming_buffer is not None:
            reasons.append("it has a streaming buffer; rebuild it once nothing has streamed in for 90 minutes")
        if live.encryption_configuration is not None:
            reasons.append("it is encrypted with a customer-managed key, which the copy would not be")
        if live.range_partitioning is not None:
            reasons.append("it is range partitioned, which a spec does not declare")
        partitioning = live.time_partitioning
        if partitioning is not None and partitioning.field is None:
            reasons.append("it is partitioned by ingestion time, which the copy would set to the rebuild's")
        if partitioning is not None and partitioning.expiration_ms is not None:
            reasons.append("its partitions expire, which the copy's would not")
        if live.require_partition_filter:
            reasons.append("it requires a partition filter, which the copy's full read would be refused")
        # The client exposes neither as a property, so they are read off the resource it returned.
        resource = cast("dict[str, object]", live.to_api_repr())
        if resource.get("defaultCollation"):
            reasons.append("it has a default collation, which the copy would not")
        if resource.get("tableConstraints"):
            reasons.append("it declares primary or foreign keys, which the copy would not")
        return reasons

    def _field_reasons(self, field: bigquery.SchemaField, path: str) -> list[str]:
        """A column, at any depth, declaring an attribute the spec cannot."""
        resource = cast("dict[str, object]", field.to_api_repr())
        reasons = [
            f"{path} declares {attribute}, which the copy would not"
            for attribute in self.UNCARRIED_FIELD_ATTRIBUTES
            if resource.get(attribute)
        ]
        for nested in field.fields:
            reasons.extend(self._field_reasons(nested, f"{path}.{nested.name}"))
        return reasons

    def _verify_copy(self, snapshot: TableAddress, snapshot_rows: int) -> None:
        """Read the copy back and compare it with the spec and with the snapshot's row count.

        :raises RebuildMismatchError: naming every difference
        """
        copy = self._client.get_table(self.copy.qualified)
        differences: list[str] = []
        found = tuple(Column.from_schema_field(field) for field in _schema(copy))
        if found != self._target.columns:
            differences.append("its columns are not the spec's")
        if (copy.num_rows or 0) != snapshot_rows:
            differences.append(f"it holds {copy.num_rows} rows, and the snapshot {snapshot.qualified} {snapshot_rows}")
        clustering = tuple(copy.clustering_fields or ())
        if clustering != self._target.clustering:
            differences.append(f"it is clustered on {clustering}, not {self._target.clustering}")
        if self._partitioning(copy) != self._declared_partitioning():
            differences.append(f"it is partitioned as {self._partitioning(copy)}, not {self._declared_partitioning()}")
        if len(differences) > 0:
            raise RebuildMismatchError(self._address.qualified, self.copy.qualified, differences)
        logger.info("copy %s matches the spec and holds %d rows", self.copy.qualified, snapshot_rows)

    @staticmethod
    def _partitioning(table: bigquery.Table) -> tuple[str | None, str] | None:
        partitioning = table.time_partitioning
        if partitioning is None:
            return None
        return (partitioning.field, str(partitioning.type_))

    def _declared_partitioning(self) -> tuple[str | None, str] | None:
        partitioning = self._target.partitioning
        if partitioning is None:
            return None
        return (partitioning.column, partitioning.granularity.value)

    def _refuse_written_since(self, live: bigquery.Table, snapshot: TableAddress) -> None:
        """Refuse to drop a table changed after the preflight read it, whose new rows the copy lacks.

        :raises RebuildRefusedError: keeping the table, the copy and the snapshot
        """
        now = self._client.get_table(self._address.qualified)
        if now.modified != live.modified or now.streaming_buffer is not None:
            kept = f"nothing was replaced; the copy {self.copy.qualified} and the snapshot {snapshot.qualified} remain"
            raise RebuildRefusedError(self._address.qualified, [f"it was written during the rebuild; {kept}"])

    def _swap(self, snapshot: TableAddress) -> None:
        """Drop the table and rename the copy into its place.

        :raises RebuildSwapError: the rename failed after the drop
        """
        self._execute(ParameterizedQuery(f"DROP TABLE {self._address.sql}", []))
        try:
            self._execute(
                ParameterizedQuery(f"ALTER TABLE {self.copy.sql} RENAME TO {identifier(self._address.name)}", [])
            )
        except GoogleAPIError as error:
            raise RebuildSwapError(self._address.qualified, self.copy.qualified, snapshot.qualified) from error
        logger.info("%s replaced by its rebuilt copy", self._address.qualified)

    def _restore_attributes(self, live: bigquery.Table) -> None:
        """The labels and expiration the dropped table had; the spec declares the rest."""
        rebuilt = self._client.get_table(self._address.qualified)
        rebuilt.labels = live.labels
        rebuilt.expires = live.expires
        self._client.update_table(rebuilt, ["labels", "expires"])

    def _execute(self, query: ParameterizedQuery) -> RowIterator:
        return self._client.query_and_wait(query.sql, job_config=query.job_config)
