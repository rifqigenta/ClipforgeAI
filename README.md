# ClipForge AI

ClipForge AI is a local-first video clipping application. The tracked implementation contains a FastAPI backend, a TypeScript React dashboard, and an optional separately run Telegram bot for importing small videos and submitting local work.

The intended deployment is a free, local Windows workflow that can run on a CPU-only machine with about 8 GB RAM. Transcription currently uses Faster Whisper on CPU; FFmpeg handles video rendering.

The existing clipping and subtitle workflows are implemented. The AI Editing Engine includes a deterministic per-clip style director, an isolated Remotion package, managed editing jobs, a local rights-aware asset catalog, hybrid B-roll, and optional full sound mixing. The Editing Studio supports source seeking, registered session-scoped style overrides, read-only plan inspection, managed render submission, and completed-output preview. It does not add general project persistence. Batch 7 validation found and fixed Windows cancellation cleanup and renderer-output path defects. A short full-layer synthetic render has been measured, while medium/maximum duration and target-laptop resource validation remain incomplete. See [Batch 6 decisions](docs/DECISIONS.md#ai-editing-engine-implementation--batch-6), [architecture](docs/ARCHITECTURE.md#editing-studio-dashboard--batch-6), and [roadmap](docs/ROADMAP.md#ai-editing-engine-initiative).

## Current backend features

- `POST /projects`, `GET /projects`, `GET /projects/{id}`, and `POST /projects/{id}/retry` persist project metadata in SQLite. The single project worker serially executes the download stage only; transcription, analysis, rendering, approval, and upload stages remain queued for later batches.

- `GET /health` returns a health status.
- `POST /media` streams a selected video into the configured media workspace, validates its duration and video stream with FFprobe, and returns only its workspace-relative filename and byte size.
- `GET /video/info?path=<local-path>` reads container format metadata with `ffprobe`.
- `POST /video/clip` creates a clip from a local file; vertical 720×1280 output is enabled by default.
- `POST /video/transcribe` queues a bounded local transcription job and immediately returns its job ID. `GET /video/transcribe/{job_id}` reports status; `GET /video/transcribe/{job_id}/result` returns language, duration, transcript segments, and word timestamps after completion.
- `POST /video/highlights` analyzes an existing transcription and returns ranked, explainable clip candidates.
- `POST /editing/direct` analyzes one transcript interval and returns a deterministic style selection, signal availability, rationale, and validated version-1 editing configuration.
- `GET /editing/styles` returns registered style variants with validated configurations.
- `POST /editing/plan` returns the canonical read-only B-roll and sound-design plan for a managed clip.
- `POST /video/subtitles` returns bounded SRT and structured subtitle cues from supplied transcription data.
- `POST /jobs/renders` queues a vertical clip render with burned-in subtitles and returns job/output metadata.
- `POST /jobs/editing` queues a Remotion edit for an existing managed clip using a validated Batch 2 configuration.
- `GET /library/assets` lists indexed local footage and audio assets with rights/provenance metadata.
- `POST /library/scan` indexes supported files placed in the local asset-library folders.
- `POST /library/metadata` records user-supplied tags, provenance, licensing restrictions, and explicit use approval.
- `POST /jobs/clips` submits a validated clip-rendering job and returns HTTP 202 with its job ID.
- `GET /jobs/{job_id}` returns the in-memory job status, timestamps, and completed output filename or a sanitized failure message.
- `POST /jobs/{job_id}/cancel` requests cancellation of an active or queued editing job.
- `GET /jobs/{job_id}/output` streams the completed managed editing output.
- `GET /clips` lists generated clips with safe metadata and pagination.
- `GET /clips/{filename}/preview` streams a clip for browser playback, including byte-range seeking.
- `GET /media/{filename}/preview` streams a workspace-confined uploaded source with byte-range seeking.
- `POST /youtube/acquire` validates one YouTube video URL, requires confirmation that the user owns the video or has permission, and attempts an unauthenticated download only when the extractor can access a video file. Successful files are validated and registered in Managed Source Media. This does not make every YouTube video downloadable.
- `GET /media/sources` lists local uploads and successful direct URL/YouTube imports. `POST /media/import-url` remains for authorized direct HTTPS video files.
- `GET /youtube/account`, `GET /youtube/connect`, `GET /youtube/oauth/callback`, and `DELETE /youtube/account` implement local account connection status, OAuth, and disconnect.
- `POST /youtube/uploads` queues a confirmed resumable upload from a managed output; `POST /youtube/uploads/{job_id}/cancel` cancels an active transfer.
- `GET /clips/{filename}/download` downloads a generated clip as an attachment.
- `DELETE /clips/{filename}` deletes one generated clip; `POST /clips/cleanup` applies configured retention.

Media input paths must resolve inside the configured local media workspace. The dashboard uploads only after a user selects a file, uses a bounded streaming upload, and never exposes the browser machine's absolute source path. There is no durable job queue or persistent project database. See [Architecture](docs/ARCHITECTURE.md) for exact behavior and [Roadmap](docs/ROADMAP.md) for planned work.

## Prerequisites

- Windows and Python 3.12 (the inspected local virtual environment uses Python 3.12).
- FFmpeg and FFprobe available on `PATH`.
- Media files stored inside the configured media workspace.
- Internet access the first time a Faster Whisper model must be downloaded, unless the model is already cached. Inference then runs locally.

The checked-in `backend/requirements.txt` declares direct runtime dependencies, including `faster-whisper==1.2.1`. `backend/requirements-dev.txt` adds pytest and HTTPX for the backend suite. FFmpeg and FFprobe are external executables. YouTube acquisition invokes the configured Go `ytdl` executable; its source/provenance is not yet documented.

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

The project database defaults to `backend\storage\projects.sqlite3`. Set `CLIPFORGE_PROJECT_DB` to a different absolute path (or a path relative to the backend directory) to select another local database. SQLite WAL/SHM files, downloaded media, project artifacts, and partial files under `backend\storage` are ignored by Git. On startup, a running download stage left by a prior process is returned to queued and retried by the worker.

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

## Remotion editing render jobs

Build and provision the isolated renderer before using the editing endpoint. The backend expects Node.js 20.10 or newer on `PATH`, the Batch 3 renderer dependencies installed, `renderer/dist/src/cli.js` built, and the pinned Remotion browser provisioned. From the repository root:

```powershell
Set-Location renderer
npm ci
npm run build
npm run browser:ensure
```

`POST /jobs/editing` accepts only a clip already registered by the managed clip store. It does not accept an arbitrary local path. Supply the `configuration` returned by `POST /editing/direct`, or another valid version-1 configuration. This compact example uses registered defaults:

```json
{
  "input_clip_filename": "0123456789abcdef0123456789abcdef.mp4",
  "source_start_seconds": 0,
  "duration_seconds": 20,
  "fps": 30,
  "configuration": {
    "schema_version": 1,
    "style_family_id": "minimal_editorial",
    "style_variant_id": "editorial_classic",
    "aspect_ratio": "9:16"
  },
  "captions": []
}
```

Duration is limited to 0.1–90 seconds; supported frame rates are 24, 30, and 60 fps. Caption cues are optional, clip-relative, and limited to 200. Only 9:16 is currently supported. The endpoint returns HTTP 202 with a queued job record, safe style/output metadata, and a `stage`; it does not invent a percentage. Poll `GET /jobs/{job_id}` for `waiting_for_resources`, `preparing_renderer`, `rendering`, `registering_output`, and terminal states. `POST /jobs/{job_id}/cancel` cancels queued/active work until the registration commit begins. `GET /jobs/{job_id}/output` streams the registered MP4 after completion. Queue/history remain process-local and are lost on backend restart.

An accepted response is shaped like:

```json
{
  "job_id": "generated-job-id",
  "status": "queued",
  "created_at": "2026-12-14T10:00:00+00:00",
  "started_at": null,
  "completed_at": null,
  "stage": "queued",
  "metadata": {
    "kind": "remotion_editing_render",
    "media_type": "video/mp4",
    "width": 720,
    "height": 1280,
    "duration": 20,
    "fps": 30,
    "style_family_id": "minimal_editorial",
    "style_variant_id": "editorial_classic"
  }
}
```

The worker shares the existing one-slot media permit with Whisper and FFmpeg, uses a bounded process timeout and diagnostics, and registers output through the existing ownership sidecars. This coordinates only work in one backend process and does not impose an OS-level memory ceiling on Node/Chromium. The Remotion individual-use/company licensing question remains open; renderer availability and a successful local render do not establish that ClipForge's distribution/use case is covered. See [the decisions](docs/DECISIONS.md#ai-editing-engine-implementation--batch-4) for the exact boundary and limitations.

## Local B-roll and sound design

The local asset library is stored under `backend\storage\library\`:

```text
backend/storage/library/
  catalog.sqlite3
  footage/
  music/
  ambience/
  sfx/
```

Copy media you have permission to use into the matching folder. Supported footage formats are MP4, MOV, MKV, WebM, M4V, and AVI. Supported music, ambience, and SFX formats are MP3, WAV, M4A, AAC, FLAC, and OGG. Files are not downloaded automatically. The catalog limits scans to 100 files per request, the library to 2,000 assets, and individual files to 512 MiB.

Start the backend, then scan a category:

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/library/scan `
  -ContentType 'application/json' -Body '{"category":"footage"}'
Invoke-RestMethod -Uri http://127.0.0.1:8000/library/assets?category=footage
```

Scanning records file type/size, FFprobe duration and video dimensions, and a stable catalog ID. New files start as `unverified` and are never selected automatically. Review the rights and provenance yourself, then approve an asset by its returned ID. For example, after replacing the ID and values with verified information:

```powershell
$body = @{
  asset_id = '0123456789abcdef0123456789abcdef'
  metadata = @{
    tags = @('ocean', 'cinematic')
    description = 'Coastal waves at sunset'
    provenance = 'Source and creator recorded by the user'
    rights_status = 'commercial'
    license_name = 'The exact license name'
    restrictions = ''
    approved_for_use = $true
  }
} | ConvertTo-Json -Depth 5
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/library/metadata `
  -ContentType 'application/json' -Body $body
```

Rights states distinguish `commercial`, `personal_noncommercial`, `public_domain`, `restricted`, `unverified`, and `prohibited`. Approval requires provenance; licensed assets also require a license name, and restricted assets require explicit restrictions. ClipForge records what the user provides but does not verify the license or claim that locally present media is reusable. A changed asset loses approval when rescanned. API responses contain library-relative paths, never absolute local paths.

Each editing job uses its caption cues as the available transcript intervals. The B-roll selector ranks approved footage from token overlap with user-entered tags/descriptions, optional preference tags, and the selected style. It does not inspect images or video frames. It selects at most two different local assets per clip, with bounded placements, and uses registered Remotion keyword/topic cards, a transcript-sourced timeline treatment, or restrained abstract motion when metadata does not find suitable footage. Text in cards comes only from supplied captions; no statistics or quotations are invented.

Sound design can select one approved style/tag-compatible music bed, optional ambience, and one transition-tagged effect when a non-cut transition is selected. The backend mixes them with the rendered source audio using FFmpeg: music/ambience are limited to the clip duration, faded in/out, and ducked under source speech; SFX are quiet and aligned to the opening transition; bounded gains and a peak limiter reduce clipping. If no suitable approved audio assets exist, the source audio remains as rendered. Final audio mixing uses the same one-slot media permit, cancellation, 60-second FFmpeg timeout, output cap, and per-job cleanup. A render stages no more than 512 MiB of selected assets.

Selection uses metadata heuristics and user-declared rights; there is no vision model, audio event detector, rights verification service, or generative video dependency. Asset scans are synchronous, and work remains process-local. SQLite stores only asset metadata; project persistence remains planned. The Studio can preview the uploaded source through a confined byte-range endpoint, seek it from timestamped transcript segments, inspect the canonical B-roll/audio plan, choose a registered style variant per clip for the current browser session, and preview actual completed managed renders. Source preview does not include planned effects; output preview uses the completed render. B-roll/audio inspection reports the plan, while final effects are present only after rendering. Job history is in memory on the backend and does not survive an API restart.

Rendering uses FFmpeg locally. It scales while preserving aspect ratio, center-crops to 9:16, then burns in an ASS subtitle script; audio is retained. `clean` uses regular-weight outlined text, `bold` uses bold outlined text, and `highlight` colors the active word using its timing while keeping the caption phrase visible. Settings include font size (24-80), horizontal margin (20-120), vertical margin (40-320), text/highlight/background colors (`#RRGGBB`), outline width (0-6), optional background and opacity (0-100), and centered top/middle/bottom alignment. The font family is a generic Arial family request with system/libass fallback; no machine-specific font path is used. Subtitle text is escaped in the ASS file and is never inserted into a shell command or filter expression. Subtitle renders share the existing single media-processing permit and 300-second FFmpeg timeout. Their temporary video is monitored during encoding and FFmpeg is terminated if it exceeds the 512 MiB default cap; set `CLIPFORGE_MAX_RENDER_SIZE_MB` to an integer from 1 to 8192 to change the cap (restart the backend to apply it). Oversized output is removed before publication. Atomic output publication, ownership registration, and rollback use the existing clip store. FFmpeg must include the `subtitles`/libass filter; failures return a sanitized failed job status. This pipeline has not been benchmarked on target hardware and does not do face-aware reframing.

## Setup and run

From the repository root, create and activate a virtual environment, then install the declared requirements:

```powershell
py -3.12 -m venv backend\.venv
backend\.venv\Scripts\Activate.ps1
backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt -r backend\requirements-dev.txt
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

### YouTube link intake and channel uploads

The source panel accepts secure `youtube.com/watch?v=…`, `youtu.be/…`, and `youtube.com/shorts/…` links. You can confirm that you own the video or have permission and ask `POST /youtube/acquire` to download one accessible video using the configured `ytdl` executable. ClipForge does not use account cookies, login, DRM circumvention, or access-restriction bypasses. Success means an actual video file was downloaded, size bounded, probed by FFprobe, and registered in Managed Source Media; that source is then selectable for transcription and Editing Studio. YouTube does not make every video available to this mechanism. Private, age/region restricted, sign-in required, unsupported, or temporarily unavailable videos return a reason and suggest local upload or an authorized direct file URL. The separate `POST /youtube/source` endpoint remains for optional official API metadata lookup when `YOUTUBE_API_KEY` is configured; metadata is not acquisition success. Caption track metadata/download permissions remain separate and are not used as a source fallback.

To enable metadata lookup, create a Google Cloud project, enable **YouTube Data API v3**, create an API key restricted to that API, and set `YOUTUBE_API_KEY`. The key stays on the backend. Missing keys and inaccessible videos produce honest metadata-unavailable states.

To connect a channel for output uploads:

1. In the Google Cloud project, enable **YouTube Data API v3** and configure the OAuth consent screen, app name, contact information, and the single requested `youtube.upload` scope.
2. During development, use External / Testing and add the channel account as a test user. Google's Testing status expires refresh tokens after seven days for scopes beyond basic identity, so reconnect when needed.
3. Create an OAuth client of type **Web application**. Add this exact authorized redirect URI: `http://127.0.0.1:8000/youtube/oauth/callback`.
4. Copy the values in `backend/.env.example` into the backend process environment (or an untracked local `backend/.env` loaded by your launcher): `YOUTUBE_OAUTH_CLIENT_ID`, `YOUTUBE_OAUTH_CLIENT_SECRET`, and `YOUTUBE_OAUTH_REDIRECT_URI`. Do not put credentials in `frontend/.env`, source control, or client-side code. Restart the backend.
5. In **Rendered clips**, click **Connect account**, finish Google's consent in the new browser tab, close it, and refresh connection status. The dashboard never receives OAuth codes, client secrets, access tokens, or refresh tokens.
6. Expand an output's YouTube section, review title, description, tags, category, and visibility, check the explicit confirmation box, then click **Upload to YouTube**. Visibility defaults to **private**. Uploads use the already-rendered ClipForge-managed MP4, never an arbitrary path, and are never triggered by rendering.

The backend uses Google's web-server authorization-code flow with state and PKCE, offline access, and the narrow `youtube.upload` scope. On Windows, encrypted refresh/access tokens are stored with current-user DPAPI under ignored `backend/storage/youtube/`. Disconnect asks Google to revoke the refresh token and removes the local token file. A revoked/expired refresh token is deleted and requires reconnection. `videos.insert` uses a resumable upload session and bounded 8 MiB chunks; progress is transfer progress, and jobs share the existing single in-process job worker. Upload jobs and retry state are process-local: a backend restart loses the job/session URI, and a partially transferred Google session cannot be resumed by this UI after restart. Same-request retries are deduplicated while the backend process retains job history.

On completion, the UI says **Transfer accepted by YouTube** and provides the resulting video URL. YouTube can continue processing after it accepts the upload; ClipForge does not claim that the video has completed processing or is publicly accessible. API project quota, OAuth consent/test-user limits, organization policy, and YouTube account eligibility can still block an upload. Google's current quota guide documents 100 `videos.insert` uploads per day per project under the default allocation; check the project's Cloud Console for current quota. Google currently states that unverified API projects are not, by that restriction alone, limited to private uploads within default quota. Complete any OAuth verification or API compliance audit required for the deployed app and requested use case. OAuth authorization is solely for uploading to the user's channel and does not grant access to download YouTube source videos.

### AI Editing Engine development status

Batch 1 records the architecture boundaries and resource/safety principles. Batch 2 implements six deterministic style families, normalized per-clip analysis, `POST /editing/direct`, and a strict version-1 renderer-neutral JSON configuration. Batch 3 adds a separate `renderer/` Node package with a shared vertical composition and a controlled local CLI. Batch 4 integrates that CLI through the existing job manager, shared media permit, and managed clip store. Batch 5 adds a SQLite local asset catalog, deterministic B-roll planning with registered visual fallback, and bounded optional sound mixing. Batch 6 completes the Editing Studio source/output preview, transcript seeking, session-scoped registered style overrides, plan inspection, render workflow, and asset curation UI. Batch 7 has a passing short synthetic FastAPI-to-Remotion lifecycle and renderer visual suite, but remains incomplete pending 20-second/90-second and target-machine resource measurements. Durable jobs and general project persistence remain unavailable.

#### Batch 7 synthetic performance check

The opt-in integration test uses FFmpeg-generated source, footage, music, ambience, and transition-effect assets; it executes upload, highlight selection, Director/configuration selection, plan inspection, one real render cancellation, another completed render, and managed ranged output retrieval. Reproducible 3-, 20-, and 90-second runs are available through `backend\scripts\benchmark_editing.ps1` (the longer cases can take several minutes). The script samples newly started Python, Node, Chrome, and FFmpeg process working sets every 500 ms; this is a sampled process total, not a system-wide peak or an OS-enforced memory limit.

Two successful 3-second full-layer runs in this development environment took 47.61 and 52.58 seconds from render submission to completion. The sampled run produced a 262,661-byte 720×1280, 24 fps MP4 with 3.0-second duration, source audio, one footage placement, one motion graphic, and three additional audio layers; cancellation cleanup took 17.75 seconds. Across newly spawned relevant processes, sampled peak working set was 831.3 MiB, sampled process-count peak was 5, and aggregate sampled CPU time was 10.16 seconds. These are synthetic development-environment measurements, not target-laptop guarantees. The environment denied WMI hardware queries, so its physical RAM and processor could not be confirmed; the 8 GB CPU-only target was not verified. The 20-second and 90-second cases were not run. Run `backend\scripts\benchmark_editing.ps1 -DurationSeconds 3`, `20`, or `90` from PowerShell to repeat with resource sampling.

#### Remotion renderer setup and local synthetic checks

The renderer is isolated from the Vite dashboard. Use Node.js 20.10 or newer (the verified development runtime was Node 24.13), FFmpeg/FFprobe on `PATH`, and the existing Python backend environment for contract-drift checks and synthetic test-plan generation. From the repository root:

```powershell
Set-Location renderer
npm ci
npm run browser:ensure
npm run typecheck
npm test
npm run test:render
```

`npm run browser:ensure` installs Remotion's matching Chrome Headless Shell locally (Chromium `158.0.8127.2`, Remotion's `remotion-v3` build). It needs network access during setup; the renderer checks the pinned executable path and does not download a browser during a render. Remotion 4.0.549, `@remotion/cli`, `@remotion/bundler`, and `@remotion/renderer` are pinned to the same version. React and React DOM 19.3.1 match the versions resolved by the existing dashboard lockfile; TypeScript is pinned to 5.8.3. The renderer owns these dependencies and does not add them to the frontend.

For a local render, place the source video in `renderer\workspace\inputs`, save a JSON plan in `renderer\workspace\plans`, build once with `npm run build`, then invoke the fixed entry point:

```powershell
npm run render -- --input interview.mp4 --plan interview-plan.json --output interview-edited.mp4
```

The plan's `configuration` is the `configuration` object returned by `POST /editing/direct`. The wrapper also accepts `schema_version: 1`, `source_start_seconds`, `duration_seconds` (0.1–90 seconds), `fps` (24, 30, or 60), and clip-relative timed `captions`/`words`. Input, plan, and output names must be relative to their respective renderer workspace folders; symlinks and traversal outside those folders are rejected. The renderer allows only 9:16 output in this initial composition, at 720×1280. Outputs remain in `renderer\workspace\outputs` and are not registered in the backend's managed clip store. Do not place media there unless you have permission to process it.

The generated JSON schema snapshot is refreshed from the backend's Pydantic configuration and style registry with `npm run contract:refresh`; `npm test` fails when the snapshot is stale. The renderer does not accept generated code or arbitrary filesystem paths in JSON props.

Remotion is proprietary source-available software, not OSI open source. Remotion's current Free License eligibility includes individuals and teams/organizations up to three people, with specific exceptions and conditions. Its current terms list a paid Remotion for Automators option for some organizations building automated video products. ClipForge's distribution, ownership, organization size, and usage eligibility must be confirmed before release; no assumption that the free terms apply is made here. The license does not grant rights to input footage, fonts, or other media. See [Remotion React 19 guidance](https://www.remotion.dev/docs/react-19), [license FAQ](https://www.remotion.dev/docs/license/faq), [current terms](https://www.remotion.dev/docs/terms), and [license/pricing](https://www.remotion.dev/docs/license/pricing).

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
$transcriptionJob = Invoke-RestMethod http://127.0.0.1:8000/video/transcribe -Method Post -ContentType 'application/json' -Body $body
$transcriptionJob
Invoke-RestMethod "http://127.0.0.1:8000/video/transcribe/$($transcriptionJob.job_id)"
```

```powershell
$transcriptionJob = Invoke-RestMethod http://127.0.0.1:8000/video/transcribe -Method Post -ContentType 'application/json' -Body (@{ input_path = 'input.mp4' } | ConvertTo-Json)
do {
  Start-Sleep -Seconds 3
  $status = Invoke-RestMethod "http://127.0.0.1:8000/video/transcribe/$($transcriptionJob.job_id)"
} while ($status.status -in @('queued', 'running'))
if ($status.status -ne 'completed') { throw $status.error }
$transcription = Invoke-RestMethod "http://127.0.0.1:8000/video/transcribe/$($transcriptionJob.job_id)/result"
$subtitleRequest = @{ transcription = $transcription; template_id = 'highlight'; font_size = 52 } | ConvertTo-Json -Depth 100
Invoke-RestMethod http://127.0.0.1:8000/video/subtitles -Method Post -ContentType 'application/json' -Body $subtitleRequest
$renderRequest = @{ input_path = 'input.mp4'; clip_start = 10; clip_end = 40; transcription = $transcription; template_id = 'highlight' } | ConvertTo-Json -Depth 100
$renderJob = Invoke-RestMethod http://127.0.0.1:8000/jobs/renders -Method Post -ContentType 'application/json' -Body $renderRequest
Invoke-RestMethod "http://127.0.0.1:8000/jobs/$($renderJob.job_id)"
```

Clip output is written under `backend\storage\clips` when launched as shown. The API returns the output filename; use the preview or download endpoint above to access a generated clip.

## Development status

Automated checks cover backend and frontend behavior, synthetic Remotion renders, a generated-media FFmpeg audio mix, asset selection/rights/path handling, and editing-job integration. POSIX-only directory-handle and conditional-cleanup cases are skipped on Windows, and symlink tests may skip when the host cannot create symlinks. Checks do not run Whisper inference, exercise external filesystem races, validate multi-process coordination, or measure runtime on representative 8 GB hardware. See [Roadmap](docs/ROADMAP.md) for remaining MVP work.
