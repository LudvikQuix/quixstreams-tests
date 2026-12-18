"""TTL Sweep Dedup: the customer's TTL dedup on one partition, instrumented to time every
TTL sweep (dev-planning/ttl-sweep-tombstone-traversal/spec.md SF1).

Every measurement record goes to `results` through a non-transactional producer.
`capture.py` turns the SDK's log lines into `sweep` records, `observe.py` publishes the
store properties, `store_tools.py` reads and compacts the closed store before the run.
"""

import logging
import os
import queue
import socket
import threading
import time
import uuid
from datetime import timedelta
from importlib.metadata import version

import quixstreams
from quixstreams import Application
from quixstreams.state.rocksdb import RocksDBOptions

from capture import Capture, crash_body, install
from noise import probe
from observe import Observer
from store_tools import Evictor, cold_table, compact_index, readback, store_dirs

logger = logging.getLogger("ttl_sweep_dedup")

MIB = 1024 * 1024
COMMIT_INTERVAL_S = 0.5
MAX_POLL_INTERVAL_MS = 900_000


def env(name: str, default: str = "") -> str:
    """The variable's value; blank counts as unset, because the Portal stores blanks."""
    return os.environ.get(name, "").strip() or default


def flag(name: str, default: str) -> bool:
    """True when the variable (or `default`) is `true`."""
    return env(name, default).lower() == "true"


def now_ms() -> int:
    """Wall clock in epoch milliseconds."""
    return int(time.time() * 1000)


class Publisher:
    """Thread-safe `put`; one daemon thread drains the queue to `topic` through a
    non-transactional `app.get_producer()`.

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
            name="sweep-publisher",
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
                fs_type, mount_source, _ = right.split(" ", 2)
                best = {
                    "mount_point": point,
                    "fs_type": fs_type,
                    "mount_source": mount_source,
                    "mount_options": fields[5],
                }
    return best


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


def startup_readbacks(
    put, state_path: str, group: str, options: RocksDBOptions, compact: bool
) -> None:
    """A `readback` of every closed store of `group`; with `compact`, its index CF is
    compacted and read back again (spec §5.3 runs 2 and 4).

    `group` is `app.config.consumer_group`: on Quix it carries the workspace prefix,
    and `StateStoreManager` names the state folder after it.
    """
    for path in store_dirs(state_path, group):
        put("readback", readback(path, options, "startup"))
        if compact:
            compact_ms = compact_index(path, options)
            put("readback", readback(path, options, "after_compact", compact_ms))


def main() -> None:
    loglevel = env("LOGLEVEL", "INFO")
    logging.basicConfig(
        level=loglevel,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    run_id = env("RUN_ID", "l2dev")
    arm = env("ARM", "build")
    ttl_seconds = int(env("TTL_SECONDS", "43200"))
    ttl = timedelta(seconds=ttl_seconds)
    write_buffer_mib = int(env("WRITE_BUFFER_MIB", "8"))
    tombstones_on = flag("TTL_CHANGELOG_TOMBSTONES", "true")
    cold = flag("COLD_READS", "true")
    compact = flag("COMPACT_INDEX_AT_START", "false")
    probe_mib = int(env("PROBE_MIB", "0"))
    state_path_env = os.environ["Quix__Deployment__State__Path"]
    state_path = os.path.realpath(state_path_env)
    sweep_path = "prepare" if tombstones_on else "flush"
    qs_path = os.path.dirname(quixstreams.__file__)

    rocksdb_options = RocksDBOptions(
        write_buffer_size=write_buffer_mib * MIB,
        ttl_changelog_tombstones=tombstones_on,
        rocksdict_options_callback=cold_table if cold else None,
    )
    app = Application(
        consumer_group=f"sweep-dedup-{run_id}",
        auto_offset_reset="latest",
        processing_guarantee="at-least-once",
        commit_interval=COMMIT_INTERVAL_S,
        state_dir=state_path,
        rocksdb_options=rocksdb_options,
        consumer_extra_config={"max.poll.interval.ms": MAX_POLL_INTERVAL_MS},
        loglevel=loglevel,
    )
    input_topic = app.topic(
        env("input", "sweep-in"), key_deserializer="str", value_deserializer="json"
    )
    output_topic = app.topic(
        env("output", "sweep-out"), key_serializer="str", value_serializer="json"
    )
    results_topic = app.topic(
        env("results", "sweep-results"), key_serializer="str", value_serializer="json"
    )

    envelope = {
        "run_id": run_id,
        "arm": arm,
        "level": env("LEVEL", "L3"),
        "app": "dedup",
        "instance_id": uuid.uuid4().hex,
        "hostname": socket.gethostname(),
        "qs_version": version("quixstreams"),
        "rocksdict_version": version("rocksdict"),
    }
    publisher = Publisher(envelope, app, results_topic, f"{run_id}:{arm}")
    publisher.start()
    counters = {"msgs_in": 0, "admitted": 0, "suppressed": 0}
    latest = {"tombstones": None, "l0_files": None}

    def partition():
        return next(iter(store_partitions(app).values()), None)

    evictor = Evictor()

    def evict() -> None:
        assigned = partition()
        evictor.evict(assigned.path, assigned._db)

    measuring = cold and arm != "build"
    on_commit = evict if measuring else (lambda: None)
    capture = Capture(publisher.put, counters, latest, sweep_path, on_commit)
    install(capture)

    config = app.config
    mount = mount_of(state_path)
    probed = probe(os.path.join(state_path, ".probe"), probe_mib) if probe_mib else {}
    publisher.put(
        "startup",
        {
            "qs_path": qs_path,
            "state_dir": str(config.state_dir),
            "state_path_env": state_path_env,
            "state_enabled": os.environ.get("Quix__Deployment__State__Enabled"),
            "consumer_group": config.consumer_group,
            "processing_guarantee": config.processing_guarantee,
            "commit_interval_s": config.commit_interval,
            "max_poll_interval_ms": MAX_POLL_INTERVAL_MS,
            "write_buffer_mib": write_buffer_mib,
            "ttl_changelog_tombstones": tombstones_on,
            "sweep_path": sweep_path,
            "cold_reads": cold,
            "compact_index_at_start": compact,
            "prefix_target": int(env("PREFIX_TARGET", "0")),
            "storage_label": env("STORAGE_LABEL", "platform"),
            "ttl_seconds": ttl_seconds,
            "fs_type": mount["fs_type"],
            "mount_source": mount["mount_source"],
            "mount_options": mount["mount_options"],
            "probe_seq_read_mib_s": probed.get("seq_read_mib_s"),
            "probe_read_4k_p50_ms": probed.get("read_4k_p50_ms"),
        },
    )
    logger.info("Starting TTL Sweep Dedup %s / %s", run_id, arm)
    logger.info("  quixstreams %s from %s", envelope["qs_version"], qs_path)
    logger.info("  state_dir %s", state_path)
    logger.info("  mount %s", mount)

    startup_readbacks(
        publisher.put, state_path, config.consumer_group, rocksdb_options, compact
    )

    def count_in(value: dict) -> None:
        counters["msgs_in"] += 1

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

    interval_s = float(env("STATS_INTERVAL_S", "5"))
    label = f"{run_id}/{arm}"
    observer = Observer(
        publisher.put, counters, capture, partition, latest, interval_s, label
    )
    observer.start()
    try:
        app.run()
    except Exception as exc:
        publisher.put("crash", crash_body(exc, capture))
        raise
    finally:
        publisher.close()


if __name__ == "__main__":
    main()
