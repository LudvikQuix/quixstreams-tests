"""Bundle Sink: bundle-rows into one PostgreSQL table per run (#1207).

The PostgreSQLSink construction is the quix-samples postgres destination's. Plain
insert, no primary key: an upsert could overwrite a NULL written by a bad batch.
"""

import logging
import os
from importlib.metadata import version

from quixstreams import Application
from quixstreams.sinks.base.item import SinkItem
from quixstreams.sinks.community.postgresql import PostgreSQLSink

logger = logging.getLogger(__name__)

POSTGRES_TABLE_PREFIX = os.environ["POSTGRES_TABLE_PREFIX"]
BATCH_SIZE = int(os.environ["BATCH_SIZE"])
BATCH_TIMEOUT = float(os.environ["BATCH_TIMEOUT"])


def table_name(item: SinkItem) -> str:
    return f"{POSTGRES_TABLE_PREFIX}_{item.value['run_id']}"


def on_connect_success():
    print("CONNECTED!")


def on_connect_failure(err):
    print(f"ERROR! Failed to connect to PostgreSQL: {err}")
    raise err


def main() -> None:
    logging.basicConfig(
        level="INFO",
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    postgres_sink = PostgreSQLSink(
        host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        table_name=table_name,
        schema_name=os.environ["POSTGRES_SCHEMA"],
        schema_auto_update=True,
        primary_key_columns=(),
        upsert_on_primary_key=False,
        on_client_connect_success=on_connect_success,
        on_client_connect_failure=on_connect_failure,
    )

    # BATCH_SIZE must stay > 1: a one-row batch can never have a first row lacking
    # humidity followed by one that has it, so #1207 would never trigger.
    app = Application(
        consumer_group=os.environ["CONSUMER_GROUP_NAME"],
        auto_offset_reset="earliest",
        commit_interval=BATCH_TIMEOUT,
        commit_every=BATCH_SIZE,
    )
    input_topic = app.topic(os.environ["input"], key_deserializer="string")

    logger.info("Starting Bundle Sink")
    logger.info("  quixstreams:           %s", version("quixstreams"))
    logger.info("  input topic:           %s", input_topic.name)
    logger.info("  POSTGRES_HOST:         %s", os.environ["POSTGRES_HOST"])
    logger.info("  POSTGRES_PORT:         %s", os.environ["POSTGRES_PORT"])
    logger.info("  POSTGRES_DB:           %s", os.environ["POSTGRES_DB"])
    logger.info("  POSTGRES_USER:         %s", os.environ["POSTGRES_USER"])
    logger.info("  POSTGRES_SCHEMA:       %s", os.environ["POSTGRES_SCHEMA"])
    logger.info("  POSTGRES_TABLE_PREFIX: %s", POSTGRES_TABLE_PREFIX)
    logger.info("  CONSUMER_GROUP_NAME:   %s", os.environ["CONSUMER_GROUP_NAME"])
    logger.info("  BATCH_SIZE:            %d", BATCH_SIZE)
    logger.info("  BATCH_TIMEOUT:         %s", BATCH_TIMEOUT)

    sdf = app.dataframe(input_topic)
    sdf.sink(postgres_sink)

    app.run()


if __name__ == "__main__":
    main()
