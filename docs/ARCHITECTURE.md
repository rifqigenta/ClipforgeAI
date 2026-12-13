# Current architecture

This document describes the checked-in implementation only. Planned components are listed in [ROADMAP.md](ROADMAP.md).

## Repository shape

- `backend/app/main.py` creates the FastAPI app, defines request models and HTTP routes, restricts supplied media paths to the configured workspace, and calls service functions.
- `backend/app/services/video_service.py` invokes the external `ffprobe` and `ffmpeg` commands with bounded timeouts and sanitized service errors.
- `backend/app/services/media_paths.py` resolves requested input paths inside the configured local media workspace.
- `backend/app/services/job_manager.py` runs bounded in-process clip jobs on standard-library worker threads and protects job state with a lock.
- `backend/app/services/clip_storage.py` lists, streams, deletes, and retains only clips with persistent, validated ownership sidecars while coordinating active writers and readers.
- `backend/app/services/resource_limiter.py` serializes CPU/RAM-intensive clip and transcription work within the process.
- `backend/app/services/transcription_service.py` lazily initializes and reuses one Faster Whisper model in the process.
- `backend/app/services/highlight_service.py` validates Whisper transcript segments and ranks bounded, explainable candidate windows using deterministic local text and pacing signals.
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
| `POST /video/clip` | Requires an existing input file inside the media workspace; accepts `start >= 0`, `0 < duration <= 90`, and `vertical` (default `true`). It validates the interval, writes through the output store, and returns the output filename. A busy media permit returns HTTP 429. |
| `POST /video/transcribe` | Requires an existing input file inside the media workspace; accepts optional `hotwords`; returns detected language, media duration, segments, and word timestamp arrays. A busy media permit returns HTTP 429. |
| `POST /video/highlights` | Enforces a 32 MiB body cap during ASGI chunk receipt before JSON parsing, then accepts `duration` and `segments` from an existing transcription response and returns up to 20 ranked windows with timestamps, score components, reasons, scoring metadata, and transcript excerpts. Oversize requests return HTTP 413, busy analysis returns HTTP 429, invalid envelope/configuration values return HTTP 422, and invalid individual segments are skipped and counted in warnings. |
| `POST /jobs/clips` | Reserves bounded capacity before validating the source and interval, then returns HTTP 202 with the initial queued job record. Queue saturation returns HTTP 429. |
| `GET /jobs/{job_id}` | Returns job state and timestamps; completed records include an output filename and failed records include a sanitized error. Unknown IDs return HTTP 404. |
| `GET /clips?limit=100&offset=0` | Lists existing managed MP4 outputs newest first with filename, size in bytes, UTC creation time, and media type. Missing output storage returns an empty list. |
| `GET /clips/{filename}/preview` | Streams a managed clip as `video/mp4`; supports one byte range and returns HTTP 206 or HTTP 416 as appropriate. |
| `GET /clips/{filename}/download` | Streams a managed clip as an attachment; supports one byte range. |
| `DELETE /clips/{filename}` | Deletes one managed clip; rejects invalid filenames with HTTP 400, missing files with HTTP 404, and files currently being written or streamed with HTTP 409. |
| `POST /clips/cleanup` | Deletes old managed clips according to `CLIPFORGE_CLIP_RETENTION_DAYS`. Retention disabled returns zero deletions. |

Input paths may be workspace-relative or absolute paths that resolve within the workspace. `CLIPFORGE_MEDIA_DIR` configures the workspace; its default is `backend/storage/media`. Traversal and paths resolving through symlinks outside the workspace are rejected. Input media is not uploaded by these routes; output downloads are limited to managed clips in the output directory.

## Generated clip outputs

Synchronous and background clip routes reserve a collision-checked UUID4 hexadecimal filename (32 lowercase hex characters plus `.mp4`) before calling the existing atomic video service. On clean render completion, the output store writes an adjacent hidden `.<filename>.clipforge.json` ownership record through a temporary file and atomic hard-link publication. The record contains a schema version, filename, size, modification time, device, and file ID, plus an HMAC-SHA256 signature over canonicalized metadata. The persistent 32-byte secret key is atomically initialized at `storage/.clipforge-ownership.key`, adjacent to but outside `storage/clips`; POSIX permissions are restricted to the owner where supported, while Windows relies on inherited file ACLs. Only complete regular outputs with a valid signature and matching current file metadata are treated as managed. If the key is absent or malformed while any ownership sidecar exists, verification fails closed and the key is not regenerated. Restore the original key to recover access. Existing legacy files and user-created matching-pattern files remain untouched and unavailable through output APIs.

The HMAC prevents forgery by an actor able to modify the clips directory but unable to read the separate key. It does not protect against a malicious process running as the same OS user, which can access the key. Record creation follows output publication, so a crash in between leaves an unmanaged orphan. If registration fails after publication, the store attempts rollback only when the captured file identity still matches. Conditional directory-relative unlink is attempted where supported; on Windows, where this implementation lacks a portable safe conditional unlink, the file is left in place. Identity mismatch or cleanup failure can also leave an unmanaged orphan. The original registration exception is propagated for internal handling and API errors remain sanitized.

Preview and download hold a reader lease from safe open until the streamed response finishes or disconnects. The response supports a single byte range, sends `Accept-Ranges`, `Content-Length`, and `Content-Range` for partial responses, and uses inline or attachment disposition. The store rejects traversal, symlinked output roots/files, missing files, and files without a valid ownership record. Delete returns HTTP 409 for files with active readers or writers. Retention cleanup uses modification time, skips active readers/writers and all files without a valid ownership record, and runs at startup plus explicit cleanup requests when `CLIPFORGE_CLIP_RETENTION_DAYS` is an integer from 1 through 36,500. Its default is disabled (`0`); invalid, non-positive, or out-of-range values also disable it. Application locks are process-local; use one backend process for consistent coordination. POSIX directory-relative no-follow operations are used for supported open/unlink paths. Windows path checks and file-identity comparisons are best-effort because equivalent portable directory-handle operations are unavailable here. FFmpeg publication remains path-based on both platforms; concurrent external mutation of the output directory is unsupported. Sidecars detect accidental inconsistency but are not cryptographic authentication against same-user processes.

## Video processing

`get_video_info` runs `ffprobe -v quiet -show_format -of json`; `get_video_duration` separately probes the container duration for clip validation. Probe commands time out after 15 seconds and clip rendering after 300 seconds. Failed or timed-out media commands raise sanitized `RuntimeError`s; failed clip rendering attempts to remove its partial output. The API maps these to generic client errors without exposing subprocess details or source paths. `create_clip` otherwise runs FFmpeg with input seeking, the requested duration, H.264 video (`libx264`, `veryfast`, CRF 23, `yuv420p`), AAC audio, and `+faststart`. When `vertical=true`, it scales and center-crops to 720×1280.

## Transcription

`get_model` reads `WHISPER_MODEL` (default `small`) and constructs `WhisperModel` with `device="cpu"`, `compute_type="int8"`, and `cpu_threads=os.cpu_count() or 4`. Lazy initialization is protected by a process-local lock. Transcription defaults to language `id` and uses beam size 5, VAD filtering, word timestamps, and `condition_on_previous_text=False`. The returned segment list is materialized before the HTTP response is created.

The model package is imported when the backend module loads, but model weights are not initialized or downloaded until transcription is requested. The checked-in requirements pin `faster-whisper` at version 1.2.1.

## Highlight analysis

Highlight analysis is a separate, synchronous, CPU-light service over the existing transcription response shape; it does not invoke transcription or initialize Whisper. An endpoint-specific ASGI middleware caps request bodies at 32 MiB while receiving chunks, including requests without `Content-Length`; this leaves headroom for JSON encoding of the service's 2,000,000-character transcript limit. It buffers no more than that cap before passing the request to FastAPI. A dedicated process-local permit allows one in-flight highlight request; another receives HTTP 429. The service accepts at most 10,000 segments and 2,000,000 transcript text characters, skips malformed individual segments with warning counts, clamps segment ends to source duration, removes exact duplicates, and merges overlaps. Candidate windows default to a 30-second target with a 10-second minimum and 60-second maximum. Requests may configure a positive minimum and target up to a maximum of 90 seconds, provided minimum <= target <= maximum. A source shorter than the configured minimum returns its full available duration. Results are capped at 20 candidates. Inputs without any valid segments return an empty candidate list.

Ranking uses version `local_transcript_signals_v2` and is deterministic and content-agnostic. Its 0-to-1 components describe expressive punctuation, `question_followed_by_utterance` (a question-marked segment followed by another segment within eight seconds), lexical novelty, lexical diversity, pace change, and `segment_density`. Reasons describe these text/timing observations; the transcript schema does not identify speakers or prove dialogue or semantic response. Full-width question/exclamation marks are normalized; unspaced CJK runs are approximated by overlapping character bigrams, so lexical metrics are not directly comparable across different language tokenization patterns. Novelty is zero and listed as unavailable unless there are at least five valid segments and 30 tokens. The response exposes the algorithm, component weights, and rounding rule: components round to four decimals, weighted sum is scaled to 100 and rounds to two. Candidate generation samples at most 1,000 transcript anchors, uses overlap suppression to avoid redundant recommendations, and limits transcript excerpts. These statistical cues do not understand topic semantics or guarantee that a suggested moment is meaningful. No keywords, cloud service, or additional dependency is used.

## Automated test coverage

`backend/tests/` covers runtime prerequisite checks; media path and clip processing safety; job lifecycle, capacity, and shutdown; shared resource limits; output ownership, retention, and reader/writer coordination; transcript highlight scoring/validation; and FastAPI ASGI route binding. Output route checks include listing/pagination, preview and download, byte-range responses, deletion, and cleanup. Highlight tests use synthetic transcript data and exercise body caps before JSON parsing, including chunked bodies without `Content-Length`. POSIX-only descriptor-relative cases are skipped on Windows; symlink-specific tests can skip when symlink creation is unavailable. Automated tests do not process real media, initialize Whisper, exercise external filesystem mutation races, validate multi-process coordination, or verify a clean installation in a separate environment.

## Runtime and storage

The API uses local filesystem inputs and output paths. Clip storage is relative to the working directory; the README run command starts Uvicorn from `backend`, so output lands in `backend/storage/clips`. Retention is opt-in and managed through the output store. FFmpeg, FFprobe, and model files are external runtime requirements; the repository bundles none of them.
