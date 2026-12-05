from uuid import UUID

from google.cloud import bigquery

from bqmigrate.environment import TableAddress
from bqmigrate.ledger import LEDGER_TABLE, Ledger, LedgerAction, LedgerEntry, MigrationResult
from tests.fakes import RecordingClient

TABLE = TableAddress(project="acme", dataset="staging_migrations", name="bqmigrate_history")
RUN_ID = UUID("0123456789abcdef0123456789abcdef")


def entry(**overrides: object) -> LedgerEntry:
    fields: dict[str, object] = {
        "run_id": RUN_ID,
        "action": LedgerAction.UPGRADE,
        "revision": "0002",
        "file_sha256": "ab" * 32,
        "release": None,
        "result": MigrationResult.APPLIED,
    }
    return LedgerEntry.model_validate({**fields, **overrides})


def bound_values(job_config: bigquery.QueryJobConfig | None) -> dict[str, object]:
    assert job_config is not None
    values: dict[str, object] = {}
    for param in job_config.query_parameters:
        assert isinstance(param, bigquery.ScalarQueryParameter)
        values[str(param.name)] = param.value
    return values


def test_prepare_creates_the_ledger_from_its_spec() -> None:
    client = RecordingClient()

    Ledger(client, TABLE).prepare()

    [created] = client.created
    assert (created.project, created.dataset_id, created.table_id) == (
        "acme",
        "staging_migrations",
        "bqmigrate_history",
    )
    assert created.schema == LEDGER_TABLE.schema_fields


def test_prepare_creates_the_ledger_dataset_first_in_the_client_location() -> None:
    client = RecordingClient()

    Ledger(client, TABLE).prepare()

    [dataset] = client.created_datasets
    assert (dataset.project, dataset.dataset_id, dataset.location) == ("acme", "staging_migrations", "EU")


def test_prepare_leaves_an_existing_ledger_alone() -> None:
    client = RecordingClient(tables={TABLE.qualified})

    Ledger(client, TABLE).prepare()

    assert client.created == []
    assert client.created_datasets == []


def test_record_binds_every_value_and_reads_the_account_from_the_session() -> None:
    client = RecordingClient()

    Ledger(client, TABLE).record(entry(release="v1.2.0"))

    [(sql, job_config)] = client.queries
    assert sql.startswith("INSERT INTO `acme.staging_migrations.bqmigrate_history`")
    assert "SESSION_USER()" in sql
    assert bound_values(job_config) == {
        "run_id": RUN_ID.hex,
        "action": "upgrade",
        "revision": "0002",
        "file_sha256": "ab" * 32,
        "release": "v1.2.0",
        "result": "applied",
    }


def test_applied_file_hashes_are_keyed_by_revision() -> None:
    client = RecordingClient(
        rows=[{"revision": "0001", "file_sha256": "aa"}, {"revision": "0002", "file_sha256": "bb"}]
    )

    hashes = Ledger(client, TABLE).applied_file_hashes()

    assert hashes == {"0001": "aa", "0002": "bb"}
    [(sql, job_config)] = client.queries
    assert "ORDER BY recorded_at DESC LIMIT 1" in sql
    assert bound_values(job_config) == {"action": "upgrade", "result": "applied"}
