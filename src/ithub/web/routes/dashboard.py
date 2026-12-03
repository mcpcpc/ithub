"""Home: the request queue for IT staff, "my equipment" for everyone else."""

from fastapi import APIRouter, Request
from fastapi.responses import Response

from ithub.auth.dependencies import AppSettings, CurrentPrincipal, DbSession
from ithub.domain.roles import Permission
from ithub.services.assets import AssetService
from ithub.services.requests import RequestFilters, RequestScope, RequestService
from ithub.web.forms import page_number
from ithub.web.templating import render

router = APIRouter()

QUEUE_VIEWS = {
    "all": RequestScope.ALL,
    "unassigned": RequestScope.UNASSIGNED,
    "mine": RequestScope.ASSIGNED,
}


@router.get("/")
def home(
    request: Request, db: DbSession, principal: CurrentPrincipal, settings: AppSettings
) -> Response:
    """Technicians triage the queue oldest first; employees see their own things."""
    requests = RequestService(db, principal, page_size=settings.page_size)
    if principal.can(Permission.REQUEST_MANAGE):
        view = request.query_params.get("view", "all")
        if view not in QUEUE_VIEWS:
            view = "all"
        page = requests.search(
            RequestFilters(scope=QUEUE_VIEWS[view], open_only=True, oldest_first=True),
            page_number(request.query_params.get("page")),
        )
        context = {"page": page, "view": view, "counts": requests.queue_counts()}
        return render(request, "queue.html", context)
    context = {
        "my_assets": AssetService(db, principal).owned_by_me(),
        "open_requests": requests.search(
            RequestFilters(scope=RequestScope.MINE, open_only=True)
        ),
    }
    return render(request, "home.html", context)
