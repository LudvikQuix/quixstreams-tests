# Bundle Sink

A **Service** in the BYOX PR-bundle chain
([spec](../dev-planning/byox-pr-bundle-chain/spec.md) §6.4) that writes `bundle-rows` to
Bundle PostgreSQL with QS's `PostgreSQLSink`.

Copied from `quix-samples/python/destinations/postgres/main.py`, constructor whole
(including the connect callbacks), without `dotenv`. Differences:

- `table_name` is a callable: `<POSTGRES_TABLE_PREFIX>_<run_id>`, a fresh table per run.
- `schema_auto_update=True`, `primary_key_columns=()` and `upsert_on_primary_key=False`
  are constants. A plain insert keeps every write visible.
- `include_metadata` stays `True`, adding the `__key` and `timestamp` columns.
- Batch size comes from `Application(commit_interval=BATCH_TIMEOUT, commit_every=BATCH_SIZE)`.

The sink never creates a column for a value that is `None` in every row it has seen, so
on L2 (no DCM) the table has no `threshold` or `unit` column.

Variables are described in `app.yaml`.
