"""TTL Stall Verdict: one row per run from `stall-results` (spec 8.5).

Reads every record with one `app.run(timeout=..., count=..., metadata=True)`, prints
the P0, status and scenario tables, publishes one record per scenario row plus a
summary, and exits 1 only when a requested run has no `startup` record.
"""

import logging
import os
import re
import sys
from collections import defaultdict
from datetime import UTC, datetime
from importlib.metadata import version
from itertools import pairwise
from operator import itemgetter
from uuid import uuid4

from quixstreams import Application

logger = logging.getLogger("ttl_stall_verdict")

MIB = 1024 * 1024
GIB = 1024 * MIB
DEFAULT_TIMEOUT_MS = 60000
ABORT_CADENCE_S = 10
MINUTES = range(-1, 10)
SEEDED = {"S0", "S1", "S1x", "S2", "S3", "S4a", "S4b"}
H1 = {"S1", "S1x", "S2"}
THROTTLED = {"S2", "S4b"}
LOCK_WARNING = "cannot acquire a lock"
LOG_TS_RE = re.compile(r"^(\d{4}/\d{2}/\d{2}-\d{2}:\d{2}:\d{2}\.\d{6})")
WALL = itemgetter("wall_ms")
SETTINGS = (
    ("pg", "processing_guarantee"),
    ("ci", "commit_interval_s"),
    ("tt", "transaction_timeout_ms"),
    ("mpi", "max_poll_interval_ms"),
    ("st", "session_timeout_ms"),
    ("mepf", "max_evictions_per_flush"),
    ("omr", "open_max_retries"),
    ("bcs", "block_cache_size"),
    ("thr", "throttle_label"),
)
SCENARIO_COLUMNS = """scenario run_id level settings instances restarts seeded evicted
drained trigger_commit_s max_commit_s max_prepare_s max_evicted_per_flush drain_s
drain_rate_per_s crashes first_crash_kind first_crash_where lock_warnings verdict
note""".split()
P0_COLUMNS = """run_id hostname fs_type mount_source mount_options seq_write_mib_s
fsync_4k_p50_ms fsync_4k_p99_ms volume_total_gb peers_seen shared_volume""".split()
STATUS_COLUMNS = """run_id hostname instance wall_ms msgs_in admitted suppressed
io_write_mib rss_mib partitions""".split()
SERIES_COLUMNS = """minute io_write_mib_per_min io_read_mib_per_min
log_events_per_min""".split()


def env(name: str, default: str = "") -> str:
    """The variable's value; blank counts as unset, because the Portal stores blanks."""
    return os.environ.get(name, "").strip() or default


def cell(value) -> str:
    """A table cell: `-` for None, lower-case booleans, floats to 2 decimals."""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def print_table(columns: list[str], rows: list[dict]) -> None:
    print(" | ".join(columns))
    for row in rows:
        print(" | ".join(cell(row[c]) for c in columns))


def by_kind(records: list[dict]) -> dict[str, list[dict]]:
    kinds: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        kinds[record["kind"]].append(record)
    return kinds


def completed(kinds: dict, phase: str) -> list[dict]:
    """The run's `gen-phase` records that completed `phase`."""
    gen = kinds["gen-phase"]
    return [r for r in gen if r["phase"] == phase and r["state"] == "complete"]


def timeout_s(startup: dict) -> float:
    """The transaction timeout the dedup ran with; null means librdkafka's 60 s."""
    return (startup["transaction_timeout_ms"] or DEFAULT_TIMEOUT_MS) / 1000


def shared_volume(kinds: dict) -> bool:
    """True when an instance listed a peer host that published its own startup."""
    hosts = {r["hostname"] for r in kinds["startup"]}
    listings = kinds["volume-probe"] + kinds["volume-peers"]
    return any(peer in hosts for r in listings for peer in r["peers_seen"])


def p0_rows(run_id: str, kinds: dict) -> list[dict]:
    """One row per `volume-probe`, with the peers that instance ever listed."""
    shared = shared_volume(kinds)
    peers: dict[str, set] = defaultdict(set)
    for r in kinds["volume-probe"] + kinds["volume-peers"]:
        peers[r["instance_id"]].update(r["peers_seen"])
    rows = []
    for r in kinds["volume-probe"]:
        row = {
            "run_id": run_id,
            "hostname": r["hostname"],
            "fs_type": r["fs_type"],
            "mount_source": r["mount_source"],
            "mount_options": r["mount_options"],
            "seq_write_mib_s": r["seq_write_mib_s"],
            "fsync_4k_p50_ms": r["fsync_4k_p50_ms"],
            "fsync_4k_p99_ms": r["fsync_4k_p99_ms"],
            "volume_total_gb": round(r["volume_total_bytes"] / GIB, 1),
            "peers_seen": ",".join(sorted(peers[r["instance_id"]])) or None,
            "shared_volume": shared,
        }
        rows.append(row)
    return rows


def status_rows(run_id: str, kinds: dict) -> list[dict]:
    """The latest `progress` of every instance of the run."""
    latest = {r["instance_id"]: r for r in sorted(kinds["progress"], key=WALL)}
    rows = []
    for r in latest.values():
        row = {
            "run_id": run_id,
            "hostname": r["hostname"],
            "instance": r["instance_id"][:8],
            "wall_ms": r["wall_ms"],
            "msgs_in": r["msgs_in"],
            "admitted": r["admitted"],
            "suppressed": r["suppressed"],
            "io_write_mib": round(r["io_write_bytes"] / MIB, 1),
            "rss_mib": round(r["rss_bytes"] / MIB, 1),
            "partitions": ",".join(sorted(r["partitions"], key=int)) or None,
        }
        rows.append(row)
    return rows


def trigger_commit(evicting: list, crashes: list) -> tuple[float | None, bool]:
    """`(seconds, crashed)` of the trigger commit: the first evicting checkpoint, or
    the first crash inside a commit when it came before that checkpoint completed.
    """
    trigger = evicting[0] if evicting else None
    end_ms = trigger["commit_end_ms"] if trigger else None
    crash = next((c for c in crashes if c["in_commit"]), None)
    if crash is not None and (end_ms is None or crash["wall_ms"] < end_ms):
        return crash["since_commit_start_ms"] / 1000, True
    if trigger is None:
        return None, False
    return trigger["commit_elapsed_s"], False


def drain_seconds(evicting: list, seeded: int) -> float | None:
    """First evicting commit start to the commit end where cumulative evictions reach
    `seeded`; None when they never do.
    """
    total = 0
    for r in sorted(evicting, key=itemgetter("commit_end_ms")):
        total += r["evicted_total"]
        if seeded and total >= seeded:
            return (r["commit_end_ms"] - evicting[0]["commit_start_ms"]) / 1000
    return None


def judge_h1(crashes: list, trigger: dict | None, startup: dict) -> tuple[str, str]:
    """Spec 3.2 on the run's first crash, else on the trigger checkpoint."""
    limit_s = timeout_s(startup)
    if crashes:
        c = crashes[0]
        fenced = c["crash_kind"] == "fenced" and c["crash_where"] == "changelog_produce"
        if not (fenced and c["in_commit"]):
            where = f"{c['crash_kind']}/{c['crash_where']}"
            return "H1 INCONCLUSIVE", f"first crash {where}, in_commit={c['in_commit']}"
        reach_s = c["since_commit_start_ms"] / 1000 + startup["commit_interval_s"]
        if reach_s >= limit_s:
            return "H1 CONFIRMED", ""
        note = f"fenced {reach_s:.2f}s in, under the {limit_s}s timeout"
        return "H1 INCONCLUSIVE", note
    if trigger is None:
        return "H1 INCONCLUSIVE", "no trigger checkpoint"
    if trigger["commit_elapsed_s"] > limit_s + ABORT_CADENCE_S:
        return "H1 REFUTED", ""
    return "H1 INCONCLUSIVE", "commit shorter than timeout + abort cadence"


def commit_windows(kinds: dict) -> list[tuple[str, int, int | None]]:
    """`(instance_id, commit_start_ms, commit_end_ms or None)` of every commit-start."""
    ends = {}
    for r in kinds["checkpoint"]:
        ends[(r["instance_id"], r["seq"])] = r["commit_end_ms"]
    windows = []
    for r in kinds["commit-start"]:
        end = ends.get((r["instance_id"], r["seq"]))
        windows.append((r["instance_id"], r["commit_start_ms"], end))
    return windows


def peer_in_commit(windows: list, instance_id: str, at_ms: int) -> bool:
    """True when an instance other than `instance_id` was inside a commit at `at_ms`."""
    for other, start, end in windows:
        if other != instance_id and start <= at_ms and (end is None or end > at_ms):
            return True
    return False


def took_over(kinds: dict, instance_id: str, after_ms: int) -> bool:
    """True when `instance_id` first processed, after `after_ms`, a partition a peer
    had processed.
    """
    theirs = set()
    for r in kinds["partition-first"]:
        if r["instance_id"] != instance_id:
            theirs.add(r["partition"])
    for r in kinds["partition-first"]:
        mine = r["instance_id"] == instance_id and r["wall_ms"] > after_ms
        if mine and r["partition"] in theirs:
            return True
    return False


def judge_h2(kinds: dict, crashes: list) -> tuple[str, str]:
    """Spec 3.3, checked in the order CONFIRMED, SKIPPED, REFUTED, INCONCLUSIVE."""
    windows = commit_windows(kinds)
    for c in crashes:
        text = c["exc_msg"] + c["traceback"]
        lock = c["crash_kind"] == "lock" and "While lock file" in text
        lock = lock and "Resource temporarily unavailable" in text
        if lock and peer_in_commit(windows, c["instance_id"], c["wall_ms"]):
            return "H2 CONFIRMED", ""
    if not shared_volume(kinds):
        return "SKIPPED", "replicas do not share the state volume"
    locked = {c["instance_id"] for c in crashes if c["crash_kind"] == "lock"}
    locked |= {r["instance_id"] for r in kinds["lib-log"] if LOCK_WARNING in r["msg"]}
    overlapped = False
    for r in kinds["rebalance"]:
        taker = r["instance_id"]
        during = peer_in_commit(windows, taker, r["created_ms"])
        if r["what"] != "assigning" or not during:
            continue
        overlapped = True
        if taker not in locked and took_over(kinds, taker, r["created_ms"]):
            return "H2 REFUTED", ""
    if overlapped:
        return "H2 INCONCLUSIVE", "rebalance during a commit, but no clean takeover"
    return "H2 INCONCLUSIVE", "no rebalance while a commit was in flight"


def log_ms(stamp: str) -> int:
    """Epoch ms of a RocksDB LOG line prefix, read as UTC."""
    parsed = datetime.strptime(stamp, "%Y/%m/%d-%H:%M:%S.%f").replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1000)


def s5_series(kinds: dict) -> list[dict]:
    """Per-minute process I/O and LOG flush/compaction lines around the burst end."""
    end_ms = completed(kinds, "burst")[0]["last_produce_ms"]
    write = dict.fromkeys(MINUTES, 0)
    read = dict.fromkeys(MINUTES, 0)
    events = dict.fromkeys(MINUTES, 0)
    ticks: dict[str, list] = defaultdict(list)
    for r in sorted(kinds["progress"], key=WALL):
        ticks[r["instance_id"]].append(r)
    for instance_ticks in ticks.values():
        for prev, cur in pairwise(instance_ticks):
            minute = (cur["wall_ms"] - end_ms) // 60000
            if minute in write:
                write[minute] += cur["io_write_bytes"] - prev["io_write_bytes"]
                read[minute] += cur["io_read_bytes"] - prev["io_read_bytes"]
    for r in kinds["rocksdb-log"]:
        for line in r["text"].splitlines():
            match = LOG_TS_RE.match(line)
            lowered = line.lower()
            if match and ("flush" in lowered or "compaction" in lowered):
                minute = (log_ms(match.group(1)) - end_ms) // 60000
                if minute in events:
                    events[minute] += 1
    return [
        {
            "minute": m,
            "io_write_mib_per_min": round(write[m] / MIB, 1),
            "io_read_mib_per_min": round(read[m] / MIB, 1),
            "log_events_per_min": events[m],
        }
        for m in MINUTES
    ]


def judge(run_id: str, records: list[dict]) -> dict:
    """The spec 8.5 scenario row of one run; an S5 row also carries `series`."""
    kinds = by_kind(records)
    startups = sorted(kinds["startup"], key=WALL)
    startup = startups[0] if startups else None
    head = startup or records[0]
    scenario = head["scenario"]
    hosts = {r["hostname"] for r in startups}
    checkpoints = sorted(kinds["checkpoint"], key=itemgetter("commit_start_ms"))
    evicting = [r for r in checkpoints if r["evicted_total"] > 0]
    crashes = sorted(kinds["crash"], key=WALL)
    first_crash = crashes[0] if crashes else {}
    commit_s = [r["commit_elapsed_s"] for r in checkpoints]
    prepare_s = [r["prepare_ms"] / 1000 for r in checkpoints]
    marks = [m["evicted"] for r in checkpoints for m in r["sweep_marks"]]
    seeded = sum(sum(r["per_partition"].values()) for r in completed(kinds, "seed"))
    evicted = sum(r["evicted_total"] for r in checkpoints)
    drained = seeded > 0 and evicted >= seeded
    trigger_s, trigger_crashed = trigger_commit(evicting, crashes)
    trigger_cell = f"{trigger_s:.2f}+crash" if trigger_crashed else trigger_s
    drain_s = drain_seconds(evicting, seeded)
    drain_rate = round(seeded / drain_s) if drain_s else None
    settings = "-"
    if startup is not None:
        settings = " ".join(f"{k}={cell(startup[f])}" for k, f in SETTINGS)

    note = ""
    if startup is None:
        verdict, note = "INCOMPLETE", "no startup record"
    elif scenario in THROTTLED and not startup["throttle_label"]:
        verdict, note = "SKIPPED", "THROTTLE_LABEL blank"
    elif scenario in SEEDED and not seeded:
        verdict, note = "INCOMPLETE", "no completed seed phase"
    elif scenario == "P0" and not kinds["volume-probe"]:
        verdict, note = "INCOMPLETE", "no volume-probe record"
    elif scenario == "P0":
        verdict = "OBSERVED"
    elif scenario == "S5" and not completed(kinds, "burst"):
        verdict, note = "INCOMPLETE", "no completed burst phase"
    elif scenario == "S5":
        verdict, note = "OBSERVED", "series below"
    elif scenario == "S0" and trigger_s is None:
        verdict, note = "INCOMPLETE", "no trigger checkpoint"
    elif scenario == "S0":
        verdict = "UNEXPECTED" if crashes else "OBSERVED"
        if not trigger_crashed:
            headroom = timeout_s(startup) - trigger_s - startup["commit_interval_s"]
            note = f"headroom_s={headroom:.2f}"
    elif scenario in H1:
        trigger = evicting[0] if evicting else None
        verdict, note = judge_h1(crashes, trigger, startup)
    elif scenario == "S3":
        verdict, note = judge_h2(kinds, crashes)
    elif scenario in ("S4a", "S4b"):
        verdict = "MITIGATES" if drained and not crashes else "DOES NOT MITIGATE"
    else:
        verdict, note = "INCOMPLETE", f"unknown scenario {scenario}"

    row = {
        "scenario": scenario,
        "run_id": run_id,
        "level": head["level"],
        "settings": settings,
        "instances": len(hosts),
        "restarts": len(startups) - len(hosts),
        "seeded": seeded,
        "evicted": evicted,
        "drained": drained,
        "trigger_commit_s": trigger_cell,
        "max_commit_s": max(commit_s, default=None),
        "max_prepare_s": max(prepare_s, default=None),
        "max_evicted_per_flush": max(marks, default=None),
        "drain_s": drain_s,
        "drain_rate_per_s": drain_rate,
        "crashes": len(crashes),
        "first_crash_kind": first_crash.get("crash_kind"),
        "first_crash_where": first_crash.get("crash_where"),
        "lock_warnings": sum(LOCK_WARNING in r["msg"] for r in kinds["lib-log"]),
        "verdict": verdict,
        "note": note,
    }
    if verdict == "OBSERVED" and scenario == "S5":
        row["series"] = s5_series(kinds)
    return row


def publish(app: Application, topic, records: list[dict]) -> None:
    """One record per scenario row plus the summary, onto the verdict topic."""
    with app.get_producer() as producer:
        for record in records:
            message = topic.serialize(key=record["run_id"], value=record)
            producer.produce(topic=topic.name, key=message.key, value=message.value)


def main() -> int:
    loglevel = env("LOGLEVEL", "INFO")
    logging.basicConfig(
        level=loglevel,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    requested = [r.strip() for r in env("RUN_IDS").split(",") if r.strip()]
    prefix = env("CONSUMER_GROUP_PREFIX", "stall_verdict")
    consumer_group = f"{prefix}-{uuid4().hex[:8]}"
    app = Application(
        consumer_group=consumer_group,
        auto_offset_reset="earliest",
        loglevel=loglevel,
    )
    results_topic = app.topic(
        env("input", "stall-results"), key_deserializer="str", value_deserializer="json"
    )
    verdict_topic = app.topic(
        env("output", "stall-verdict"), key_serializer="str", value_serializer="json"
    )
    app.dataframe(results_topic)

    logger.info("Starting TTL Stall Verdict")
    logger.info("  quixstreams %s, group %s", version("quixstreams"), consumer_group)
    logger.info("  input %s, output %s", results_topic.name, verdict_topic.name)
    logger.info("  RUN_IDS %s", requested or "(all)")

    records = app.run(
        timeout=float(env("IDLE_TIMEOUT_S", "20")),
        count=int(env("MAX_RECORDS", "3000000")),
        metadata=True,
    )
    runs: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        runs[record["run_id"]].append(record)
    wanted = requested or sorted(runs)
    present = [r for r in wanted if r in runs]
    kinds = {run_id: by_kind(runs[run_id]) for run_id in present}
    print(f"read {len(records)} records over {len(runs)} runs; judging {wanted}")

    print("\nP0")
    print_table(P0_COLUMNS, [x for r in present for x in p0_rows(r, kinds[r])])
    print("\nSTATUS")
    print_table(STATUS_COLUMNS, [x for r in present for x in status_rows(r, kinds[r])])
    rows = [judge(run_id, runs[run_id]) for run_id in present]
    print("\nSCENARIOS")
    print_table(SCENARIO_COLUMNS, rows)

    for run_id in present:
        crashes = sorted(kinds[run_id]["crash"], key=WALL)[:3]
        if crashes:
            print(f"\n{run_id}: first {len(crashes)} crash(es)")
        for c in crashes:
            print(f"  {c['hostname']} {c['exc_type']}: {c['exc_msg'][:400]}")
    for row in rows:
        if "series" in row:
            print(f"\n{row['run_id']}: S5 minutes from the burst's last produce")
            print_table(SERIES_COLUMNS, row["series"])

    missing = [r for r in wanted if r not in kinds or not kinds[r]["startup"]]
    exit_code = 1 if missing else 0
    if missing:
        print(f"\nINCOMPLETE RIG: no startup record for {missing}")
    summary = {
        "run_id": "summary",
        "runs": wanted,
        "missing_startup": missing,
        "exit_code": exit_code,
    }
    publish(app, verdict_topic, [*rows, summary])
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
