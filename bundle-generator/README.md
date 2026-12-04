# Bundle Generator

A **Service** that produces one run of the BYOX PR-bundle chain into `bundle-raw`
([spec](../dev-planning/byox-pr-bundle-chain/spec.md) §6.2).

1. If `CONFIG_API_URL` is set, it POSTs one DCM configuration per device
   (`{"threshold": 20.0 + i, "unit": "C"}`, `valid_from` 2020-01-01) and logs
   `SEEDED key=… status=…`, then sleeps `CONFIG_SETTLE_S`.
2. It produces `MESSAGE_COUNT` messages, round-robin over `DEVICE_COUNT` keys. Each value is
   a JSON list of 1-3 readings; each reading is on time, late (`ts` `LATE_DELAY_MS` behind)
   or ts-less, and has a humidity value, `null`, or no humidity key.
3. It produces one closer (`<RUN_ID>-closer`) `CLOSER_JUMP_MS` past the last message, logs
   `RUN COMPLETE` with the counts, and idles until stopped. A Service that exits is
   restarted by the platform and would replay the run.

All randomness comes from `random.Random(SEED)`. Variables are described in `app.yaml`.
