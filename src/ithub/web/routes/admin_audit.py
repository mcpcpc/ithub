"""Audit log browser (IT staff)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from ithub.auth.dependencies import AppSettings, DbSession, require_permission
from ithub.domain.roles import Permission, Principal
from ithub.services.audit import AuditService, entity_labels, reference_labels
from ithub.services.metadata_fields import MetadataFieldService
from ithub.web.forms import page_number
from ithub.web.presenters import present_history
from ithub.web.templating import render

router = APIRouter(prefix="/admin/audit")
AuditViewer = Annotated[Principal, Depends(require_permission(Permission.AUDIT_VIEW))]

ENTITY_TYPES = {
    "asset": "Assets",
    "request": "Requests",
    "location": "Locations",
    "org": "Orgs",
    "metadata_field": "Fields",
    "user": "Users",
}


@router.get("")
def audit_log(
    request: Request, db: DbSession, principal: AuditViewer, settings: AppSettings
) -> Response:
    """Show the audit log, newest first, optionally filtered by record type."""
    entity_type = request.query_params.get("entity_type") or ""
    if entity_type not in ENTITY_TYPES:
        entity_type = ""
    page = AuditService(db, principal, page_size=settings.page_size).search(
        entity_type=entity_type or None,
        page=page_number(request.query_params.get("page")),
    )
    fields = MetadataFieldService(db, principal).list(include_inactive=True)
    context = {
        "page": page,
        "items": present_history(
            page.items,
            reference_labels(db, page.items),
            {field.key: field.label for field in fields},
            entity_labels(db, page.items),
        ),
        "entity_type": entity_type,
        "entity_types": ENTITY_TYPES,
    }
    return render(request, "admin/audit.html", context)
