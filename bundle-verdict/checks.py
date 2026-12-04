"""The verdict's rules: V1-V4 and H1 over raw readings, Postgres rows and window output.

Pure functions over already-collected records; no environment, broker or database.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field

MAX_EXAMPLES = 10
SPARSE_COLUMNS = ("humidity", "ts")


@dataclass
class Check:
    """One verdict row. `gated=False` reports SKIPPED and never fails the run."""

    check: str
    fix: str
    observed: str
    coverage: int
    violations: list[str] = field(default_factory=list)
    min_coverage: int = 1
    gated: bool = True

    @property
    def verdict(self) -> str:
        if not self.gated:
            return "SKIPPED"
        if self.coverage < self.min_coverage:
            return "FAIL not exercised"
        return "FAIL" if self.violations else "PASS"

    def record(self, run_id: str) -> dict:
        return {
            "run_id": run_id,
            "check": self.check,
            "fix": self.fix,
            "verdict": self.verdict,
            "observed": self.observed,
            "coverage": self.coverage,
            "examples": self.violations[:MAX_EXAMPLES],
        }


def expand_raw(messages: list[dict]) -> list[dict]:
    """One dict per reading, in (partition, offset, list position) order.

    Adds `_key`, `expected_ts` (the reading's ts, else its message's Kafka timestamp)
    and `follows_ts` (ts-less, directly after a ts-bearing reading of the same message).
    """
    readings = []
    for message in sorted(messages, key=lambda m: (m["_partition"], m["_offset"])):
        previous_has_ts = False
        for reading in message["_value"]:
            has_ts = "ts" in reading
            readings.append(
                {
                    **reading,
                    "_key": message["_key"],
                    "expected_ts": reading.get("ts", message["_timestamp"]),
                    "follows_ts": previous_has_ts and not has_ts,
                }
            )
            previous_has_ts = has_ts
    return readings


def check_v1(readings: list[dict], rows: list[dict]) -> Check:
    """#1209: each row's row_ts is its reading's ts, else its message's timestamp."""
    expected = {r["reading_id"]: r["expected_ts"] for r in readings}
    checked = 0
    violations = []
    for row in rows:
        want = expected.get(row["reading_id"])
        if want is None:
            continue
        checked += 1
        if row["row_ts"] != want:
            violations.append(
                f"{row['reading_id']} row_ts={row['row_ts']} expected={want}"
            )
    return Check(
        check="V1",
        fix="#1209 split-row timestamps",
        observed=f"{checked} rows checked, {len(violations)} with a wrong row_ts",
        coverage=sum(1 for r in readings if r["follows_ts"]),
        violations=violations,
    )


def check_v2(readings: list[dict], rows: list[dict]) -> Check:
    """#1207: every reading landed, and no NULL where the raw reading had a value."""
    rows_by_id = defaultdict(list)
    for row in rows:
        rows_by_id[row["reading_id"]].append(row)
    known = {r["reading_id"] for r in readings}
    violations = [
        f"{rid} in Postgres, not in bundle-raw"
        for rid in rows_by_id
        if rid not in known
    ]

    missing = 0
    nulled = 0
    for reading in readings:
        rid = reading["reading_id"]
        landed = rows_by_id.get(rid, [])
        if not landed:
            missing += 1
            violations.append(f"{rid} missing from Postgres")
        for row in landed:
            for column in SPARSE_COLUMNS:
                if reading.get(column) is not None and row[column] is None:
                    nulled += 1
                    violations.append(f"{rid} {column} NULL, raw={reading[column]}")

    landed_count = len(readings) - missing
    return Check(
        check="V2",
        fix="#1207 sparse fields",
        observed=f"{landed_count}/{len(readings)} landed, {nulled} values NULLed",
        coverage=sum(1 for r in readings if r.get("humidity") is None),
        violations=violations,
    )


def check_v3(
    windows: list[dict],
    readings: list[dict],
    devices: set[str],
    duration_ms: int,
    step_ms: int,
) -> Check:
    """#1211: no duplicate window, no gap in starts, last end after last reading."""
    emitted = Counter((w["_key"], w["start"], w["end"]) for w in windows)
    violations = [
        f"duplicate {key} [{start},{end}) x{n}"
        for (key, start, end), n in emitted.items()
        if n > 1
    ]

    last_reading: dict[str, int] = {}
    for r in readings:
        last_reading[r["_key"]] = max(last_reading.get(r["_key"], 0), r["expected_ts"])

    for device in sorted(devices):
        device_windows = [w for w in windows if w["_key"] == device]
        if not device_windows:
            violations.append(f"{device} emitted no window")
            continue
        starts = sorted({w["start"] for w in device_windows})
        violations.extend(
            f"{device} gap {a} -> {b}"
            for a, b in zip(starts, starts[1:])
            if b - a != step_ms
        )
        last_end = max(w["end"] for w in device_windows)
        if last_end <= last_reading[device]:
            violations.append(
                f"{device} last end {last_end} <= last reading {last_reading[device]}"
            )

    ends = {w["end"] for w in windows}
    return Check(
        check="V3",
        fix="#1211 windows keep closing",
        observed=f"{len(windows)} windows, {len(ends)} ends, {len(devices)} devices",
        coverage=len(ends) if duration_ms % step_ms else 0,
        violations=violations,
        min_coverage=10,
    )


def check_v4(
    updates: list[dict], readings: list[dict], grace_ms: int, step_ms: int
) -> Check:
    """#1213: per window, .current() counts run 1..n in offset order, never restart."""
    counts: dict[tuple, list[int]] = defaultdict(list)
    for u in sorted(updates, key=lambda r: (r["_partition"], r["_offset"])):
        counts[(u["_key"], u["start"], u["end"])].append(u["count"])
    violations = [
        f"{key} [{start},{end}) counts {sequence[:20]}"
        for (key, start, end), sequence in counts.items()
        if sequence != list(range(1, len(sequence) + 1))
    ]

    late = 0
    running_max = 0
    for reading in readings:
        if running_max - reading["expected_ts"] > grace_ms + step_ms:
            late += 1
        running_max = max(running_max, reading["expected_ts"])

    return Check(
        check="V4",
        fix="#1213 no reopen after emit",
        observed=f"{len(updates)} updates over {len(counts)} windows",
        coverage=late,
        violations=violations,
    )


def check_h1(
    readings: list[dict], rows: list[dict], devices: set[str], expected: bool
) -> Check:
    """Chain health: every device row carries the DCM threshold."""
    if not expected:
        return Check(
            check="H1",
            fix="chain health (DCM)",
            observed="EXPECT_ENRICHMENT=false",
            coverage=0,
            gated=False,
        )
    device_of = {r["reading_id"]: r["_key"] for r in readings}
    device_rows = [row for row in rows if device_of.get(row["reading_id"]) in devices]
    violations = [
        f"{row['reading_id']} threshold NULL"
        for row in device_rows
        if row["threshold"] is None
    ]
    enriched = len(device_rows) - len(violations)
    return Check(
        check="H1",
        fix="chain health (DCM)",
        observed=f"{enriched}/{len(device_rows)} device rows enriched",
        coverage=len(device_rows),
        violations=violations,
    )
