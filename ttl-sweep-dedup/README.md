# ttl-sweep-dedup

The customer's TTL dedup (`state.set(id, True, ttl=...)` on first sight, drop when
present) on the quixstreams build pinned in `requirements.txt`, at-least-once, one partition, instrumented to time
every TTL sweep (`dev-planning/ttl-sweep-tombstone-traversal/spec.md` SF1).

- `main.py`: env, the publisher to `results`, the startup record, the read-back (and the
  index compaction with `COMPACT_INDEX_AT_START=true`) of the closed store, the dedup
  chain.
- `capture.py`: a `logging.Handler` that turns the SDK's own checkpoint and sweep log
  lines into one `sweep` record per checkpoint with writes.
- `observe.py`: the observer thread (`progress` records, the tombstone count the next
  `sweep` record carries).
- `store_tools.py`: RocksDB read-back, index compaction, page-cache evictor, the
  `COLD_READS` table options.
- `noise.py`: the storage probe, `python3 noise.py --probe`.

`Quix__Deployment__State__Path` is required and passed as `state_dir`. The consumer group
is `sweep-dedup-<RUN_ID>`; on Quix the SDK prefixes it with the workspace id, and the
store lives under `<state_dir>/<prefixed group>`. The read-back and the compaction use
the prefixed group from `app.config.consumer_group`. Variables are described in
`app.yaml`.

## Arm C

Arm C (spec §0b) runs this image on a Quix Streams source tree instead of the installed
build: `tools/sweep_local/compose.fix.yaml` mounts the tree read-only at `/qs` and sets
`PYTHONPATH=/qs`. The `startup` record's `qs_path` names the directory `quixstreams`
was imported from; `run_cell.py` stops when arm C's is not under `/qs/`. One build runs
A, then C, then B. Use a new `--letter`: a used run_id reuses its store and group.

    python tools/sweep_local/run_cell.py --wb 8 --path prepare --prefix l --letter b --with-c --qs-src C:/repos/quix-streams-wt-sc77537 --with-b
