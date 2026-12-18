# ttl-stall-generator

One-shot producer for the TTL expiry-stall rig
(`dev-planning/ttl-expiry-stall-repro/spec.md` SF3). A plain script around
`app.get_producer()`: every key goes to an explicit partition with an explicit Kafka
timestamp, which a realtime `Source` cannot do.

| `PHASE` | produces |
|---|---|
| `seed` | `KEYS_PER_PARTITION` keys on each of `SEED_PARTITIONS`, all at `T0 = now - SEED_AGE_S`, at `SEED_RATE` msgs/s |
| `trigger` | one key per partition at now, flushed; then `TRICKLE_PER_PARTITION_PER_S` new keys per partition per second for `TRICKLE_S` |
| `burst` | `BURST_COUNT` keys round-robin at `BURST_RATE` msgs/s, at now |

Keys and ids are 56 chars: `<RUN_ID>-<tag>-p<ppp>-<iiiiiiiii>-` plus a blake2b hex cut
to length; tag `SEED_TAG` (default `s`), `t` or `b`. A `gen-phase` record goes to `results` before and after
the phase, then the log says `PHASE COMPLETE`. The Service idles afterwards unless
`EXIT_WHEN_DONE=true` (L2).

`LEVEL` (default `L3`) labels the `gen-phase` envelope; only the L2 compose sets it, so
it is not a Portal variable.
