"""Ingest worker: runs the shared MessageIngestor over a MessageQueue."""

import logging

from avdata.ingest import ALERT_FOR_EVENT, MessageIngestor
from workers.queue import MessageQueue

logger = logging.getLogger(__name__)

__all__ = ["ALERT_FOR_EVENT", "IngestWorker"]


class IngestWorker(MessageIngestor):
    async def run(self, queue: MessageQueue) -> None:
        """Consume messages forever. A failed message is logged and dropped;
        with SQS it would be retried and then sent to the dead-letter queue."""
        while True:
            message = await queue.receive()
            try:
                await self.handle(message)
            except Exception:
                self.stats["failed"] += 1
                logger.exception("Failed to process message %s", message.get("msg_id"))
            finally:
                queue.ack(message)
