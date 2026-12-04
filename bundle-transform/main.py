"""Bundle Transform: the code paths of #1209, #1211 and #1213 on live Kafka.

bundle-raw lists are split into rows (JSONListDeserializer), each row timestamped by
extract_ts, enriched from the DCM, written to bundle-rows, and windowed twice with the
same hopping definition: `.final()` for #1211, `.current()` for #1213. A window
reopened after its emit never reaches `.final()` (issue #1212); on `.current()` its
count restarts at 1.
"""

import logging
import os
from importlib.metadata import version
from typing import Any

from quixstreams import Application
from quixstreams.dataframe.joins.lookups import QuixConfigurationService
from quixstreams.dataframe.windows import Count, Mean
from quixstreams.models.serializers.json import JSONDeserializer

logger = logging.getLogger(__name__)

CONFIG_TYPE = os.environ["CONFIG_TYPE"]
DURATION_MS = int(os.environ["DURATION_MS"])
STEP_MS = int(os.environ["STEP_MS"])
GRACE_MS = int(os.environ["GRACE_MS"])
CONSUMER_GROUP = os.environ["CONSUMER_GROUP"]
LOGLEVEL = os.environ["LOGLEVEL"]


class JSONListDeserializer(JSONDeserializer):
    """JSONDeserializer whose list value is split into one row per item.

    QuixStreams ships no list-splitting JSON deserializer; `split_values` is the
    extension point (models/serializers/base.py:50-56).
    """

    @property
    def split_values(self) -> bool:
        return True


def extract_ts(value: dict, headers: Any, timestamp: int, timestamp_type: Any) -> int:
    return value.get("ts", timestamp)


def on_late(
    value: Any,
    key: Any,
    timestamp_ms: int,
    late_by_ms: int,
    start: int,
    end: int,
    store_name: str,
    topic: str,
    partition: int,
    offset: int,
) -> bool:
    """Log one LATE line per dropped (reading, window); suppress the library's."""
    logger.info(
        "LATE store=%s key=%s reading_id=%s ts=%d window=[%d,%d) late_by=%d",
        store_name,
        key,
        value["reading_id"],
        timestamp_ms,
        start,
        end,
        late_by_ms,
    )
    return False


def describe(value: dict, key: str, timestamp: int, headers: Any) -> dict:
    return {**value, "device_id": key, "run_id": key.split("-", 1)[0]}


def main() -> None:
    logging.basicConfig(
        level=LOGLEVEL,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    # No state_dir argument: Application consults Quix__Deployment__State__Path only
    # while state_dir is None.
    app = Application(
        consumer_group=CONSUMER_GROUP,
        auto_offset_reset="earliest",
        loglevel=LOGLEVEL,
    )

    raw_topic = app.topic(
        os.environ["input"],
        value_deserializer=JSONListDeserializer(),
        key_deserializer="str",
        timestamp_extractor=extract_ts,
    )
    config_topic = app.topic(os.environ["config_topic"])
    rows_topic = app.topic(
        os.environ["rows_output"], value_serializer="json", key_serializer="str"
    )
    windows_topic = app.topic(
        os.environ["windows_output"], value_serializer="json", key_serializer="str"
    )
    updates_topic = app.topic(
        os.environ["updates_output"], value_serializer="json", key_serializer="str"
    )

    logger.info("Starting Bundle Transform")
    logger.info("  quixstreams:      %s", version("quixstreams"))
    logger.info("  state_dir:        %s", app.config.state_dir)
    logger.info(
        "  Quix__Deployment__State__Path:    %s",
        os.environ.get("Quix__Deployment__State__Path"),
    )
    logger.info(
        "  Quix__Deployment__State__Enabled: %s",
        os.environ.get("Quix__Deployment__State__Enabled"),
    )
    logger.info("  CONFIG_TYPE:      %s", CONFIG_TYPE)
    logger.info("  DURATION_MS:      %d", DURATION_MS)
    logger.info("  STEP_MS:          %d", STEP_MS)
    logger.info("  GRACE_MS:         %d", GRACE_MS)
    logger.info("  CONSUMER_GROUP:   %s", CONSUMER_GROUP)
    logger.info("  input topic:      %s", raw_topic.name)
    logger.info("  config topic:     %s", config_topic.name)
    logger.info("  rows topic:       %s", rows_topic.name)
    logger.info("  windows topic:    %s", windows_topic.name)
    logger.info("  updates topic:    %s", updates_topic.name)

    lookup = QuixConfigurationService(
        topic=config_topic, app_config=app.config, fallback="default"
    )
    fields = {
        "threshold": lookup.json_field(
            jsonpath="$.threshold", type=CONFIG_TYPE, default=None
        ),
        "unit": lookup.json_field(jsonpath="$.unit", type=CONFIG_TYPE, default=None),
    }

    sdf = app.dataframe(raw_topic).join_lookup(lookup, fields)
    sdf = sdf.apply(
        lambda value, key, timestamp, headers: {**value, "row_ts": timestamp},
        metadata=True,
    )
    sdf.to_topic(rows_topic)

    # Explicit store names: the two identical definitions would otherwise collide.
    (
        sdf.hopping_window(
            duration_ms=DURATION_MS,
            step_ms=STEP_MS,
            grace_ms=GRACE_MS,
            name="bundle-final",
            on_late=on_late,
        )
        .agg(count=Count(), mean_temp=Mean("temp"), humidity_n=Count("humidity"))
        .final(closing_strategy="partition")
        .apply(describe, metadata=True)
        .to_topic(windows_topic, key=lambda value: value["device_id"])
    )
    (
        sdf.hopping_window(
            duration_ms=DURATION_MS,
            step_ms=STEP_MS,
            grace_ms=GRACE_MS,
            name="bundle-current",
            on_late=on_late,
        )
        .agg(count=Count())
        .current(closing_strategy="partition")
        .apply(describe, metadata=True)
        .to_topic(updates_topic, key=lambda value: value["device_id"])
    )

    app.run()


if __name__ == "__main__":
    main()
