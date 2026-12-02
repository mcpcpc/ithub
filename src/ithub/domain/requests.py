"""Asset request (ticket) types, statuses, and the status state machine."""

from collections.abc import Mapping
from enum import StrEnum


class RequestType(StrEnum):
    """What the requester is asking IT to do."""

    NEW_ASSET = "new_asset"
    REPAIR = "repair"
    TRANSFER = "transfer"
    RETURN = "return"
    OTHER = "other"

    @property
    def label(self) -> str:
        """Return the human-readable request type."""
        return self.value.replace("_", " ").capitalize()


class RequestStatus(StrEnum):
    """Lifecycle states of an asset request."""

    OPEN = "open"
    IN_PROGRESS = "in_progress"
    FULFILLED = "fulfilled"
    REJECTED = "rejected"
    CANCELLED = "cancelled"

    @property
    def label(self) -> str:
        """Return the human-readable status."""
        return self.value.replace("_", " ").capitalize()

    @property
    def is_terminal(self) -> bool:
        """Return True when no further transitions are possible."""
        return self in TERMINAL_STATUSES


TERMINAL_STATUSES = frozenset(
    {RequestStatus.FULFILLED, RequestStatus.REJECTED, RequestStatus.CANCELLED}
)

ASSET_REQUIRED_TYPES = frozenset(
    {RequestType.REPAIR, RequestType.TRANSFER, RequestType.RETURN}
)

ALLOWED_TRANSITIONS: Mapping[RequestStatus, frozenset[RequestStatus]] = {
    RequestStatus.OPEN: frozenset(
        {RequestStatus.IN_PROGRESS, RequestStatus.REJECTED, RequestStatus.CANCELLED}
    ),
    RequestStatus.IN_PROGRESS: frozenset(
        {RequestStatus.OPEN, RequestStatus.FULFILLED, RequestStatus.REJECTED}
    ),
    RequestStatus.FULFILLED: frozenset(),
    RequestStatus.REJECTED: frozenset(),
    RequestStatus.CANCELLED: frozenset(),
}


class InvalidTransitionError(ValueError):
    """Raised when a status change is not allowed for the actor."""


def transition(
    current: RequestStatus,
    target: RequestStatus,
    *,
    is_manager: bool,
    is_requester: bool,
) -> RequestStatus:
    """Validate a status change and return ``target``.

    Only the requester may cancel, and only while the request is open. Every
    other transition requires a manager.
    """
    if target not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransitionError(
            f"Cannot move a request from {current} to {target}."
        )
    if target is RequestStatus.CANCELLED:
        if not is_requester:
            raise InvalidTransitionError("Only the requester can cancel a request.")
        return target
    if not is_manager:
        raise InvalidTransitionError("Only IT staff can change a request's status.")
    return target


def available_transitions(
    current: RequestStatus, *, is_manager: bool, is_requester: bool
) -> list[RequestStatus]:
    """List the statuses this actor can move a request to from ``current``."""
    options = []
    for target in ALLOWED_TRANSITIONS[current]:
        try:
            transition(
                current, target, is_manager=is_manager, is_requester=is_requester
            )
        except InvalidTransitionError:
            continue
        options.append(target)
    return sorted(options, key=list(RequestStatus).index)


def validate_request_fields(
    request_type: RequestType,
    *,
    title: str,
    asset_id: int | None,
    target_org_id: int | None,
    target_location_id: int | None,
) -> dict[str, str]:
    """Return field errors for a new request; an empty dict means valid."""
    errors: dict[str, str] = {}
    if not title.strip():
        errors["title"] = "A short summary is required."
    elif len(title) > 200:
        errors["title"] = "Keep the summary under 200 characters."
    if request_type in ASSET_REQUIRED_TYPES and asset_id is None:
        errors["asset_id"] = f"{request_type.label} requests must name an asset."
    if (
        request_type is RequestType.TRANSFER
        and target_org_id is None
        and target_location_id is None
    ):
        errors["target"] = "Transfers need a target org or location."
    return errors
