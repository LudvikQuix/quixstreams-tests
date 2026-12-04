"""Bundle Dashboard: one page with a run's verdict, window charts and #1207 counts.

QS folds the four bundle topics into RUNS on the main thread; a stdlib HTTP server on
a daemon thread serves RUNS as JSON. The consumer group is fresh on every start, so a
restart replays the topics from earliest and rebuilds the same view.
"""

import json
import logging
import os
import threading
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg2
from psycopg2 import errors, sql
from quixstreams import Application

logger = logging.getLogger(__name__)

PORT = 8080
LOGLEVEL = os.environ["LOGLEVEL"]
POSTGRES_TABLE_PREFIX = os.environ["POSTGRES_TABLE_PREFIX"]
INDEX = (Path(__file__).parent / "index.html").read_bytes()


@dataclass
class Run:
    checks: dict[str, dict] = field(default_factory=dict)
    verdict_at: int | None = None
    windows: defaultdict[str, list[tuple[int, int]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    # (device_id, start, end) -> [last count, max count, restarts]
    updates: dict[tuple[str, int, int], list[int]] = field(default_factory=dict)
    readings: int = 0
    humidity_missing: int = 0


# Guards every read that iterates RUNS: the HTTP threads build payloads while the
# SDF thread inserts.
LOCK = threading.Lock()
RUNS: defaultdict[str, Run] = defaultdict(Run)


def ingest_verdict(value: dict, key: str, timestamp: int, headers: Any) -> None:
    with LOCK:
        run = RUNS[value["run_id"]]
        run.checks[value["check"]] = value
        if value["check"] == "summary":
            run.verdict_at = timestamp


def ingest_window(value: dict, key: str, timestamp: int, headers: Any) -> None:
    with LOCK:
        RUNS[value["run_id"]].windows[value["device_id"]].append(
            (value["start"], value["count"])
        )


def ingest_update(value: dict, key: str, timestamp: int, headers: Any) -> None:
    """A count that is not last + 1 is a reopened window (#1213), as in V4."""
    with LOCK:
        slot = RUNS[value["run_id"]].updates.setdefault(
            (value["device_id"], value["start"], value["end"]), [0, 0, 0]
        )
        if value["count"] != slot[0] + 1:
            slot[2] += 1
        slot[0] = value["count"]
        slot[1] = max(slot[1], value["count"])


def ingest_raw(value: list[dict], key: str, timestamp: int, headers: Any) -> None:
    with LOCK:
        run = RUNS[key.split("-", 1)[0]]
        run.readings += len(value)
        run.humidity_missing += sum(1 for r in value if r.get("humidity") is None)


INGEST = {
    "verdict_input": ingest_verdict,
    "windows_input": ingest_window,
    "updates_input": ingest_update,
    "raw_input": ingest_raw,
}


def summary(run: Run) -> str | None:
    return run.checks.get("summary", {}).get("verdict")


def run_payload(run_id: str) -> dict | None:
    """The page's view of one run, without `postgres`; None for an unknown run."""
    with LOCK:
        if run_id not in RUNS:
            return None
        run = RUNS[run_id]
        windows = {}
        for device, points in run.windows.items():
            ordered = sorted(points)
            windows[device] = {
                "start": [start for start, _ in ordered],
                "count": [count for _, count in ordered],
            }
        updates: dict[str, dict[str, list]] = {}
        for (device, start, _end), slot in sorted(run.updates.items()):
            series = updates.setdefault(
                device, {"start": [], "max_count": [], "restarted": []}
            )
            series["start"].append(start)
            series["max_count"].append(slot[1])
            series["restarted"].append(slot[2] > 0)
        return {
            "run_id": run_id,
            "summary": summary(run),
            "verdict_at": run.verdict_at,
            "checks": [c for c in run.checks.values() if c["check"] != "summary"],
            "windows": windows,
            "updates": updates,
            "restarted_windows": sum(1 for slot in run.updates.values() if slot[2]),
            "raw": {
                "readings": run.readings,
                "humidity_missing": run.humidity_missing,
            },
        }


def pg_counts(run_id: str) -> dict | None:
    """Rows and NULL humidity in the sink's table; None before the sink creates it."""
    table = f"{POSTGRES_TABLE_PREFIX}_{run_id}"
    statement = "SELECT count(*), count(*) FILTER (WHERE humidity IS NULL) FROM {}"
    query = sql.SQL(statement).format(sql.Identifier("public", table))
    connection = psycopg2.connect(
        host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=3,
    )
    with closing(connection), connection.cursor() as cursor:
        try:
            cursor.execute(query)
        except errors.UndefinedTable:
            return None
        rows, humidity_null = cursor.fetchone()
    return {"table": table, "rows": rows, "humidity_null": humidity_null}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/":
            self.reply(INDEX, "text/html; charset=utf-8")
        elif self.path == "/healthz":
            self.reply_json({"runs": len(RUNS)})
        elif self.path == "/api/runs":
            with LOCK:
                runs = [
                    {"run_id": run_id, "summary": summary(run)}
                    for run_id, run in RUNS.items()
                ]
            self.reply_json(runs)
        elif self.path.startswith("/api/runs/"):
            run_id = self.path.removeprefix("/api/runs/")
            payload = run_payload(run_id)
            if payload is None:
                self.send_error(404)
                return
            payload["postgres"] = pg_counts(run_id)
            self.reply_json(payload)
        else:
            self.send_error(404)

    def reply(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply_json(self, body: Any) -> None:
        self.reply(json.dumps(body).encode(), "application/json")

    def log_message(self, *args: Any) -> None:
        pass


def main() -> None:
    logging.basicConfig(
        level=LOGLEVEL,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    consumer_group = f"{os.environ['CONSUMER_GROUP_PREFIX']}_{uuid4().hex[:8]}"
    app = Application(
        consumer_group=consumer_group,
        auto_offset_reset="earliest",
        loglevel=LOGLEVEL,
    )

    logger.info("Starting Bundle Dashboard")
    logger.info("  quixstreams:           %s", version("quixstreams"))
    for variable, ingest in INGEST.items():
        topic = app.topic(
            os.environ[variable], value_deserializer="json", key_deserializer="str"
        )
        app.dataframe(topic).update(ingest, metadata=True)
        logger.info("  %-22s %s", f"{variable}:", topic.name)
    logger.info("  POSTGRES_HOST:         %s", os.environ["POSTGRES_HOST"])
    logger.info("  POSTGRES_PORT:         %s", os.environ["POSTGRES_PORT"])
    logger.info("  POSTGRES_DB:           %s", os.environ["POSTGRES_DB"])
    logger.info("  POSTGRES_USER:         %s", os.environ["POSTGRES_USER"])
    logger.info("  POSTGRES_TABLE_PREFIX: %s", POSTGRES_TABLE_PREFIX)
    logger.info("  CONSUMER_GROUP_PREFIX: %s", os.environ["CONSUMER_GROUP_PREFIX"])
    logger.info("  consumer group:        %s", consumer_group)
    logger.info("  port:                  %d", PORT)

    server = ThreadingHTTPServer(("", PORT), Handler)
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    app.run()


if __name__ == "__main__":
    main()
