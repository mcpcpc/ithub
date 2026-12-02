"""Asset requests (tickets): submit, triage, resolve and discuss."""

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ithub.db.models import (
    AssetRequest,
    AuditLogEntry,
    Location,
    Org,
    RequestComment,
    User,
)
from ithub.domain.events import (
    RequestAssigned,
    RequestCommented,
    RequestStatusChanged,
    RequestSubmitted,
)
from ithub.domain.policies import can_view_request
from ithub.domain.requests import (
    InvalidTransitionError,
    RequestStatus,
    RequestType,
    available_transitions,
    transition,
    validate_request_fields,
)
from ithub.domain.roles import Permission, Principal, Role
from ithub.events.outbox import record_event
from ithub.services.assets import AssetService
from ithub.services.audit import entity_history
from ithub.services.common import (
    NotFoundError,
    Page,
    ValidationError,
    clean,
    diff,
    paginate,
    require,
)
from ithub.timeutil import utcnow

MAX_DESCRIPTION_LENGTH = 5000
MAX_COMMENT_LENGTH = 5000


class RequestScope(StrEnum):
    """Which requests a list shows."""

    MINE = "mine"
    ASSIGNED = "assigned"
    UNASSIGNED = "unassigned"
    ALL = "all"


@dataclass(frozen=True)
class RequestInput:
    """Values submitted with a new request."""

    request_type: str
    title: str
    description: str = ""
    asset_id: int | None = None
    target_org_id: int | None = None
    target_location_id: int | None = None


@dataclass(frozen=True)
class RequestFilters:
    """Search criteria for the request list."""

    scope: RequestScope = RequestScope.MINE
    status: str | None = None
    open_only: bool = False


class RequestService:
    """Request workflow with RBAC: users see their own, IT staff see all."""

    def __init__(
        self, session: Session, principal: Principal, *, page_size: int = 50
    ) -> None:
        self._session = session
        self._principal = principal
        self._page_size = page_size

    @property
    def _is_manager(self) -> bool:
        return self._principal.can(Permission.REQUEST_MANAGE)

    # Queries --------------------------------------------------------------

    def search(self, filters: RequestFilters, page: int = 1) -> Page[AssetRequest]:
        """Return one page of visible requests, newest first."""
        query = select(AssetRequest).order_by(
            AssetRequest.created_at.desc(), AssetRequest.id.desc()
        )
        scope = filters.scope if self._is_manager else RequestScope.MINE
        if scope is RequestScope.MINE:
            query = query.where(AssetRequest.requester_id == self._principal.id)
        elif scope is RequestScope.ASSIGNED:
            query = query.where(AssetRequest.assignee_id == self._principal.id)
        elif scope is RequestScope.UNASSIGNED:
            query = query.where(AssetRequest.assignee_id.is_(None))
        if filters.status:
            query = query.where(AssetRequest.status == filters.status)
        elif filters.open_only:
            query = query.where(
                AssetRequest.status.in_([RequestStatus.OPEN, RequestStatus.IN_PROGRESS])
            )
        return paginate(self._session, query, page, self._page_size)

    def for_asset(self, asset_id: int) -> list[AssetRequest]:
        """Return visible requests linked to an asset, newest first."""
        query = (
            select(AssetRequest)
            .where(AssetRequest.asset_id == asset_id)
            .order_by(AssetRequest.created_at.desc())
        )
        if not self._is_manager:
            query = query.where(AssetRequest.requester_id == self._principal.id)
        return list(self._session.scalars(query))

    def queue_counts(self) -> dict[str, int]:
        """Return open, in-progress and unassigned counts for the IT dashboard."""
        require(self._principal, Permission.REQUEST_MANAGE)
        rows = self._session.execute(
            select(AssetRequest.status, func.count()).group_by(AssetRequest.status)
        ).all()
        counts = {str(status): count for status, count in rows}
        unassigned = self._session.scalar(
            select(func.count())
            .select_from(AssetRequest)
            .where(
                AssetRequest.assignee_id.is_(None),
                AssetRequest.status.in_(
                    [RequestStatus.OPEN, RequestStatus.IN_PROGRESS]
                ),
            )
        )
        return {
            "open": counts.get(RequestStatus.OPEN, 0),
            "in_progress": counts.get(RequestStatus.IN_PROGRESS, 0),
            "unassigned": unassigned or 0,
        }

    def get(self, request_id: int) -> AssetRequest:
        """Return a visible request or raise NotFoundError."""
        request = self._session.get(AssetRequest, request_id)
        if request is None or not can_view_request(
            self._principal, requester_id=request.requester_id
        ):
            raise NotFoundError("Request not found.")
        return request

    def comments(self, request_id: int) -> list[RequestComment]:
        """Return comments on a visible request, oldest first."""
        self.get(request_id)
        query = (
            select(RequestComment)
            .where(RequestComment.request_id == request_id)
            .order_by(RequestComment.created_at, RequestComment.id)
        )
        return list(self._session.scalars(query))

    def history(self, request_id: int) -> list[AuditLogEntry]:
        """Return the audit trail of a visible request, newest first."""
        self.get(request_id)
        return entity_history(self._session, "request", request_id)

    def transitions_for(self, request: AssetRequest) -> list[RequestStatus]:
        """Return the statuses the principal may move ``request`` to."""
        return available_transitions(
            RequestStatus(request.status),
            is_manager=self._is_manager,
            is_requester=request.requester_id == self._principal.id,
        )

    # Commands -------------------------------------------------------------

    def submit(self, data: RequestInput) -> AssetRequest:
        """Create a request after validating the referenced asset and targets."""
        require(self._principal, Permission.REQUEST_SUBMIT)
        errors: dict[str, str] = {}
        try:
            request_type = RequestType(data.request_type)
        except ValueError:
            raise ValidationError({"request_type": "Pick a request type."}) from None
        title = clean(data.title, 300)
        errors.update(
            validate_request_fields(
                request_type,
                title=title,
                asset_id=data.asset_id,
                target_org_id=data.target_org_id,
                target_location_id=data.target_location_id,
            )
        )
        if data.asset_id is not None and "asset_id" not in errors:
            try:
                AssetService(self._session, self._principal).get(data.asset_id)
            except NotFoundError:
                errors["asset_id"] = "Pick an asset you can see."
        if data.target_org_id is not None:
            org = self._session.get(Org, data.target_org_id)
            if org is None or not org.active:
                errors["target_org_id"] = "Pick an active org."
        if data.target_location_id is not None:
            location = self._session.get(Location, data.target_location_id)
            if location is None or not location.active:
                errors["target_location_id"] = "Pick an active location."
        if len(data.description) > MAX_DESCRIPTION_LENGTH:
            errors["description"] = (
                f"Keep the description under {MAX_DESCRIPTION_LENGTH} characters."
            )
        if errors:
            raise ValidationError(errors)
        request = AssetRequest(
            request_type=request_type.value,
            title=title,
            description=data.description.strip(),
            status=RequestStatus.OPEN.value,
            requester_id=self._principal.id,
            asset_id=data.asset_id,
            target_org_id=data.target_org_id,
            target_location_id=data.target_location_id,
        )
        self._session.add(request)
        self._session.flush()
        record_event(
            self._session,
            RequestSubmitted(
                entity_id=request.id,
                actor_id=self._principal.id,
                requester_id=request.requester_id,
                changes={
                    "request_type": request.request_type,
                    "title": request.title,
                    "asset_id": request.asset_id,
                    "target_org_id": request.target_org_id,
                    "target_location_id": request.target_location_id,
                },
            ),
        )
        self._session.commit()
        return request

    def assign(self, request_id: int, assignee_id: int | None) -> AssetRequest:
        """Assign an open request to a technician, or unassign it with None."""
        require(self._principal, Permission.REQUEST_MANAGE)
        request = self.get(request_id)
        if RequestStatus(request.status).is_terminal:
            raise ValidationError(
                {"assignee_id": "Closed requests cannot be reassigned."}
            )
        if assignee_id is not None:
            assignee = self._session.get(User, assignee_id)
            if (
                assignee is None
                or not assignee.active
                or assignee.role not in (Role.MANAGER, Role.ADMIN)
            ):
                raise ValidationError(
                    {"assignee_id": "Pick an active IT staff member."}
                )
        if request.assignee_id == assignee_id:
            return request
        changes = diff(
            {"assignee_id": request.assignee_id}, {"assignee_id": assignee_id}
        )
        request.assignee_id = assignee_id
        record_event(
            self._session,
            RequestAssigned(
                entity_id=request.id,
                actor_id=self._principal.id,
                requester_id=request.requester_id,
                assignee_id=assignee_id,
                changes=changes,
            ),
        )
        self._session.commit()
        return request

    def change_status(self, request_id: int, target: str) -> AssetRequest:
        """Move a request to ``target`` if the state machine and role allow it."""
        request = self.get(request_id)
        try:
            new_status = transition(
                RequestStatus(request.status),
                RequestStatus(target),
                is_manager=self._is_manager,
                is_requester=request.requester_id == self._principal.id,
            )
        except (InvalidTransitionError, ValueError) as exc:
            raise ValidationError({"status": str(exc)}) from None
        changes = diff({"status": request.status}, {"status": new_status.value})
        request.status = new_status.value
        request.resolved_at = utcnow() if new_status.is_terminal else None
        record_event(
            self._session,
            RequestStatusChanged(
                entity_id=request.id,
                actor_id=self._principal.id,
                requester_id=request.requester_id,
                assignee_id=request.assignee_id,
                changes=changes,
            ),
        )
        self._session.commit()
        return request

    def comment(self, request_id: int, body: str) -> RequestComment:
        """Add a comment to a visible request."""
        request = self.get(request_id)
        body = body.strip()
        if not body:
            raise ValidationError({"body": "Write a comment first."})
        if len(body) > MAX_COMMENT_LENGTH:
            raise ValidationError(
                {"body": f"Keep comments under {MAX_COMMENT_LENGTH} characters."}
            )
        comment = RequestComment(
            request_id=request.id, author_id=self._principal.id, body=body
        )
        self._session.add(comment)
        self._session.flush()
        record_event(
            self._session,
            RequestCommented(
                entity_id=request.id,
                actor_id=self._principal.id,
                requester_id=request.requester_id,
                assignee_id=request.assignee_id,
                changes={"comment_id": comment.id},
            ),
        )
        self._session.commit()
        return comment
