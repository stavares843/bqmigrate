# bqmigrate

BigQuery schema migrations for Python.

- **Tables declared in Python.** Each table's columns, modes, nested records, partitioning and
  clustering live in one spec, the single source of truth for its schema.
- **Revisions that know BigQuery.** Alembic revisions whose operations run in place when BigQuery
  can make the change, and rebuild the table, snapshot first and verified after, when it cannot.
- **A cost limit on every statement.** Each query job is capped at a scan limit, raised explicitly
  only around the statements that need more.
- **A ledger that cannot be rewritten.** Every applied revision is recorded with the hash of its
  file, and an applied revision that was edited is refused.
- **Drift checks.** The live tables are compared with their specs in each environment.

Status: pre-alpha, under construction.
