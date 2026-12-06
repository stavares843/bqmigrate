from __future__ import annotations

import io
import json
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest

from bqmigrate.cli import main
from bqmigrate.run import MigrationRun
from tests.fakes import LiveTables
from tests.test_drift import USERS as LIVE_USERS
from tests.test_drift import resource

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from bqmigrate.environment import Environment

SPECS = """
from bqmigrate.spec import Column, Dataset, Table
from bqmigrate.types import ColumnType

USERS = Table(name="users", columns=(Column(name="id", type=ColumnType.STRING),))
ORDERS = Table(name="orders", columns=(Column(name="id", type=ColumnType.STRING),), clustering=("id",))
DATASETS = (Dataset(name="analytics", tables=(USERS, ORDERS)),)
"""
CONFIG = """revisions = "migrations"
datasets = "{module}:DATASETS"

[environments.staging]
project = "acme"
dataset_prefix = "staging_"
known_drift = "drift/staging.json"
"""


@pytest.fixture
def config(tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(sys, "path", list(sys.path))
    module = f"specs_{request.node.name}"
    (tmp_path / f"{module}.py").write_text(SPECS)
    path = tmp_path / "bqmigrate.toml"
    path.write_text(CONFIG.format(module=module))
    return path


def run(config: Path, *arguments: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    client = LiveTables({"acme.staging_analytics.users": resource(LIVE_USERS)})
    status = main(["--config", str(config), *arguments], client_factory=lambda _: client, out=out, err=err)
    return status, out.getvalue(), err.getvalue()


def test_unknown_drift_fails_naming_it(config: Path) -> None:
    status, _, err = run(config, "drift", "staging")

    assert status == 1
    assert "unknown drift: acme.staging_analytics.orders: table_missing" in err


def test_accepted_drift_passes_until_it_is_gone(config: Path) -> None:
    accepted = run(config, "drift", "staging", "--accept")
    check = run(config, "drift", "staging")

    assert accepted == (0, f"1 drift accepted in {config.parent.resolve() / 'drift' / 'staging.json'}\n", "")
    assert check == (0, "no unknown drift; 1 accepted\n", "")
    assert json.loads((config.parent / "drift" / "staging.json").read_text())[0]["kind"] == "table_missing"


def test_plan_lists_each_change_and_the_rebuilds(config: Path) -> None:
    status, out, _ = run(config, "plan", "staging")

    assert status == 0
    assert out == (
        "acme.staging_analytics.orders: table_missing, declared None, found None "
        "-> in place with operations.create_table\n"
        "1 changes; rebuild: none\n"
    )


def test_an_unknown_environment_is_refused(config: Path) -> None:
    status, _, err = run(config, "plan", "dev")

    assert status == 1
    assert "no environment 'dev'" in err


def test_a_missing_config_is_refused(tmp_path: Path) -> None:
    status, _, err = run(tmp_path / "absent.toml", "plan", "staging")

    assert status == 1
    assert "absent.toml" in err


def test_upgrade_opens_a_run_on_the_environment_and_reports_what_applied(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[dict[str, object]] = []

    class AppliedRun:
        applied_revisions: list[str] = ["0001", "0002"]  # noqa: RUF012

        def upgrade(self, directory: Path, *, target: str) -> None:
            opened.append({"directory": directory, "target": target})

    @contextmanager
    def open_run(environment: Environment, **options: str | None) -> Generator[AppliedRun, None, None]:
        opened.append({"environment": environment.name, **options})
        yield AppliedRun()

    monkeypatch.setattr(MigrationRun, "open", open_run)

    status, out, _ = run(config, "upgrade", "staging", "--release", "v2")

    assert (status, out) == (0, "applied 2: 0001, 0002\n")
    assert opened == [
        {"environment": "staging", "ledger_dataset": "migrations", "release": "v2"},
        {"directory": config.parent.resolve() / "migrations", "target": "head"},
    ]


def test_a_command_line_it_cannot_read_exits_2(config: Path) -> None:
    with pytest.raises(SystemExit) as exited:
        run(config, "downgrade", "staging")

    assert exited.value.code == 2
