"""Landing page: my assets, my requests and (for IT staff) the request queue."""

from fastapi import APIRouter, Request
from fastapi.responses import Response

from ithub.auth.dependencies import CurrentPrincipal, DbSession
from ithub.domain.roles import Permission
from ithub.services.assets import AssetService
from ithub.services.requests import RequestFilters, RequestScope, RequestService
from ithub.web.templating import render

router = APIRouter()


@router.get("/")
def dashboard(request: Request, db: DbSession, principal: CurrentPrincipal) -> Response:
    """Show the signed-in user's overview."""
    requests = RequestService(db, principal, page_size=10)
    context = {
        "my_assets": AssetService(db, principal).owned_by_me(),
        "my_requests": requests.search(
            RequestFilters(scope=RequestScope.MINE, open_only=True)
        ),
        "queue": None,
        "unassigned": None,
        "assigned": None,
    }
    if principal.can(Permission.REQUEST_MANAGE):
        context["queue"] = requests.queue_counts()
        context["unassigned"] = requests.search(
            RequestFilters(scope=RequestScope.UNASSIGNED, open_only=True)
        )
        context["assigned"] = requests.search(
            RequestFilters(scope=RequestScope.ASSIGNED, open_only=True)
        )
    return render(request, "dashboard.html", context)
