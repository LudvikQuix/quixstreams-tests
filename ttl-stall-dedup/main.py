"""TTL Stall Dedup: the customer's TTL dedup, instrumented for the stall rig.

Spec: dev-planning/ttl-expiry-stall-repro/spec.md. Every measurement record goes to
`results` through a non-transactional producer, so an aborted EOS transaction cannot
take the evidence with it. `capture.py` turns the SDK's log lines into records.
"""

import logging
import os
import queue
import socket
import statistics
import threading
import time
import uuid
from datetime import timedelta
from importlib.metadata import version

from quixstreams import Application, message_context
from quixstreams.state.rocksdb import RocksDBOptions
from rocksdict import Rdict

from capture import Capture, crash_body, install

logger = logging.getLogger("ttl_stall_dedup")

MIB = 1024 * 1024
FSYNC_ROUNDS = 200
PEERS_DELAY_S = 30
LOG_CHUNK_BYTES = 8000
TTL_INDEX_CF = "__ttl_index__"
ESTIMATE_KEYS = "rocksdb.estimate-num-keys"
PARTITION_PROPERTIES = {
    "running_compactions": "rocksdb.num-running-compactions",
    "running_flushes": "rocksdb.num-running-flushes",
    "mem_tables_bytes": "rocksdb.cur-size-all-mem-tables",
    "pending_compaction_bytes": "rocksdb.estimate-pending-compaction-bytes",
}
ROCKSDB_OVERRIDE_VARS = (
    ("MAX_EVICTIONS_PER_FLUSH", "max_evictions_per_flush"),
    ("OPEN_MAX_RETRIES", "open_max_retries"),
    ("BLOCK_CACHE_SIZE", "block_cache_size"),
)
CONSUMER_VARS = (
    ("MAX_POLL_INTERVAL_MS", "max.poll.interval.ms"),
    ("SESSION_TIMEOUT_MS", "session.timeout.ms"),
)


def env(name: str, default: str = "") -> str:
    """The variable's value; blank counts as unset, because the Portal stores blanks."""
    return os.environ.get(name, "").strip() or default


def now_ms() -> int:
    return int(time.time() * 1000)


class Publisher:
    """Thread-safe `put`; one daemon thread drains the queue to `topic`.

    The thread owns an `app.get_producer()`, which is non-transactional, so a record
    survives an aborted checkpoint transaction.

    :param envelope: merged into every record.
    :param key: message key of every record.
    """

    def __init__(self, envelope: dict, app: Application, topic, key: str) -> None:
        self._envelope = envelope
        self._queue: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            args=(app, topic, key),
            name="stall-publisher",
            daemon=True,
        )

    def put(self, kind: str, body: dict) -> None:
        self._queue.put({**self._envelope, "wall_ms": now_ms(), "kind": kind, **body})

    def start(self) -> None:
        self._thread.start()

    def close(self, timeout_s: float = 15.0) -> None:
        """Produce everything already queued, flush, and stop the thread."""
        self._stop.set()
        self._thread.join(timeout_s)

    def _run(self, app: Application, topic, key: str) -> None:
        with app.get_producer() as producer:
            while not (self._stop.is_set() and self._queue.empty()):
                try:
                    record = self._queue.get(timeout=1)
                except queue.Empty:
                    producer.poll(0)
                    continue
                message = topic.serialize(key=key, value=record)
                producer.produce(topic=topic.name, key=message.key, value=message.value)
            producer.flush()


def mount_of(path: str) -> dict:
    """The mountinfo entry whose mount point is the longest prefix of `path`."""
    best: dict = {}
    with open("/proc/self/mountinfo") as fh:
        for line in fh:
            left, right = line.rstrip("\n").split(" - ", 1)
            fields = left.split()
            point = fields[4]
            inside = path == point or path.startswith(point.rstrip("/") + "/")
            if inside and len(point) >= len(best.get("mount_point", "")):
                fs_type, mount_source, super_options = right.split(" ", 2)
                best = {
                    "mount_point": point,
                    "fs_type": fs_type,
                    "mount_source": mount_source,
                    "mount_options": fields[5],
                    "super_options": super_options,
                }
    return best


def write_test(path: str, mib: int) -> float:
    """MiB/s of `mib` 1 MiB writes from one reused buffer, one fsync and close."""
    block = os.urandom(MIB)
    start = time.perf_counter()
    with open(path, "wb") as fh:
        for _ in range(mib):
            fh.write(block)
        fh.flush()
        os.fsync(fh.fileno())
    elapsed = time.perf_counter() - start
    os.remove(path)
    return round(mib / elapsed, 1)


def fsync_test(path: str) -> tuple[float, float]:
    """(p50, p99) in ms of `FSYNC_ROUNDS` times (append 4 KiB, fsync)."""
    block = os.urandom(4096)
    latencies = []
    with open(path, "ab") as fh:
        for _ in range(FSYNC_ROUNDS):
            start = time.perf_counter()
            fh.write(block)
            fh.flush()
            os.fsync(fh.fileno())
            latencies.append((time.perf_counter() - start) * 1000)
    os.remove(path)
    cuts = statistics.quantiles(latencies, n=100)
    return round(cuts[49], 3), round(cuts[98], 3)


def list_peers(marker_dir: str, hostname: str) -> list[str]:
    """Marker names of other hosts; the probe's `.bin` scratch files are skipped."""
    names = os.listdir(marker_dir)
    return sorted(n for n in names if n != hostname and not n.endswith(".bin"))


def volume_probe(state_path: str, marker_dir: str, instance_id: str) -> dict:
    """The `volume-probe` body (spec SF1 steps 2-6); writes this host's marker last."""
    hostname = socket.gethostname()
    write_mb = int(env("PROBE_WRITE_MB", "64"))
    os.makedirs(marker_dir, exist_ok=True)
    stats = os.statvfs(state_path)
    body = {
        "state_path": state_path,
        **mount_of(state_path),
        "volume_total_bytes": stats.f_blocks * stats.f_frsize,
        "volume_free_bytes": stats.f_bavail * stats.f_frsize,
        "seq_write_mib_s": None,
        "fsync_4k_p50_ms": None,
        "fsync_4k_p99_ms": None,
    }
    if write_mb > 0:
        write_path = os.path.join(marker_dir, f"write-{hostname}.bin")
        body["seq_write_mib_s"] = write_test(write_path, write_mb)
        p50, p99 = fsync_test(os.path.join(marker_dir, f"fsync-{hostname}.bin"))
        body["fsync_4k_p50_ms"], body["fsync_4k_p99_ms"] = p50, p99
    with open(os.path.join(marker_dir, hostname), "w") as fh:
        fh.write(instance_id)
    body["peers_seen"] = list_peers(marker_dir, hostname)
    return body


def store_partitions(app: Application) -> dict:
    """`{partition number: store partition}` of every open store.

    Each registry level is copied with `list()`: a rebalance on the main thread
    mutates it while the observer thread reads it.
    """
    out = {}
    for stream_stores in list(app._state_manager.stores.values()):
        for store in list(stream_stores.values()):
            for number, partition in list(store.partitions.items()):
                out[number] = partition
    return out


def proc_stats() -> dict:
    """Cumulative `/proc/self/io` counters and `VmRSS` of the whole process."""
    with open("/proc/self/io") as fh:
        io = dict(line.split(": ") for line in fh.read().splitlines())
    with open("/proc/self/status") as fh:
        status = dict(line.split(":", 1) for line in fh)
    return {
        "io_read_bytes": int(io["read_bytes"]),
        "io_write_bytes": int(io["write_bytes"]),
        "io_rchar": int(io["rchar"]),
        "io_wchar": int(io["wchar"]),
        "rss_bytes": int(status["VmRSS"].split()[0]) * 1024,
    }


def partition_props(partition) -> dict:
    """The spec 8.4 RocksDB properties of one store partition."""
    db = partition._db
    props = {f: db.property_int_value(p) for f, p in PARTITION_PROPERTIES.items()}
    props["est_keys_default"] = db.property_int_value(ESTIMATE_KEYS)
    props["est_keys_ttl_index"] = None
    if TTL_INDEX_CF in partition.list_column_families():
        index = db.get_column_family(TTL_INDEX_CF)
        props["est_keys_ttl_index"] = index.property_int_value(ESTIMATE_KEYS)
    return props


def log_chunks(data: bytes, base: int) -> list[tuple[int, str]]:
    """Whole-line `(file offset, text)` chunks of at most `LOG_CHUNK_BYTES` bytes."""
    chunks = []
    start = 0
    while start < len(data):
        end = min(start + LOG_CHUNK_BYTES, len(data))
        cut = data.rfind(b"\n", start, end)
        if end < len(data) and cut >= start:
            end = cut + 1
        chunks.append((base + start, data[start:end].decode(errors="replace")))
        start = end
    return chunks


class Observer:
    """Daemon thread: `volume-peers` once `PEERS_DELAY_S` after start, then every
    `STATS_INTERVAL_S` a `progress` record, the `rocksdb-log` tail while it is active
    and one INFO status line. A failed tick publishes `observer-error` and goes on.

    :param put: `Publisher.put`.
    :param counters: the dedup counters, written by the main thread.
    """

    def __init__(
        self,
        app: Application,
        put,
        counters: dict,
        capture: Capture,
        marker_dir: str,
    ) -> None:
        self._app = app
        self._put = put
        self._counters = counters
        self._capture = capture
        self._marker_dir = marker_dir
        self._run_id = env("RUN_ID", "p0")
        self._interval_s = float(env("STATS_INTERVAL_S", "10"))
        self._log_tail_ms = float(env("LOG_TAIL_S", "0")) * 1000
        self._log_partition = int(env("LOG_TAIL_PARTITION", "0"))
        self._log_offset = 0
        self._peers_at = time.monotonic() + PEERS_DELAY_S
        self._peers_done = False

    def start(self) -> None:
        threading.Thread(target=self._run, name="stall-observer", daemon=True).start()

    def _run(self) -> None:
        while True:
            time.sleep(self._interval_s)
            try:
                self._tick()
            except Exception as exc:
                self._put("observer-error", {"error": f"{type(exc).__name__}: {exc}"})

    def _tick(self) -> None:
        if not self._peers_done and time.monotonic() >= self._peers_at:
            peers = list_peers(self._marker_dir, socket.gethostname())
            self._put("volume-peers", {"peers_seen": peers})
            self._peers_done = True
        parts = store_partitions(self._app)
        counters = self._counters
        self._put(
            "progress",
            {
                "msgs_in": counters["msgs_in"],
                "admitted": counters["admitted"],
                "suppressed": counters["suppressed"],
                **proc_stats(),
                "partitions": {str(n): partition_props(p) for n, p in parts.items()},
            },
        )
        if self._tailing() and self._log_partition in parts:
            self._tail(parts[self._log_partition])
        logger.info(
            "%s msgs_in=%d admitted=%d suppressed=%d evicted_total=%d last_commit_s=%s",
            self._run_id,
            counters["msgs_in"],
            counters["admitted"],
            counters["suppressed"],
            self._capture.evicted_total,
            self._capture.last_commit_s,
        )

    def _tailing(self) -> bool:
        first = self._counters["first_message_ms"]
        open_ended = first is None or now_ms() < first + self._log_tail_ms
        return self._log_tail_ms > 0 and open_ended

    def _tail(self, partition) -> None:
        with open(os.path.join(partition.path, "LOG"), "rb") as fh:
            fh.seek(self._log_offset)
            data = fh.read()
        end = data.rfind(b"\n") + 1
        number = self._log_partition
        for offset, text in log_chunks(data[:end], self._log_offset):
            body = {"partition": number, "file_offset": offset, "text": text}
            self._put("rocksdb-log", body)
        self._log_offset += end


def main() -> None:
    loglevel = env("LOGLEVEL", "INFO")
    logging.basicConfig(
        level=loglevel,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    run_id = env("RUN_ID", "p0")
    scenario = env("SCENARIO", "P0")
    ttl_seconds = int(env("TTL_SECONDS", "3600"))
    ttl = timedelta(seconds=ttl_seconds)
    state_path = os.path.realpath(os.environ["Quix__Deployment__State__Path"])
    marker_dir = os.path.join(state_path, ".stall-probe", run_id)

    commit_interval = env("COMMIT_INTERVAL_S")
    transaction_timeout = env("TRANSACTION_TIMEOUT_MS")
    producer_config = {}
    if transaction_timeout:
        producer_config["transaction.timeout.ms"] = int(transaction_timeout)
    consumer_config = {k: int(env(var)) for var, k in CONSUMER_VARS if env(var)}
    overrides = {k: int(env(var)) for var, k in ROCKSDB_OVERRIDE_VARS if env(var)}
    rocksdb_options = RocksDBOptions(**overrides) if overrides else None
    optional = {"commit_interval": float(commit_interval)} if commit_interval else {}

    app = Application(
        consumer_group=f"stall-dedup-{run_id}",
        auto_offset_reset="latest",
        processing_guarantee=env("PROCESSING_GUARANTEE", "exactly-once"),
        state_dir=state_path,
        rocksdb_options=rocksdb_options,
        producer_extra_config=producer_config or None,
        consumer_extra_config=consumer_config or None,
        loglevel=loglevel,
        **optional,
    )
    input_topic = app.topic(
        env("input", "stall-in"), key_deserializer="str", value_deserializer="json"
    )
    output_topic = app.topic(
        env("output", "stall-out"), key_serializer="str", value_serializer="json"
    )
    results_topic = app.topic(
        env("results", "stall-results"), key_serializer="str", value_serializer="json"
    )

    instance_id = uuid.uuid4().hex
    envelope = {
        "run_id": run_id,
        "scenario": scenario,
        "level": env("LEVEL", "L3"),
        "app": "dedup",
        "instance_id": instance_id,
        "hostname": socket.gethostname(),
        "qs_version": version("quixstreams"),
        "rocksdict_version": version("rocksdict"),
    }
    publisher = Publisher(envelope, app, results_topic, f"{run_id}:{scenario}")
    publisher.start()
    counters = {"msgs_in": 0, "admitted": 0, "suppressed": 0, "first_message_ms": None}

    def partition_of(path: str) -> int | None:
        parts = store_partitions(app).items()
        return next((n for n, p in parts if p.path == path), None)

    capture = Capture(publisher.put, counters, partition_of)
    install(capture)

    config = app.config
    producer_cfg = config.producer_extra_config
    consumer_cfg = config.consumer_extra_config
    effective = rocksdb_options or RocksDBOptions()
    publisher.put(
        "startup",
        {
            "state_dir": str(config.state_dir),
            "consumer_group": config.consumer_group,
            "processing_guarantee": config.processing_guarantee,
            "commit_interval_s": config.commit_interval,
            "transaction_timeout_ms": producer_cfg.get("transaction.timeout.ms"),
            "max_poll_interval_ms": consumer_cfg.get("max.poll.interval.ms"),
            "session_timeout_ms": consumer_cfg.get("session.timeout.ms"),
            "max_evictions_per_flush": effective.max_evictions_per_flush,
            "open_max_retries": effective.open_max_retries,
            "open_retry_backoff_s": effective.open_retry_backoff,
            "block_cache_size": effective.block_cache_size,
            "ttl_seconds": ttl_seconds,
            "throttle_label": env("THROTTLE_LABEL") or None,
            "has_cancel_all_background": hasattr(Rdict, "cancel_all_background"),
        },
    )
    logger.info("Starting TTL Stall Dedup %s / %s", run_id, scenario)
    logger.info("  quixstreams %s, state_dir %s", envelope["qs_version"], state_path)
    logger.info("  consumer group %s", config.consumer_group)

    probe = volume_probe(state_path, marker_dir, instance_id)
    publisher.put("volume-probe", probe)
    logger.info("  volume probe %s", probe)

    seen: set[int] = set()

    def count_in(value: dict) -> None:
        counters["msgs_in"] += 1
        context = message_context()
        if context.partition not in seen:
            if not seen:
                counters["first_message_ms"] = now_ms()
            seen.add(context.partition)
            body = {"partition": context.partition, "offset": context.offset}
            publisher.put("partition-first", body)

    def dedup(value: dict, state) -> bool:
        if state.get(value["id"]) is not None:
            counters["suppressed"] += 1
            return False
        state.set(value["id"], True, ttl=ttl)
        counters["admitted"] += 1
        return True

    sdf = app.dataframe(input_topic)
    sdf = sdf.update(count_in)
    sdf = sdf.filter(dedup, stateful=True)
    sdf = sdf.apply(lambda value: {"id": value["id"], "run_id": value["run_id"]})
    sdf.to_topic(output_topic)

    Observer(app, publisher.put, counters, capture, marker_dir).start()
    try:
        app.run()
    except Exception as exc:
        publisher.put("crash", crash_body(exc, capture))
        raise
    finally:
        publisher.close()


if __name__ == "__main__":
    main()
