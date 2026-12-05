"""The run end to end against SQLite for Alembic's version table and a recording client for the ledger."""

from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

import pytest
from google.api_core.exceptions import BadRequest
from google.cloud import bigquery
from sqlalchemy import Connection, create_engine

from bqmigrate.environment import Environment
from bqmigrate.errors import MigrationError, RevisionEditedError, ScanLimitExceededError
from bqmigrate.ledger import Ledger
from bqmigrate.revisions import file_sha256
from bqmigrate.run import MigrationRun
from bqmigrate.scan_limit import ScanLimit
from tests.fakes import RecordingClient

RUN_ID = UUID("0123456789abcdef0123456789abcdef")
ENVIRONMENT = Environment(name="staging", project="acme", dataset_prefix="staging_")


def write_revision(directory: Path, revision: str, down_revision: str | None, body: str = "pass") -> Path:
    path = directory / "versions" / f"{revision}_step.py"
    path.parent.mkdir(exist_ok=True)
    down = "None" if down_revision is None else repr(down_revision)
    path.write_text(f"revision = {revision!r}\ndown_revision = {down}\n\ndef upgrade():\n    {body}\n")
    return path


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    (tmp_path / "env.py").write_text(
        "from bqmigrate.run import MigrationRun\n\nMigrationRun.current().run_migrations()\n"
    )
    write_revision(tmp_path, "0001", None)
    write_revision(tmp_path, "0002", "0001")
    return tmp_path


@pytest.fixture
def connection() -> Iterator[Connection]:
    engine = create_engine("sqlite://")
    with engine.connect() as opened:
        yield opened
    engine.dispose()


def make_run(connection: Connection, client: RecordingClient) -> MigrationRun:
    ledger_table = ENVIRONMENT.dataset("migrations").table("bqmigrate_history")
    return MigrationRun(
        environment=ENVIRONMENT,
        client=client,
        connection=connection,
        ledger=Ledger(client, ledger_table),
        version_table_schema=None,
        run_id=RUN_ID,
        default_scan_limit=ScanLimit(tebibytes=1),
        release="v1",
    )


def ledger_rows(client: RecordingClient) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for sql, job_config in client.queries:
        if sql.startswith("INSERT") and job_config is not None:
            values: dict[str, object] = {}
            for param in job_config.query_parameters:
                assert isinstance(param, bigquery.ScalarQueryParameter)
                values[str(param.name)] = param.value
            rows.append(values)
    return rows


def test_every_job_is_labelled_with_the_run_and_capped(connection: Connection) -> None:
    client = RecordingClient()

    make_run(connection, client)

    job_config = client.default_query_job_config
    assert job_config is not None
    assert job_config.labels == {"bqmigrate_run_id": RUN_ID.hex}
    assert job_config.maximum_bytes_billed == 2**40


def test_upgrade_applies_each_pending_revision_with_a_ledger_row(directory: Path, connection: Connection) -> None:
    client = RecordingClient()
    run = make_run(connection, client)

    assert run.pending(directory) == ["0001", "0002"]
    run.upgrade(directory)

    assert run.applied_revisions == ["0001", "0002"]
    assert run.pending(directory) == []
    rows = ledger_rows(client)
    assert [(row["action"], row["revision"], row["result"], row["release"]) for row in rows] == [
        ("upgrade", "0001", "applied", "v1"),
        ("upgrade", "0002", "applied", "v1"),
    ]
    assert rows[1]["file_sha256"] == file_sha256(directory / "versions" / "0002_step.py")


def test_an_applied_revision_edited_afterwards_is_refused_before_anything_applies(
    directory: Path, connection: Connection
) -> None:
    make_run(connection, RecordingClient()).upgrade(directory, target="0001")
    write_revision(directory, "0003", "0002")
    edited = write_revision(directory, "0001", None, body="pass  # edited")
    recorded = {"revision": "0001", "file_sha256": "0" * 64}
    client = RecordingClient(rows=[recorded])
    run = make_run(connection, client)

    with pytest.raises(RevisionEditedError, match="edited after they applied: 0001"):
        run.upgrade(directory)

    assert run.applied_revisions == []
    assert run.pending(directory) == ["0002", "0003"]
    assert [(row["revision"], row["result"]) for row in ledger_rows(client)] == [("head", "failed")]
    assert file_sha256(edited) != recorded["file_sha256"]


def test_an_unchanged_applied_revision_passes_the_check(directory: Path, connection: Connection) -> None:
    make_run(connection, RecordingClient()).upgrade(directory, target="0001")
    unchanged = {"revision": "0001", "file_sha256": file_sha256(directory / "versions" / "0001_step.py")}
    run = make_run(connection, RecordingClient(rows=[unchanged]))

    run.upgrade(directory)

    assert run.applied_revisions == ["0002"]


def test_a_failing_revision_records_a_failed_run(directory: Path, connection: Connection) -> None:
    write_revision(directory, "0003", "0002", body="raise RuntimeError('broken')")
    client = RecordingClient()
    run = make_run(connection, client)

    with pytest.raises(RuntimeError, match="broken"):
        run.upgrade(directory)

    assert [(row["revision"], row["result"]) for row in ledger_rows(client)] == [
        ("0001", "applied"),
        ("0002", "applied"),
        ("head", "failed"),
    ]


def test_a_scan_limit_refusal_names_the_limit_in_force(directory: Path, connection: Connection) -> None:
    error = "BadRequest('too big', errors=[{'reason': 'bytesBilledLimitExceeded'}])"
    refusal = f"from google.api_core.exceptions import BadRequest; raise {error}"
    write_revision(directory, "0003", "0002", body=refusal)
    run = make_run(connection, RecordingClient())

    with pytest.raises(ScanLimitExceededError, match="scan limit of 1 TiB"):
        run.upgrade(directory)


def test_a_raised_limit_applies_inside_and_is_restored_after(connection: Connection) -> None:
    client = RecordingClient()
    run = make_run(connection, client)
    limits_inside: list[int | None] = []

    def statement_over_the_limit() -> None:
        with run.scan_limit_raised_to(ScanLimit(tebibytes=3)):
            assert client.default_query_job_config is not None
            limits_inside.append(client.default_query_job_config.maximum_bytes_billed)
            raise BadRequest("too big", errors=[{"reason": "bytesBilledLimitExceeded"}])

    with pytest.raises(ScanLimitExceededError, match="scan limit of 3 TiB"):
        statement_over_the_limit()

    assert limits_inside == [3 * 2**40]
    assert run.scan_limit == ScanLimit(tebibytes=1)
    assert client.default_query_job_config is not None
    assert client.default_query_job_config.maximum_bytes_billed == 2**40
    assert client.default_query_job_config.labels == {"bqmigrate_run_id": RUN_ID.hex}


def test_current_refuses_outside_a_run(tmp_path: Path) -> None:
    from alembic.config import Config  # noqa: PLC0415  only this test needs Alembic's config
    from alembic.runtime.environment import EnvironmentContext  # noqa: PLC0415
    from alembic.script import ScriptDirectory  # noqa: PLC0415

    (tmp_path / "versions").mkdir()
    config = Config()
    config.set_main_option("script_location", str(tmp_path))
    with (
        EnvironmentContext(config, ScriptDirectory.from_config(config)),
        pytest.raises(MigrationError, match="only through bqmigrate"),
    ):
        MigrationRun.current()


def test_current_refuses_when_alembic_is_not_running() -> None:
    with pytest.raises(MigrationError, match="only through bqmigrate"):
        MigrationRun.current()


def test_a_failed_upgrade_says_what_it_applied_first(directory: Path, connection: Connection) -> None:
    write_revision(directory, "0003", "0002", body="raise RuntimeError('broken')")
    run = make_run(connection, RecordingClient())

    with pytest.raises(RuntimeError) as raised:
        run.upgrade(directory)

    assert raised.value.__notes__ == ["bqmigrate: upgrade to head failed; revisions applied before it: 0001, 0002"]


def test_the_callers_own_job_defaults_are_kept_under_the_run_label_and_cap(connection: Connection) -> None:
    client = RecordingClient()
    client.default_query_job_config = bigquery.QueryJobConfig(labels={"team": "data"}, use_query_cache=False)
    run = make_run(connection, client)

    with run.scan_limit_raised_to(ScanLimit(tebibytes=2)):
        inside = client.default_query_job_config
        assert inside is not None
        assert inside.labels == {"team": "data", "bqmigrate_run_id": RUN_ID.hex}
        assert inside.maximum_bytes_billed == 2 * 2**40

    after = client.default_query_job_config
    assert after is not None
    assert after.labels == {"team": "data", "bqmigrate_run_id": RUN_ID.hex}
    assert after.use_query_cache is False
    assert after.maximum_bytes_billed == 2**40
