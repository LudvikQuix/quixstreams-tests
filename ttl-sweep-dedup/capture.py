"""SDK log lines to one `sweep` record per checkpoint with writes (spec §5.4)."""

import logging
import re
import traceback

MSG_LIMIT = 2000
TRACEBACK_LIMIT = 6000
CHECKPOINT_LOGGER = "quixstreams.checkpointing.checkpoint"
PARTITION_LOGGER = "quixstreams.state.rocksdb.partition"
APP_LOGGER = "quixstreams.app"
DEBUG_LOGGERS = (CHECKPOINT_LOGGER, PARTITION_LOGGER, APP_LOGGER)

# checkpoint.py:488, :570, :653 (DEBUG).
SINKS = "Checkpoint: flushing sinks"
PRODUCER = "Checkpoint: flushing producer"
CONSUMER = "Checkpoint: committing consumer"
# checkpoint.py:439-444; the phases are _PhaseTimer.__str__ (:111-112), 2 decimals.
COMMIT_RE = re.compile(r"^Checkpoint: commit took ([\d.]+)s \((.*)\)$")
PHASE_RE = re.compile(r"(\w+)=([\d.]+)s")
# partition.py:5058-5070 (_log_sweep); logged only when evicting or >= 1 s.
SWEEP_RE = re.compile(
    r"^TTL sweep (?:evicted|tombstoned) (\d+) expired entries on partition "
    r"path=\S+ now_ms=\d+ budget=\d+ visited=(\d+) duration=([\d.]+)s"
)
# partition.py:4257-4263; on the OFF path it follows the sweep (:4238-4250).
FLUSHING = "Flushing state changes to the disk"


def rchar() -> int:
    """`rchar` of this process, the first line of /proc/self/io."""
    with open("/proc/self/io") as fh:
        return int(fh.readline().split()[1])


class Capture(logging.Handler):
    """Turns the SDK's own log lines into `sweep`, `rebalance` and `lib-log` records.

    :param put: `Publisher.put`.
    :param counters: the dedup counters; `admitted` is read.
    :param latest: the observer's last `tombstones` and `l0_files`.
    :param sweep_path: `prepare` (ON path) or `flush` (OFF path).
    :param on_commit: called on the main thread after every commit.
    """

    def __init__(
        self, put, counters: dict, latest: dict, sweep_path: str, on_commit
    ) -> None:
        super().__init__(level=logging.DEBUG)
        self._put = put
        self._counters = counters
        self._latest = latest
        self._sweep_path = sweep_path
        self._on_commit = on_commit
        self._seq = 0
        self._admitted_mark = 0
        self.current: dict | None = None
        self.evicted_total = 0
        self.last_commit_s: float | None = None

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        name = record.name
        created = record.created
        if name == CHECKPOINT_LOGGER:
            if msg == SINKS:
                self._open(created)
            elif msg == PRODUCER:
                self._mark("producer", created)
            elif msg == CONSUMER:
                self._mark("consumer", created)
            elif msg.startswith("Checkpoint: commit took"):
                self._close(msg, created)
        elif name == PARTITION_LOGGER:
            if msg.startswith("TTL sweep "):
                evicted, visited, duration_s = SWEEP_RE.search(msg).groups()
                self.current["sweep"] = (int(evicted), int(visited), float(duration_s))
            elif msg.startswith(FLUSHING):
                self._mark("flushing", created)
        elif name == APP_LOGGER and msg.startswith("Rebalancing:"):
            what = msg.removeprefix("Rebalancing: ").removesuffix(" partitions")
            self._put("rebalance", {"what": what, "created_ms": int(created * 1000)})
        level = record.levelno
        state_info = level >= logging.INFO and name.startswith("quixstreams.state")
        if level >= logging.WARNING or state_info:
            self._lib_log(record, msg, created)

    def _open(self, created: float) -> None:
        self._seq += 1
        self.current = {
            "seq": self._seq,
            "sinks": created,
            "rchar_sinks": rchar(),
            "admitted": self._counters["admitted"],
            "tombstones": self._latest["tombstones"],
            "l0_files": self._latest["l0_files"],
            "sweep": None,
        }

    def _mark(self, what: str, created: float) -> None:
        self.current[what] = created
        self.current[f"rchar_{what}"] = rchar()

    def _close(self, msg: str, created: float) -> None:
        cp = self.current
        total, phases_text = COMMIT_RE.match(msg).groups()
        cp["closed"] = created
        cp["total"] = float(total)
        phases = {k: float(v) for k, v in PHASE_RE.findall(phases_text)}
        admitted_delta = cp["admitted"] - self._admitted_mark
        self._admitted_mark = cp["admitted"]
        self.evicted_total += cp["sweep"][0] if cp["sweep"] else 0
        self.last_commit_s = cp["total"]
        if admitted_delta > 0 and "state_flush" in phases:
            body = self._sweep_body(cp, phases)
            self._put("sweep", {**body, "admitted_delta": admitted_delta})
        self.current = None
        self._on_commit()

    def _sweep_body(self, cp: dict, phases: dict) -> dict:
        """The `sweep` record (spec §5.4 table); times are log-record timestamps."""
        state_flush = phases["state_flush"]
        if self._sweep_path == "prepare":
            start, end = cp["sinks"], cp["producer"]
            read_bytes = cp["rchar_producer"] - cp["rchar_sinks"]
        else:
            start, end = cp["closed"] - state_flush, cp["flushing"]
            read_bytes = cp["rchar_flushing"] - cp["rchar_consumer"]
        duration_ms = (end - start) * 1000
        source, visited, evicted = "timestamps", 0, 0
        if cp["sweep"]:
            evicted, visited, duration_s = cp["sweep"]
            duration_ms = duration_s * 1000
            source = "sweep_line"
        return {
            "seq": cp["seq"],
            "sweep_path": self._sweep_path,
            "start_ms": round(start * 1000, 3),
            "end_ms": round(end * 1000, 3),
            "sweep_duration_ms": round(duration_ms, 3),
            "duration_source": source,
            "state_prepare_ms": round((cp["producer"] - cp["sinks"]) * 1000, 3),
            "state_flush_ms": round(state_flush * 1000, 3),
            "commit_total_ms": round(cp["total"] * 1000, 3),
            "visited": visited,
            "evicted": evicted,
            "noise": "off",
            "read_bytes": read_bytes,
            "tombstones_at_sweep": cp["tombstones"],
            "l0_files": cp["l0_files"],
        }

    def _lib_log(self, record: logging.LogRecord, msg: str, created: float) -> None:
        if record.exc_info:
            msg = f"{msg}\n{logging.Formatter().formatException(record.exc_info)}"
        body = {
            "logger": record.name,
            "level": record.levelname,
            "msg": msg[:MSG_LIMIT],
            "created_ms": int(created * 1000),
        }
        self._put("lib-log", body)


def install(capture: Capture) -> None:
    """Attach `capture` to the `quixstreams` logger and raise the SDK loggers it parses
    to DEBUG. Call after `Application()`, which configures that logger.
    """
    logging.getLogger("quixstreams").addHandler(capture)
    for name in DEBUG_LOGGERS:
        logging.getLogger(name).setLevel(logging.DEBUG)


def crash_body(exc: Exception, capture: Capture) -> dict:
    """The `crash` body for the exception `app.run()` raised; call inside `except`."""
    current = capture.current
    return {
        "exc_type": type(exc).__name__,
        "exc_msg": str(exc)[:MSG_LIMIT],
        "traceback": traceback.format_exc()[-TRACEBACK_LIMIT:],
        "in_commit": current is not None,
        "commit_seq": current["seq"] if current is not None else None,
    }
