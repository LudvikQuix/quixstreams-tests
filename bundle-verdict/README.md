# Bundle Verdict

A **Job** in the BYOX PR-bundle chain
([spec](../dev-planning/byox-pr-bundle-chain/spec.md) §6.5, §7.5). It reads `bundle-raw`,
`bundle-windows` and `bundle-updates` in one `app.run(timeout=…, count=…, metadata=True)`,
reads `public.<POSTGRES_TABLE_PREFIX>_<RUN_ID>` with psycopg2, prints one table and exits
0 only if every gated check passes.

| check | fix | PASS rule | coverage (must be > 0) |
|---|---|---|---|
| V1 | #1209 | every row's `row_ts` is its reading's `ts`, else its message's Kafka timestamp | ts-less readings directly after a ts-bearing one |
| V2 | #1207 | every reading landed; no NULL `humidity`/`ts` where the raw reading had a value | readings with `humidity` absent or `null` |
| V3 | #1211 | no duplicate window; per device, starts step by `STEP_MS`; last end after last reading | distinct ends, when `DURATION_MS % STEP_MS != 0` (needs >= 10) |
| V4 | #1213 | per window, `.current()` counts run 1..n in offset order | readings more than `GRACE_MS + STEP_MS` behind the running max |
| H1 | DCM health | every device row has a `threshold` | device rows; `SKIPPED` when `EXPECT_ENRICHMENT=false` |

A coverage below the minimum is `FAIL not exercised`. Duplicated `reading_id`s in
`bundle-raw` mean the generator restarted inside one `RUN_ID`: the Job prints
`INVALID RUN — rerun with a new RUN_ID` and exits 1.

The closer key `<RUN_ID>-closer` is not a device: it is excluded from V3 and H1.

One record per check plus `{"run_id", "check": "summary", "verdict"}` is published to
`output`. The rules are pure functions in `checks.py`; `main.py` does the Kafka and
Postgres I/O. Variables are described in `app.yaml`.
