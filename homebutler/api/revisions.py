"""What kinds of household data changed (store/revisions.py): a few numbers the Dashboard asks for every few
seconds while a page is open, refetching a page only when its kind's number moved. Says nothing about the
data itself, so the remote-control role may ask too."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from homebutler.api.auth import DashboardUser, dashboard_user

router = APIRouter()


@router.get("/v2/revisions")
def revisions(request: Request, _: DashboardUser = Depends(dashboard_user)):
    return request.app.state.store.revisions.snapshot()
