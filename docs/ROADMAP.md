# MVP roadmap

This roadmap is planned work, not a description of current functionality. It reflects the approved implementation sequence for a simple, free, local-first MVP on Windows with about 8 GB RAM and CPU-only inference.

## 1. Reproducible local setup

- [x] Add the inspected `faster-whisper==1.2.1` dependency pin.
- [x] Document Python, FFmpeg/FFprobe, model caching/download, startup, and storage behavior.
- [x] Verify a clean installation in an isolated Python 3.12 environment.
- Keep inference local and dependencies minimal.

## 2. Safer media operations

- [x] Constrain media access to an explicit local workspace.
- [x] Validate requested clip intervals against media duration.
- [x] Add subprocess timeouts and cleanup of failed partial outputs.
- [x] Define output filenames and failure cleanup behavior.
- [x] Add generated clip listing, browser preview/range streaming, download, and individual deletion.
- [x] Add opt-in retention cleanup restricted to managed outputs; leave it disabled by default.

## 3. Resource controls for the target machine

- [x] Make model size and CPU thread count configurable with conservative defaults.
- [x] Bound simultaneous transcription and rendering work within one application process.
- Measure memory use and runtime on the target 8 GB CPU-only Windows machine before tuning defaults.

## 4. Batch 9 — Frontend Dashboard

- [x] Build a local interface to import media, submit work, show progress and errors, review transcripts and clips, and preview or download rendered files.
- Keep any new API behavior aligned with the existing FastAPI backend and document it only after implementation.

## 5. Transcript-based clip selection and captions

- [x] Analyze transcript segments and return ranked, explainable candidate clip intervals.
- [x] Generate bounded SRT and structured subtitle cues from word timestamps, with segment-timing fallback.
- [x] Provide clean, bold, and active-word-highlight subtitle templates with validated appearance settings.
- [x] Queue local 9:16 subtitle-burned renders through the existing jobs, media-limiter, and managed-output path.
- Allow users to review and edit boundaries and captions before rendering.
- Consider subject-aware vertical reframing after the basic crop workflow is usable.

## 6. Verification and maintenance

- Add focused coverage for request validation, subprocess failures, transcription response shape, and output lifecycle.
- [x] Cover generated output listing, range streaming, download, deletion, retention, and active-file protection with mocked/temp-file tests.
- [x] Cover transcript highlight scoring, validation, ranking, deduplication, and API integration with synthetic data.
- [x] Cover subtitle timing/templates, FFmpeg command construction, and queued render integration with synthetic data and mocks.
- Add structured logs and concise local API usage documentation.

## Batch 10 — Telegram Bot

- [x] Add an optional, separately executable bot with explicit token and authorized chat ID configuration.
- [x] Reuse the local media upload, transcription, highlight, render-job, job-status, and clip-list APIs.
- [x] Validate supported uploads and Telegram's hosted file-download limit; sanitize API failures and avoid exposing local paths or credentials.
- [x] Document setup, commands, local-only backend configuration, and Telegram media privacy implications; add mocked bot tests.

## Batch 11 — Production Readiness

- [x] Bound request bodies for small JSON API routes and constrain transcription hotwords.
- [x] Configure conservative Whisper CPU-thread defaults with a validated override.
- [x] Add structured, sanitized operational logs for model startup, API startup, and background failures.
- [x] Complete backend/frontend tests, dependency checks, startup/import checks, and final repository hygiene review.

## Constraints

- Do not introduce Redis, Kafka, Celery, paid APIs, or unnecessary infrastructure.
- Prefer sequential local workloads and predictable CPU/RAM use over throughput-oriented complexity.
- Keep existing behavior intact unless a reviewed change deliberately changes it.
