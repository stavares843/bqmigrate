"""What a migration run refuses to do, each naming what to change."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, cast

from google.api_core.exceptions import GoogleAPICallError

if TYPE_CHECKING:
    from bqmigrate.drift import Drift
    from bqmigrate.scan_limit import ScanLimit


class MigrationError(Exception):
    """Any refusal of a migration run."""


class ScanLimitExceededError(MigrationError):
    """A statement BigQuery refused, before scanning, because it would bill more than the scan limit."""

    # The reason BigQuery gives a job refused for its `maximum_bytes_billed`.
    REASON: ClassVar[str] = "bytesBilledLimitExceeded"

    def __init__(self, limit: ScanLimit) -> None:
        self.limit = limit
        remedy = "wrap the statements that need more in `with run.scan_limit_raised_to(ScanLimit(tebibytes=N)):`"
        super().__init__(f"BigQuery refused a statement that would bill more than the scan limit of {limit}; {remedy}")

    @classmethod
    def caused(cls, error: BaseException) -> bool:
        """Whether BigQuery's refusal for the limit is `error` or an error it was raised from.

        A statement run through Alembic reaches the caller wrapped by the DB-API and again by
        SQLAlchemy, so the chain is followed through each error's cause, then its context. The reason
        is read from the error's details, since the client raises a different class depending on the
        API method it called.
        """
        current: BaseException | None = error
        while current is not None:
            if isinstance(current, GoogleAPICallError) and cls._carries_reason(current):
                return True
            current = current.__cause__ if current.__cause__ is not None else current.__context__
        return False

    @classmethod
    def _carries_reason(cls, error: GoogleAPICallError) -> bool:
        # The client types `errors` loosely; each detail is a JSON object from the API.
        details = cast("list[object]", error.errors)
        for detail in details:
            if isinstance(detail, dict) and cast("dict[str, object]", detail).get("reason") == cls.REASON:
                return True
        return False


class MultipleHeadsError(MigrationError):
    """A revision directory with more than one head, as two branches that each add a revision leave it."""

    def __init__(self, heads: list[str]) -> None:
        self.heads = heads
        super().__init__(
            f"the revisions have {len(heads)} heads: {', '.join(heads)}; point one down_revision at the other"
        )


class RevisionEditedError(MigrationError):
    """Applied revisions whose files changed after they applied."""

    def __init__(self, revisions: list[str]) -> None:
        self.revisions = revisions
        remedy = "restore each file and put the change in a new revision"
        super().__init__(f"revisions edited after they applied: {', '.join(revisions)}; {remedy}")


class NotInPlaceError(MigrationError):
    """A schema change BigQuery cannot make in place, which takes a table rebuild instead."""


class UndeclaredColumnError(MigrationError):
    """A change naming a column the table's spec does not declare."""

    def __init__(self, table: str) -> None:
        self.table = table
        super().__init__(f"no such column to add to {table}; check the name against the table's spec")


class RebuildRefusedError(MigrationError):
    """A rebuild refused before it replaced anything, with every reason found."""

    def __init__(self, table: str, reasons: list[str]) -> None:
        self.table = table
        self.reasons = reasons
        super().__init__(f"cannot rebuild {table}: {'; '.join(reasons)}")


class RebuildMismatchError(MigrationError):
    """A rebuilt copy that does not read back as its spec, found before the table was touched."""

    def __init__(self, table: str, copy: str, differences: list[str]) -> None:
        self.table = table
        self.copy = copy
        self.differences = differences
        super().__init__(
            f"the rebuilt copy {copy} differs from the spec: {'; '.join(differences)}; {table} was left as it was"
        )


class RebuildSwapError(MigrationError):
    """A rebuild that dropped the table but could not rename its copy into the table's place."""

    def __init__(self, table: str, copy: str, snapshot: str) -> None:
        self.table = table
        self.copy = copy
        self.snapshot = snapshot
        name = table.rsplit(".", 1)[-1]
        super().__init__(
            f"{table} was dropped but {copy} could not take its place; "
            f"finish it with ALTER TABLE `{copy}` RENAME TO `{name}`, "
            f"and the rows as they were are in the snapshot {snapshot}"
        )


class DriftError(MigrationError):
    """Live tables that differ from their specs in ways the environment's known drift does not list, or
    known drift that is gone.
    """

    def __init__(self, unknown: list[Drift], gone: list[Drift]) -> None:
        self.unknown = unknown
        self.gone = gone
        parts: list[str] = []
        if len(unknown) > 0:
            parts.append(f"unknown drift: {'; '.join(str(drift) for drift in unknown)}")
        if len(gone) > 0:
            parts.append(
                f"known drift that is gone, to remove from the list: {'; '.join(str(drift) for drift in gone)}"
            )
        super().__init__(". ".join(parts))
