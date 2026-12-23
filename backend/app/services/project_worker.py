"""Single sequential worker for persistent project download stages."""

from __future__ import annotations

import logging
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from typing import Callable

from app.services.media_download_service import MediaDownloadError
from app.services.project_store import ProjectStore
from app.services.resource_limiter import media_resource_limiter

logger = logging.getLogger(__name__)


class ProjectDownloadWorker:
    def __init__(self, store: ProjectStore, storage_root: Path, downloader: Callable, *, poll_seconds: float = 0.5, wake: Event | None = None):
        self.store, self.storage_root, self.downloader = store, Path(storage_root), downloader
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
            claim = self.store.claim_next(("download",))
            if claim is None:
                self._wake.wait(self.poll_seconds)
                self._wake.clear()
                continue
            if self._stopping.is_set():
                # Leave running in SQLite; startup recovery will requeue it.
                return
            self._download(claim)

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
