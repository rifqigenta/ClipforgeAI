# ClipForge AI

ClipForge AI is an early-stage, local-first video clipping project. The tracked implementation currently contains a FastAPI backend for video metadata, clip rendering, and speech transcription. A frontend, bot, automatic highlight discovery, and the rest of an end-to-end MVP are not implemented in the tracked repository.

The intended deployment is a free, local Windows workflow that can run on a CPU-only machine with about 8 GB RAM. Transcription currently uses Faster Whisper on CPU; FFmpeg handles video rendering.

## Current backend features

- `GET /health` returns a health status.
- `GET /video/info?path=<local-path>` reads container format metadata with `ffprobe`.
- `POST /video/clip` creates a clip from a local file; vertical 720×1280 output is enabled by default.
- `POST /video/transcribe` returns language, duration, transcript segments, and word timestamps.
- `POST /jobs/clips` submits a validated clip-rendering job and returns HTTP 202 with its job ID.
- `GET /jobs/{job_id}` returns the in-memory job status, timestamps, and completed output filename or a sanitized failure message.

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

Background clip jobs use one processing worker and allow up to two additional admitted jobs (active plus waiting capacity is three). Admission is reserved before FFprobe validation, so a full queue returns HTTP 429 without probing the submitted file. A single shared process-local media permit serializes background clipping, synchronous clipping, and transcription to limit CPU/RAM pressure. Job state and history are held in memory and are lost when the API restarts. During shutdown, queued jobs are marked failed and the application waits up to 10 seconds by default. If active work exceeds that deadline, shutdown returns with its status still `processing`; its daemon worker may finish later, and the manager rejects further submissions once shutdown starts. The wait is configurable through the job manager constructor.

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

The default transcription model is `small`, runs on CPU with `int8`, and defaults to Indonesian. The first transcription may fetch model files. `WHISPER_MODEL` can select a Faster Whisper model name supported by the installed package. A shared process-local permit serializes background clipping, synchronous clipping, and transcription; synchronous clip and transcription requests return HTTP 429 when the permit is busy, while background clip jobs wait for it. This limits simultaneous media processing within one application process.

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

Clip output is written under `backend\storage\clips` when launched as shown. The API returns the output filename; it does not provide a download route.

## Development status

The tracked tree currently has backend source and documentation only; `frontend/`, `bot/`, and `docs/` have no tracked feature implementation. Focused backend smoke tests are in `backend/tests/`; broader automated coverage is not yet present. See [Roadmap](docs/ROADMAP.md) for the proposed MVP sequence.
