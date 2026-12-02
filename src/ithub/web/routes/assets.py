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
from ithub.services.assets import (
    CUSTOM_FIELD_PREFIX,
    AssetFilters,
    AssetInput,
    AssetService,
)
from ithub.services.audit import reference_labels
from ithub.services.common import ValidationError, require
from ithub.services.locations import LocationService
from ithub.services.metadata_fields import MetadataFieldService
from ithub.services.orgs import OrgService
from ithub.services.requests import RequestService
from ithub.services.users import UserService
from ithub.web.forms import FormData, optional_int, page_number
from ithub.web.templating import flash, is_htmx, render

router = APIRouter(prefix="/assets", dependencies=[Depends(csrf_protect)])


def _filters(request: Request) -> AssetFilters:
    params = request.query_params
    return AssetFilters(
        q=params.get("q", "")[:100],
        org_id=optional_int(params.get("org_id")),
        location_id=optional_int(params.get("location_id")),
        status=params.get("status") or None,
        owner_id=optional_int(params.get("owner_id")),
    )


@router.get("")
def list_assets(
    request: Request, db: DbSession, principal: CurrentPrincipal, settings: AppSettings
) -> Response:
    """Searchable, filterable asset list; HTMX requests get only the results table."""
    filters = _filters(request)
    service = AssetService(db, principal, page_size=settings.page_size)
    context = {
        "page": service.search(filters, page_number(request.query_params.get("page"))),
        "filters": filters,
        "orgs": OrgService(db, principal).list(include_inactive=True),
        "locations": LocationService(db, principal).list(include_inactive=True),
        "statuses": list(AssetStatus),
    }
    if is_htmx(request) and request.headers.get("hx-target") == "asset-results":
        return render(request, "assets/_table.html", context)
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
) -> dict[str, Any]:
    return {
        "asset": asset,
        "values": values,
        "errors": errors or {},
        "fields": MetadataFieldService(db, principal).list(),
        "orgs": _with_current(OrgService(db, principal).list(), asset and asset.org),
        "locations": _with_current(
            LocationService(db, principal).list(), asset and asset.location
        ),
        "owners": _with_current(
            UserService(db, principal, hasher).list_assignable(), asset and asset.owner
        ),
        "statuses": list(AssetStatus),
        "FieldType": FieldType,
    }


@router.get("/new")
def new_asset_page(
    request: Request, db: DbSession, principal: CurrentPrincipal, hasher: Hasher
) -> Response:
    """Show the create-asset form."""
    require(principal, Permission.ASSET_WRITE)
    values = {"status": AssetStatus.IN_STOCK.value}
    return render(
        request, "assets/form.html", _form_context(db, principal, hasher, values=values)
    )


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


@router.get("/{asset_id}")
def asset_detail(
    request: Request, asset_id: int, db: DbSession, principal: CurrentPrincipal
) -> Response:
    """Show an asset with its metadata, linked requests and history."""
    service = AssetService(db, principal)
    asset = service.get(asset_id)
    history = service.history(asset_id)
    context = {
        "asset": asset,
        "fields": MetadataFieldService(db, principal).list(include_inactive=True),
        "requests": RequestService(db, principal).for_asset(asset_id),
        "history": history,
        "labels": reference_labels(db, history),
    }
    return render(request, "assets/detail.html", context)


@router.get("/{asset_id}/edit")
def edit_asset_page(
    request: Request,
    asset_id: int,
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
    asset_id: int,
    db: DbSession,
    principal: CurrentPrincipal,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Save asset changes; a stale ``version`` produces a 409 conflict page."""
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
    flash(request, f"Asset {asset.asset_tag} saved.")
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)
