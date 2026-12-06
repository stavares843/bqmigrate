"""A project's `bqmigrate.toml`: where its revisions and specs are, and its environments.

    revisions = "migrations"
    datasets = "myapp.schemas:DATASETS"

    [environments.staging]
    project = "acme-staging"
    dataset_prefix = "staging_"
    location = "EU"
    known_drift = "drift/staging.json"

Paths are relative to the file. `datasets` names a sequence of `Dataset` specs as `module:attribute`,
imported with the file's directory on the import path.
"""

from __future__ import annotations

import importlib
import json
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from bqmigrate.drift import Drift
from bqmigrate.environment import Environment
from bqmigrate.errors import MigrationError
from bqmigrate.spec import Dataset

_KNOWN_DRIFT = TypeAdapter(list[Drift])
_DATASETS = TypeAdapter(Sequence[Dataset])


class ConfigError(MigrationError):
    """A `bqmigrate.toml` that names something that is not there."""


class EnvironmentSettings(BaseModel):
    """One environment's entry: what `Environment` takes, the ledger's dataset and its known drift file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    project: str = Field(min_length=1)
    dataset_prefix: str = ""
    location: str = "US"
    ledger_dataset: str = Field(default="migrations", min_length=1)
    known_drift: Path | None = None


class ProjectConfig(BaseModel):
    """The whole file, with `root` the directory it was read from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    FILE_NAME: ClassVar[str] = "bqmigrate.toml"

    root: Path
    revisions: Path
    datasets: str = Field(pattern=r"^[\w.]+:\w+$")
    environments: dict[str, EnvironmentSettings] = Field(min_length=1)

    @classmethod
    def load(cls, path: Path) -> Self:
        """The config in `path`.

        :raises FileNotFoundError: there is no such file
        :raises ValidationError: the file does not hold a config
        """
        with path.open("rb") as file:
            values = tomllib.load(file)
        return cls.model_validate({**values, "root": path.parent.resolve()})

    @property
    def revision_directory(self) -> Path:
        """The Alembic script directory, holding `env.py` and `versions/`."""
        return self.root / self.revisions

    def settings(self, name: str) -> EnvironmentSettings:
        """The settings of the environment named `name`.

        :raises ConfigError: no environment has that name
        """
        settings = self.environments.get(name)
        if settings is None:
            raise ConfigError(f"no environment {name!r}; the config has {', '.join(sorted(self.environments))}")
        return settings

    def environment(self, name: str) -> Environment:
        """The environment named `name`.

        :raises ConfigError: no environment has that name
        """
        settings = self.settings(name)
        return Environment(
            name=name, project=settings.project, dataset_prefix=settings.dataset_prefix, location=settings.location
        )

    def load_datasets(self) -> list[Dataset]:
        """The dataset specs `datasets` names, imported with `root` on the import path.

        :raises ConfigError: the attribute is missing or does not hold dataset specs
        """
        module_name, attribute = self.datasets.split(":")
        root = str(self.root)
        if root not in sys.path:
            sys.path.insert(0, root)
        module = importlib.import_module(module_name)
        datasets: object = getattr(module, attribute, None)
        try:
            # Strict: the specs are taken as declared, never rebuilt from other shapes.
            return list(_DATASETS.validate_python(datasets, strict=True))
        except ValidationError as error:
            raise ConfigError(f"{self.datasets} is not a sequence of Dataset specs") from error

    def known_drift(self, name: str) -> list[Drift]:
        """The drift environment `name` has accepted, empty when it lists none or its file does not exist yet."""
        path = self.settings(name).known_drift
        if path is None or not (self.root / path).exists():
            return []
        return _KNOWN_DRIFT.validate_json((self.root / path).read_bytes())

    def write_known_drift(self, name: str, drifts: Sequence[Drift]) -> Path:
        """Record `drifts` as environment `name`'s accepted drift.

        :raises ConfigError: the environment names no known drift file
        """
        path = self.settings(name).known_drift
        if path is None:
            raise ConfigError(f"environment {name!r} has no known_drift file to write")
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        entries = [drift.model_dump(mode="json") for drift in drifts]
        target.write_text(json.dumps(entries, indent=2) + "\n")
        return target
