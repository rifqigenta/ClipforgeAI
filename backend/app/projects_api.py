"""Persistent project metadata API. Heavy stages remain queued for the worker batch."""

from typing import Annotated
import json
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.services.youtube_service import YouTubeValidationError, normalize_youtube_url

router = APIRouter(tags=["projects"])


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: StrictStr = Field(min_length=1, max_length=2048)
    clip_count: StrictInt = Field(ge=1, le=10)


class CandidateSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_ids: list[StrictStr] = Field(max_length=10)


class RenderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_id: StrictStr = Field(min_length=1, max_length=128)
    template: StrictStr = Field(min_length=1, max_length=64)


RENDER_TEMPLATES = {"podcast_bold": {"caption_template": "highlight", "width": 720, "height": 1280}}


def _render_public(item: dict) -> dict:
    result = {"id": item["id"], "candidate_id": item["candidate_id"], "template": item["template"], "status": item["status"], "attempts": item["attempts"], "error": item["error"], "created_at": item["created_at"], "updated_at": item["updated_at"], "metadata": item["metadata"]}
    if item["status"] == "completed":
        result["stream_url"] = f"/projects/{item['project_id']}/renders/{item['id']}/stream"
        result["download_url"] = f"/projects/{item['project_id']}/renders/{item['id']}/download"
    return result


@router.post("/projects/{project_id}/renders", status_code=202)
def create_render(project_id: str, body: RenderCreate, request: Request, response: Response):
    store = request.app.state.project_store
    project = store.get_project(project_id)
    if project is None:
        raise HTTPException(404, "Project not found.")
    if body.template not in RENDER_TEMPLATES:
        raise HTTPException(422, {"code": "unknown_template", "message": "Unknown render template. Supported template: podcast_bold."})
    if not all(next(s for s in project["stages"] if s["name"] == n)["status"] == "completed" for n in ("download", "transcribe", "analyze")):
        raise HTTPException(409, "Project candidates are not ready for rendering.")
    try:
        item, queued = store.create_render_request(project_id, body.candidate_id, body.template)
    except KeyError as error:
        raise HTTPException(404, "Candidate not found in project.") from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    if queued:
        request.app.state.project_worker.notify()
    response.status_code = 202 if queued else (200 if item["status"] == "completed" else 202)
    return _render_public(item)


@router.get("/projects/{project_id}/renders")
def list_renders(project_id: str, request: Request):
    store = request.app.state.project_store
    if store.get_project(project_id) is None:
        raise HTTPException(404, "Project not found.")
    return {"items": [_render_public(item) for item in store.list_renders(project_id)]}


def _render_file(project_id: str, render_id: str, request: Request, attachment: bool):
    store = request.app.state.project_store
    if store.get_project(project_id) is None:
        raise HTTPException(404, "Project not found.")
    item = store.get_render(render_id)
    if item is None or item["project_id"] != project_id:
        raise HTTPException(404, "Render not found.")
    if item["status"] != "completed":
        raise HTTPException(409, "Render is not completed.")
    reference = item["metadata"].get("video_ref")
    if not isinstance(reference, str) or Path(reference).name != reference.split("/")[-1] or reference != f"projects/{project_id}/{render_id}.mp4":
        raise HTTPException(500, "Render artifact reference is invalid.")
    path = request.app.state.project_worker.storage_root / reference
    if not path.is_file():
        raise HTTPException(404, "Render artifact is unavailable.")
    return FileResponse(path, media_type="video/mp4", filename=f"{render_id}.mp4" if attachment else None, content_disposition_type="attachment" if attachment else "inline")


@router.get("/projects/{project_id}/renders/{render_id}/stream")
def stream_render(project_id: str, render_id: str, request: Request):
    return _render_file(project_id, render_id, request, False)


@router.get("/projects/{project_id}/renders/{render_id}/download")
def download_render(project_id: str, render_id: str, request: Request):
    return _render_file(project_id, render_id, request, True)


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


@router.get("/projects/{project_id}/transcript")
def get_transcript(project_id: str, request: Request,
                   offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
                   limit: Annotated[int, Query(ge=1, le=500)] = 100):
    project = request.app.state.project_store.get_project(project_id)
    if project is None:
        raise HTTPException(404, "Project not found.")
    stage = next(item for item in project["stages"] if item["name"] == "transcribe")
    if stage["status"] != "completed" or not stage["output"]:
        raise HTTPException(409, "Transcript is not available yet.")
    name = stage["output"].get("filename")
    if name != "transcript.json":
        raise HTTPException(500, "Transcript artifact reference is invalid.")
    path = request.app.state.project_worker.storage_root / "projects" / project_id / name
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(404, "Transcript artifact is unavailable.") from exc
    segments = document.get("segments", [])
    return {"schema_version": document.get("schema_version"), "language": document.get("language"),
            "duration": document.get("duration"), "model": document.get("model"),
            "segments": segments[offset:offset + limit], "offset": offset, "limit": limit,
            "total": len(segments)}


@router.get("/projects/{project_id}/candidates")
def list_candidates(project_id: str, request: Request):
    store = request.app.state.project_store
    if store.get_project(project_id) is None:
        raise HTTPException(404, "Project not found.")
    return {"items": store.list_candidates(project_id)}


@router.post("/projects/{project_id}/candidates/selection")
def select_candidates(project_id: str, body: CandidateSelection, request: Request):
    store = request.app.state.project_store
    if store.get_project(project_id) is None:
        raise HTTPException(404, "Project not found.")
    try:
        store.select_candidates(project_id, body.candidate_ids)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"selected": body.candidate_ids}
