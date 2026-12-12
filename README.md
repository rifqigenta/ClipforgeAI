# ClipForge AI

ClipForge AI is an early-stage, local-first video clipping project. The tracked implementation currently contains a FastAPI backend for video metadata, clip rendering, and speech transcription. A frontend, bot, automatic highlight discovery, and the rest of an end-to-end MVP are not implemented in the tracked repository.

The intended deployment is a free, local Windows workflow that can run on a CPU-only machine with about 8 GB RAM. Transcription currently uses Faster Whisper on CPU; FFmpeg handles video rendering.

## Current backend features

- `GET /health` returns a health status.
- `GET /video/info?path=<local-path>` reads container format metadata with `ffprobe`.
- `POST /video/clip` creates a clip from a local file; vertical 720×1280 output is enabled by default.
- `POST /video/transcribe` returns language, duration, transcript segments, and word timestamps.

These routes accept local filesystem paths. There is no upload interface, frontend, job queue, or persistent project database in the current implementation. See [Architecture](docs/ARCHITECTURE.md) for exact behavior and [Roadmap](docs/ROADMAP.md) for planned work.

## Prerequisites

- Windows and Python 3.12 (the inspected local virtual environment uses Python 3.12).
- FFmpeg and FFprobe available on `PATH`.
- Internet access the first time a Faster Whisper model must be downloaded, unless the model is already cached. Inference then runs locally.

The checked-in `backend/requirements.txt` currently does **not** declare `faster-whisper`, even though the app imports it. The inspected local virtual environment contains `faster-whisper==1.2.1`. A clean install from requirements alone is therefore incomplete until the dependency-fix batch adds the pin. No dependency file was changed in this documentation batch.

## Setup and run

From the repository root, create and activate a virtual environment, then install the declared requirements:

```powershell
py -3.12 -m venv backend\.venv
backend\.venv\Scripts\Activate.ps1
python -m pip install -r backend\requirements.txt
```

**Current setup limitation:** those commands do not install Faster Whisper. Until the dependency-fix batch updates `requirements.txt`, install the inspected version into this environment as a temporary setup workaround:

```powershell
python -m pip install faster-whisper==1.2.1
```

Install FFmpeg separately using a trusted Windows distribution and confirm both `ffmpeg` and `ffprobe` resolve on `PATH`. The repository does not bundle these executables.

Start the API from the `backend` directory:

```powershell
Set-Location backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

The server is local-only with this host setting. Interactive API documentation is available at `http://127.0.0.1:8000/docs` while it is running.

The default transcription model is `small`, runs on CPU with `int8`, and defaults to Indonesian. The first transcription may fetch model files. `WHISPER_MODEL` can select a Faster Whisper model name supported by the installed package. On an 8 GB RAM machine, avoid running multiple transcriptions or renders at once; current code does not enforce a global workload limit.

## Request examples

Use paths that are accessible to the backend process. Requests below use PowerShell's `Invoke-RestMethod`:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod 'http://127.0.0.1:8000/video/info?path=C%3A%5CMedia%5Cinput.mp4'
```

```powershell
$body = @{
  input_path = 'C:\Media\input.mp4'
  start = 12
  duration = 30
  vertical = $true
} | ConvertTo-Json
Invoke-RestMethod http://127.0.0.1:8000/video/clip -Method Post -ContentType 'application/json' -Body $body
```

```powershell
$body = @{ input_path = 'C:\Media\input.mp4'; hotwords = 'ClipForge' } | ConvertTo-Json
Invoke-RestMethod http://127.0.0.1:8000/video/transcribe -Method Post -ContentType 'application/json' -Body $body
```

Clip output is written under `backend\storage\clips` when launched as shown. The returned output is a filesystem path; the current API does not provide a download route.

## Development status

The tracked tree currently has backend source and documentation only; `frontend/`, `bot/`, and `docs/` have no tracked implementation files apart from the documentation being established here. No test suite is currently present in the tracked files. See [Roadmap](docs/ROADMAP.md) for the proposed MVP sequence.
