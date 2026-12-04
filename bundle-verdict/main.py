"""Bundle Verdict: four end-to-end observables (V1-V4) and one chain-health check (H1).

Every expectation is derived from bundle-raw, read with the plain json deserializer so
it never passes through the split deserializer under test. The rules live in
checks.py; this module collects the records, reads Postgres, prints and publishes.
"""

import json
import logging
import os
import sys
from collections import Counter, defaultdict
from importlib.metadata import version

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from quixstreams import Application

from checks import (
    MAX_EXAMPLES,
    Check,
    check_h1,
    check_v1,
    check_v2,
    check_v3,
    check_v4,
    expand_raw,
)

logger = logging.getLogger(__name__)


def read_rows(table: str, with_threshold: bool) -> list[dict]:
    """The rows the sink wrote. QuixStreams has no bulk SQL read primitive."""
    columns = ["reading_id", "row_ts", "ts", "humidity"]
    # The sink creates no column for a field that was None in every row (L2: no DCM).
    if with_threshold:
        columns.append("threshold")
    query = sql.SQL("SELECT {} FROM {}").format(
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.Identifier("public", table),
    )
    connection = psycopg2.connect(
        host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
    )
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(query)
        rows = [dict(row) for row in cursor.fetchall()]
    connection.close()
    return rows


def print_report(checks: list[Check]) -> None:
    print("check | fix | observed | coverage | verdict")
    for c in checks:
        print(f"{c.check} | {c.fix} | {c.observed} | {c.coverage} | {c.verdict}")
    for c in checks:
        if c.verdict.startswith("FAIL"):
            print()
            print(f"{c.check}: {len(c.violations)} violation(s)")
            for example in c.violations[:MAX_EXAMPLES]:
                print(f"  {example}")


def publish(app: Application, topic, run_id: str, records: list[dict]) -> None:
    """One record per check plus the summary, onto the verdict topic."""
    with app.get_producer() as producer:
        for record in records:
            message = topic.serialize(key=f"{run_id}-{record['check']}", value=record)
            producer.produce(topic=topic.name, key=message.key, value=message.value)


def main() -> int:
    loglevel = os.environ["LOGLEVEL"]
    logging.basicConfig(
        level=loglevel,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    run_id = os.environ["RUN_ID"]
    duration_ms = int(os.environ["DURATION_MS"])
    step_ms = int(os.environ["STEP_MS"])
    grace_ms = int(os.environ["GRACE_MS"])
    table = f"{os.environ['POSTGRES_TABLE_PREFIX']}_{run_id}"
    expect_enrichment = os.environ["EXPECT_ENRICHMENT"].strip().lower() == "true"

    app = Application(
        consumer_group=os.environ["CONSUMER_GROUP"],
        auto_offset_reset="earliest",
        loglevel=loglevel,
    )
    raw_topic = app.topic(
        os.environ["raw_input"], value_deserializer="json", key_deserializer="str"
    )
    windows_topic = app.topic(
        os.environ["windows_input"], value_deserializer="json", key_deserializer="str"
    )
    updates_topic = app.topic(
        os.environ["updates_input"], value_deserializer="json", key_deserializer="str"
    )
    verdict_topic = app.topic(
        os.environ["output"], value_serializer="json", key_serializer="str"
    )
    for topic in (raw_topic, windows_topic, updates_topic):
        app.dataframe(topic)

    logger.info("Starting Bundle Verdict")
    logger.info("  quixstreams:       %s", version("quixstreams"))
    logger.info("  raw topic:         %s", raw_topic.name)
    logger.info("  windows topic:     %s", windows_topic.name)
    logger.info("  updates topic:     %s", updates_topic.name)
    logger.info("  output topic:      %s", verdict_topic.name)
    logger.info("  RUN_ID:            %s", run_id)
    logger.info("  DURATION_MS:       %d", duration_ms)
    logger.info("  STEP_MS:           %d", step_ms)
    logger.info("  GRACE_MS:          %d", grace_ms)
    logger.info("  table:             public.%s", table)
    logger.info("  POSTGRES_HOST:     %s", os.environ["POSTGRES_HOST"])
    logger.info("  POSTGRES_PORT:     %s", os.environ["POSTGRES_PORT"])
    logger.info("  POSTGRES_DB:       %s", os.environ["POSTGRES_DB"])
    logger.info("  POSTGRES_USER:     %s", os.environ["POSTGRES_USER"])
    logger.info("  EXPECT_ENRICHMENT: %s", expect_enrichment)
    logger.info("  IDLE_TIMEOUT_S:    %s", os.environ["IDLE_TIMEOUT_S"])
    logger.info("  MAX_RECORDS:       %s", os.environ["MAX_RECORDS"])
    logger.info("  CONSUMER_GROUP:    %s", os.environ["CONSUMER_GROUP"])

    records = app.run(
        timeout=int(os.environ["IDLE_TIMEOUT_S"]),
        count=int(os.environ["MAX_RECORDS"]),
        metadata=True,
    )

    prefix = f"{run_id}-"
    read_counts = Counter(record["_topic"] for record in records)
    by_topic: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        if record["_key"].startswith(prefix):
            by_topic[record["_topic"]].append(record)
    print(f"run_id={run_id} table=public.{table}")
    for topic in (raw_topic, windows_topic, updates_topic):
        mine = len(by_topic[topic.name])
        print(f"  {topic.name}: read {read_counts[topic.name]}, run {mine}")

    readings = expand_raw(by_topic[raw_topic.name])
    reading_ids = Counter(r["reading_id"] for r in readings)
    duplicated = sorted(rid for rid, n in reading_ids.items() if n > 1)
    if duplicated:
        print("INVALID RUN — rerun with a new RUN_ID")
        print(f"  {len(duplicated)} duplicated, e.g. {duplicated[:MAX_EXAMPLES]}")
        return 1

    rows = read_rows(table, expect_enrichment)
    devices = {r["_key"] for r in readings} - {f"{run_id}-closer"}
    windows = by_topic[windows_topic.name]
    updates = by_topic[updates_topic.name]
    print(f"  {len(readings)} readings, {len(rows)} rows, {len(devices)} devices")
    print()

    checks = [
        check_v1(readings, rows),
        check_v2(readings, rows),
        check_v3(windows, readings, devices, duration_ms, step_ms),
        check_v4(updates, readings, grace_ms, step_ms),
        check_h1(readings, rows, devices, expect_enrichment),
    ]
    print_report(checks)

    passed = all(c.verdict in ("PASS", "SKIPPED") for c in checks)
    summary = {
        "run_id": run_id,
        "check": "summary",
        "verdict": "PASS" if passed else "FAIL",
    }
    published = [c.record(run_id) for c in checks] + [summary]
    publish(app, verdict_topic, run_id, published)
    print()
    print(json.dumps(summary))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
