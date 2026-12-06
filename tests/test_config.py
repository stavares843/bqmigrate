import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from bqmigrate.config import ConfigError, ProjectConfig
from bqmigrate.drift import Drift, DriftKind

SPECS = """
from bqmigrate.spec import Column, Dataset, Table
from bqmigrate.types import ColumnType

EVENTS = Table(name="events", columns=(Column(name="id", type=ColumnType.STRING),))
DATASETS = (Dataset(name="analytics", tables=(EVENTS,)),)
NOT_SPECS = ["analytics"]
"""


def write_config(directory: Path, module: str, attribute: str = "DATASETS") -> Path:
    (directory / f"{module}.py").write_text(SPECS)
    path = directory / ProjectConfig.FILE_NAME
    path.write_text(
        f'revisions = "migrations"\ndatasets = "{module}:{attribute}"\n\n'
        '[environments.staging]\nproject = "acme"\ndataset_prefix = "staging_"\nknown_drift = "drift/staging.json"\n\n'
        '[environments.production]\nproject = "acme-prod"\n'
    )
    return path


@pytest.fixture(autouse=True)
def restore_import_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))


def test_the_config_reads_its_environments_relative_to_its_file(tmp_path: Path) -> None:
    config = ProjectConfig.load(write_config(tmp_path, "specs_environments"))

    assert config.revision_directory == tmp_path.resolve() / "migrations"
    staging = config.environment("staging")
    assert (staging.project, staging.dataset_prefix, staging.location) == ("acme", "staging_", "US")
    assert config.settings("production").ledger_dataset == "migrations"


def test_an_unknown_environment_names_the_ones_there_are(tmp_path: Path) -> None:
    config = ProjectConfig.load(write_config(tmp_path, "specs_unknown"))

    with pytest.raises(ConfigError, match="no environment 'dev'; the config has production, staging"):
        config.environment("dev")


def test_the_datasets_are_imported_from_the_project(tmp_path: Path) -> None:
    datasets = ProjectConfig.load(write_config(tmp_path, "specs_import")).load_datasets()

    assert [dataset.name for dataset in datasets] == ["analytics"]


def test_an_attribute_holding_no_specs_is_refused(tmp_path: Path) -> None:
    config = ProjectConfig.load(write_config(tmp_path, "specs_wrong", attribute="NOT_SPECS"))

    with pytest.raises(ConfigError, match="specs_wrong:NOT_SPECS is not a sequence of Dataset specs"):
        config.load_datasets()


def test_a_malformed_datasets_reference_is_refused(tmp_path: Path) -> None:
    path = write_config(tmp_path, "specs_malformed")
    path.write_text(path.read_text().replace('"specs_malformed:DATASETS"', '"specs_malformed.DATASETS"'))

    with pytest.raises(ValidationError, match="datasets"):
        ProjectConfig.load(path)


def test_known_drift_round_trips_through_its_file(tmp_path: Path) -> None:
    config = ProjectConfig.load(write_config(tmp_path, "specs_known"))
    drifts = [
        Drift(table="acme.staging_analytics.events", kind=DriftKind.COLUMN_NOT_DECLARED, column="x", found="INT64")
    ]

    assert config.known_drift("staging") == []
    written = config.write_known_drift("staging", drifts)

    assert written == tmp_path.resolve() / "drift" / "staging.json"
    assert config.known_drift("staging") == drifts


def test_an_environment_without_a_known_drift_file_cannot_accept_drift(tmp_path: Path) -> None:
    config = ProjectConfig.load(write_config(tmp_path, "specs_no_file"))

    assert config.known_drift("production") == []
    with pytest.raises(ConfigError, match="no known_drift file"):
        config.write_known_drift("production", [])
