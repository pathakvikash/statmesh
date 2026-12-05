"""`Viewer`: the signed-in owner behind `x-statmesh-user` (hosted uploads only)."""

from typing import Annotated

from fastapi import Depends, Header, HTTPException
from starlette.concurrency import run_in_threadpool

from statmesh import orrery, service
from statmesh.userauth import viewer_from_token


def _owner(token: str | None) -> str | None:
    """Owner id, or None (header missing, or flag off / not hosted: the header is ignored).
    A bad token is 401."""
    s = service._engine().settings
    if not token or s.mode != "hosted" or not s.hosted_uploads:
        return None
    try:
        return viewer_from_token(token)
    except orrery.AuthError:
        raise HTTPException(401, "invalid user token") from None


async def _read_viewer(
    x_statmesh_user: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> str | None:
    """Read routes: best-effort restore of the owner's uploads (bounded wait; a bucket outage or
    a busy gate is logged and skipped, never a 502/429 on a read)."""
    viewer = _owner(x_statmesh_user)
    if viewer:
        await run_in_threadpool(service.ensure_hydrated, viewer, strict=False)
    return viewer


async def _upload_viewer(
    x_statmesh_user: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> str | None:
    """Upload routes: no restore here; service._owner_ctx hydrates strictly (502 / 429)."""
    return _owner(x_statmesh_user)


Viewer = Annotated[str | None, Depends(_read_viewer)]
UploadViewer = Annotated[str | None, Depends(_upload_viewer)]
