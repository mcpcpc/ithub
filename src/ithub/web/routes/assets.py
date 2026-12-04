"""Asset list, detail, create and edit pages."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import AppSettings, CurrentPrincipal, DbSession, Hasher
from ithub.db.models import Asset
from ithub.domain.assets import AssetStatus
from ithub.domain.metadata import FieldType
from ithub.domain.roles import Permission, Principal
from ithub.services.asset_csv import AssetCsvService, ImportResult
from ithub.services.assets import (
    CUSTOM_FIELD_PREFIX,
    AssetFilters,
    AssetInput,
    AssetService,
)
from ithub.services.audit import reference_labels
from ithub.services.common import ConflictError, ValidationError, require
from ithub.services.locations import LocationService
from ithub.services.metadata_fields import MetadataFieldService
from ithub.services.orgs import OrgService
from ithub.services.requests import RequestService
from ithub.services.users import UserService
from ithub.timeutil import utcnow
from ithub.web.forms import (
    FormData,
    RecordId,
    UploadedFile,
    optional_int,
    page_number,
)
from ithub.web.presenters import present_history
from ithub.web.templating import flash, is_htmx, render

router = APIRouter(prefix="/assets", dependencies=[Depends(csrf_protect)])

_CORE_LABELS = {
    "asset_tag": "Asset tag",
    "name": "Name / model",
    "status": "Status",
    "owner_id": "Owner",
    "org_id": "Assigned org",
    "location_id": "Installation location",
}


def _filters(request: Request) -> AssetFilters:
    params = request.query_params
    status = params.get("status") or None
    if status not in {s.value for s in AssetStatus}:
        status = None
    return AssetFilters(
        q=params.get("q", "")[:100],
        org_id=optional_int(params.get("org_id")),
        location_id=optional_int(params.get("location_id")),
        status=status,
        owner_id=optional_int(params.get("owner_id")),
    )


@router.get("")
def list_assets(
    request: Request, db: DbSession, principal: CurrentPrincipal, settings: AppSettings
) -> Response:
    """Searchable, filterable asset list; HTMX requests get only the results."""
    filters = _filters(request)
    service = AssetService(db, principal, page_size=settings.page_size)
    sees_all = principal.can(Permission.ASSET_VIEW_ALL)
    context = {
        "page": service.search(filters, page_number(request.query_params.get("page"))),
        "filters": filters,
        "orgs": (
            OrgService(db, principal).list(include_inactive=True) if sees_all else []
        ),
        "locations": LocationService(db, principal).list(include_inactive=True),
        "statuses": list(AssetStatus),
        "filtered": any(
            (filters.q, filters.org_id, filters.location_id, filters.status)
        ),
    }
    if is_htmx(request) and request.headers.get("hx-target") == "asset-results":
        return render(request, "assets/_results.html", context)
    return render(request, "assets/list.html", context)


def _values_from_asset(asset: Asset) -> dict[str, str]:
    values = {
        "asset_tag": asset.asset_tag,
        "name": asset.name,
        "status": asset.status,
        "org_id": str(asset.org_id),
        "location_id": str(asset.location_id),
        "owner_id": str(asset.owner_id or ""),
        "version": str(asset.version),
    }
    for key, value in (asset.custom_fields or {}).items():
        if isinstance(value, bool):
            values[f"{CUSTOM_FIELD_PREFIX}{key}"] = "true" if value else ""
        else:
            values[f"{CUSTOM_FIELD_PREFIX}{key}"] = str(value)
    return values


def _input_from_form(form: dict[str, str]) -> AssetInput:
    prefix_length = len(CUSTOM_FIELD_PREFIX)
    return AssetInput(
        asset_tag=form.get("asset_tag", ""),
        name=form.get("name", ""),
        status=form.get("status", ""),
        org_id=optional_int(form.get("org_id")),
        location_id=optional_int(form.get("location_id")),
        owner_id=optional_int(form.get("owner_id")),
        custom_fields={
            key[prefix_length:]: value
            for key, value in form.items()
            if key.startswith(CUSTOM_FIELD_PREFIX)
        },
    )


def _with_current(options: list, current: Any) -> list:
    """Keep an inactive, currently selected option in a dropdown."""
    if current is not None and all(option.id != current.id for option in options):
        return [*options, current]
    return options


def _form_context(
    db: Session,
    principal: Principal,
    hasher: Hasher,
    *,
    values: dict[str, str],
    errors: dict[str, str] | None = None,
    asset: Asset | None = None,
    saved: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "asset": asset,
        "values": values,
        "errors": errors or {},
        "saved": saved or {},
        "fields": MetadataFieldService(db, principal).list(),
        "orgs": _with_current(OrgService(db, principal).list(), asset and asset.org),
        "locations": LocationService(db, principal).options(
            optional_int(values.get("org_id")),
            keep=asset.location_id if asset else None,
        ),
        "owners": _with_current(
            UserService(db, principal, hasher).list_assignable(), asset and asset.owner
        ),
        "statuses": list(AssetStatus),
        "FieldType": FieldType,
    }


def _saved_differences(
    db: Session, asset: Asset, submitted: dict[str, str], principal: Principal
) -> dict[str, str]:
    """For a conflict: the saved value of every field the user's copy disagrees with."""
    current = _values_from_asset(asset)
    yes_no = {
        f"{CUSTOM_FIELD_PREFIX}{field.key}"
        for field in MetadataFieldService(db, principal).list()
        if field.field_type == FieldType.BOOLEAN
    }
    labels = {
        "org_id": {
            str(o.id): o.name
            for o in OrgService(db, principal).list(include_inactive=True)
        },
        "location_id": {
            str(loc.id): loc.name
            for loc in LocationService(db, principal).list(include_inactive=True)
        },
        "status": {s.value: s.label for s in AssetStatus},
    }
    if asset.owner is not None:
        labels["owner_id"] = {str(asset.owner.id): asset.owner.username}
    saved = {}
    keys = set(_CORE_LABELS) | {k for k in current if k.startswith(CUSTOM_FIELD_PREFIX)}
    keys |= {k for k in submitted if k.startswith(CUSTOM_FIELD_PREFIX)}
    for key in keys:
        mine, theirs = submitted.get(key, ""), current.get(key, "")
        if key == "asset_tag":
            mine = " ".join(mine.split()).upper()
        if key in yes_no:
            mine = "Yes" if mine.lower() in {"on", "true", "1", "yes"} else "No"
            theirs = "Yes" if theirs == "true" else "No"
        if mine.strip() != theirs:
            saved[key] = labels.get(key, {}).get(theirs, theirs) or "empty"
    return saved


@router.get("/new")
def new_asset_page(
    request: Request, db: DbSession, principal: CurrentPrincipal, hasher: Hasher
) -> Response:
    """Show the create-asset form."""
    require(principal, Permission.ASSET_WRITE)
    values = {
        "status": AssetStatus.IN_STOCK.value,
        "org_id": str(principal.org_id or ""),
    }
    return render(
        request, "assets/form.html", _form_context(db, principal, hasher, values=values)
    )


@router.get("/location-options")
def asset_location_options(
    request: Request, db: DbSession, principal: CurrentPrincipal
) -> Response:
    """Return the location choices for the org picked on the asset form (HTMX)."""
    require(principal, Permission.ASSET_WRITE)
    params = request.query_params
    selected = optional_int(params.get("location_id"))
    context = {
        "locations": LocationService(db, principal).options(
            optional_int(params.get("org_id")), keep=selected
        ),
        "selected": selected,
        "blank": "Choose a location",
    }
    return render(request, "locations/_options.html", context)


@router.post("/new")
def create_asset(
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Create an asset or redisplay the form with errors."""
    try:
        asset = AssetService(db, principal).create(_input_from_form(form))
    except ValidationError as exc:
        context = _form_context(db, principal, hasher, values=form, errors=exc.errors)
        return render(request, "assets/form.html", context, status_code=422)
    flash(request, f"Asset {asset.asset_tag} created.")
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)


@router.get("/export.csv")
def export_assets(
    request: Request, db: DbSession, principal: CurrentPrincipal
) -> Response:
    """Download the assets matching the list's filters as CSV."""
    content = AssetCsvService(db, principal).export(_filters(request))
    filename = f"assets-{utcnow():%Y-%m-%d}.csv"
    return Response(
        content.encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _import_context(
    db: Session,
    principal: Principal,
    result: ImportResult | None = None,
    *,
    checked: bool = False,
) -> dict[str, Any]:
    return {
        "fields": MetadataFieldService(db, principal).list(),
        "statuses": list(AssetStatus),
        "result": result,
        "checked": checked,
    }


@router.get("/import")
def import_assets_page(
    request: Request, db: DbSession, principal: CurrentPrincipal
) -> Response:
    """Show the CSV import form and the columns it accepts."""
    require(principal, Permission.ASSET_WRITE)
    return render(request, "assets/import.html", _import_context(db, principal))


@router.post("/import")
def import_assets(
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
    form: FormData,
    upload: UploadedFile,
) -> Response:
    """Check or import an uploaded CSV; nothing is saved unless every row is valid."""
    require(principal, Permission.ASSET_WRITE)
    if upload is None:
        context = _import_context(db, principal)
        context["missing_file"] = True
        return render(request, "assets/import.html", context, status_code=422)
    checking = form.get("mode") == "check"
    result = AssetCsvService(db, principal).import_csv(upload, dry_run=checking)
    if result.applied:
        flash(
            request,
            f"Import finished: {result.created} created, {result.updated} updated, "
            f"{result.unchanged} unchanged.",
        )
        return RedirectResponse("/assets", status_code=303)
    context = _import_context(db, principal, result, checked=checking)
    return render(
        request,
        "assets/import.html",
        context,
        status_code=200 if result.ok else 422,
    )


@router.get("/{asset_id}")
def asset_detail(
    request: Request, asset_id: RecordId, db: DbSession, principal: CurrentPrincipal
) -> Response:
    """Show an asset with its metadata, linked requests and history."""
    service = AssetService(db, principal)
    asset = service.get(asset_id)
    fields = MetadataFieldService(db, principal).list(include_inactive=True)
    entries = service.history(asset_id)
    context = {
        "asset": asset,
        "fields": fields,
        "requests": RequestService(db, principal).for_asset(asset_id),
        "history": present_history(
            entries,
            reference_labels(db, entries),
            {field.key: field.label for field in fields},
        ),
    }
    return render(request, "assets/detail.html", context)


@router.get("/{asset_id}/edit")
def edit_asset_page(
    request: Request,
    asset_id: RecordId,
    db: DbSession,
    principal: CurrentPrincipal,
    hasher: Hasher,
) -> Response:
    """Show the edit form for an asset."""
    require(principal, Permission.ASSET_WRITE)
    asset = AssetService(db, principal).get(asset_id)
    context = _form_context(
        db, principal, hasher, values=_values_from_asset(asset), asset=asset
    )
    return render(request, "assets/form.html", context)


@router.post("/{asset_id}/edit")
def update_asset(
    request: Request,
    asset_id: RecordId,
    db: DbSession,
    principal: CurrentPrincipal,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Save asset changes.

    If someone else saved first, the form comes back with this user's edits
    intact, the saved values beside each field that differs, and a fresh
    version, so nothing typed is lost.
    """
    service = AssetService(db, principal)
    try:
        asset = service.update(
            asset_id,
            _input_from_form(form),
            expected_version=optional_int(form.get("version")) or 0,
        )
    except ValidationError as exc:
        asset = service.get(asset_id)
        context = _form_context(
            db, principal, hasher, values=form, errors=exc.errors, asset=asset
        )
        return render(request, "assets/form.html", context, status_code=422)
    except ConflictError:
        db.expire_all()
        asset = service.get(asset_id)
        values = {**form, "version": str(asset.version)}
        context = _form_context(
            db,
            principal,
            hasher,
            values=values,
            asset=asset,
            errors={"_conflict": "conflict"},
            saved=_saved_differences(db, asset, form, principal),
        )
        return render(request, "assets/form.html", context, status_code=409)
    flash(request, f"Asset {asset.asset_tag} saved.")
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)
