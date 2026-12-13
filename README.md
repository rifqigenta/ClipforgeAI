# ClipForge AI

ClipForge AI is an early-stage, local-first video clipping project. The tracked implementation contains a FastAPI backend, a TypeScript React dashboard, and an optional separately run Telegram bot for importing small videos and submitting local work.

The intended deployment is a free, local Windows workflow that can run on a CPU-only machine with about 8 GB RAM. Transcription currently uses Faster Whisper on CPU; FFmpeg handles video rendering.

## Current backend features

- `GET /health` returns a health status.
- `POST /media` streams a selected video into the configured media workspace, validates its duration and video stream with FFprobe, and returns only its workspace-relative filename and byte size.
- `GET /video/info?path=<local-path>` reads container format metadata with `ffprobe`.
- `POST /video/clip` creates a clip from a local file; vertical 720×1280 output is enabled by default.
- `POST /video/transcribe` returns language, duration, transcript segments, and word timestamps.
- `POST /video/highlights` analyzes an existing transcription and returns ranked, explainable clip candidates.
- `POST /video/subtitles` returns bounded SRT and structured subtitle cues from supplied transcription data.
- `POST /jobs/renders` queues a vertical clip render with burned-in subtitles and returns job/output metadata.
- `POST /jobs/clips` submits a validated clip-rendering job and returns HTTP 202 with its job ID.
- `GET /jobs/{job_id}` returns the in-memory job status, timestamps, and completed output filename or a sanitized failure message.
- `GET /clips` lists generated clips with safe metadata and pagination.
- `GET /clips/{filename}/preview` streams a clip for browser playback, including byte-range seeking.
- `GET /clips/{filename}/download` downloads a generated clip as an attachment.
- `DELETE /clips/{filename}` deletes one generated clip; `POST /clips/cleanup` applies configured retention.

Media input paths must resolve inside the configured local media workspace. The dashboard uploads only after a user selects a file, uses a bounded streaming upload, and never exposes the browser machine's absolute source path. There is no durable job queue or persistent project database. See [Architecture](docs/ARCHITECTURE.md) for exact behavior and [Roadmap](docs/ROADMAP.md) for planned work.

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

Background clip jobs use one processing worker and allow up to two additional admitted jobs (active plus waiting capacity is three). Admission is reserved before FFprobe validation, so a full queue returns HTTP 429 without probing the submitted file. A single shared process-local media permit serializes background clipping, synchronous clipping, and transcription to limit CPU/RAM pressure. Highlight, subtitle, and render requests have a 32 MiB request-body cap; transcription, synchronous clip, and queued clip JSON bodies are capped at 1 MiB. These request limits apply before JSON parsing. Job state and history are held in memory and are lost when the API restarts. During shutdown, queued jobs are marked failed and the application waits up to 10 seconds by default. If active work exceeds that deadline, shutdown returns with its status still `processing`; its daemon worker may finish later, and the manager rejects further submissions once shutdown starts. The wait is configurable through the job manager constructor.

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

## Subtitles and vertical rendering

`POST /video/subtitles` accepts a `/video/transcribe` response in `transcription`, an optional `clip_start`/`clip_end`, a `template_id` (`clean`, `bold`, or `highlight`), and bounded appearance settings. It returns SRT plus structured cues with clip-relative times and word timings. This endpoint shares the 32 MiB request cap and one-request transcript-processing permit with highlight analysis and render-job admission. Word timestamps are preferred and grouped into readable phrases; missing or unusable word timings fall back to the original segment text and timing. Text is preserved as Unicode. The response is capped at 10,000 segments, 50,000 words, 2,000,000 transcript characters, and 4 MiB of subtitle output.

`POST /jobs/renders` accepts `input_path`, `clip_start`, `clip_end`, the existing transcription object, and the same template settings. It validates the source inside the configured media workspace and queues at most the existing job manager's bounded capacity. The job status includes a safe output filename when complete and metadata for the 720x1280 MP4, selected template, clip interval, subtitle mode, cue count, and warnings. Outputs use the existing managed clip store and can be listed, previewed, downloaded, and deleted through `/clips` routes.

Rendering uses FFmpeg locally. It scales while preserving aspect ratio, center-crops to 9:16, then burns in an ASS subtitle script; audio is retained. `clean` uses regular-weight outlined text, `bold` uses bold outlined text, and `highlight` colors the active word using its timing while keeping the caption phrase visible. Settings include font size (24-80), horizontal margin (20-120), vertical margin (40-320), text/highlight/background colors (`#RRGGBB`), outline width (0-6), optional background and opacity (0-100), and centered top/middle/bottom alignment. The font family is a generic Arial family request with system/libass fallback; no machine-specific font path is used. Subtitle text is escaped in the ASS file and is never inserted into a shell command or filter expression. Subtitle renders share the existing single media-processing permit and 300-second FFmpeg timeout. Their temporary video is monitored during encoding and FFmpeg is terminated if it exceeds the 512 MiB default cap; set `CLIPFORGE_MAX_RENDER_SIZE_MB` to an integer from 1 to 8192 to change the cap (restart the backend to apply it). Oversized output is removed before publication. Atomic output publication, ownership registration, and rollback use the existing clip store. FFmpeg must include the `subtitles`/libass filter; failures return a sanitized failed job status. This pipeline has not been benchmarked on target hardware and does not do face-aware reframing.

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

The tests use mocked executable discovery and subprocess results; they do not download Whisper models or process media. Batch 8 verified the requirements in a fresh isolated Python 3.12 environment, ran the backend suite there, and removed that temporary environment afterward.

Start the API from the `backend` directory:

```powershell
Set-Location backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

The server is local-only with this host setting. Interactive API documentation is available at `http://127.0.0.1:8000/docs` while it is running.

## Local dashboard

The dashboard uses Node.js 20 or newer. From the repository root, install its locked dependencies and start the Vite development server:

```powershell
Set-Location frontend
Copy-Item .env.example .env
npm ci
npm run dev
```

Open `http://127.0.0.1:5173`. In another terminal, start the backend using the Python setup above. Vite forwards `/api` requests to `http://127.0.0.1:8000`; set `CLIPFORGE_API_TARGET` in `frontend/.env` if the backend listens on another local address. `VITE_API_BASE_URL` defaults to `/api` and controls the frontend API prefix. For a local production preview, run `npm run build` and then `npm run preview`; the preview server uses the same local API proxy.

The workflow is: select a supported video (MP4, MOV, MKV, WebM, AVI, or M4V), wait for upload and FFprobe validation, transcribe locally, review timestamped transcript segments, analyze and select heuristic highlight candidates, and queue either a subtitle-burned vertical render or a quick clip. Recent job states are polled from the in-memory backend API; the API does not provide percentage progress and loses job history when it restarts. Completed managed clips can be previewed and downloaded in the dashboard. Run `npm run test` for the frontend contract/component tests, `npm run build` for a production build, and `npm audit` to check the locked frontend packages.

## Optional Telegram bot

The Telegram bot is a separate long-polling process. It does not start with FastAPI, load Whisper during startup, or add a Python package dependency. It calls the existing local `/health`, `/media`, transcription, highlight, render-job, job-status, and clip-list APIs. The API and frontend continue to work normally when Telegram is not configured.

Create the bot with Telegram's BotFather, copy `backend/.env.example` to `backend/.env`, then set `CLIPFORGE_TELEGRAM_BOT_TOKEN` and a comma-separated `CLIPFORGE_TELEGRAM_ALLOWED_CHAT_IDS`. Find a chat ID using a trusted Telegram bot or update inspection, then allow only the intended private chat IDs. The bot ignores messages from every other chat. Do not commit the `.env` file or share its token. The backend address defaults to `http://127.0.0.1:8000`; `CLIPFORGE_API_BASE_URL` accepts loopback addresses only.

With the backend virtual environment active, from the `backend` directory run:

```powershell
Copy-Item .env.example .env
# Edit .env with the bot token and authorized chat IDs.
python -m app.telegram_bot
```

Supported commands are `/start` and `/help`, `/status`, `/clips`, and `/job <job_id>`. Send an MP4, MOV, MKV, WebM, AVI, or M4V video to upload it into the backend workspace, transcribe it locally, and review up to five heuristic highlight suggestions. Selecting a suggestion queues the existing vertical subtitle render job; check the returned job ID with `/job`. Completed clips remain in local storage and are previewed/downloaded from the dashboard. The bot does not return clip files through Telegram.

Telegram's hosted Bot API currently limits bot file downloads to 20 MB, so larger uploads are rejected before download; the existing backend upload cap can be lower and remains authoritative. Media sent to this bot passes through Telegram before reaching the local API. Use Telegram only if that transfer matches your privacy needs; the bot then forwards the selected bytes to the configured loopback ClipForge API. API and Telegram failures are sanitized in chat responses, and the bot logs do not include the token. A disconnected backend, unavailable FFmpeg/FFprobe, invalid token, or missing authorized chat list prevents the bot workflow; none of these conditions prevents starting the FastAPI application itself.

`POST /media` accepts video bytes as `application/octet-stream` and the percent-encoded original filename in `X-Filename`. It streams at most `CLIPFORGE_MAX_UPLOAD_SIZE_MB` MiB (default 1024; accepted configuration 1–8192), rejects unsupported or unreadable videos and filename paths, avoids overwriting an existing workspace file, and returns `{ "input_path": "relative-name.mp4", "size_bytes": 123 }`. No upload dependency or multipart parser is required.

The default transcription model is `small`, runs on CPU with `int8`, and defaults to Indonesian. The model initializes only on the first transcription request; that request may download model files. Set `WHISPER_MODEL` to choose a Faster Whisper model name and optionally set `WHISPER_CPU_THREADS` to an integer from 1 to 32. If unset, the thread count defaults to no more than four and no more than the detected logical CPU count. In PowerShell, set these environment variables before starting the backend, for example `$env:WHISPER_MODEL = 'small'` and `$env:WHISPER_CPU_THREADS = '4'`. Model size and thread overrides can increase memory use and processing time. A shared process-local permit serializes background clipping, synchronous clipping, and transcription; synchronous clip and transcription requests return HTTP 429 when the permit is busy, while background clip jobs wait for it. Highlight analysis uses a separate one-request permit. These limits apply within one application process.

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

```powershell
$transcription = Invoke-RestMethod http://127.0.0.1:8000/video/transcribe -Method Post -ContentType 'application/json' -Body (@{ input_path = 'input.mp4' } | ConvertTo-Json)
$subtitleRequest = @{ transcription = $transcription; template_id = 'highlight'; font_size = 52 } | ConvertTo-Json -Depth 100
Invoke-RestMethod http://127.0.0.1:8000/video/subtitles -Method Post -ContentType 'application/json' -Body $subtitleRequest
$renderRequest = @{ input_path = 'input.mp4'; clip_start = 10; clip_end = 40; transcription = $transcription; template_id = 'highlight' } | ConvertTo-Json -Depth 100
$renderJob = Invoke-RestMethod http://127.0.0.1:8000/jobs/renders -Method Post -ContentType 'application/json' -Body $renderRequest
Invoke-RestMethod "http://127.0.0.1:8000/jobs/$($renderJob.job_id)"
```

Clip output is written under `backend\storage\clips` when launched as shown. The API returns the output filename; use the preview or download endpoint above to access a generated clip.

## Development status

Automated backend tests cover runtime prerequisite checks; media path, upload, clip interval, request-body limits, and processing safety; background job lifecycle and admission; shared resource limiting; output ownership and lifecycle; transcript highlight analysis; subtitle generation/templates; rendering command construction and route integration; conservative Whisper configuration; and FastAPI routes through ASGI tests. Output coverage includes pagination, preview/download headers, byte ranges, deletion, cleanup, and active reader/writer protection. Frontend tests cover API request contracts and dashboard review components. POSIX-only directory-handle and conditional-cleanup cases are skipped on Windows, and symlink tests may skip when the host cannot create symlinks. Automated checks do not execute real FFmpeg renders or Whisper inference, exercise external filesystem races, validate multi-process coordination, or measure runtime on representative 8 GB hardware. See [Roadmap](docs/ROADMAP.md) for remaining MVP work.
