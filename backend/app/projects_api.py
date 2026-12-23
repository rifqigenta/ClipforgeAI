"""Persistent project metadata API. Heavy stages remain queued for the worker batch."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.services.youtube_service import YouTubeValidationError, normalize_youtube_url

router = APIRouter(tags=["projects"])


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: StrictStr = Field(min_length=1, max_length=2048)
    clip_count: StrictInt = Field(ge=1, le=10)


def _public(project: dict) -> dict:
    return {"id": project["id"], "source_url": project["source_url"], "title": project["title"],
            "clip_count": project["options"].get("clip_count", 1), "created_at": project["created_at"],
            "updated_at": project["updated_at"], "stages": [
                {"name": s["name"], "status": s["status"], "attempts": s.get("attempts", 0),
                 "error": s["error"], "started_at": s["started_at"], "finished_at": s["finished_at"],
                 "updated_at": s["updated_at"], "artifact": s["output"]} for s in project["stages"]]}


@router.post("/projects")
def create_project(body: ProjectCreate, request: Request, response: Response):
    try:
        canonical, video_id = normalize_youtube_url(body.url)
    except YouTubeValidationError as exc:
        raise HTTPException(422, "Enter a supported secure YouTube video URL.") from exc
    store = request.app.state.project_store
    project, created = store.create_or_get(canonical, video_id, {"clip_count": body.clip_count})
    response.status_code = 201 if created else 200
    if not created and project["options"].get("clip_count", body.clip_count) != body.clip_count:
        if any(stage["name"] == "analyze" and stage["status"] in {"running", "completed", "waiting_for_approval"} for stage in project["stages"]):
            raise HTTPException(409, {"code": "clip_count_locked", "message": "Clip count is locked after analysis starts.", "project": _public(project)})
        store.update_options(project["id"], {"clip_count": body.clip_count})
        project = store.get_project(project["id"])
    if created:
        request.app.state.project_worker.notify()
    return {"created": created, "project": _public(project)}


@router.get("/projects")
def list_projects(request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 20,
                  offset: Annotated[int, Query(ge=0, le=100000)] = 0):
    projects = request.app.state.project_store.list_projects()
    return {"items": [_public(p) for p in projects[offset:offset + limit]], "limit": limit, "offset": offset, "total": len(projects)}


@router.get("/projects/{project_id}")
def get_project(project_id: str, request: Request):
    project = request.app.state.project_store.get_project(project_id)
    if project is None:
        raise HTTPException(404, "Project not found.")
    return _public(project)


@router.post("/projects/{project_id}/retry")
def retry_project(project_id: str, request: Request):
    store = request.app.state.project_store
    project = store.get_project(project_id)
    if project is None:
        raise HTTPException(404, "Project not found.")
    for stage in project["stages"]:
        if stage["status"] in {"failed", "cancelled"}:
            store.retry_stage(project_id, stage["name"])
            request.app.state.project_worker.notify()
            return _public(store.get_project(project_id))
        if stage["status"] in {"queued", "running"}:
            return _public(project)
    raise HTTPException(409, {"code": "project_completed", "message": "All project stages are complete."})
