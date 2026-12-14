"""Writes a marker into each stateful sample deployment (MODE=write) or reads it back (MODE=read).

Each check_* takes (host, port, cfg) and returns the value it wrote or found, or None when
the service answers but the marker is absent. Prometheus takes no write: in both modes it
returns the oldest `up` sample of the last 6 hours.
"""

import csv
import io
import os
import queue
import time
from contextlib import closing
from datetime import UTC, datetime

import paho.mqtt.client as mqtt
import psycopg2
import pymongo
import redis
import requests
import urllib3
from minio import Minio

MODE = os.environ["MODE"]
TIMEOUT = 5
MARKER = f"statecheck-{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"
LINE = "statecheck v=42"


def http(method, url, **kwargs):
    response = requests.request(method, url, timeout=TIMEOUT, **kwargs)
    response.raise_for_status()
    return response


def check_redis(host, port, cfg):
    with redis.Redis(
        host=host,
        port=port,
        socket_connect_timeout=TIMEOUT,
        socket_timeout=TIMEOUT,
        decode_responses=True,
    ) as client:
        if MODE == "write":
            client.set("statecheck", MARKER)
            return MARKER
        return client.get("statecheck")


def check_postgres(host, port, cfg):
    conn = psycopg2.connect(
        host=host,
        port=port,
        user=cfg["user"],
        password=os.environ[cfg["secret"]],
        dbname=cfg["db"],
        connect_timeout=TIMEOUT,
    )
    with closing(conn), conn, conn.cursor() as cur:
        cur.execute("create table if not exists statecheck(v text)")
        if MODE == "write":
            cur.execute("insert into statecheck values (%s)", (MARKER,))
            return MARKER
        cur.execute("select v from statecheck limit 1")
        row = cur.fetchone()
    return row[0] if row else None


def check_mongodb(host, port, cfg):
    with pymongo.MongoClient(
        host=host,
        port=port,
        username=cfg["user"],
        password=os.environ[cfg["secret"]],
        serverSelectionTimeoutMS=TIMEOUT * 1000,
        connectTimeoutMS=TIMEOUT * 1000,
    ) as client:
        collection = client.statecheck.c
        if MODE == "write":
            collection.insert_one({"v": MARKER})
            return MARKER
        doc = collection.find_one()
    return doc["v"] if doc else None


def check_influxdb1(host, port, cfg):
    url = f"http://{host}:{port}"
    auth = (cfg["user"], os.environ[cfg["secret"]])
    if MODE == "write":
        http("POST", f"{url}/write", params={"db": cfg["db"]}, data=LINE, auth=auth)
        return LINE
    params = {"db": cfg["db"], "q": "SELECT last(v) FROM statecheck"}
    series = http("GET", f"{url}/query", params=params, auth=auth).json()["results"][0].get("series")
    if not series:
        return None
    time_, value = series[0]["values"][0]
    return f"v={value} at {time_}"


def check_influxdb2(host, port, cfg):
    url = f"http://{host}:{port}/api/v2"
    headers = {"Authorization": f"Token {os.environ[cfg['secret']]}"}
    if MODE == "write":
        params = {"org": cfg["org"], "bucket": cfg["bucket"]}
        http("POST", f"{url}/write", params=params, data=LINE, headers=headers)
        return LINE
    flux = (
        f'from(bucket: "{cfg["bucket"]}") |> range(start: 0)'
        ' |> filter(fn: (r) => r._measurement == "statecheck") |> last()'
    )
    body = {"query": flux, "type": "flux", "dialect": {"annotations": []}}
    response = http("POST", f"{url}/query", params={"org": cfg["org"]}, json=body, headers=headers)
    row = next(csv.DictReader(io.StringIO(response.text)), None)
    return f"v={row['_value']} at {row['_time']}" if row else None


def check_influxdb3(host, port, cfg):
    url = f"http://{host}:{port}/api/v3"
    if MODE == "write":
        http("POST", f"{url}/write_lp", params={"db": cfg["db"]}, data=LINE)
        return LINE
    sql = "SELECT time, v FROM statecheck ORDER BY time DESC LIMIT 1"
    params = {"db": cfg["db"], "q": sql, "format": "json"}
    response = requests.get(f"{url}/query_sql", params=params, timeout=TIMEOUT)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    rows = response.json()
    return f"v={rows[0]['v']} at {rows[0]['time']}" if rows else None


def check_minio(host, port, cfg):
    client = Minio(
        endpoint=f"{host}:{port}",
        access_key=cfg["user"],
        secret_key=os.environ[cfg["secret"]],
        secure=False,
        http_client=urllib3.PoolManager(timeout=TIMEOUT, retries=False),
    )
    exists = client.bucket_exists(bucket_name="statecheck")
    if MODE == "write":
        if not exists:
            client.make_bucket(bucket_name="statecheck")
        data = MARKER.encode()
        client.put_object(
            bucket_name="statecheck",
            object_name="marker",
            data=io.BytesIO(data),
            length=len(data),
        )
        return MARKER
    if not exists:
        return None
    return client.get_object(bucket_name="statecheck", object_name="marker").read().decode()


def check_mqtt(host, port, cfg):
    acks, messages = queue.Queue(), queue.Queue()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.username_pw_set(cfg["user"], os.environ[cfg["secret"]])
    client.on_connect = lambda c, u, flags, reason, props: acks.put(reason)
    client.on_message = lambda c, u, message: messages.put(message.payload.decode())
    client.connect(host, port)
    client.loop_start()
    try:
        reason = acks.get(timeout=TIMEOUT)
        if reason.is_failure:
            raise ConnectionError(f"CONNACK {reason}")
        if MODE == "write":
            info = client.publish("statecheck", MARKER, qos=1, retain=True)
            info.wait_for_publish(TIMEOUT)
            if not info.is_published():
                raise TimeoutError("no PUBACK")
            return MARKER
        client.subscribe("statecheck", qos=1)
        try:
            return messages.get(timeout=TIMEOUT)
        except queue.Empty:
            return None
    finally:
        client.disconnect()
        client.loop_stop()


def check_grafana(host, port, cfg):
    url = f"http://{host}:{port}/api/folders"
    auth = (cfg["user"], os.environ[cfg["secret"]])
    if MODE == "write":
        uid = http("POST", url, json={"title": "statecheck"}, auth=auth).json()["uid"]
        return f"folder statecheck uid={uid}"
    uids = [f["uid"] for f in http("GET", url, auth=auth).json() if f["title"] == "statecheck"]
    return f"folder statecheck uid={uids[0]}" if uids else None


def check_prometheus(host, port, cfg):
    end = time.time()
    params = {"query": "up", "start": end - 6 * 3600, "end": end, "step": 15}
    url = f"http://{host}:{port}/api/v1/query_range"
    series = http("GET", url, params=params).json()["data"]["result"]
    if not series:
        return None
    oldest = min(float(s["values"][0][0]) for s in series)
    return f"oldest up sample {datetime.fromtimestamp(oldest, UTC):%Y-%m-%dT%H:%M:%SZ}"


# deployment, host, port, check, non-secret settings ("secret" names the env var holding it)
TARGETS = [
    ("Bundle MongoDB", "mongodb", 27017, check_mongodb, {"user": "admin", "secret": "MONGO_PASSWORD"}),
    ("Sample MongoDB NoState", "sn-mongodb", 27017, check_mongodb, {"user": "admin", "secret": "MONGO_PASSWORD"}),
    ("Sample Grafana 2", "sample-grafana", 80, check_grafana, {"user": "admin", "secret": "GF_SECURITY_ADMIN_PASSWORD"}),
    ("Sample Grafana NoState", "sn-grafana", 3000, check_grafana, {"user": "admin", "secret": "GF_SECURITY_ADMIN_PASSWORD"}),
    ("Sample InfluxDB1", "sv-influxdb1", 8086, check_influxdb1, {"user": "admin", "db": "quix", "secret": "INFLUXDB1_PASSWORD"}),
    ("Sample InfluxDB1 NoState", "sn-influxdb1", 8086, check_influxdb1, {"user": "admin", "db": "quix", "secret": "INFLUXDB1_PASSWORD"}),
    ("Sample InfluxDB2", "sv-influxdb2", 8086, check_influxdb2, {"org": "quix", "bucket": "quix", "secret": "INFLUXDB2_TOKEN"}),
    ("Sample InfluxDB2 NoState", "sn-influxdb2", 8086, check_influxdb2, {"org": "quix", "bucket": "quix", "secret": "INFLUXDB2_TOKEN"}),
    ("Sample InfluxDB3", "sv-influxdb3", 8181, check_influxdb3, {"db": "statecheck"}),
    ("Sample InfluxDB3 NoState", "sn-influxdb3", 8181, check_influxdb3, {"db": "statecheck"}),
    ("Sample MinIO", "sv-minio", 9000, check_minio, {"user": "minioadmin", "secret": "AWS_SECRET_ACCESS_KEY"}),
    ("Sample MinIO NoState", "sn-minio", 9000, check_minio, {"user": "minioadmin", "secret": "AWS_SECRET_ACCESS_KEY"}),
    ("Sample MQTT", "sv-mqtt", 1883, check_mqtt, {"user": "admin", "secret": "mqtt_password"}),
    ("Sample MQTT NoState", "sn-mqtt", 1883, check_mqtt, {"user": "admin", "secret": "mqtt_password"}),
    ("Sample PostgreSQL", "sv-postgres", 5432, check_postgres, {"user": "admin", "db": "quix", "secret": "POSTGRES_PASSWORD"}),
    ("Sample PostgreSQL NoState", "sn-postgres", 5432, check_postgres, {"user": "admin", "db": "quix", "secret": "POSTGRES_PASSWORD"}),
    ("Sample Prometheus", "sv-prometheus", 9090, check_prometheus, {}),
    ("Sample Prometheus NoState", "sn-prometheus", 9090, check_prometheus, {}),
    ("Sample Redis", "sv-redis", 6379, check_redis, {}),
    ("Sample Redis NoState", "sn-redis", 6379, check_redis, {}),
]


def main():
    counts = {"OK": 0, "MISSING": 0, "ERROR": 0}
    for deployment, host, port, check, cfg in TARGETS:
        try:
            value = check(host, port, cfg)
            status, detail = ("OK", value) if value is not None else ("MISSING", "-")
        except Exception as e:
            status, detail = "ERROR", " ".join(f"{type(e).__name__}: {e}".split())
        counts[status] += 1
        print(f"RESULT {MODE} {deployment.replace(' ', '_')} {status} {detail}")
    print(f"DONE {MODE} ok={counts['OK']} missing={counts['MISSING']} error={counts['ERROR']}")
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
