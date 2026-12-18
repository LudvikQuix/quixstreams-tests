"""RocksDB helpers: the cold table options, the startup read-back, the index compaction
and the page-cache evictor (spec §5.3, §5.5)."""

import os
import re
import time

from quixstreams.state.rocksdb import RocksDBOptions
from rocksdict import (
    AccessType,
    BlockBasedOptions,
    BottommostLevelCompaction,
    CompactOptions,
    Options,
    Rdict,
    ReadOptions,
)

TTL_INDEX_CF = "__ttl_index__"
METADATA_CF = "__metadata__"
# state/rocksdb/metadata.py:22; the value is the 8-byte big-endian event-time ms.
HIGH_WATER_KEY = b"__ttl_high_water_ms__"
BLOOM_BITS_PER_KEY = 10
LEVELS = 7
MEM_DELETES = (
    "rocksdb.num-deletes-active-mem-table",
    "rocksdb.num-deletes-imm-mem-tables",
)
DELETIONS_RE = re.compile(r"# deletions=(\d+)")


def cold_table(opts: Options) -> None:
    """`rocksdict_options_callback` for COLD_READS: no block cache, the SDK's bloom
    filter (options.py:369-376)."""
    table = BlockBasedOptions()
    table.disable_cache()
    table.set_bloom_filter(BLOOM_BITS_PER_KEY, True)
    opts.set_block_based_table_factory(table)


def store_dirs(state_path: str, group: str) -> list[str]:
    """Every directory under `<state_path>/<group>` that holds a RocksDB `CURRENT`."""
    root = os.path.join(state_path, group)
    return sorted(d for d, _, files in os.walk(root) if "CURRENT" in files)


def open_store(path: str, options: RocksDBOptions, access: AccessType) -> Rdict:
    """The store at `path`, with `options` for the DB and every column family."""
    opts = options.to_options()
    cfs = {name: opts for name in Rdict.list_cf(path, opts)}
    return Rdict(path, opts, column_families=cfs, access_type=access)


def index_stats(index: Rdict) -> dict:
    """Tombstones, files per level and key estimate of the index CF handle `index`.

    SST tombstones are `# deletions` of `rocksdb.aggregated-table-properties`, because
    rocksdict's `live_files()` has no column-family field.
    """
    by_level = {
        str(n): int(index.property_value(f"rocksdb.num-files-at-level{n}"))
        for n in range(LEVELS)
    }
    aggregated = index.property_value("rocksdb.aggregated-table-properties")
    return {
        "tombstones_mem": sum(index.property_int_value(p) for p in MEM_DELETES),
        "tombstones_sst": int(DELETIONS_RE.search(aggregated).group(1)),
        "files_by_level": by_level,
        "l0_files": by_level["0"],
        "est_keys": index.property_int_value("rocksdb.estimate-num-keys"),
    }


class Evictor:
    """Drops the page cache of every live SST of a store. One fd is kept per file and
    closed once the file is no longer live."""

    def __init__(self) -> None:
        self._fds: dict[str, int] = {}

    def evict(self, path: str, db: Rdict) -> None:
        """`POSIX_FADV_DONTNEED` on every live SST of the store `db` at `path`."""
        live = {
            os.path.join(path, os.path.basename(f["name"])) for f in db.live_files()
        }
        for name in self._fds.keys() - live:
            os.close(self._fds.pop(name))
        for name in live:
            if name not in self._fds:
                self._fds[name] = os.open(name, os.O_RDONLY)
            os.posix_fadvise(self._fds[name], 0, 0, os.POSIX_FADV_DONTNEED)

    def close(self) -> None:
        for fd in self._fds.values():
            os.close(fd)
        self._fds.clear()


def readback(
    path: str, options: RocksDBOptions, when: str, compact_ms: float | None = None
) -> dict:
    """The `readback` body of the closed store at `path` (spec §5.3, §7.2).

    Opens it read-only, drops its SST pages, then times one traversal of the index
    range every sweep reads, `[b"", high_water + 1)` (partition.py:5274-5287).
    """
    access = AccessType.read_only(error_if_log_file_exist=False)
    db = open_store(path, options, access)
    index = db.get_column_family(TTL_INDEX_CF)
    stats = index_stats(index)
    metadata = db.get_column_family(METADATA_CF)
    high_water = int.from_bytes(metadata[HIGH_WATER_KEY], "big")
    default_est_keys = db.property_int_value("rocksdb.estimate-num-keys")
    evictor = Evictor()
    evictor.evict(path, db)
    read_opt = ReadOptions()
    read_opt.set_iterate_upper_bound((high_water + 1).to_bytes(8, "big"))
    start = time.perf_counter()
    live = sum(1 for _ in index.keys(from_key=b"", read_opt=read_opt))
    traversal_ms = (time.perf_counter() - start) * 1000
    evictor.close()
    db.close()
    return {
        "when": when,
        "store_path": path,
        "index_tombstones_mem": stats["tombstones_mem"],
        "index_tombstones_sst": stats["tombstones_sst"],
        "index_l0_files": stats["l0_files"],
        "index_files_by_level": stats["files_by_level"],
        "index_est_keys": stats["est_keys"],
        "default_est_keys": default_est_keys,
        "high_water_ms": high_water,
        "live_index_le_high_water": live,
        "cold_traversal_ms": round(traversal_ms, 3),
        "compact_ms": compact_ms,
    }


def compact_index(path: str, options: RocksDBOptions) -> float:
    """Compact the index CF of the closed store at `path` into its bottom level, which
    drops every tombstone and the entries it covers. Returns the time in ms."""
    db = open_store(path, options, AccessType.read_write())
    compact = CompactOptions()
    compact.set_bottommost_level_compaction(BottommostLevelCompaction.force())
    start = time.perf_counter()
    db.get_column_family(TTL_INDEX_CF).compact_range(None, None, compact)
    compact_ms = (time.perf_counter() - start) * 1000
    db.close()
    return round(compact_ms, 3)
