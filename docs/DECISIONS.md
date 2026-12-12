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

The current clip routes write generated MP4s under a relative `storage/clips` directory and return only the output filename. No database is currently used to track them.

### Use a bounded in-process manager for background clip jobs

Background clip rendering uses one standard-library worker with two additional admission slots by default. Admission is reserved before FFprobe validation. A process-local bounded semaphore allows one media-intensive task at a time across background clip rendering, synchronous clipping, and transcription. Shutdown waits up to 10 seconds by default; if active work remains, it retains `processing` status and its daemon worker may finish later. Job state is thread-safe and process-local, so it is lost on restart. The synchronous clip route remains available for compatibility.

### Avoid unnecessary infrastructure

For the approved MVP scope, do not add Redis, Kafka, Celery, paid APIs, or similar services. Prefer simple local coordination and bounded work.

## Known gaps (not decisions to preserve)

- A clean Python 3.12 installation has not yet been verified in a separate environment.
- Jobs and media-intensive work are bounded within one process. Jobs still lack cancellation and progress reporting, and multiple application processes would each have their own limits.
- The current default language is Indonesian (`id`) and model default is `small`; configurability and performance tuning remain planned work.

## Open

- Whether media is selected through a bounded folder or copied into an application-managed workspace.
- Which frontend approach best fits a local Windows workflow.
- Measured model and FFmpeg resource settings for representative target-machine hardware.
