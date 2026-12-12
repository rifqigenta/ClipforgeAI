# Architecture decisions

This log records current choices visible in the implementation and the project direction approved for the MVP. It does not imply that planned behavior has already been built.

## Adopted

### Keep the backend as a small FastAPI application

The current API and service modules are the foundation. Keep the route-to-service structure straightforward and avoid introducing a separate service platform for the MVP.

### Process media locally

The existing service invokes local FFmpeg/FFprobe and Faster Whisper CPU inference. The product direction is free and local-first; media processing should remain local by default and avoid paid APIs.

### Use CPU `int8` Faster Whisper with lazy initialization

The current model setup uses CPU, `int8`, defaults to the `small` model, and creates the model on first transcription. A lock prevents concurrent model initialization. Retain this simple baseline while adding explicit resource controls based on target-machine measurements.

### Keep rendered clips as local files

The current clip route writes generated MP4s under a relative `storage/clips` directory and returns the path. No database is currently used to track them.

### Avoid unnecessary infrastructure

For the approved MVP scope, do not add Redis, Kafka, Celery, paid APIs, or similar services. Prefer simple local coordination and bounded work.

## Known gaps (not decisions to preserve)

- `faster-whisper` is imported but missing from `backend/requirements.txt`. The inspected local virtual environment reports version **1.2.1**; add that exact pin in the dependency-fix batch.
- API paths are currently accepted directly from clients. A constrained workspace or local import workflow is planned for safer media handling.
- Current FFmpeg jobs have no timeout, cancellation, progress, or application-level concurrency bound. Resource controls are roadmap work.
- The current default language is Indonesian (`id`) and model default is `small`; configurability and performance tuning remain planned work.

## Open

- Whether media is selected through a bounded folder or copied into an application-managed workspace.
- Which frontend approach best fits a local Windows workflow.
- Measured model and FFmpeg resource settings for representative target-machine hardware.
