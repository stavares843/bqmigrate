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

## Planned

- Table rebuilds for what `ALTER` cannot do, snapshot first and verified after.
- Drift checks between the specs and the live tables, per environment.
- A `plan` command listing which spec changes run in place, which need a rebuild, and which have no
  revision yet.
- A command line.
