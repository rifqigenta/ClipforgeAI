"""Single sequential worker for persistent project download stages."""

from __future__ import annotations

import logging
import hashlib
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from typing import Callable

from app.services.media_download_service import MediaDownloadError
from app.services.project_store import ProjectStore
from app.services.highlight_service import HighlightConfig, analyze_transcript
from app.services.resource_limiter import media_resource_limiter
from app.services.render_service import render_prepared_vertical_clip, VERTICAL_WIDTH, VERTICAL_HEIGHT
from app.services.subtitle_service import prepare_subtitles, render_ass, SubtitleTemplateSettings
from app.services.video_service import get_video_info

logger = logging.getLogger(__name__)


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _atomic_text(target: Path, value: str) -> None:
    temporary = target.with_name(f".{target.name}.partial")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(value); handle.flush(); os.fsync(handle.fileno())
    os.replace(temporary, target)


def _extract_cover(video: Path, target: Path) -> None:
    temporary = target.with_name(f".{target.stem}.partial.jpg")
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", "0.5", "-i", str(video), "-frames:v", "1", "-q:v", "3", str(temporary)], capture_output=True, timeout=60, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise RuntimeError("Cover extraction failed.")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


class ProjectDownloadWorker:
    def __init__(self, store: ProjectStore, storage_root: Path, downloader: Callable, transcriber: Callable | None = None, *, poll_seconds: float = 0.5, wake: Event | None = None):
        self.store, self.storage_root, self.downloader, self.transcriber = store, Path(storage_root), downloader, transcriber
        self.poll_seconds, self._wake = poll_seconds, wake or Event()
        self._stopping = Event()
        self._thread: Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.store.recover_interrupted()
        self._stopping.clear()
        self._thread = Thread(target=self._run, name="clipforge-project-worker", daemon=True)
        self._thread.start()

    def notify(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 10.0) -> None:
        self._stopping.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        while not self._stopping.is_set():
            supported = ("download", "transcribe", "analyze", "render") if self.transcriber is not None else ("download",)
            claim = self.store.claim_next(supported)
            if claim is None:
                self._wake.wait(self.poll_seconds)
                self._wake.clear()
                continue
            if self._stopping.is_set():
                # Leave running in SQLite; startup recovery will requeue it.
                return
            {"download": self._download, "transcribe": self._transcribe, "analyze": self._analyze, "render": self._render}[claim["name"]](claim)

    def _render(self, claim: dict) -> None:
        project_id = claim["project_id"]
        render_started = monotonic()
        request_id = json.loads(claim["input_json"]).get("render_id")
        request = self.store.get_render(request_id) if request_id else None
        directory = self.storage_root / "projects" / project_id
        try:
            if not request:
                raise ValueError("Render request is unavailable.")
            project = self.store.get_project(project_id)
            candidate = next((c for c in self.store.list_candidates(project_id) if c["id"] == request["candidate_id"]), None)
            if not project or not candidate:
                raise ValueError("Render project data is unavailable.")
            download = next(s for s in project["stages"] if s["name"] == "download")
            source_name = (download["output"] or {}).get("filename", "")
            if Path(source_name).name != source_name:
                raise ValueError("Render source reference is invalid.")
            source = directory / source_name
            transcript = json.loads((directory / "transcript.json").read_text(encoding="utf-8"))
            source_hash = _file_hash(source); transcript_hash = _file_hash(directory / "transcript.json")
            start, end = float(candidate["start"]), float(candidate["end"])
            settings = SubtitleTemplateSettings(font_size=58, margin_vertical=130, alignment=2)
            document = prepare_subtitles(transcript, clip_start=start, clip_end=end)
            ass_text = render_ass(document, "highlight", settings)
            ass_target = directory / f"{request_id}.ass"
            _atomic_text(ass_target, ass_text)
            mp4 = directory / f"{request_id}.mp4"
            cover = directory / f"{request_id}.jpg"
            with media_resource_limiter.acquire("project_render"):
                for partial in directory.glob(f".{request_id}.*.partial.mp4"):
                    partial.unlink(missing_ok=True)
                if mp4.is_file():
                    try:
                        recovered = get_video_info(str(mp4))
                        recovered_streams = recovered.get("streams", [])
                        valid_recovery = any(s.get("codec_type") == "video" and s.get("width") == VERTICAL_WIDTH and s.get("height") == VERTICAL_HEIGHT for s in recovered_streams) and any(s.get("codec_type") == "audio" for s in recovered_streams)
                    except Exception:
                        valid_recovery = False
                    if not valid_recovery:
                        mp4.unlink(missing_ok=True)
                if not mp4.is_file():
                    render_prepared_vertical_clip(str(source), str(mp4), start, end, document, template_id="highlight", settings=settings)
                _extract_cover(mp4, cover)
            info = get_video_info(str(mp4))
            streams = info.get("streams", [])
            video = next((s for s in streams if s.get("codec_type") == "video"), None)
            audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
            duration = float((info.get("format") or {}).get("duration", 0))
            if not video or not audio or video.get("width") != VERTICAL_WIDTH or video.get("height") != VERTICAL_HEIGHT or not math.isfinite(duration) or duration <= 0 or duration > 90:
                raise ValueError("Rendered media failed technical validation.")
            metadata = {"candidate_id": request["candidate_id"], "template": request["template"], "start_seconds": start, "end_seconds": end, "width": VERTICAL_WIDTH, "height": VERTICAL_HEIGHT, "duration_seconds": duration, "size_bytes": mp4.stat().st_size, "source_sha256": source_hash, "transcript_sha256": transcript_hash, "video_ref": f"projects/{project_id}/{mp4.name}", "cover_ref": f"projects/{project_id}/{cover.name}", "ass_ref": f"projects/{project_id}/{ass_target.name}", "caption_cues": len(document.cues), "settings": {"preset": os.getenv("CLIPFORGE_RENDER_PRESET", "veryfast"), "crf": 23, "audio_loudness": "loudnorm=I=-14:TP=-1.5:LRA=11", "caption_font_size": settings.font_size, "crop": "center"}, "preset": os.getenv("CLIPFORGE_RENDER_PRESET", "veryfast"), "elapsed_seconds": round(monotonic() - render_started, 3)}
            self.store.finish_render(request_id, "completed", metadata)
        except Exception as error:
            logger.warning("event=project_render_failed project_id=%s error_type=%s", project_id, type(error).__name__)
            if request:
                self.store.finish_render(request_id, "failed", error="Render failed. Check source, transcript, and FFmpeg availability.")

    def _analyze(self, claim: dict) -> None:
        project_id = claim["project_id"]
        project = self.store.get_project(project_id)
        try:
            path = self.storage_root / "projects" / project_id / "transcript.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            count = int(project["options"].get("clip_count", 1))
            result = analyze_transcript(document, HighlightConfig(max_candidates=count))
            candidates = []
            for item in result["candidates"]:
                excerpt = item.get("transcript_excerpt", "")
                candidates.append({"id": f"{project_id[:8]}-{len(candidates)+1}", "start": item["start"], "end": item["end"], "score": item["score"], "score_components": item.get("score_components", {}), "reasons": item.get("reasons", []), "transcript": excerpt, "suggested_title": " ".join(excerpt.split()[:8])[:90]})
            self.store.save_candidates(project_id, candidates)
            self.store.transition_stage(project_id, "analyze", "completed", output={"candidate_count": len(candidates), "warnings": result.get("warnings", {})})
        except Exception as error:
            logger.warning("event=project_analysis_failed project_id=%s error_type=%s", project_id, type(error).__name__)
            self.store.transition_stage(project_id, "analyze", "failed", error="Candidate analysis failed. Check the saved transcript and project settings.")

    def _transcribe(self, claim: dict) -> None:
        project_id = claim["project_id"]
        project = self.store.get_project(project_id)
        if project is None:
            self.store.transition_stage(project_id, "transcribe", "failed", error="Project metadata is unavailable.")
            return
        download = next(stage for stage in project["stages"] if stage["name"] == "download")
        filename = (download["output"] or {}).get("filename", "")
        if Path(filename).name != filename:
            self.store.transition_stage(project_id, "transcribe", "failed", error="Downloaded source reference is invalid.")
            return
        source = self.storage_root / "projects" / project_id / filename
        if not source.is_file():
            self.store.transition_stage(project_id, "transcribe", "failed", error="Downloaded source artifact is unavailable.")
            return
        directory = source.parent
        audio = directory / ".transcription-input.wav"
        temp_json = directory / ".transcript.json.partial"
        try:
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(audio)], capture_output=True, timeout=300, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            result = self.transcriber(str(audio))
            hasher = hashlib.sha256()
            with source.open("rb") as source_stream:
                for block in iter(lambda: source_stream.read(1024 * 1024), b""):
                    hasher.update(block)
            digest = hasher.hexdigest()
            document = {"schema_version": 1, "source_sha256": digest, "model": os.getenv("WHISPER_MODEL", "small"), "settings": {"device": "cpu", "compute_type": "int8"}, **result}
            with temp_json.open("w", encoding="utf-8") as handle:
                json.dump(document, handle, ensure_ascii=False)
                handle.flush(); os.fsync(handle.fileno())
            os.replace(temp_json, directory / "transcript.json")
            self.store.transition_stage(project_id, "transcribe", "completed", output={"filename": "transcript.json", "word_count": sum(len(s.get("words", [])) for s in result.get("segments", [])), "language": result.get("language"), "duration": result.get("duration")})
        except Exception as error:
            logger.warning("event=project_transcription_failed project_id=%s error_type=%s", project_id, type(error).__name__)
            self.store.transition_stage(project_id, "transcribe", "failed", error="Local transcription failed. Check FFmpeg and the configured Whisper model.")
        finally:
            audio.unlink(missing_ok=True)
            temp_json.unlink(missing_ok=True)

    def _download(self, claim: dict) -> None:
        project_id = claim["project_id"]
        project = self.store.get_project(project_id)
        if project is None:
            self.store.transition_stage(project_id, "download", "failed", error="Project metadata is unavailable.")
            return
        directory = self.storage_root / "projects" / project_id
        directory.mkdir(parents=True, exist_ok=True)
        # Remove only this project's known partial download files from a prior crash.
        for partial in directory.glob(".clipforge-youtube-*"):
            if partial.is_dir():
                import shutil
                shutil.rmtree(partial, ignore_errors=True)
            else:
                partial.unlink(missing_ok=True)
        started = monotonic()
        try:
            acquired = False
            while not self._stopping.is_set() and not acquired:
                with media_resource_limiter.try_acquire("project_download") as acquired:
                    if acquired:
                        result = self.downloader(project["source_url"], directory)
                        break
                sleep(0.1)
            if self._stopping.is_set():
                return
            if self._stopping.is_set():
                return
            filename = result["filename"]
            artifact = directory / filename
            if Path(filename).name != filename or not artifact.is_file() or artifact.stat().st_size <= 0:
                raise MediaDownloadError("Downloader did not publish a valid source artifact.", 422)
            safe_result = {"filename": filename, "size_bytes": artifact.stat().st_size,
                           "duration_seconds": result.get("duration_seconds"), "title": result.get("title"),
                           "source_url": project["source_url"], "elapsed_seconds": round(monotonic() - started, 3)}
            self.store.transition_stage(project_id, "download", "completed", output=safe_result)
        except Exception as error:
            logger.warning("event=project_download_failed project_id=%s error_type=%s", project_id, type(error).__name__)
            message = str(error)[:300] if isinstance(error, MediaDownloadError) else "Download failed. Check source availability and local downloader setup."
            try:
                self.store.transition_stage(project_id, "download", "failed", error=message[:300])
            except (KeyError, ValueError):
                logger.exception("Could not persist project download failure state.")
