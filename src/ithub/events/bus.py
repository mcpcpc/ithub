"""Publish/subscribe event bus abstraction and its in-process implementation."""

from collections import defaultdict
from collections.abc import Callable
from typing import Protocol

from ithub.domain.events import DomainEvent

EventHandler = Callable[[DomainEvent], None]


class EventBus(Protocol):
    """Delivers published events to subscribed handlers."""

    def subscribe(self, event_class: type[DomainEvent], handler: EventHandler) -> None:
        """Register ``handler`` for ``event_class`` and all of its subclasses."""

    def publish(self, event: DomainEvent) -> None:
        """Deliver ``event`` to every matching handler; raise if any handler fails."""


class InProcessEventBus:
    """Synchronous bus that calls handlers in subscription order.

    Subscribing to a base class (for example ``DomainEvent``) receives every
    subclass. The first handler error propagates so the outbox retries the
    event, which is why handlers must be idempotent.
    """

    def __init__(self) -> None:
        self._handlers: dict[type[DomainEvent], list[EventHandler]] = defaultdict(list)

    def subscribe(self, event_class: type[DomainEvent], handler: EventHandler) -> None:
        """Register ``handler`` for ``event_class`` and all of its subclasses."""
        self._handlers[event_class].append(handler)

    def publish(self, event: DomainEvent) -> None:
        """Deliver ``event`` to every handler subscribed to its class hierarchy."""
        for event_class in type(event).__mro__:
            for handler in self._handlers.get(event_class, ()):
                handler(event)
