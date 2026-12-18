"""SDK log lines to measurement records, and crash classification (spec SF2, 8.4)."""

import logging
import re
import time
import traceback

MSG_LIMIT = 2000
TRACEBACK_LIMIT = 6000
CONTEXT_LOGGER = "quixstreams.processing.context"
CHECKPOINT_LOGGER = "quixstreams.checkpointing.checkpoint"
PARTITION_LOGGER = "quixstreams.state.rocksdb.partition"
APP_LOGGER = "quixstreams.app"
DEBUG_LOGGERS = (CONTEXT_LOGGER, CHECKPOINT_LOGGER, PARTITION_LOGGER, APP_LOGGER)
SWEEP_RE = re.compile(
    r"(\d+) expired entries on partition path=(\S+) now_ms=(\d+) budget=(\d+)"
)
FORCED_RE = re.compile(r"forced=(True|False)")
ELAPSED_RE = re.compile(r"time_elapsed=([\d.]+)s")

CRASH_KINDS = (
    ("fenced", ("_FENCED",)),
    ("lock", ("While lock file",)),
    ("msg_timed_out", ("_MSG_TIMED_OUT",)),
    ("max_poll", ("_MAX_POLL_EXCEEDED",)),
    ("illegal_generation", ("ILLEGAL_GENERATION",)),
    ("txn_abortable", ("TXN_REQUIRES_ABORT", "txn_requires_abort")),
)
CRASH_WHERE = (
    ("changelog_produce", r'state/recovery\.py", line \d+, in produce$'),
    ("commit_transaction", r"commit_transaction\("),
    ("producer_flush", r'checkpoint\.py", line \d+, in \w+\n.*_producer\.flush\('),
    ("store_open", r'rocksdb/partition\.py", line \d+, in (_init_rocksdb|_open\w*)$'),
)


class Capture(logging.Handler):
    """Turns the SDK's own log lines into `commit-start`, `checkpoint`, `rebalance`
    and `lib-log` records (spec SF2 capture table). It only enqueues via `put`.

    :param put: `Publisher.put`.
    :param counters: the dedup counters; `msgs_in` and `admitted` are read.
    :param partition_of: maps a store partition path to its partition number.
    """

    def __init__(self, put, counters: dict, partition_of) -> None:
        super().__init__(level=logging.DEBUG)
        self._put = put
        self._counters = counters
        self._partition_of = partition_of
        self._seq = 0
        self._marks = {"msgs_in": 0, "admitted": 0}
        self.current: dict | None = None
        self.last_commit_end_ms: int | None = None
        self.last_commit_s: float | None = None
        self.evicted_total = 0

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        name = record.name
        created_ms = int(record.created * 1000)
        if name == CONTEXT_LOGGER and msg.startswith("Committing a checkpoint"):
            self._open(msg, created_ms)
        elif name == PARTITION_LOGGER and msg.startswith("TTL sweep tombstoned"):
            self._sweep(msg, created_ms)
        elif name == CHECKPOINT_LOGGER and msg == "Checkpoint: flushing producer":
            self.current["prepare_end_ms"] = created_ms
        elif name == CONTEXT_LOGGER and msg.startswith("Committed a checkpoint"):
            self._close(msg, created_ms)
        elif name == APP_LOGGER and msg.startswith("Rebalancing:"):
            what = msg.removeprefix("Rebalancing: ").removesuffix(" partitions")
            self._put("rebalance", {"what": what, "created_ms": created_ms})
        level = record.levelno
        state_info = level >= logging.INFO and name.startswith("quixstreams.state")
        if level >= logging.WARNING or state_info:
            self._lib_log(record, msg, created_ms)

    def _open(self, msg: str, created_ms: int) -> None:
        self._seq += 1
        forced = FORCED_RE.search(msg).group(1) == "True"
        self.current = {
            "seq": self._seq,
            "forced": forced,
            "commit_start_ms": created_ms,
            "prepare_end_ms": None,
            "sweep_marks": [],
        }
        self._put(
            "commit-start",
            {"seq": self._seq, "commit_start_ms": created_ms, "forced": forced},
        )

    def _sweep(self, msg: str, created_ms: int) -> None:
        evicted, path, sweep_now_ms, budget = SWEEP_RE.search(msg).groups()
        mark = {
            "partition": self._partition_of(path),
            "evicted": int(evicted),
            "now_ms": int(sweep_now_ms),
            "budget": int(budget),
            "created_ms": created_ms,
        }
        self.current["sweep_marks"].append(mark)

    def _close(self, msg: str, created_ms: int) -> None:
        cp = self.current
        by_partition: dict[str, int] = {}
        for mark in cp["sweep_marks"]:
            key = str(mark["partition"])
            by_partition[key] = by_partition.get(key, 0) + mark["evicted"]
        evicted = sum(by_partition.values())
        elapsed = float(ELAPSED_RE.search(msg).group(1))
        gap_ms = None
        if self.last_commit_end_ms is not None:
            gap_ms = cp["commit_start_ms"] - self.last_commit_end_ms
        msgs_in = self._counters["msgs_in"]
        admitted = self._counters["admitted"]
        self._put(
            "checkpoint",
            {
                "seq": cp["seq"],
                "forced": cp["forced"],
                "commit_start_ms": cp["commit_start_ms"],
                "prepare_end_ms": cp["prepare_end_ms"],
                "commit_end_ms": created_ms,
                "commit_elapsed_s": elapsed,
                "prepare_ms": cp["prepare_end_ms"] - cp["commit_start_ms"],
                "post_prepare_ms": created_ms - cp["prepare_end_ms"],
                "gap_ms": gap_ms,
                "evicted_total": evicted,
                "evicted_by_partition": by_partition,
                "sweep_marks": cp["sweep_marks"],
                "msgs_in_delta": msgs_in - self._marks["msgs_in"],
                "admitted_delta": admitted - self._marks["admitted"],
            },
        )
        self._marks = {"msgs_in": msgs_in, "admitted": admitted}
        self.evicted_total += evicted
        self.last_commit_end_ms = created_ms
        self.last_commit_s = elapsed
        self.current = None

    def _lib_log(self, record: logging.LogRecord, msg: str, created_ms: int) -> None:
        if record.exc_info:
            msg = f"{msg}\n{logging.Formatter().formatException(record.exc_info)}"
        body = {
            "logger": record.name,
            "level": record.levelname,
            "msg": msg[:MSG_LIMIT],
            "created_ms": created_ms,
        }
        self._put("lib-log", body)


def install(capture: Capture) -> None:
    """Attach `capture` to the `quixstreams` logger and raise the four SDK loggers it
    parses to DEBUG. Call after `Application()`, which configures that logger.
    """
    logging.getLogger("quixstreams").addHandler(capture)
    for name in DEBUG_LOGGERS:
        logging.getLogger(name).setLevel(logging.DEBUG)


def classify(text: str) -> tuple[str, str]:
    """`(crash_kind, crash_where)` of a crash text; first match wins (spec 8.4)."""
    kinds = [k for k, needles in CRASH_KINDS if any(n in text for n in needles)]
    wheres = [w for w, pattern in CRASH_WHERE if re.search(pattern, text, re.M)]
    return (kinds + ["other"])[0], (wheres + ["other"])[0]


def crash_body(exc: Exception, capture: Capture) -> dict:
    """The `crash` body for the exception `app.run()` raised; call inside `except`."""
    text = traceback.format_exc()
    exc_msg = str(exc)
    kind, where = classify(f"{exc_msg}\n{text}")
    current = capture.current
    body = {
        "exc_type": type(exc).__name__,
        "exc_msg": exc_msg[:MSG_LIMIT],
        "traceback": text[-TRACEBACK_LIMIT:],
        "crash_kind": kind,
        "crash_where": where,
        "in_commit": current is not None,
        "commit_seq": None,
        "since_commit_start_ms": None,
    }
    if current is not None:
        body["commit_seq"] = current["seq"]
        since_ms = int(time.time() * 1000) - current["commit_start_ms"]
        body["since_commit_start_ms"] = since_ms
    return body
