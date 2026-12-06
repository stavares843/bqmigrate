# bqmigrate

BigQuery schema migrations for Python.

[![PyPI](https://img.shields.io/pypi/v/bqmigrate)](https://pypi.org/project/bqmigrate/)

![Terminal animation of bqmigrate running](https://raw.githubusercontent.com/stavares843/bqmigrate/main/docs/bqmigrate.gif)

## Install

```sh
pip install bqmigrate
```

or `uv add bqmigrate`. Python 3.12 or later.

## Works today

- **Tables declared in Python.** Each table's columns, modes, nested records, partitioning and
  clustering live in one spec, checked where it is declared, so a spec BigQuery would refuse fails
  on import.
- **Alembic revisions that know BigQuery.** In-place changes rendered from the spec (`add_column`,
  `drop_column`, `rename_column`, `widen_type`, defaults and descriptions), each safe to rerun. A
  change BigQuery cannot make in place, such as adding a REQUIRED column, is refused.
- **A cost limit on every statement.** Each query job is capped at a scan limit and labelled with
  the run id; a revision raises the limit explicitly, only around the statements that need more.
- **A ledger that cannot be rewritten.** Every applied revision is recorded with the hash of its
  file, and a run refuses to start when an applied revision was edited.
- **Table rebuilds for what `ALTER` cannot do.** The table is snapshotted, a copy is written as the
  spec declares it and checked against the spec and the row count, and only then swapped in. A table
  whose rows or attributes the rebuild would lose is refused before anything is written, and so is a
  swap when the table was written during the rebuild.
- **Drift checks per environment.** Each spec is compared with its live table, columns at every
  depth, description, partitioning and clustering. Drift an environment has accepted is listed, and
  the check fails on anything else, and on listed drift that is gone.
- **A plan for the next revision.** Each drift is named with how BigQuery can make it good: in place
  with a named operation, through a schema update, or by a rebuild, and which tables need rebuilding.
- **A command line.** `upgrade`, `pending`, `drift` and `plan`, each against one environment.

## Usage

Declare the tables:

```python
# myapp/schemas.py
from bqmigrate.spec import Column, Dataset, Table
from bqmigrate.types import ColumnType, Mode

EVENTS = Table(
    name="events",
    columns=(
        Column(name="id", type=ColumnType.STRING, mode=Mode.REQUIRED),
        Column(name="country", type=ColumnType.STRING),
    ),
    clustering=("id",),
)
ANALYTICS = Dataset(name="analytics", tables=(EVENTS,))
DATASETS = (ANALYTICS,)
```

Describe the project in `bqmigrate.toml`:

```toml
revisions = "migrations"
datasets = "myapp.schemas:DATASETS"

[environments.staging]
project = "acme-staging"
dataset_prefix = "staging_"
known_drift = "drift/staging.json"

[environments.production]
project = "acme"
```

`migrations/env.py` hands Alembic to the run:

```python
from bqmigrate.run import MigrationRun

MigrationRun.current().run_migrations()
```

A revision in `migrations/versions/` states its change in the spec's terms:

```python
from alembic.op import execute

from bqmigrate import operations
from bqmigrate.run import MigrationRun
from myapp.schemas import ANALYTICS, EVENTS

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    events = MigrationRun.current().environment.dataset(ANALYTICS).table(EVENTS)
    execute(operations.add_column(events, column=EVENTS.column("country")))
```

Then, per environment:

```sh
bqmigrate plan staging                       # what differs from the specs, and how to make it good
bqmigrate upgrade staging --release v1.4.0   # apply the pending revisions
bqmigrate drift staging                      # fail on drift the environment has not accepted
```

## Tests

`uv run pytest` runs the unit tests. The operations, drift check, rebuild and `upgrade` also run
against a real BigQuery project when `BQMIGRATE_TEST_PROJECT` names one the default credentials can
create datasets in:

```sh
BQMIGRATE_TEST_PROJECT=my-project uv run pytest tests/test_bigquery_integration.py
```

Each run creates datasets of its own and deletes them afterwards. The project needs billing enabled:
the ledger and Alembic's version table are written with DML, which a sandbox project refuses.
