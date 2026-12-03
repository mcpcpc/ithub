"""Tests for the event bus, transactional outbox, dispatcher and handlers."""

import unittest
from unittest import mock

from sqlalchemy import func, select

from ithub.db.models import AuditLogEntry, Org, OutboxEvent
from ithub.domain.events import (
    AssetCreated,
    DomainEvent,
    OrgCreated,
    RequestAssigned,
    RequestCommented,
    RequestStatusChanged,
    RequestSubmitted,
)
from ithub.events.bus import InProcessEventBus
from ithub.events.handlers import (
    AuditLogHandler,
    LogNotifier,
    Notification,
    NotificationHandler,
)
from ithub.events.outbox import OutboxDispatcher, record_event
from tests.fixtures.support import RecordingNotifier, make_db


class BusTests(unittest.TestCase):
    def test_base_class_subscribers_receive_subclasses(self):
        bus = InProcessEventBus()
        seen_all, seen_assets, seen_orgs = [], [], []
        bus.subscribe(DomainEvent, seen_all.append)
        bus.subscribe(AssetCreated, seen_assets.append)
        bus.subscribe(OrgCreated, seen_orgs.append)
        event = AssetCreated(entity_id=1, actor_id=None)
        bus.publish(event)
        self.assertEqual(seen_all, [event])
        self.assertEqual(seen_assets, [event])
        self.assertEqual(seen_orgs, [])

    def test_handler_error_propagates(self):
        bus = InProcessEventBus()
        bus.subscribe(DomainEvent, mock.Mock(side_effect=RuntimeError("boom")))
        with self.assertRaises(RuntimeError):
            bus.publish(AssetCreated(entity_id=1, actor_id=None))


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.engine, self.session_factory = make_db()
        self.addCleanup(self.engine.dispose)
        self.bus = InProcessEventBus()
        self.received: list[DomainEvent] = []
        self.bus.subscribe(DomainEvent, self.received.append)
        self.dispatcher = OutboxDispatcher(
            self.session_factory, self.bus, max_attempts=3
        )

    def _count(self, model) -> int:
        with self.session_factory() as session:
            return session.scalar(select(func.count()).select_from(model))

    def test_event_is_committed_with_the_change(self):
        with self.session_factory() as session:
            session.add(Org(name="Org A", code="A"))
            record_event(session, OrgCreated(entity_id=1, actor_id=None))
            session.commit()
        self.assertEqual(self._count(OutboxEvent), 1)

    def test_rollback_discards_the_event(self):
        with self.session_factory() as session:
            session.add(Org(name="Org A", code="A"))
            record_event(session, OrgCreated(entity_id=1, actor_id=None))
            session.rollback()
        self.assertEqual(self._count(OutboxEvent), 0)
        self.assertEqual(self._count(Org), 0)

    def test_dispatch_delivers_in_order_exactly_once(self):
        first = OrgCreated(entity_id=1, actor_id=None)
        second = AssetCreated(entity_id=2, actor_id=None)
        with self.session_factory() as session:
            record_event(session, first)
            record_event(session, second)
            session.commit()
        self.assertEqual(self.dispatcher.pending_count(), 2)
        self.assertEqual(self.dispatcher.dispatch_pending(), 2)
        self.assertEqual(self.dispatcher.dispatch_pending(), 0)
        self.assertEqual(self.received, [first, second])
        self.assertEqual(self.dispatcher.pending_count(), 0)

    def test_failed_delivery_is_recorded_and_retried(self):
        flaky = mock.Mock(side_effect=[RuntimeError("smtp down"), None])
        self.bus.subscribe(DomainEvent, flaky)
        with self.session_factory() as session:
            record_event(session, OrgCreated(entity_id=1, actor_id=None))
            session.commit()

        with self.assertLogs("ithub.events.outbox", "WARNING"):
            self.assertEqual(self.dispatcher.dispatch_pending(), 0)
        with self.session_factory() as session:
            row = session.scalars(select(OutboxEvent)).one()
            self.assertEqual(row.attempts, 1)
            self.assertIn("smtp down", row.last_error)
            self.assertIsNone(row.delivered_at)

        self.assertEqual(self.dispatcher.dispatch_pending(), 1)
        with self.session_factory() as session:
            row = session.scalars(select(OutboxEvent)).one()
            self.assertEqual(row.attempts, 2)
            self.assertIsNone(row.last_error)
            self.assertIsNotNone(row.delivered_at)

    def test_gives_up_after_max_attempts(self):
        self.bus.subscribe(DomainEvent, mock.Mock(side_effect=RuntimeError("always")))
        with self.session_factory() as session:
            record_event(session, OrgCreated(entity_id=1, actor_id=None))
            session.commit()
        with self.assertLogs("ithub.events.outbox", "WARNING"):
            for _ in range(5):
                self.dispatcher.dispatch_pending()
        with self.session_factory() as session:
            self.assertEqual(session.scalars(select(OutboxEvent)).one().attempts, 3)


class AuditHandlerTests(unittest.TestCase):
    def setUp(self):
        self.engine, self.session_factory = make_db()
        self.addCleanup(self.engine.dispose)
        self.handler = AuditLogHandler(self.session_factory)

    def test_writes_one_row_and_is_idempotent(self):
        event = AssetCreated(entity_id=7, actor_id=None, changes={"asset_tag": "IT-1"})
        self.handler(event)
        self.handler(event)
        with self.session_factory() as session:
            rows = session.scalars(select(AuditLogEntry)).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].event_type, "AssetCreated")
        self.assertEqual(rows[0].entity_type, "asset")
        self.assertEqual(rows[0].entity_id, 7)
        self.assertEqual(rows[0].changes, {"asset_tag": "IT-1"})
        self.assertEqual(rows[0].event_id, event.event_id)


class NotificationHandlerTests(unittest.TestCase):
    def setUp(self):
        self.notifier = RecordingNotifier()
        self.handler = NotificationHandler(self.notifier)

    def recipients(self):
        return [n.recipient_id for n in self.notifier.sent]

    def test_ignores_non_request_events(self):
        self.handler(AssetCreated(entity_id=1, actor_id=1))
        self.assertEqual(self.notifier.sent, [])

    def test_submission_notifies_it_queue(self):
        self.handler(RequestSubmitted(entity_id=1, actor_id=5, requester_id=5))
        self.assertEqual(
            self.notifier.sent,
            [Notification(None, "RequestSubmitted", "request", 1)],
        )

    def test_assignment_notifies_assignee_and_requester_but_not_actor(self):
        self.handler(
            RequestAssigned(entity_id=1, actor_id=9, requester_id=5, assignee_id=7)
        )
        self.assertEqual(self.recipients(), [7, 5])

    def test_self_assignment_skips_actor(self):
        self.handler(
            RequestAssigned(entity_id=1, actor_id=7, requester_id=5, assignee_id=7)
        )
        self.assertEqual(self.recipients(), [5])

    def test_status_change_and_comments(self):
        self.handler(
            RequestStatusChanged(entity_id=1, actor_id=7, requester_id=5, assignee_id=7)
        )
        self.handler(
            RequestCommented(entity_id=1, actor_id=5, requester_id=5, assignee_id=None)
        )
        self.handler(
            RequestCommented(entity_id=1, actor_id=5, requester_id=5, assignee_id=5)
        )
        self.assertEqual(self.recipients(), [5])

    def test_log_notifier_logs_ids_only(self):
        with self.assertLogs("ithub.events.handlers", "INFO") as logs:
            LogNotifier().send(Notification(None, "RequestSubmitted", "request", 3))
            LogNotifier().send(Notification(4, "RequestAssigned", "request", 3))
        self.assertIn("recipient=it-queue request=3", logs.output[0])
        self.assertIn("recipient=4", logs.output[1])


if __name__ == "__main__":
    unittest.main()
