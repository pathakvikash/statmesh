"""Self-host data uploads; the logic lives in statmesh.service (hosted mode never mounts this)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from statmesh import service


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
async def upload_file(request: Request, filename: str) -> dict:
    cl = request.headers.get("content-length")
    return await service.save_upload(
        filename, request.stream(), int(cl) if cl and cl.isdigit() else None
    )


@router.post("/uploads/url", dependencies=mutating)
def upload_url(body: UrlBody) -> dict:
    return service.fetch_upload_url(body.url)


@router.get("/uploads")
def list_uploads() -> list[dict]:
    return service.list_uploads()


@router.get("/uploads/{upload_id}/preview")
def preview(upload_id: str, sheet: str | None = None, skip_rows: int = 0) -> dict:
    return service.preview_upload(upload_id, sheet, skip_rows)


@router.post("/uploads/{upload_id}/mapping", dependencies=mutating)
def check_mapping(upload_id: str, body: MappingBody) -> dict:
    return service.check_upload_mapping(upload_id, body.mapping, body.geo_fixes)


@router.post("/uploads/{upload_id}/ingest", dependencies=mutating)
def ingest(upload_id: str, body: MappingBody) -> dict:
    return service.ingest_upload(upload_id, body.mapping, body.geo_fixes, body.name)


@router.delete("/uploads/{upload_id}", dependencies=mutating)
def delete(upload_id: str) -> dict:
    service.delete_upload(upload_id)
    return {"deleted": upload_id}
