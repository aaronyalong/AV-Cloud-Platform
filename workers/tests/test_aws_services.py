"""The AWS-backed queue and notifier, tested against in-memory fakes of the
AWS clients, so no account or network is needed."""

import asyncio
import threading
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from avdata.messages import Envelope
from avdata.mongo import TenantDocuments
from workers import sqs as sqs_module
from workers.notify import AlertNotifier, LogNotifier, SnsNotifier, alert_message
from workers.sqs import SqsQueue

pytestmark = pytest.mark.anyio

URL = "https://sqs.us-east-2.amazonaws.com/123456789012/av-ingest"
ARN = "arn:aws:sns:us-east-2:123456789012:av-alerts"
T0 = datetime(2026, 11, 11, 20, 0, 0, tzinfo=UTC)


class FakeSqs:
    """Behaves like an SQS queue: batches of 10 at most, and a message stays
    until it is deleted. The queue calls it from worker threads, so every
    operation holds a lock."""

    def __init__(self, fail_first_send: bool = False) -> None:
        self.waiting: list[tuple[str, str]] = []  # (receipt handle, body)
        self.in_flight: dict[str, str] = {}
        self.requests: Counter[str] = Counter()
        self.fail_first_send = fail_first_send
        self._lock = threading.Lock()

    def send_message_batch(self, QueueUrl, Entries):
        with self._lock:
            assert QueueUrl == URL and 1 <= len(Entries) <= 10
            self.requests["send"] += 1
            if self.fail_first_send and self.requests["send"] == 1:
                return {"Failed": [{"Id": entry["Id"]} for entry in Entries]}
            for entry in Entries:
                self.waiting.append((uuid.uuid4().hex, entry["MessageBody"]))
            return {"Successful": [{"Id": entry["Id"]} for entry in Entries]}

    def receive_message(self, QueueUrl, MaxNumberOfMessages, WaitTimeSeconds):
        with self._lock:
            self.requests["receive"] += 1
            taken, self.waiting = (
                self.waiting[:MaxNumberOfMessages],
                self.waiting[MaxNumberOfMessages:],
            )
            self.in_flight.update(taken)
            if not taken:
                return {}
            return {"Messages": [{"ReceiptHandle": h, "Body": b} for h, b in taken]}

    def get_queue_attributes(self, QueueUrl, AttributeNames):
        with self._lock:
            self.requests["count"] += 1
            return {
                "Attributes": {
                    "ApproximateNumberOfMessages": str(len(self.waiting)),
                    "ApproximateNumberOfMessagesNotVisible": str(len(self.in_flight)),
                }
            }

    def delete_message_batch(self, QueueUrl, Entries):
        with self._lock:
            assert 1 <= len(Entries) <= 10
            self.requests["delete"] += 1
            for entry in Entries:
                del self.in_flight[entry["ReceiptHandle"]]
            return {}


def envelope(channel: str, data: dict, seconds: int = 0) -> dict:
    return Envelope(
        msg_id=uuid.uuid4().hex,
        tenant_id="t-acme",
        vehicle_id="veh-07",
        run_id="r1",
        ts=T0 + timedelta(seconds=seconds),
        channel=channel,
        data=data,
    ).to_message()


@pytest.fixture(autouse=True)
def fast_flush(monkeypatch):
    monkeypatch.setattr(sqs_module, "FLUSH_INTERVAL_S", 0.02)


# ---- SQS


async def test_messages_are_sent_received_and_deleted_in_batches():
    client = FakeSqs()
    queue = SqsQueue(URL, None, client=client)
    sent = [{"msg_id": str(n)} for n in range(25)]
    for message in sent:
        await queue.publish(message)
    await asyncio.sleep(0.1)  # the last 5 go out on the timer
    assert client.requests["send"] == 3
    assert len(client.waiting) == 25

    received = []
    for _ in sent:
        message = await queue.receive()
        received.append(message)
        queue.ack(message)
    assert received == sent
    assert client.requests["receive"] == 3
    await queue.drain()
    assert client.in_flight == {} and client.waiting == []
    assert client.requests["delete"] == 3


async def test_a_message_that_is_not_acked_stays_in_the_queue():
    client = FakeSqs()
    queue = SqsQueue(URL, None, client=client)
    await queue.publish({"msg_id": "kept"})
    await asyncio.sleep(0.1)
    await queue.receive()
    await asyncio.sleep(0.1)
    assert len(client.in_flight) == 1  # SQS would deliver it again later
    assert client.requests["delete"] == 0


async def test_entries_sqs_rejects_are_sent_again():
    client = FakeSqs(fail_first_send=True)
    queue = SqsQueue(URL, None, client=client)
    await queue.publish({"msg_id": "a"})
    await asyncio.sleep(0.15)
    assert client.requests["send"] >= 2
    assert [await queue.receive()] == [{"msg_id": "a"}]


async def test_a_body_that_is_not_a_message_is_removed_not_returned():
    client = FakeSqs()
    client.waiting.append(("stray", "not json"))
    queue = SqsQueue(URL, None, client=client)
    await queue.publish({"msg_id": "real"})
    await asyncio.sleep(0.1)
    assert await queue.receive() == {"msg_id": "real"}
    await asyncio.sleep(0.1)
    assert "stray" not in client.in_flight


async def test_ingest_worker_stores_vehicle_data_that_arrives_through_sqs(worker):
    """The same worker loop as with the in-process queue, including a message
    SQS delivers twice."""
    client = FakeSqs()
    queue = SqsQueue(URL, None, client=client)
    sample = {
        "speed_kmh": 30.0,
        "x": 1.0,
        "y": 2.0,
        "heading_deg": 90.0,
        "throttle": 0.3,
        "brake": 0.0,
        "steer": 0.1,
    }
    telemetry = envelope("telemetry", sample)
    for message in (envelope("heartbeat", {}), telemetry, telemetry):
        await queue.publish(message)

    consumer = asyncio.create_task(worker.run(queue))
    try:
        await queue.drain()
    finally:
        consumer.cancel()
    assert dict(worker.stats) == {"heartbeat": 1, "telemetry": 1, "duplicate": 1}
    assert client.waiting == [] and client.in_flight == {}


# ---- SNS


class FakeSns:
    def __init__(self, fail: bool = False) -> None:
        self.published: list[dict] = []
        self.fail = fail

    def publish(self, **message):
        if self.fail:
            raise RuntimeError("not authorized to publish")
        self.published.append(message)


async def raise_alert(worker, severity="high", created_at=None, vehicle="veh-07"):
    docs = TenantDocuments(worker.mongo_db, "t-acme")
    return await docs.create_alert(
        vehicle_id=vehicle,
        alert_type="Emergency Audio Detected",
        severity=severity,
        description="The audio model heard a siren.",
        confidence=0.99,
        created_at=created_at,
    )


async def test_each_new_high_severity_alert_is_published_once(worker):
    sns = FakeSns()
    notifier = AlertNotifier(
        worker.mongo_db,
        ["t-acme", "t-beta"],
        SnsNotifier(ARN, None, client=sns),
        dashboard_url="http://demo.example:8000/",
        since=T0,
    )
    alert = await raise_alert(worker, created_at=T0 + timedelta(seconds=5))
    await raise_alert(worker, severity="medium", created_at=T0 + timedelta(seconds=6))
    # Raised before the notifier started: not announced.
    await raise_alert(worker, created_at=T0 - timedelta(hours=1), vehicle="veh-09")

    assert await notifier.poll_once() == 1
    (message,) = sns.published
    assert message["TopicArn"] == ARN
    assert message["Subject"] == (
        "High severity alert: Emergency Audio Detected on veh-07"
    )
    assert "Confidence: 99%" in message["Message"]
    assert "Details: The audio model heard a siren." in message["Message"]
    assert message["Message"].endswith(
        f"http://demo.example:8000/alerts?tenant=t-acme&alert={alert['alert_id']}"
    )
    assert await notifier.poll_once() == 0
    assert len(sns.published) == 1


async def test_a_failed_send_is_tried_again(worker):
    await raise_alert(worker, created_at=T0 + timedelta(seconds=5))
    failing = AlertNotifier(
        worker.mongo_db,
        ["t-acme"],
        SnsNotifier(ARN, None, client=FakeSns(fail=True)),
        since=T0,
    )
    with pytest.raises(RuntimeError):
        await failing.poll_once()

    sns = FakeSns()
    working = AlertNotifier(
        worker.mongo_db, ["t-acme"], SnsNotifier(ARN, None, client=sns), since=T0
    )
    assert await working.poll_once() == 1
    assert len(sns.published) == 1


async def test_without_a_topic_the_notification_goes_to_the_log(worker, caplog):
    await raise_alert(worker, created_at=T0 + timedelta(seconds=5))
    notifier = AlertNotifier(worker.mongo_db, ["t-acme"], LogNotifier(), since=T0)
    with caplog.at_level("INFO", logger="workers.notify"):
        assert await notifier.poll_once() == 1
    assert "High severity alert: Emergency Audio Detected on veh-07" in caplog.text


def test_subject_fits_what_sns_accepts():
    alert = {
        "alert_id": "a1",
        "tenant_id": "t-acme",
        "vehicle_id": "véh-07\n" + "x" * 200,
        "alert_type": "Emergency Audio Detected",
        "created_at": T0,
    }
    subject, body = alert_message(alert)
    assert len(subject) <= 100
    assert subject.isascii() and "\n" not in subject
    assert "Raised: 2026-11-11 20:00:00 UTC" in body
    assert "Review:" not in body  # no dashboard address was given


def test_sns_client_uses_the_topics_own_region():
    notifier = SnsNotifier("arn:aws:sns:eu-west-1:123456789012:av-alerts", None)
    assert notifier._client.meta.region_name == "eu-west-1"
