"""Header search: jump straight to an exact match, else show filtered results."""

from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from ithub.auth.dependencies import CurrentPrincipal, DbSession
from ithub.services.assets import AssetService
from ithub.services.common import NotFoundError
from ithub.services.requests import RequestService

router = APIRouter()


@router.get("/search")
def search(request: Request, db: DbSession, principal: CurrentPrincipal) -> Response:
    """Open the record an exact tag, serial, MAC or request number names.

    ``#12`` opens request 12 when visible. Anything else lands on the asset
    list filtered by the query, so a search never dead-ends.
    """
    q = request.query_params.get("q", "").strip()[:100]
    if not q:
        return RedirectResponse("/assets", status_code=303)
    if q.startswith("#") and q[1:].isascii() and q[1:].isdigit() and len(q) < 19:
        try:
            ticket = RequestService(db, principal).get(int(q[1:]))
        except NotFoundError:
            pass
        else:
            return RedirectResponse(f"/requests/{ticket.id}", status_code=303)
    asset = AssetService(db, principal).find_exact(q)
    if asset is not None:
        return RedirectResponse(f"/assets/{asset.id}", status_code=303)
    return RedirectResponse(f"/assets?{urlencode({'q': q})}", status_code=303)
