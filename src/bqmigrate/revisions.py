"""The revision directory: how its revisions chain, which one is the head, what an environment has not
had yet, and what each revision file hashes to.

Everything here but `pending` reads only the files, so the head check runs in CI before any environment
sees a revision.
"""

from __future__ import annotations

import hashlib
import logging
from enum import StrEnum
from typing import TYPE_CHECKING

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import Script, ScriptDirectory

from bqmigrate.errors import MultipleHeadsError

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy import Connection

logger = logging.getLogger(__name__)


class RevisionMarker(StrEnum):
    """Alembic's names for the two ends of the chain: before the first revision, and after the last."""

    BASE = "base"
    HEAD = "head"


def file_sha256(path: Path) -> str:
    """The sha256 of a revision file, as the ledger records it."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


class RevisionDirectory:
    """The revisions in one directory, read through Alembic."""

    def __init__(self, path: Path) -> None:
        self.path = path
        config = Config()
        config.set_main_option("script_location", str(path))
        self.scripts = ScriptDirectory.from_config(config)

    def single_head(self) -> str | None:
        """The one head, or None when the directory holds no revision yet.

        :raises MultipleHeadsError: the directory has more than one head, naming them all
        """
        heads = sorted(self.scripts.get_heads())
        if len(heads) > 1:
            raise MultipleHeadsError(heads)
        if len(heads) == 0:
            return None
        return heads[0]

    def after(self, revision: str | None) -> list[Script]:
        """The revisions after `revision`, newest first; every revision when it is None.

        :raises alembic.util.CommandError: `revision` is not in the directory
        """
        lower = RevisionMarker.BASE.value if revision is None else revision
        return list(self.scripts.iterate_revisions(RevisionMarker.HEAD.value, lower))

    def pending(self, connection: Connection, *, version_table_schema: str | None) -> list[str]:
        """The revisions the environment behind `connection` has not had yet, in the order an upgrade
        applies them.

        Reads only Alembic's version table, which does not exist before the first upgrade: every revision
        is then pending. Writes nothing.
        """
        context = MigrationContext.configure(connection, opts={"version_table_schema": version_table_schema})
        current_heads = context.get_current_heads()
        applied_up_to = current_heads if len(current_heads) > 0 else RevisionMarker.BASE.value
        newest_first = self.scripts.iterate_revisions(RevisionMarker.HEAD.value, applied_up_to)
        return [script.revision for script in reversed(list(newest_first))]
