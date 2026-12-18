"""Observer thread: a `progress` record every STATS_INTERVAL_S (spec §7.2)."""

import logging
import threading
import time

from store_tools import TTL_INDEX_CF, index_stats

logger = logging.getLogger("ttl_sweep_dedup")

DB_PROPS = {
    "running_compactions": "rocksdb.num-running-compactions",
    "running_flushes": "rocksdb.num-running-flushes",
}
INDEX_PROPS = {
    "compaction_pending": "rocksdb.compaction-pending",
    "index_mem_bytes": "rocksdb.cur-size-active-mem-table",
    "index_mem_entries": "rocksdb.num-entries-active-mem-table",
}


def proc_stats() -> dict:
    """Page-cache bytes of the container's cgroup; RSS and `rchar` of the process."""
    with open("/sys/fs/cgroup/memory.stat") as fh:
        memory = dict(line.split() for line in fh)
    with open("/proc/self/status") as fh:
        status = dict(line.split(":", 1) for line in fh)
    with open("/proc/self/io") as fh:
        io = dict(line.split(": ") for line in fh.read().splitlines())
    return {
        "cgroup_file_bytes": int(memory["file"]),
        "rss_bytes": int(status["VmRSS"].split()[0]) * 1024,
        "io_rchar": int(io["rchar"]),
    }


def store_stats(partition) -> dict:
    """Properties of the open store partition. The index CF handle is the one the SDK
    cached on its first use (partition.py:4980-4998); before that only the DB-wide
    counters are read."""
    db = partition._db
    body = {k: db.property_int_value(p) for k, p in DB_PROPS.items()}
    index = partition._cf_cache.get(TTL_INDEX_CF)
    if index is None:
        return body
    stats = index_stats(index)
    return {
        **body,
        **{k: index.property_int_value(p) for k, p in INDEX_PROPS.items()},
        "index_tombstones": stats["tombstones_mem"] + stats["tombstones_sst"],
        "index_l0_files": stats["l0_files"],
    }


class Observer:
    """Daemon thread: every `interval_s` a `progress` record, the `latest` tombstone
    and L0 counts for the capture, and one INFO status line. A failed tick publishes
    `observer-error` and goes on.

    :param put: `Publisher.put`.
    :param counters: the dedup counters, written by the main thread.
    :param capture: the `Capture`; `evicted_total` and `last_commit_s` are read.
    :param partition: returns the assigned store partition, or None.
    :param latest: shared with the capture; written here.
    """

    def __init__(
        self,
        put,
        counters: dict,
        capture,
        partition,
        latest: dict,
        interval_s: float,
        label: str,
    ) -> None:
        self._put = put
        self._counters = counters
        self._capture = capture
        self._partition = partition
        self._latest = latest
        self._interval_s = interval_s
        self._label = label

    def start(self) -> None:
        threading.Thread(target=self._run, name="sweep-observer", daemon=True).start()

    def _run(self) -> None:
        while True:
            time.sleep(self._interval_s)
            try:
                self._tick()
            except Exception as exc:
                self._put("observer-error", {"error": f"{type(exc).__name__}: {exc}"})

    def _tick(self) -> None:
        partition = self._partition()
        store = store_stats(partition) if partition is not None else {}
        self._latest["tombstones"] = store.get("index_tombstones")
        self._latest["l0_files"] = store.get("index_l0_files")
        counters = self._counters
        self._put(
            "progress",
            {
                "msgs_in": counters["msgs_in"],
                "admitted": counters["admitted"],
                "suppressed": counters["suppressed"],
                "evicted_total": self._capture.evicted_total,
                **store,
                **proc_stats(),
            },
        )
        logger.info(
            "%s admitted=%d evicted_total=%d tombstones=%s l0=%s last_commit_s=%s",
            self._label,
            counters["admitted"],
            self._capture.evicted_total,
            store.get("index_tombstones"),
            store.get("index_l0_files"),
            self._capture.last_commit_s,
        )
