"""Audit log browser (IT staff)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from ithub.auth.dependencies import AppSettings, DbSession, require_permission
from ithub.domain.roles import Permission, Principal
from ithub.services.audit import AuditService, reference_labels
from ithub.web.forms import page_number
from ithub.web.templating import render

router = APIRouter(prefix="/admin/audit")
AuditViewer = Annotated[Principal, Depends(require_permission(Permission.AUDIT_VIEW))]

ENTITY_TYPES = ("asset", "request", "location", "org", "metadata_field", "user")


@router.get("")
def audit_log(
    request: Request, db: DbSession, principal: AuditViewer, settings: AppSettings
) -> Response:
    """Show the audit log, newest first, optionally filtered by entity type."""
    entity_type = request.query_params.get("entity_type") or None
    if entity_type not in ENTITY_TYPES:
        entity_type = None
    page = AuditService(db, principal, page_size=settings.page_size).search(
        entity_type=entity_type, page=page_number(request.query_params.get("page"))
    )
    context = {
        "page": page,
        "entity_type": entity_type or "",
        "entity_types": ENTITY_TYPES,
        "labels": reference_labels(db, page.items),
    }
    return render(request, "admin/audit.html", context)
