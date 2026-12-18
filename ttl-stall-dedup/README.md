# ttl-stall-dedup

The customer's TTL dedup (`state.set(id, True, ttl=...)` on first sight, drop when
present) on the quixstreams build pinned in `requirements.txt`, exactly-once by default, instrumented for the TTL
expiry-stall rig (`dev-planning/ttl-expiry-stall-repro/spec.md` SF1, SF2).

- `main.py`: the P0 volume probe at startup, the dedup chain, the non-transactional
  publisher to `results`, and the observer thread (`progress`, `rocksdb-log`, one INFO
  status line per tick for the Portal log view).
- `capture.py`: a `logging.Handler` on the `quixstreams` logger that turns the SDK's own
  DEBUG lines into `commit-start`, `checkpoint` and `rebalance` records, forwards library
  warnings as `lib-log`, and classifies a crash.

`Quix__Deployment__State__Path` is required and passed as `state_dir`. The consumer group
is `stall-dedup-<RUN_ID>`; a new `RUN_ID` gives a fresh store and changelog. Change
replicas or any variable only while the deployment is Stopped. Variables are described
in `app.yaml`.
