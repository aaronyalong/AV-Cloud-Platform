"""Alert notifications: tells staff about each new high-severity alert, once.

It polls for alerts that have not been notified yet, so it covers every way an
alert is raised: vehicle events, the audio detector, the connectivity monitor,
and the alert simulator. With an SNS topic the message goes to its
subscribers (email or text); without one it is written to the log.
"""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Protocol

from pymongo.asynchronous.database import AsyncDatabase

from avdata.mongo import TenantDocuments

logger = logging.getLogger(__name__)

POLL_INTERVAL_S = 2.0
RETRY_AFTER_S = 30.0
NOTIFY_SEVERITY = "high"
SUBJECT_LIMIT = 100  # SNS's limit for a subject line


class Notifier(Protocol):
    def send(self, subject: str, body: str) -> None:
        """Deliver one message. Raises if it could not be handed over."""


class LogNotifier:
    """The stand-in without AWS: writes each notification to the log."""

    def send(self, subject: str, body: str) -> None:
        logger.info("Notification: %s", subject)


class SnsNotifier:
    """Publishes to an Amazon SNS topic, which emails or texts its subscribers."""

    def __init__(self, topic_arn: str, region: str | None, client=None) -> None:
        self.topic_arn = topic_arn
        if client is None:
            import boto3

            # The topic's own region, from its ARN, unless one is given.
            client = boto3.client("sns", region_name=region or topic_arn.split(":")[3])
        self._client = client

    def send(self, subject: str, body: str) -> None:
        self._client.publish(TopicArn=self.topic_arn, Subject=subject, Message=body)


def alert_message(alert: dict, dashboard_url: str | None = None) -> tuple[str, str]:
    """The subject and body of an alert's notification."""
    subject = f"High severity alert: {alert['alert_type']} on {alert['vehicle_id']}"
    # SNS accepts only printable ASCII in a subject, with no line breaks.
    subject = "".join(c for c in subject if " " <= c <= "~")[:SUBJECT_LIMIT]
    lines = [
        f"Alert: {alert['alert_type']}",
        f"Vehicle: {alert['vehicle_id']}",
        f"Tenant: {alert['tenant_id']}",
        f"Raised: {alert['created_at']:%Y-%m-%d %H:%M:%S} UTC",
    ]
    if alert.get("confidence") is not None:
        lines.append(f"Confidence: {alert['confidence']:.0%}")
    if alert.get("description"):
        lines.append(f"Details: {alert['description']}")
    if dashboard_url:
        lines.append(
            f"Review: {dashboard_url.rstrip('/')}/alerts"
            f"?tenant={alert['tenant_id']}&alert={alert['alert_id']}"
        )
    return subject, "\n".join(lines)


class AlertNotifier:
    def __init__(
        self,
        mongo_db: AsyncDatabase,
        tenant_ids: list[str],
        notifier: Notifier,
        dashboard_url: str | None = None,
        since: datetime | None = None,
    ) -> None:
        self.mongo_db = mongo_db
        self.tenant_ids = tenant_ids
        self.notifier = notifier
        self.dashboard_url = dashboard_url
        # Only alerts raised from now on: starting up must not announce old ones.
        self.since = since or datetime.now(UTC)
        self.sent = 0

    async def poll_once(self) -> int:
        """Notify every waiting alert. Returns how many were sent."""
        sent = 0
        for tenant_id in self.tenant_ids:
            docs = TenantDocuments(self.mongo_db, tenant_id)
            waiting = await docs.alerts_awaiting_notification(
                NOTIFY_SEVERITY, self.since
            )
            for alert in waiting:
                # Claim it first, so two notifiers can't both send it.
                if not await docs.mark_notified(alert["alert_id"], datetime.now(UTC)):
                    continue
                subject, body = alert_message(alert, self.dashboard_url)
                try:
                    await asyncio.to_thread(self.notifier.send, subject, body)
                except Exception:
                    await docs.clear_notified(alert["alert_id"])
                    raise
                sent += 1
        self.sent += sent
        return sent

    async def run(self) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception:
                logger.exception(
                    "Alert notification failed; retrying in %.0f s", RETRY_AFTER_S
                )
                await asyncio.sleep(RETRY_AFTER_S)
            await asyncio.sleep(POLL_INTERVAL_S)
