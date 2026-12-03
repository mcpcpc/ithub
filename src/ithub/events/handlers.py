"""Event handlers: the audit-log projection and request notifications."""

import logging
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ithub.db.models import AuditLogEntry
from ithub.domain.events import (
    DomainEvent,
    RequestAssigned,
    RequestCommented,
    RequestEvent,
    RequestStatusChanged,
    RequestSubmitted,
)

logger = logging.getLogger(__name__)


class AuditLogHandler:
    """Projects every domain event into the ``audit_log`` table, idempotently."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def __call__(self, event: DomainEvent) -> None:
        """Write one audit row for ``event`` unless it was already recorded."""
        with self._session_factory() as session:
            exists = session.scalar(
                select(AuditLogEntry.id).where(AuditLogEntry.event_id == event.event_id)
            )
            if exists is not None:
                return
            session.add(
                AuditLogEntry(
                    event_id=event.event_id,
                    occurred_at=event.occurred_at,
                    actor_id=event.actor_id,
                    event_type=event.event_type(),
                    entity_type=event.entity_type,
                    entity_id=event.entity_id,
                    changes=dict(event.changes),
                )
            )
            session.commit()


@dataclass(frozen=True)
class Notification:
    """A message for one user (``recipient_id``) or the IT queue (``None``)."""

    recipient_id: int | None
    kind: str
    entity_type: str
    entity_id: int


class Notifier(Protocol):
    """Delivers notifications (email, chat, ...). Implementations must not log PII."""

    def send(self, notification: Notification) -> None:
        """Deliver ``notification``."""


class LogNotifier:
    """Default notifier that only logs identifiers."""

    def send(self, notification: Notification) -> None:
        """Log the notification kind and ids."""
        logger.info(
            "notification kind=%s recipient=%s %s=%s",
            notification.kind,
            (
                notification.recipient_id
                if notification.recipient_id is not None
                else "it-queue"
            ),
            notification.entity_type,
            notification.entity_id,
        )


class NotificationHandler:
    """Turns request events into notifications for the people involved."""

    def __init__(self, notifier: Notifier) -> None:
        self._notifier = notifier

    def __call__(self, event: DomainEvent) -> None:
        """Send the notifications that ``event`` calls for, if any."""
        if not isinstance(event, RequestEvent):
            return
        for recipient in self._recipients(event):
            self._notifier.send(
                Notification(
                    recipient_id=recipient,
                    kind=event.event_type(),
                    entity_type=event.entity_type,
                    entity_id=event.entity_id,
                )
            )

    @staticmethod
    def _recipients(event: RequestEvent) -> list[int | None]:
        """Pick recipients, never notifying the actor about their own action."""
        if isinstance(event, RequestSubmitted):
            return [None]
        candidates: list[int | None] = []
        if isinstance(event, RequestAssigned):
            candidates = [event.assignee_id, event.requester_id]
        elif isinstance(event, RequestStatusChanged | RequestCommented):
            candidates = [event.requester_id, event.assignee_id]
        seen: list[int | None] = []
        for candidate in candidates:
            if (
                candidate is not None
                and candidate != event.actor_id
                and candidate not in seen
            ):
                seen.append(candidate)
        return seen
