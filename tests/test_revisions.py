from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, create_engine

from bqmigrate.errors import MultipleHeadsError
from bqmigrate.revisions import RevisionDirectory, file_sha256


def write_revision(directory: Path, revision: str, down_revision: str | None) -> Path:
    path = directory / "versions" / f"{revision}_step.py"
    path.parent.mkdir(exist_ok=True)
    down = "None" if down_revision is None else repr(down_revision)
    path.write_text(f"revision = {revision!r}\ndown_revision = {down}\n\ndef upgrade():\n    pass\n")
    return path


@pytest.fixture
def chain(tmp_path: Path) -> Path:
    write_revision(tmp_path, "0001", None)
    write_revision(tmp_path, "0002", "0001")
    write_revision(tmp_path, "0003", "0002")
    return tmp_path


def test_an_empty_directory_has_no_head(tmp_path: Path) -> None:
    (tmp_path / "versions").mkdir()

    assert RevisionDirectory(tmp_path).single_head() is None


def test_a_linear_chain_has_one_head(chain: Path) -> None:
    assert RevisionDirectory(chain).single_head() == "0003"


def test_two_branches_are_refused_naming_both_heads(chain: Path) -> None:
    write_revision(chain, "0004", "0003")
    write_revision(chain, "0005", "0003")

    with pytest.raises(MultipleHeadsError, match="2 heads: 0004, 0005"):
        RevisionDirectory(chain).single_head()


def test_after_lists_newer_revisions_newest_first(chain: Path) -> None:
    directory = RevisionDirectory(chain)

    assert [script.revision for script in directory.after("0001")] == ["0003", "0002"]
    assert [script.revision for script in directory.after(None)] == ["0003", "0002", "0001"]
    assert directory.after("0003") == []


def test_a_file_hash_changes_with_its_content(tmp_path: Path) -> None:
    path = write_revision(tmp_path, "0001", None)
    before = file_sha256(path)

    path.write_text(path.read_text() + "# edited\n")

    assert file_sha256(path) != before
    assert len(before) == 64


@pytest.fixture
def connection() -> Iterator[Connection]:
    engine = create_engine("sqlite://")
    with engine.connect() as opened:
        yield opened
    engine.dispose()


def test_every_revision_is_pending_before_the_first_upgrade(chain: Path, connection: Connection) -> None:
    pending = RevisionDirectory(chain).pending(connection, version_table_schema=None)

    assert pending == ["0001", "0002", "0003"]


def test_only_the_revisions_after_the_current_version_are_pending(chain: Path, connection: Connection) -> None:
    MigrationContext.configure(connection).stamp(RevisionDirectory(chain).scripts, "0001")

    pending = RevisionDirectory(chain).pending(connection, version_table_schema=None)

    assert pending == ["0002", "0003"]
