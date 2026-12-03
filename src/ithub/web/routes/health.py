"""Unauthenticated liveness/readiness probe used by Docker."""

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from ithub.auth.dependencies import DbSession

router = APIRouter()


@router.api_route("/healthz", methods=["GET", "HEAD"])
def healthz(db: DbSession) -> JSONResponse:
    """Return 200 when the database answers, 503 otherwise."""
    try:
        db.execute(text("SELECT 1"))
    except Exception:  # any database failure means "not ready"
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse({"status": "ok"})
