"""TTL Stall Generator: one-shot seed, trigger and burst phases onto the dedup's input.

Spec: dev-planning/ttl-expiry-stall-repro/spec.md SF3. Every key goes to an explicit
partition with an explicit Kafka timestamp, so each partition's expiry backlog is an
exact count.
"""

import hashlib
import logging
import os
import socket
import time
import uuid
from collections import Counter
from importlib.metadata import version

from quixstreams import Application

logger = logging.getLogger("ttl_stall_generator")

ID_LENGTH = 56
PACE_EVERY = 1000
TAGS = {"seed": "s", "trigger": "t", "burst": "b"}


def env(name: str, default: str = "") -> str:
    """The variable's value; blank counts as unset, because the Portal stores blanks."""
    return os.environ.get(name, "").strip() or default


def now_ms() -> int:
    return int(time.time() * 1000)


def make_id(run_id: str, tag: str, p: int, i: int) -> str:
    """The 56-char key and id of key `i` on partition `p`; `tag` is SEED_TAG, t or b."""
    prefix = f"{run_id}-{tag}-p{p:03d}-{i:09d}-"
    digest = hashlib.blake2b(f"{run_id}:{tag}:{p}:{i}".encode(), digest_size=32)
    keep = ID_LENGTH - len(prefix)
    return prefix + digest.hexdigest()[:keep]


def seed_partitions(raw: str, partitions: int) -> list[int]:
    """`SEED_PARTITIONS`: blank = every partition, else the inclusive range `a-b`."""
    if not raw:
        return list(range(partitions))
    first, last = raw.split("-")
    return list(range(int(first), int(last) + 1))


class Phase:
    """Produces one phase's keys, paced, and reports the phase as `gen-phase` records.

    :param tag: the id tag of the phase's keys.
    :param rate: msgs/s cap, checked every `PACE_EVERY` messages; 0 = unpaced.
    :param t_event_ms: the phase's event time when known up front (the seed's T0);
        otherwise the timestamp of its first key.
    """

    def __init__(
        self,
        name: str,
        tag: str,
        rate: int,
        producer,
        topic,
        results,
        envelope: dict,
        t_event_ms: int | None,
    ) -> None:
        self.name = name
        self.t_event_ms = t_event_ms
        self._tag = tag
        self._rate = rate
        self._producer = producer
        self._topic = topic
        self._results = results
        self._envelope = envelope
        self._run_id = envelope["run_id"]
        self._key = f"{envelope['run_id']}:{envelope['scenario']}"
        self._per_partition: Counter = Counter()
        self._produced = 0
        self._first_produce_ms: int | None = None
        self._last_produce_ms: int | None = None
        self._started = time.monotonic()

    def emit(self, p: int, i: int, ts: int) -> None:
        """Produce key `i` of partition `p` with Kafka timestamp `ts`."""
        key = make_id(self._run_id, self._tag, p, i)
        value = {"id": key, "run_id": self._run_id, "phase": self.name, "p": p, "i": i}
        message = self._topic.serialize(key=key, value=value)
        self._producer.produce(
            topic=self._topic.name,
            key=message.key,
            value=message.value,
            partition=p,
            timestamp=ts,
        )
        wall = now_ms()
        if self._first_produce_ms is None:
            self._first_produce_ms = wall
            self.t_event_ms = self.t_event_ms or ts
        self._last_produce_ms = wall
        self._per_partition[p] += 1
        self._produced += 1
        if self._rate and self._produced % PACE_EVERY == 0:
            ahead = self._produced / self._rate - (time.monotonic() - self._started)
            time.sleep(max(ahead, 0))

    def flush(self) -> None:
        self._producer.flush()

    def report(self, state: str) -> None:
        """Produce a `gen-phase` record with `state` (`start` or `complete`)."""
        body = {
            "phase": self.name,
            "state": state,
            "t_event_ms": self.t_event_ms,
            "per_partition": {str(p): n for p, n in self._per_partition.items()},
            "produced": self._produced,
            "first_produce_ms": self._first_produce_ms,
            "last_produce_ms": self._last_produce_ms,
        }
        record = {**self._envelope, "wall_ms": now_ms(), "kind": "gen-phase", **body}
        message = self._results.serialize(key=self._key, value=record)
        self._producer.produce(
            topic=self._results.name,
            key=message.key,
            value=message.value,
        )

    def complete(self) -> None:
        """Flush the phase's keys, then report and flush its `complete` record."""
        self.flush()
        self.report("complete")
        self.flush()
        logger.info(
            "PHASE COMPLETE phase=%s produced=%d per_partition=%s",
            self.name,
            self._produced,
            dict(sorted(self._per_partition.items())),
        )


def run_seed(phase: Phase, partitions: list[int], keys_per_partition: int) -> None:
    """`keys_per_partition` keys on each of `partitions`, all at the seed T0."""
    for i in range(keys_per_partition):
        for p in partitions:
            phase.emit(p, i, phase.t_event_ms)


def run_trigger(phase: Phase, partitions: int, per_s: int, trickle_s: int) -> None:
    """One key per partition at now, flushed; then `per_s` new keys per partition
    every second for `trickle_s` seconds, each at now.
    """
    for p in range(partitions):
        phase.emit(p, 0, now_ms())
    phase.flush()
    i = 1
    deadline = time.monotonic() + trickle_s
    while time.monotonic() < deadline:
        second = time.monotonic()
        for _ in range(per_s):
            for p in range(partitions):
                phase.emit(p, i, now_ms())
            i += 1
        time.sleep(max(1 - (time.monotonic() - second), 0))


def run_burst(phase: Phase, partitions: int, count: int) -> None:
    """`count` keys round-robin over every partition, each at now."""
    for i in range(count):
        phase.emit(i % partitions, i, now_ms())


def main() -> None:
    loglevel = env("LOGLEVEL", "INFO")
    logging.basicConfig(
        level=loglevel,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    run_id = env("RUN_ID", "p0")
    scenario = env("SCENARIO", "P0")
    phase_name = env("PHASE", "seed")
    partitions = int(env("PARTITIONS", "8"))
    ttl_seconds = int(env("TTL_SECONDS", "3600"))
    seed_age_s = int(env("SEED_AGE_S", str(ttl_seconds + 3600)))
    rates = {
        "seed": int(env("SEED_RATE", "20000")),
        "trigger": 0,
        "burst": int(env("BURST_RATE", "1000")),
    }

    app = Application(loglevel=loglevel)
    topic = app.topic(
        env("output", "stall-in"), key_serializer="str", value_serializer="json"
    )
    results = app.topic(
        env("results", "stall-results"), key_serializer="str", value_serializer="json"
    )
    envelope = {
        "run_id": run_id,
        "scenario": scenario,
        "level": env("LEVEL", "L3"),
        "app": "gen",
        "instance_id": uuid.uuid4().hex,
        "hostname": socket.gethostname(),
        "qs_version": version("quixstreams"),
        "rocksdict_version": version("rocksdict"),
    }
    logger.info("Starting TTL Stall Generator %s / %s", run_id, scenario)
    logger.info("  PHASE %s, PARTITIONS %d", phase_name, partitions)
    logger.info("  quixstreams %s", envelope["qs_version"])
    logger.info("  output %s, results %s", topic.name, results.name)

    tags = {**TAGS, "seed": env("SEED_TAG", TAGS["seed"])}
    t0 = now_ms() - seed_age_s * 1000 if phase_name == "seed" else None
    with app.get_producer() as producer:
        phase = Phase(
            phase_name,
            tags[phase_name],
            rates[phase_name],
            producer,
            topic,
            results,
            envelope,
            t0,
        )
        phase.report("start")
        if phase_name == "seed":
            keys = int(env("KEYS_PER_PARTITION", "200000"))
            run_seed(phase, seed_partitions(env("SEED_PARTITIONS"), partitions), keys)
        elif phase_name == "trigger":
            per_s = int(env("TRICKLE_PER_PARTITION_PER_S", "2"))
            run_trigger(phase, partitions, per_s, int(env("TRICKLE_S", "600")))
        else:
            run_burst(phase, partitions, int(env("BURST_COUNT", "66000")))
        phase.complete()

    if env("EXIT_WHEN_DONE", "false").lower() != "true":
        while True:
            time.sleep(60)


if __name__ == "__main__":
    main()
