# bqmigrate

BigQuery schema migrations for Python.

Status: pre-alpha, under construction. Not ready for production use.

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

## Planned

- A command line: `upgrade`, `drift` and `plan` per environment.
- A test suite against a real BigQuery project.
