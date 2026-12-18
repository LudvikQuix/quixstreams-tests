# ttl-stall-verdict

A **Job** of the TTL expiry-stall rig (`dev-planning/ttl-expiry-stall-repro/spec.md` SF4,
section 8.5). It reads `stall-results` from earliest with a fresh consumer group
(`<CONSUMER_GROUP_PREFIX>-<8 hex>`) per start, groups the records by `run_id`, and prints:

1. the P0 table, one row per `volume-probe` record;
2. the status table, the latest `progress` per instance;
3. the scenario table, one row per run, with the section 8.5 columns and verdict rules;
4. the first three crash messages of every run that crashed, and the per-minute series
   of every S5 run.

One record per scenario row (S5 rows carry `series`) plus a `summary` record go to
`output`. Exit 0 when every requested run has a `startup` record, else 1. A REFUTED
hypothesis is a result, not a rig failure.
