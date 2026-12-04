"""Bundle Generator: JSON lists of 1-3 readings per device onto bundle-raw.

Seeds one DCM configuration per device (only when CONFIG_API_URL is set), produces
MESSAGE_COUNT lists, one closer, logs RUN COMPLETE and idles.
"""

import logging
import os
import random
import time
from dataclasses import dataclass
from importlib.metadata import version

import httpx
from quixstreams import Application
from quixstreams.sources import Source

logger = logging.getLogger(__name__)

# Every ts-bearing on-time reading sits strictly below batch_ms, so a ts-less reading,
# which takes the Kafka timestamp batch_ms, never equals its predecessor's timestamp.
ROW_SPACING_MS = 40

# A fixed past valid_from makes every reading, late ones included, resolve a version.
CONFIG_VALID_FROM = "2020-01-01T00:00:00+00:00"
CONFIG_CATEGORY = "bundle-chain"


@dataclass(frozen=True)
class Params:
    """Every generator parameter, resolved once in `main()`."""

    run_id: str
    device_count: int
    message_count: int
    tick_ms: int
    produce_rate_ms: int
    ts_less_pct: int
    humidity_missing_pct: int
    late_pct: int
    late_delay_ms: int
    closer_jump_ms: int
    seed: int
    base_ms: int
    config_api_url: str
    config_type: str
    config_settle_s: float


def params_from_env() -> Params:
    """Read every parameter from the environment. Blank `BASE_MS` means "now"."""
    base_ms_raw = os.environ.get("BASE_MS", "").strip()
    return Params(
        run_id=os.environ["RUN_ID"],
        device_count=int(os.environ["DEVICE_COUNT"]),
        message_count=int(os.environ["MESSAGE_COUNT"]),
        tick_ms=int(os.environ["TICK_MS"]),
        produce_rate_ms=int(os.environ["PRODUCE_RATE_MS"]),
        ts_less_pct=int(os.environ["TS_LESS_PCT"]),
        humidity_missing_pct=int(os.environ["HUMIDITY_MISSING_PCT"]),
        late_pct=int(os.environ["LATE_PCT"]),
        late_delay_ms=int(os.environ["LATE_DELAY_MS"]),
        closer_jump_ms=int(os.environ["CLOSER_JUMP_MS"]),
        seed=int(os.environ["SEED"]),
        base_ms=int(base_ms_raw) if base_ms_raw else int(time.time() * 1000),
        config_api_url=os.environ.get("CONFIG_API_URL", "").strip(),
        config_type=os.environ["CONFIG_TYPE"],
        config_settle_s=float(os.environ["CONFIG_SETTLE_S"]),
    )


def device_key(p: Params, index: int) -> str:
    return f"{p.run_id}-d{index:02d}"


class BundleGenerator(Source):
    """Produce the seeded schedule, then the closer, then idle."""

    def __init__(self, name: str, params: Params) -> None:
        super().__init__(name=name)
        self._p = params
        self._produced = 0
        self._readings = 0
        self._ts_less = 0
        self._humidity_missing = 0
        self._late = 0
        self._max_ts = 0

    def run(self) -> None:
        p = self._p
        rng = random.Random(p.seed)
        logger.info(
            "RUN START base_ms=%d topic=%s", p.base_ms, self.producer_topic.name
        )

        batch_ms = p.base_ms
        for m in range(p.message_count):
            if not self.running:
                return
            batch_ms = p.base_ms + m * p.tick_ms
            key = device_key(p, m % p.device_count)
            n = rng.randint(1, 3)
            readings = [self._reading(rng, key, m, j, n, batch_ms) for j in range(n)]
            self._emit(key, readings, batch_ms)
            time.sleep(p.produce_rate_ms / 1000)

        closer_key = f"{p.run_id}-closer"
        closer_ms = batch_ms + p.closer_jump_ms
        closer = {
            "run_id": p.run_id,
            "reading_id": f"{closer_key}-r0",
            "device_id": closer_key,
            "temp": 20.0,
            "humidity": 50.0,
            "ts": closer_ms,
        }
        self._emit(closer_key, [closer], closer_ms)
        logger.info(
            "RUN COMPLETE produced=%d readings=%d ts_less=%d humidity_missing=%d "
            "late=%d max_ts=%d closer_ts=%d",
            self._produced,
            self._readings,
            self._ts_less,
            self._humidity_missing,
            self._late,
            self._max_ts,
            closer_ms,
        )
        # A Service whose process exits is restarted and would replay the whole run.
        while self.running:
            time.sleep(1)

    def _reading(
        self, rng: random.Random, key: str, m: int, j: int, n: int, batch_ms: int
    ) -> dict:
        p = self._p
        reading = {
            "run_id": p.run_id,
            "reading_id": f"{p.run_id}-m{m:06d}-r{j}",
            "device_id": key,
            "temp": round(rng.uniform(15, 30), 2),
        }

        kind = rng.random() * 100
        if kind < p.late_pct:
            reading["ts"] = batch_ms - p.late_delay_ms - (n - j) * ROW_SPACING_MS
            self._late += 1
        elif kind < p.late_pct + p.ts_less_pct:
            self._ts_less += 1
        else:
            reading["ts"] = batch_ms - (n - j) * ROW_SPACING_MS

        humidity = rng.random() * 100
        if humidity < p.humidity_missing_pct / 2:
            self._humidity_missing += 1
        elif humidity < p.humidity_missing_pct:
            reading["humidity"] = None
            self._humidity_missing += 1
        else:
            reading["humidity"] = round(rng.uniform(30, 70), 2)

        self._max_ts = max(self._max_ts, reading.get("ts", batch_ms))
        return reading

    def _emit(self, key: str, readings: list[dict], timestamp_ms: int) -> None:
        message = self.serialize(key=key, value=readings, timestamp_ms=timestamp_ms)
        self.produce(
            key=message.key,
            value=message.value,
            headers=message.headers,
            timestamp=message.timestamp,
        )
        self.flush()
        self._produced += 1
        self._readings += len(readings)
        logger.debug("key=%s ts=%d readings=%d", key, timestamp_ms, len(readings))


def seed_dcm(p: Params) -> None:
    """POST one configuration per device key. QuixStreams has no DCM write client."""
    headers = {"Authorization": f"Bearer {os.environ['Quix__Sdk__Token']}"}
    for i in range(p.device_count):
        key = device_key(p, i)
        response = httpx.post(
            f"{p.config_api_url}/api/v1/configurations",
            headers=headers,
            json={
                "metadata": {
                    "type": p.config_type,
                    "target_key": key,
                    "valid_from": CONFIG_VALID_FROM,
                    "category": CONFIG_CATEGORY,
                },
                "content": {"threshold": 20.0 + i, "unit": "C"},
                "replace": True,
            },
        )
        response.raise_for_status()
        logger.info("SEEDED key=%s status=%d", key, response.status_code)
    # Gives the transform's lookup thread time to consume the config events.
    time.sleep(p.config_settle_s)


def log_startup(p: Params, topic_name: str, num_partitions: int) -> None:
    logger.info("Starting Bundle Generator")
    logger.info("  quixstreams:          %s", version("quixstreams"))
    logger.info("  output topic:         %s", topic_name)
    logger.info("  topic num_partitions: %d", num_partitions)
    logger.info("  RUN_ID:               %s", p.run_id)
    logger.info("  DEVICE_COUNT:         %d", p.device_count)
    logger.info("  MESSAGE_COUNT:        %d", p.message_count)
    logger.info("  TICK_MS:              %d", p.tick_ms)
    logger.info("  PRODUCE_RATE_MS:      %d", p.produce_rate_ms)
    logger.info("  TS_LESS_PCT:          %d", p.ts_less_pct)
    logger.info("  HUMIDITY_MISSING_PCT: %d", p.humidity_missing_pct)
    logger.info("  LATE_PCT:             %d", p.late_pct)
    logger.info("  LATE_DELAY_MS:        %d", p.late_delay_ms)
    logger.info("  CLOSER_JUMP_MS:       %d", p.closer_jump_ms)
    logger.info("  SEED:                 %d", p.seed)
    logger.info("  base_ms:              %d", p.base_ms)
    logger.info("  CONFIG_API_URL:       %r", p.config_api_url)
    logger.info("  CONFIG_TYPE:          %s", p.config_type)
    logger.info("  CONFIG_SETTLE_S:      %s", p.config_settle_s)
    logger.info("  ROW_SPACING_MS:       %d", ROW_SPACING_MS)


def main() -> None:
    loglevel = os.environ["LOGLEVEL"]
    logging.basicConfig(
        level=loglevel,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    params = params_from_env()

    app = Application(loglevel=loglevel)
    output_topic = app.topic(
        name=os.environ["output"],
        value_serializer="json",
        key_serializer="str",
    )
    log_startup(params, output_topic.name, output_topic.broker_config.num_partitions)

    if params.config_api_url:
        seed_dcm(params)

    app.add_source(
        BundleGenerator(name="bundle-generator", params=params),
        topic=output_topic,
    )
    app.run()


if __name__ == "__main__":
    main()
