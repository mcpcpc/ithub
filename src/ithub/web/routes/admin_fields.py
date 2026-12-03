"""Custom metadata field definition pages (administrators only)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import DbSession, require_permission
from ithub.domain.metadata import FieldType
from ithub.domain.roles import Permission, Principal
from ithub.services.common import ValidationError
from ithub.services.metadata_fields import MetadataFieldService
from ithub.web.forms import FormData, RecordId, checkbox, choices_from, int_field
from ithub.web.templating import flash, render

router = APIRouter(prefix="/admin/fields", dependencies=[Depends(csrf_protect)])
FieldAdmin = Annotated[Principal, Depends(require_permission(Permission.FIELD_MANAGE))]


def _context(field=None, values=None, errors=None) -> dict:
    return {
        "field": field,
        "values": values or {},
        "errors": errors or {},
        "types": list(FieldType),
    }


@router.get("")
def list_fields(request: Request, db: DbSession, principal: FieldAdmin) -> Response:
    """List every custom field in display order."""
    fields = MetadataFieldService(db, principal).list(include_inactive=True)
    return render(request, "admin/fields.html", {"fields": fields})


@router.get("/new")
def new_field_page(request: Request, _principal: FieldAdmin) -> Response:
    """Show the define-field form."""
    return render(
        request, "admin/field_form.html", _context(values={"field_type": "text"})
    )


@router.post("/new")
def create_field(
    request: Request, db: DbSession, principal: FieldAdmin, form: FormData
) -> Response:
    """Define a new custom field."""
    order_errors: dict[str, str] = {}
    sort_order = int_field(order_errors, form, "sort_order")
    try:
        if order_errors:
            raise ValidationError(order_errors)
        field = MetadataFieldService(db, principal).create(
            label=form.get("label", ""),
            key=form.get("key", ""),
            field_type=form.get("field_type", ""),
            required=checkbox(form, "required"),
            choices=choices_from(form),
            sort_order=sort_order,
        )
    except ValidationError as exc:
        return render(
            request,
            "admin/field_form.html",
            _context(values=form, errors=exc.errors),
            status_code=422,
        )
    flash(request, f"Field {field.label} defined.")
    return RedirectResponse("/admin/fields", status_code=303)


@router.get("/{field_id}/edit")
def edit_field_page(
    request: Request, field_id: RecordId, db: DbSession, principal: FieldAdmin
) -> Response:
    """Show the edit form for a field (key and type are read-only)."""
    field = MetadataFieldService(db, principal).get(field_id)
    values = {
        "label": field.label,
        "required": "on" if field.required else "",
        "choices": "\n".join(field.choices or []),
        "sort_order": str(field.sort_order),
    }
    return render(
        request, "admin/field_form.html", _context(field=field, values=values)
    )


@router.post("/{field_id}/edit")
def update_field(
    request: Request,
    field_id: RecordId,
    db: DbSession,
    principal: FieldAdmin,
    form: FormData,
) -> Response:
    """Save field changes."""
    service = MetadataFieldService(db, principal)
    order_errors: dict[str, str] = {}
    sort_order = int_field(order_errors, form, "sort_order")
    try:
        if order_errors:
            raise ValidationError(order_errors)
        field = service.update(
            field_id,
            label=form.get("label", ""),
            required=checkbox(form, "required"),
            choices=choices_from(form),
            sort_order=sort_order,
        )
    except ValidationError as exc:
        return render(
            request,
            "admin/field_form.html",
            _context(field=service.get(field_id), values=form, errors=exc.errors),
            status_code=422,
        )
    flash(request, f"Field {field.label} saved.")
    return RedirectResponse("/admin/fields", status_code=303)


@router.post("/{field_id}/active")
def set_field_active(
    request: Request,
    field_id: RecordId,
    db: DbSession,
    principal: FieldAdmin,
    form: FormData,
) -> Response:
    """Retire or restore a field."""
    field = MetadataFieldService(db, principal).set_active(
        field_id, checkbox(form, "active")
    )
    flash(request, f"Field {field.label} {'restored' if field.active else 'retired'}.")
    return RedirectResponse("/admin/fields", status_code=303)
