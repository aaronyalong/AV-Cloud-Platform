"""Amazon SQS as the message queue, in place of InProcessQueue.

SQS charges per request, so messages are sent, received, and deleted in
batches of up to 10. SQS delivers a message at least once and in no fixed
order; the ingest worker already stores each msg_id once and orders by
timestamp, so neither changes what is stored.
"""

import asyncio
import json
import logging
from collections import deque

logger = logging.getLogger(__name__)

BATCH = 10  # the most SQS accepts in one request
FLUSH_INTERVAL_S = 0.2
RECEIVE_WAIT_S = 1
DRAIN_TIMEOUT_S = 15.0


class SqsQueue:
    def __init__(self, queue_url: str, region: str | None, client=None) -> None:
        self.queue_url = queue_url
        if client is None:
            import boto3

            client = boto3.client("sqs", region_name=region)
        self._client = client
        self._outbox: list[dict] = []
        self._inbox: deque[dict] = deque()
        # Receipt handles: for messages being handled, then for those to delete.
        self._receipts: dict[int, str] = {}
        self._handled: list[str] = []
        self._requests_in_progress = 0  # sends and deletes on their way to SQS
        self._flusher: asyncio.Task | None = None

    async def publish(self, message: dict) -> None:
        self._outbox.append(message)
        if self._flusher is None:
            self._flusher = asyncio.create_task(self._flush_forever())
        if len(self._outbox) >= BATCH:
            await self._send_batch()

    async def receive(self) -> dict:
        while not self._inbox:
            response = await asyncio.to_thread(
                self._client.receive_message,
                QueueUrl=self.queue_url,
                MaxNumberOfMessages=BATCH,
                WaitTimeSeconds=RECEIVE_WAIT_S,
            )
            for item in response.get("Messages", []):
                try:
                    message = json.loads(item["Body"])
                except ValueError:
                    message = None
                if not isinstance(message, dict):
                    # Not one of ours. Delete it, or it would come back forever.
                    self._handled.append(item["ReceiptHandle"])
                    continue
                self._receipts[id(message)] = item["ReceiptHandle"]
                self._inbox.append(message)
        return self._inbox.popleft()

    def ack(self, message: dict) -> None:
        receipt = self._receipts.pop(id(message), None)
        if receipt is not None:
            self._handled.append(receipt)

    async def drain(self) -> None:
        """Send what is waiting, then wait for the queue to empty, up to a limit."""
        deadline = asyncio.get_running_loop().time() + DRAIN_TIMEOUT_S
        while True:
            while self._outbox:
                await self._send_batch()
            while self._handled:
                await self._delete_batch()
            idle = not (self._inbox or self._receipts or self._requests_in_progress)
            if idle and await self._is_empty():
                break
            if asyncio.get_running_loop().time() >= deadline:
                logger.warning(
                    "SQS queue still had messages after %.0f s", DRAIN_TIMEOUT_S
                )
                break
            await asyncio.sleep(FLUSH_INTERVAL_S)
        if self._flusher is not None:
            self._flusher.cancel()
            self._flusher = None

    async def _is_empty(self) -> bool:
        """SQS's own count of messages waiting or being handled. It is
        approximate, so drain also has a time limit."""
        response = await asyncio.to_thread(
            self._client.get_queue_attributes,
            QueueUrl=self.queue_url,
            AttributeNames=[
                "ApproximateNumberOfMessages",
                "ApproximateNumberOfMessagesNotVisible",
            ],
        )
        return all(int(count) == 0 for count in response["Attributes"].values())

    async def _flush_forever(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_INTERVAL_S)
            try:
                if self._outbox:
                    await self._send_batch()
                if self._handled:
                    await self._delete_batch()
            except Exception:
                logger.exception("SQS request failed; will retry")
                await asyncio.sleep(2.0)

    async def _send_batch(self) -> None:
        batch, self._outbox = self._outbox[:BATCH], self._outbox[BATCH:]
        if not batch:
            return
        entries = [
            {"Id": str(index), "MessageBody": json.dumps(message, default=str)}
            for index, message in enumerate(batch)
        ]
        self._requests_in_progress += 1
        try:
            response = await asyncio.to_thread(
                self._client.send_message_batch,
                QueueUrl=self.queue_url,
                Entries=entries,
            )
        except Exception:
            self._outbox = batch + self._outbox  # keep them for the next attempt
            raise
        finally:
            self._requests_in_progress -= 1
        failed = [batch[int(entry["Id"])] for entry in response.get("Failed", [])]
        self._outbox = failed + self._outbox

    async def _delete_batch(self) -> None:
        batch, self._handled = self._handled[:BATCH], self._handled[BATCH:]
        if not batch:
            return
        entries = [
            {"Id": str(index), "ReceiptHandle": receipt}
            for index, receipt in enumerate(batch)
        ]
        # A failed delete only means the message is delivered again, and the
        # worker stores each msg_id once.
        self._requests_in_progress += 1
        try:
            await asyncio.to_thread(
                self._client.delete_message_batch,
                QueueUrl=self.queue_url,
                Entries=entries,
            )
        finally:
            self._requests_in_progress -= 1
