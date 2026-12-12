# Current architecture

This document describes the checked-in implementation only. Planned components are listed in [ROADMAP.md](ROADMAP.md).

## Repository shape

- `backend/app/main.py` creates the FastAPI app, defines request models and HTTP routes, restricts supplied media paths to the configured workspace, and calls service functions.
- `backend/app/services/video_service.py` invokes the external `ffprobe` and `ffmpeg` commands with bounded timeouts and sanitized service errors.
- `backend/app/services/media_paths.py` resolves requested input paths inside the configured local media workspace.
- `backend/app/services/job_manager.py` runs bounded in-process clip jobs on standard-library worker threads and protects job state with a lock.
- `backend/app/services/transcription_service.py` lazily initializes and reuses one Faster Whisper model in the process.
- `backend/requirements.txt` pins FastAPI and its associated Python packages, including the imported `faster-whisper` package.
- `bot/`, `frontend/`, and `docs/` had no tracked feature implementation before this documentation batch.

There is no database, durable or external job queue, upload subsystem, authentication layer, or inter-service network call in the tracked backend. Clip jobs use a bounded in-process queue.

## Request flow

The synchronous routes run in FastAPI's worker pool. `POST /jobs/clips` reserves one of three admission slots before validating the input path and interval with FFprobe, then the worker repeats validation immediately before rendering through the existing video service. A full manager returns HTTP 429 before validation. `GET /jobs/{job_id}` returns a thread-safe snapshot. One worker and two additional admitted jobs are allowed by default. The manager keeps at most 1,000 in-memory job records and evicts the oldest completed or failed records when needed. A process-local bounded semaphore permits one media-intensive operation at a time across background clips, synchronous clips, and transcription.

Job state is process-local and is lost on restart. On shutdown, new admission stops immediately and queued jobs are marked failed. The manager waits up to 10 seconds by default (configurable through its constructor). If active work is still executing at the deadline, its record stays `processing` and its daemon worker may finish later; that stopped manager does not accept further jobs. The legacy `POST /video/clip` endpoint remains synchronous and does not use the background queue, but it shares the media-operation permit.

### Routes

| Route | Implemented behavior |
|---|---|
| `GET /health` | Returns `{"status": "healthy"}`. |
| `GET /video/info?path=...` | Requires an existing file inside the media workspace and returns JSON decoded from `ffprobe -show_format` without the source filename. It does not request stream details. |
| `POST /video/clip` | Requires an existing input file inside the media workspace; accepts `start >= 0`, `0 < duration <= 90`, and `vertical` (default `true`). It validates the interval against probed media duration, creates `storage/clips` relative to the process working directory, and returns the output filename. |
| `POST /video/transcribe` | Requires an existing input file inside the media workspace; accepts optional `hotwords`; returns detected language, media duration, segments, and word timestamp arrays. |
| `POST /jobs/clips` | Accepts the same clip request as `POST /video/clip`, validates the source and interval, and returns HTTP 202 with the initial queued job record. Queue saturation returns HTTP 429. |
| `GET /jobs/{job_id}` | Returns job state and timestamps; completed records include an output filename and failed records include a sanitized error. Unknown IDs return HTTP 404. |

Input paths may be workspace-relative or absolute paths that resolve within the workspace. `CLIPFORGE_MEDIA_DIR` configures the workspace; its default is `backend/storage/media`. Traversal and paths resolving through symlinks outside the workspace are rejected. There is no upload, download, or project-management route.

## Video processing

`get_video_info` runs `ffprobe -v quiet -show_format -of json`; `get_video_duration` separately probes the container duration for clip validation. Probe commands time out after 15 seconds and clip rendering after 300 seconds. Failed or timed-out media commands raise sanitized `RuntimeError`s; failed clip rendering attempts to remove its partial output. The API maps these to generic client errors without exposing subprocess details or source paths. `create_clip` otherwise runs FFmpeg with input seeking, the requested duration, H.264 video (`libx264`, `veryfast`, CRF 23, `yuv420p`), AAC audio, and `+faststart`. When `vertical=true`, it scales and center-crops to 720×1280.

## Transcription

`get_model` reads `WHISPER_MODEL` (default `small`) and constructs `WhisperModel` with `device="cpu"`, `compute_type="int8"`, and `cpu_threads=os.cpu_count() or 4`. Lazy initialization is protected by a process-local lock. Transcription defaults to language `id` and uses beam size 5, VAD filtering, word timestamps, and `condition_on_previous_text=False`. The returned segment list is materialized before the HTTP response is created.

The model package is imported when the backend module loads, but model weights are not initialized or downloaded until transcription is requested. The checked-in requirements pin `faster-whisper` at version 1.2.1.

## Runtime and storage

The API uses local filesystem inputs and output paths. Clip storage is relative to the working directory; the README run command starts Uvicorn from `backend`, so output lands in `backend/storage/clips`. There is no output expiration or cleanup service. FFmpeg, FFprobe, and model files are external runtime requirements; the repository bundles none of them.
