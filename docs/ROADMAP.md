# MVP roadmap

This roadmap is planned work, not a description of current functionality. It reflects the approved implementation sequence for a simple, free, local-first MVP on Windows with about 8 GB RAM and CPU-only inference.

## 1. Reproducible local setup

- Add the inspected `faster-whisper==1.2.1` dependency pin in the dependency-fix batch.
- Document and validate Python, FFmpeg/FFprobe, model caching/download, startup, and storage behavior.
- Keep inference local and dependencies minimal.

## 2. Safer media operations

- Constrain media access to an explicit local workspace or introduce a local upload/import workflow.
- Validate requested clip intervals against media duration and stream metadata.
- Add subprocess timeouts and reliable handling of failed or partial outputs.
- Define output naming and cleanup behavior.

## 3. Resource controls for the target machine

- Make model size and CPU thread count configurable with conservative defaults.
- Bound simultaneous transcription and rendering work.
- Measure memory use and runtime on the target 8 GB CPU-only Windows machine before tuning defaults.

## 4. Basic user workflow

- Build a local interface to import media, submit work, show progress and errors, review transcripts and clips, and preview or download rendered files.
- Keep any new API behavior aligned with the existing FastAPI backend and document it only after implementation.

## 5. Transcript-based clip selection and captions

- Propose candidate clip intervals from transcript segments.
- Allow users to review and edit boundaries and captions before rendering.
- Consider subject-aware vertical reframing after the basic crop workflow is usable.

## 6. Verification and maintenance

- Add focused coverage for request validation, subprocess failures, transcription response shape, and output lifecycle.
- Add structured logs and concise local API usage documentation.

## Constraints

- Do not introduce Redis, Kafka, Celery, paid APIs, or unnecessary infrastructure.
- Prefer sequential local workloads and predictable CPU/RAM use over throughput-oriented complexity.
- Keep existing behavior intact unless a reviewed change deliberately changes it.
