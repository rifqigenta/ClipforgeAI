# ClipForge AI

ClipForge AI is an early-stage, local-first video clipping project. The tracked implementation currently contains a FastAPI backend for video metadata, clip rendering, speech transcription, and transcript-based highlight candidate ranking. A frontend, bot, and the rest of an end-to-end MVP are not implemented in the tracked repository.

The intended deployment is a free, local Windows workflow that can run on a CPU-only machine with about 8 GB RAM. Transcription currently uses Faster Whisper on CPU; FFmpeg handles video rendering.

## Current backend features

- `GET /health` returns a health status.
- `GET /video/info?path=<local-path>` reads container format metadata with `ffprobe`.
- `POST /video/clip` creates a clip from a local file; vertical 720×1280 output is enabled by default.
- `POST /video/transcribe` returns language, duration, transcript segments, and word timestamps.
- `POST /video/highlights` analyzes an existing transcription and returns ranked, explainable clip candidates.
- `POST /jobs/clips` submits a validated clip-rendering job and returns HTTP 202 with its job ID.
- `GET /jobs/{job_id}` returns the in-memory job status, timestamps, and completed output filename or a sanitized failure message.
- `GET /clips` lists generated clips with safe metadata and pagination.
- `GET /clips/{filename}/preview` streams a clip for browser playback, including byte-range seeking.
- `GET /clips/{filename}/download` downloads a generated clip as an attachment.
- `DELETE /clips/{filename}` deletes one generated clip; `POST /clips/cleanup` applies configured retention.

Media input paths must resolve inside the configured local media workspace. There is no upload interface, frontend, durable job queue, or persistent project database in the current implementation. See [Architecture](docs/ARCHITECTURE.md) for exact behavior and [Roadmap](docs/ROADMAP.md) for planned work.

## Prerequisites

- Windows and Python 3.12 (the inspected local virtual environment uses Python 3.12).
- FFmpeg and FFprobe available on `PATH`.
- Media files stored inside the configured media workspace.
- Internet access the first time a Faster Whisper model must be downloaded, unless the model is already cached. Inference then runs locally.

The checked-in `backend/requirements.txt` declares the Python packages used by the backend, including `faster-whisper==1.2.1`. FFmpeg and FFprobe are external executables and are not installed by the Python requirements file. The backend checks both tools at startup and reports their versions. If either is unavailable, the API still starts, but video operations requiring these tools will fail until FFmpeg is installed and available on PATH.

Verify the tools from Windows PowerShell with:

```powershell
Get-Command ffmpeg, ffprobe -ErrorAction Stop | Select-Object Name, Source
ffmpeg -version
ffprobe -version
```

The media workspace defaults to `backend\storage\media`. To use a different directory, set `CLIPFORGE_MEDIA_DIR` before starting the API. The configured directory may be absolute; a relative value resolves from the backend directory. For example:

```powershell
$env:CLIPFORGE_MEDIA_DIR = 'D:\ClipForge\media'
```

API requests may use a path relative to that workspace or an absolute path inside it. Paths that resolve outside the workspace, including traversal paths and external symlinks, are rejected. The API creates the default workspace when resolving an input.

Background clip jobs use one processing worker and allow up to two additional admitted jobs (active plus waiting capacity is three). Admission is reserved before FFprobe validation, so a full queue returns HTTP 429 without probing the submitted file. A single shared process-local media permit serializes background clipping, synchronous clipping, and transcription to limit CPU/RAM pressure. Highlight analysis has a separate single-request permit and a 32 MiB request-body cap; a busy analysis request returns HTTP 429. Job state and history are held in memory and are lost when the API restarts. During shutdown, queued jobs are marked failed and the application waits up to 10 seconds by default. If active work exceeds that deadline, shutdown returns with its status still `processing`; its daemon worker may finish later, and the manager rejects further submissions once shutdown starts. The wait is configurable through the job manager constructor.

## Generated clip outputs

Generated clips are stored in `backend\storage\clips` when launched as shown. New output names use all 32 hexadecimal characters of a UUID4 followed by `.mp4`; output APIs never accept filesystem paths. A hidden adjacent `.<filename>.clipforge.json` sidecar records the schema version, filename, size, modification timestamp, device, and file ID. The sidecar is published atomically only after FFmpeg has published a completed clip. Listing, preview, download, deletion, and retention require a well-formed sidecar whose recorded file metadata still matches. A missing, malformed, or inconsistent record means the file is unmanaged.

Existing output files are not adopted or removed automatically, including legacy eight-hex-character outputs and user files that happen to match the new UUID filename format. They are omitted from listing and cannot be previewed, downloaded, deleted, or retention-cleaned through these APIs. A crash after clip publication but before sidecar publication can leave an unmanaged orphan; the application does not auto-adopt or delete it.

Sidecars are authenticated with HMAC-SHA256 over canonicalized ownership metadata. The persistent 32-byte key is stored at `backend\storage\.clipforge-ownership.key`, adjacent to but outside the clips directory, and is atomically created on first use. POSIX permissions are restricted to the owner where supported; Windows uses the key file's inherited ACL. If the key is missing or corrupt while sidecars exist, ownership checks fail closed and the application will not generate a replacement key. Restore the original key from backup to regain access to owned outputs. HMAC protects against an actor who can alter the clips directory but cannot read the separate key; it does not protect against a malicious process running as the same OS user, which can generally read that key.

If ownership registration fails after a render, the application attempts to remove the output only when its captured file identity still matches. On platforms with the required directory-relative unlink support this is an identity-checked best effort; Windows leaves the output untouched because this implementation cannot safely perform a conditional handle-relative unlink there. If the identity changed or cleanup fails, an unmanaged orphan may remain. The original registration failure is retained internally, while the API returns a sanitized error.

Preview and download stream completed files and support a single HTTP byte range for browser seeking. Invalid or unsatisfiable ranges return HTTP 416. Preview is inline; download uses an attachment disposition. A file being written or streamed cannot be deleted; an individual delete attempt returns HTTP 409 while the file is in use. Missing clips return HTTP 404.

Retention is disabled by default to protect deliverables. Set `CLIPFORGE_CLIP_RETENTION_DAYS` to an integer from 1 through 36,500 to enable cleanup of owned clips whose modification time is older than that many days. With retention enabled, cleanup runs at startup and can be requested with `POST /clips/cleanup`. The endpoint uses the same configured policy; it does not accept a client-supplied age. Cleanup skips active writers/readers and never removes partial encoder files or files without a valid ownership sidecar. A zero, negative, invalid, or out-of-range setting disables cleanup. Output listing and lifecycle coordination are process-local; use a single backend process for consistent application-managed operations.

The store uses no-follow directory-relative operations on POSIX systems where Python exposes them, including safe relative opens and unlinking. Windows does not expose equivalent portable directory-handle operations through this implementation; path checks and file-identity comparisons reduce risk but cannot eliminate races. FFmpeg itself receives a filesystem path on every platform. Concurrent external replacement or mutation of the output directory or its entries is unsupported; keep the output directory writable only by the local ClipForge user/process. This is not protection against a malicious process running as that same user.

## Highlight detection

`POST /video/highlights` accepts the `duration` and `segments` fields from a `/video/transcribe` response; transcription is a separate step, and this route does not load Whisper. A 32 MiB ASGI body cap is enforced while receiving request chunks, before JSON parsing; it leaves headroom for UTF-8 JSON around the service's 2,000,000-character transcript limit. Oversized requests return HTTP 413 even without `Content-Length`. The route returns up to 20 ranked time windows with start, end, duration, a 0–100 score, component scores, reasons, scoring algorithm/version and weights, and a bounded transcript excerpt. The deterministic ranker uses normalized question/exclamation punctuation, whether a question-marked segment is followed by another segment within eight seconds, transcript-relative lexical novelty and diversity, speaking-rate changes, and segment density. Full-width punctuation is normalized, and unspaced CJK runs use overlapping character bigrams as an approximate tokenization. Lexical novelty is neutral and marked unavailable for fewer than five valid segments or fewer than 30 tokens. The exposed v2 weights apply to components rounded to four decimals, then scale the weighted sum to 100 and round to two decimals. These are observable text/timing heuristics: the transcript schema does not establish speaker identity, actual dialogue, semantic response, or objective interest. Defaults target 30-second clips with a 10–60 second configured range; candidates never exceed the source duration or 90 seconds. For recordings shorter than the configured minimum, the available source duration is returned. Invalid individual segments are skipped with warning counts; invalid transcript envelopes and inconsistent duration settings return HTTP 422.

## Setup and run

From the repository root, create and activate a virtual environment, then install the declared requirements:

```powershell
py -3.12 -m venv backend\.venv
backend\.venv\Scripts\Activate.ps1
python -m pip install -r backend\requirements.txt
```

The requirements file installs the backend's declared Python dependencies, including Faster Whisper. Install FFmpeg separately using a trusted Windows distribution and confirm both `ffmpeg` and `ffprobe` resolve on `PATH`. The repository does not bundle these executables.

## Backend smoke tests

From the repository root, run the focused backend tests and check installed package compatibility in the active Python 3.12 environment:

```powershell
Set-Location backend
python -m unittest discover -s tests -v
python -m pip check
```

The tests use mocked executable discovery and subprocess results; they do not download Whisper models or process media. For a clean setup, create a new Python 3.12 virtual environment and install `backend\requirements.txt` before running these commands. The existing environment has not been treated as a fresh-install verification.

Start the API from the `backend` directory:

```powershell
Set-Location backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

The server is local-only with this host setting. Interactive API documentation is available at `http://127.0.0.1:8000/docs` while it is running.

The default transcription model is `small`, runs on CPU with `int8`, and defaults to Indonesian. The first transcription may fetch model files. `WHISPER_MODEL` can select a Faster Whisper model name supported by the installed package. A shared process-local permit serializes background clipping, synchronous clipping, and transcription; synchronous clip and transcription requests return HTTP 429 when the permit is busy, while background clip jobs wait for it. Highlight analysis uses a separate one-request permit. These limits apply within one application process.

## Request examples

Use paths that are accessible to the backend process. Requests below use PowerShell's `Invoke-RestMethod`:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod 'http://127.0.0.1:8000/video/info?path=input.mp4'
```

```powershell
$body = @{
  input_path = 'input.mp4'
  start = 12
  duration = 30
  vertical = $true
} | ConvertTo-Json
Invoke-RestMethod http://127.0.0.1:8000/video/clip -Method Post -ContentType 'application/json' -Body $body
```

```powershell
$job = Invoke-RestMethod http://127.0.0.1:8000/jobs/clips -Method Post -ContentType 'application/json' -Body $body
$job
Invoke-RestMethod "http://127.0.0.1:8000/jobs/$($job.job_id)"
```

```powershell
$body = @{ input_path = 'input.mp4'; hotwords = 'ClipForge' } | ConvertTo-Json
Invoke-RestMethod http://127.0.0.1:8000/video/transcribe -Method Post -ContentType 'application/json' -Body $body
```

Clip output is written under `backend\storage\clips` when launched as shown. The API returns the output filename; use the preview or download endpoint above to access a generated clip.

## Development status

Automated backend tests cover runtime prerequisite checks; media path, clip interval, and processing safety; background job lifecycle and admission; shared resource limiting; output ownership and lifecycle; and FastAPI routes through ASGI tests. Output coverage includes pagination, preview/download headers, byte ranges, deletion, cleanup, and active reader/writer protection. POSIX-only directory-handle and conditional-cleanup cases are skipped on Windows, and symlink tests may skip when the host cannot create symlinks. The suite does not exercise real FFmpeg/media or Whisper inference, external filesystem races, multi-process coordination, frontend behavior, or a fresh Python environment. See [Roadmap](docs/ROADMAP.md) for remaining MVP work.
