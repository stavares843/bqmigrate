"""The `bqmigrate` command: upgrade, pending, drift and plan, each against one environment of `bqmigrate.toml`.

    bqmigrate upgrade staging --release v1.4.0
    bqmigrate pending production
    bqmigrate drift staging
    bqmigrate plan staging

It exits 0 when the command did what it says, 1 when it refused or found unknown drift, and 2 for a
command line it cannot read.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from google.cloud import bigquery

from bqmigrate.config import ProjectConfig
from bqmigrate.drift import DriftCheck
from bqmigrate.errors import MigrationError
from bqmigrate.plan import Planner
from bqmigrate.revisions import RevisionMarker
from bqmigrate.run import MigrationRun

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from contextlib import AbstractContextManager

    from bqmigrate.environment import Environment

type ClientFactory = Callable[[Environment], bigquery.Client]


def _client(environment: Environment) -> bigquery.Client:
    return bigquery.Client(project=environment.project, location=environment.location)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bqmigrate", description="BigQuery schema migrations.")
    parser.add_argument("--config", type=Path, default=Path(ProjectConfig.FILE_NAME), help="the project's config file")
    commands = parser.add_subparsers(dest="command", required=True)

    upgrade = commands.add_parser("upgrade", help="apply the revisions the environment has not had")
    upgrade.add_argument("environment")
    upgrade.add_argument("--target", default=RevisionMarker.HEAD.value, help="the last revision to apply")
    upgrade.add_argument("--release", help="what is being deployed, recorded in the ledger")

    pending = commands.add_parser("pending", help="list the revisions the environment has not had")
    pending.add_argument("environment")

    drift = commands.add_parser("drift", help="compare the specs with the environment's tables")
    drift.add_argument("environment")
    drift.add_argument("--accept", action="store_true", help="record every drift found as accepted")

    plan = commands.add_parser("plan", help="say how each drift would be made good")
    plan.add_argument("environment")
    return parser


class Cli:
    """One invocation, writing its results to `out`."""

    def __init__(self, config: ProjectConfig, *, client_factory: ClientFactory, out: TextIO) -> None:
        self._config = config
        self._client_factory = client_factory
        self._out = out

    def upgrade(self, name: str, *, target: str, release: str | None) -> None:
        """Apply the pending revisions up to `target`."""
        with self._open_run(name, release=release) as run:
            run.upgrade(self._config.revision_directory, target=target)
            self._write(f"applied {len(run.applied_revisions)}: {', '.join(run.applied_revisions) or 'none'}")

    def pending(self, name: str) -> None:
        """List the revisions not applied yet, in apply order."""
        with self._open_run(name, release=None) as run:
            revisions = run.pending(self._config.revision_directory)
        self._write("\n".join(revisions) if len(revisions) > 0 else "nothing pending")

    def drift(self, name: str, *, accept: bool) -> None:
        """Fail on drift the environment has not accepted, or record all of it as accepted.

        :raises DriftError: unknown drift, or accepted drift that is gone
        """
        check = self._drift_check(name)
        if accept:
            drifts = check.run()
            path = self._config.write_known_drift(name, drifts)
            self._write(f"{len(drifts)} drift accepted in {path}")
            return
        known = self._config.known_drift(name)
        check.raise_on_unknown(known)
        self._write(f"no unknown drift; {len(known)} accepted")

    def plan(self, name: str) -> None:
        """Every drift with how it would be made good, then the tables that need a rebuild."""
        environment = self._config.environment(name)
        datasets = self._config.load_datasets()
        drifts = DriftCheck(self._client_factory(environment), environment, datasets).run()
        changes = Planner(environment, datasets).plan(drifts)
        for change in changes:
            self._write(str(change))
        rebuilds = Planner.tables_to_rebuild(changes)
        self._write(f"{len(changes)} changes; rebuild: {', '.join(rebuilds) or 'none'}")

    def _drift_check(self, name: str) -> DriftCheck:
        environment = self._config.environment(name)
        return DriftCheck(self._client_factory(environment), environment, self._config.load_datasets())

    def _open_run(self, name: str, *, release: str | None) -> AbstractContextManager[MigrationRun]:
        settings = self._config.settings(name)
        return MigrationRun.open(
            self._config.environment(name), ledger_dataset=settings.ledger_dataset, release=release
        )

    def _write(self, line: str) -> None:
        self._out.write(f"{line}\n")


def main(
    argv: Sequence[str] | None = None,
    *,
    client_factory: ClientFactory = _client,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    """Run the command `argv` spells; the exit status is the return value."""
    arguments = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=err, format="%(message)s")
    try:
        cli = Cli(ProjectConfig.load(arguments.config), client_factory=client_factory, out=out)
        match arguments.command:
            case "upgrade":
                cli.upgrade(arguments.environment, target=arguments.target, release=arguments.release)
            case "pending":
                cli.pending(arguments.environment)
            case "drift":
                cli.drift(arguments.environment, accept=arguments.accept)
            case _:
                cli.plan(arguments.environment)
    except (MigrationError, FileNotFoundError) as error:
        err.write(f"bqmigrate: {error}\n")
        return 1
    return 0
