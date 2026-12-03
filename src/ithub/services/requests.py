"""Asset requests (tickets): submit, triage, resolve and discuss."""

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import func, or_, select, update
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
from ithub.domain.policies import can_view_request, location_fits_org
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
    ConflictError,
    NotFoundError,
    Page,
    ValidationError,
    diff,
    paginate,
    require,
)
from ithub.timeutil import utcnow

MAX_DESCRIPTION_LENGTH = 5000
MAX_COMMENT_LENGTH = 5000
ACTIVE_STATUSES = (RequestStatus.OPEN.value, RequestStatus.IN_PROGRESS.value)
_CHANGED = "This request changed while you were looking at it. Review it and try again."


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
    """Search criteria for request lists."""

    scope: RequestScope = RequestScope.MINE
    status: str | None = None
    open_only: bool = False
    q: str = ""
    oldest_first: bool = False


def _normalize_newlines(text: str) -> str:
    """Count a line break as one character, however the browser sent it."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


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
        """Return one page of visible requests (newest first unless asked otherwise)."""
        if filters.oldest_first:
            order = (AssetRequest.created_at.asc(), AssetRequest.id.asc())
        else:
            order = (AssetRequest.created_at.desc(), AssetRequest.id.desc())
        query = select(AssetRequest).order_by(*order)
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
            query = query.where(AssetRequest.status.in_(ACTIVE_STATUSES))
        if term := filters.q.strip():
            conditions = [
                func.casefold(AssetRequest.title).contains(
                    term.casefold(), autoescape=True
                ),
                func.casefold(AssetRequest.description).contains(
                    term.casefold(), autoescape=True
                ),
            ]
            number = term.lstrip("#")
            if number.isascii() and number.isdigit() and len(number) < 18:
                conditions.append(AssetRequest.id == int(number))
            query = query.where(or_(*conditions))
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
        """Return counts of still-open requests per queue tab (IT staff only)."""
        require(self._principal, Permission.REQUEST_MANAGE)

        def count(*conditions) -> int:
            return (
                self._session.scalar(
                    select(func.count())
                    .select_from(AssetRequest)
                    .where(AssetRequest.status.in_(ACTIVE_STATUSES), *conditions)
                )
                or 0
            )

        return {
            "unassigned": count(AssetRequest.assignee_id.is_(None)),
            "assigned": count(AssetRequest.assignee_id == self._principal.id),
            "all": count(),
            "in_progress": count(AssetRequest.status == RequestStatus.IN_PROGRESS),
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
        title = data.title.strip()
        description = _normalize_newlines(data.description).strip()
        errors.update(
            validate_request_fields(
                request_type,
                title=title,
                asset_id=data.asset_id,
                target_org_id=data.target_org_id,
                target_location_id=data.target_location_id,
            )
        )
        asset = None
        if data.asset_id is not None and "asset_id" not in errors:
            try:
                asset = AssetService(self._session, self._principal).get(data.asset_id)
            except NotFoundError:
                errors["asset_id"] = "Pick an asset you can see."
        if data.target_org_id is not None:
            org = self._session.get(Org, data.target_org_id)
            if org is None or not org.active:
                errors["target_org_id"] = "Pick an active org."
        if data.target_location_id is not None:
            location = self._session.get(Location, data.target_location_id)
            destination = data.target_org_id or (asset.org_id if asset else None)
            if location is None or not location.active:
                errors["target_location_id"] = "Pick an active location."
            elif destination is not None and not location_fits_org(
                location.org_id, destination
            ):
                errors["target_location_id"] = (
                    "Pick a location in the destination org, or a shared one."
                )
        if len(description) > MAX_DESCRIPTION_LENGTH:
            errors["description"] = (
                f"Keep the description under {MAX_DESCRIPTION_LENGTH} characters."
            )
        if errors:
            raise ValidationError(errors)
        request = AssetRequest(
            request_type=request_type.value,
            title=title,
            description=description,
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
        """Assign an open request to a technician, or unassign it with None.

        The write is conditional on the request still being open and still
        having the assignee this actor saw, so racing edits cannot both win.
        """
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
        self._set_assignee(request, assignee_id)
        self._session.commit()
        self._session.refresh(request)
        return request

    def release_assignments(self, user_id: int) -> None:
        """Return every open request assigned to ``user_id`` to the queue.

        Runs inside the caller's transaction; the caller commits.
        """
        require(self._principal, Permission.REQUEST_MANAGE)
        rows = self._session.scalars(
            select(AssetRequest).where(
                AssetRequest.assignee_id == user_id,
                AssetRequest.status.in_(ACTIVE_STATUSES),
            )
        ).all()
        for request in rows:
            self._set_assignee(request, None)

    def change_status(self, request_id: int, target: str) -> AssetRequest:
        """Move a request to ``target`` if the state machine and role allow it.

        The write only applies if the status is still the one this actor saw.
        """
        request = self.get(request_id)
        try:
            target_status = RequestStatus(target)
        except ValueError:
            raise ValidationError({"status": "Pick a valid status."}) from None
        current = RequestStatus(request.status)
        try:
            new_status = transition(
                current,
                target_status,
                is_manager=self._is_manager,
                is_requester=request.requester_id == self._principal.id,
            )
        except InvalidTransitionError as exc:
            raise ValidationError({"status": str(exc)}) from None
        result = self._session.execute(
            update(AssetRequest)
            .where(AssetRequest.id == request.id, AssetRequest.status == current.value)
            .values(
                status=new_status.value,
                resolved_at=utcnow() if new_status.is_terminal else None,
                updated_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            self._session.rollback()
            raise ConflictError(_CHANGED)
        record_event(
            self._session,
            RequestStatusChanged(
                entity_id=request.id,
                actor_id=self._principal.id,
                requester_id=request.requester_id,
                assignee_id=request.assignee_id,
                changes=diff({"status": current.value}, {"status": new_status.value}),
            ),
        )
        self._session.commit()
        self._session.refresh(request)
        return request

    def comment(self, request_id: int, body: str) -> RequestComment:
        """Add a comment to a visible request."""
        request = self.get(request_id)
        body = _normalize_newlines(body).strip()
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
        request.updated_at = utcnow()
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

    # Helpers --------------------------------------------------------------

    def _set_assignee(self, request: AssetRequest, assignee_id: int | None) -> None:
        previous = request.assignee_id
        same_assignee = (
            AssetRequest.assignee_id.is_(None)
            if previous is None
            else AssetRequest.assignee_id == previous
        )
        result = self._session.execute(
            update(AssetRequest)
            .where(
                AssetRequest.id == request.id,
                AssetRequest.status.in_(ACTIVE_STATUSES),
                same_assignee,
            )
            .values(assignee_id=assignee_id, updated_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            self._session.rollback()
            raise ConflictError(_CHANGED)
        record_event(
            self._session,
            RequestAssigned(
                entity_id=request.id,
                actor_id=self._principal.id,
                requester_id=request.requester_id,
                assignee_id=assignee_id,
                changes=diff({"assignee_id": previous}, {"assignee_id": assignee_id}),
            ),
        )
