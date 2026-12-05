"""Data uploads; the logic lives in statmesh.service. Hosted mode mounts this only behind
STATMESH_HOSTED_UPLOADS, with the signed-in owner from `x-statmesh-user`."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from statmesh import service
from statmesh.api.viewer import UploadViewer as Viewer


def _guard(x_statmesh_upload: Annotated[str | None, Header()] = None) -> None:
    # A cross-site form cannot set this header and CORS preflight blocks a cross-site fetch.
    if x_statmesh_upload != "1":
        raise HTTPException(403, "missing X-Statmesh-Upload: 1 header")


router = APIRouter(include_in_schema=False)  # web-UI plumbing, not part of the agent API
mutating = [Depends(_guard)]


class UrlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str


class MappingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mapping: dict
    geo_fixes: dict[str, str] = {}
    name: str = "Upload"


@router.post("/uploads", dependencies=mutating)
async def upload_file(request: Request, filename: str, viewer: Viewer = None) -> dict:
    cl = request.headers.get("content-length")
    return await service.save_upload(
        filename, request.stream(), int(cl) if cl and cl.isdigit() else None, viewer
    )


@router.post("/uploads/url", dependencies=mutating)
def upload_url(body: UrlBody, viewer: Viewer = None) -> dict:
    return service.fetch_upload_url(body.url, viewer)


@router.get("/uploads")
def list_uploads(viewer: Viewer = None) -> list[dict]:
    return service.list_uploads(viewer)


@router.get("/uploads/{upload_id}/preview")
def preview(
    upload_id: str, sheet: str | None = None, skip_rows: int = 0, viewer: Viewer = None
) -> dict:
    return service.preview_upload(upload_id, sheet, skip_rows, viewer)


@router.post("/uploads/{upload_id}/mapping", dependencies=mutating)
def check_mapping(upload_id: str, body: MappingBody, viewer: Viewer = None) -> dict:
    return service.check_upload_mapping(upload_id, body.mapping, body.geo_fixes, viewer)


@router.post("/uploads/{upload_id}/ingest", dependencies=mutating)
def ingest(upload_id: str, body: MappingBody, viewer: Viewer = None) -> dict:
    return service.ingest_upload(upload_id, body.mapping, body.geo_fixes, body.name, viewer)


@router.delete("/uploads/{upload_id}", dependencies=mutating)
def delete(upload_id: str, viewer: Viewer = None) -> dict:
    service.delete_upload(upload_id, viewer)
    return {"deleted": upload_id}
