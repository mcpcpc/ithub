"""Transactional outbox: record events with state changes, dispatch them later."""

import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ithub.db.models import OutboxEvent
from ithub.domain.events import DomainEvent, deserialize, serialize
from ithub.events.bus import EventBus
from ithub.timeutil import utcnow

logger = logging.getLogger(__name__)

MAX_ERROR_LENGTH = 2000


def record_event(session: Session, event: DomainEvent) -> None:
    """Add ``event`` to the outbox inside the caller's open transaction."""
    event_type, payload = serialize(event)
    session.add(
        OutboxEvent(
            event_id=event.event_id,
            event_type=event_type,
            payload=payload,
            actor_id=event.actor_id,
            occurred_at=event.occurred_at,
        )
    )


class OutboxDispatcher:
    """Publishes undelivered outbox events to the bus, at least once, in order.

    A handler failure leaves the event pending with ``attempts`` incremented
    and ``last_error`` recorded; it is retried on the next run until
    ``max_attempts`` is reached.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        bus: EventBus,
        *,
        batch_size: int = 100,
        max_attempts: int = 10,
    ) -> None:
        self._session_factory = session_factory
        self._bus = bus
        self._batch_size = batch_size
        self._max_attempts = max_attempts

    def dispatch_pending(self) -> int:
        """Deliver one batch of pending events; return how many were delivered."""
        delivered = 0
        with self._session_factory() as session:
            rows = session.scalars(
                select(OutboxEvent)
                .where(
                    OutboxEvent.delivered_at.is_(None),
                    OutboxEvent.attempts < self._max_attempts,
                )
                .order_by(OutboxEvent.id)
                .limit(self._batch_size)
            ).all()
            for row in rows:
                try:
                    self._bus.publish(deserialize(row.event_type, row.payload))
                except Exception as exc:  # any handler failure is recorded and retried
                    row.attempts += 1
                    row.last_error = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_LENGTH]
                    logger.warning(
                        "Outbox event %s (%s) failed on attempt %d",
                        row.id,
                        row.event_type,
                        row.attempts,
                    )
                else:
                    row.attempts += 1
                    row.delivered_at = utcnow()
                    row.last_error = None
                    delivered += 1
                session.commit()
        return delivered

    def pending_count(self) -> int:
        """Return how many events are still waiting for delivery."""
        with self._session_factory() as session:
            return session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.delivered_at.is_(None))
            )
