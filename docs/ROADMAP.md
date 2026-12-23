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

## AI Editing Engine initiative

This is a new initiative after the completed original roadmap. It does not renumber, revise, or insert work into the completed batches above. Its Batch 1 is architecture and technical foundation only; none of the future runtime components below are implemented by recording them here.

### Batch 1 — Architecture & Technical Foundation

- [x] Reinspect existing backend, job, resource, storage, transcript, and frontend integration boundaries.
- [x] Decide the isolated Remotion runtime boundary, validated configuration handoff, and local process safety requirements.
- [x] Choose SQLite for future project/render-plan/style/asset metadata persistence and document migration and lifecycle policy.
- [x] Define a local asset-library layout and rights/provenance metadata requirements.
- [x] Record conservative initial render/preview constraints, shared-resource coordination, and open licensing/runtime decisions.
- [x] Update architecture, decisions, setup, and this roadmap without changing existing application behavior.

### Batch 2 — AI Editing Director & Style Registry

- [x] Register all six candidate style families with two renderer-neutral variants each and validated defaults.
- [x] Normalize per-clip transcript, duration, highlight, pace, lexical, caller-supplied context, tone, and speaker signals with known/heuristic/unavailable status.
- [x] Add deterministic per-clip family and variant selection, concise reasons, score-margin confidence, stable tie-breaking, and a conservative fallback.
- [x] Add strict version-1 JSON editing configuration validation, separate from selection rationale and analysis.
- [x] Expose `POST /editing/direct` through the existing bounded transcript-analysis request path.
- [x] Add synthetic unit and API tests for registry completeness, analysis, selection, fallback, serialization, and invalid input.
- [x] Document the implementation and limitations without changing the completed original roadmap batches.

### Batch 3 — Remotion Rendering Foundation

- [x] Add an isolated Node renderer package with exact dependency pins and a matching lockfile, separate from the Vite dashboard.
- [x] Generate the renderer's JSON Schema and registered IDs from Batch 2's Pydantic models and add a contract-drift check.
- [x] Add one reusable 9:16 Remotion composition with source video/audio, animated captions and highlights, registered typography/position presets, camera movement, transitions, and motion overlays.
- [x] Add a fixed workspace-confined CLI that validates plans and paths, serializes one local render at a time, bounds runtime/cache/output size, verifies completed media, and removes partial outputs.
- [x] Provision Remotion's matching browser locally; prevent render-time browser downloads.
- [x] Verify actual synthetic renders for dimensions, duration, audio, visible captions/highlighting, style variation, invalid config/path/media, and output cleanup.
- [x] Document actual dependencies, browser setup, licensing caveats, runtime limits, and the absence of FastAPI integration.

### Batch 4 implementation and subsequent milestones

Batch 4 and Batch 5 are complete. Batches 6–7 remain planned; the original completed roadmap above is preserved.

**Batch 4 — Backend Integration & Job Management (complete):**

- [x] Add editing render submit, status, output retrieval, and cancellation routes using the existing in-process job manager.
- [x] Reuse the shared media semaphore with cancellation-aware waiting and a one-render-at-a-time policy.
- [x] Validate managed source clips, Batch 2 configuration, clip interval, renderer output protocol, media stream, output size, and duration.
- [x] Invoke only the fixed Remotion CLI with argument arrays, a restricted environment, bounded diagnostics, timeout, cancellation, and process-tree cleanup.
- [x] Publish through `ClipOutputStore`, clean generated per-job workspaces, and keep registered outputs outside workspace cleanup.
- [x] Add focused mocked process, API, limiter, lifecycle, and storage tests; document process-local job durability and remaining resource/licensing limitations.
- [x] Preserve existing quick-clip and subtitle routes; add no dependency or external infrastructure.

**Batch 5 — Hybrid B-roll & Full Sound Design (complete):**

- [x] Add a bounded SQLite catalog under `backend/storage/library/` for supported local footage, music, ambience, and SFX, including stable IDs, probed metadata, provenance, license/restriction fields, and explicit approval.
- [x] Add safe scan/list/metadata APIs with path confinement, symlink rejection, file/scan/catalog bounds, approval revocation after changed file identity, and relative-path-only responses.
- [x] Add deterministic metadata-only B-roll ranking by caption interval, asset tags/descriptions, style, and user preferences; exclude unapproved rights and bound placements/reuse.
- [x] Add registered Remotion footage picture-in-picture, transcript-sourced keyword/topic cards, and abstract motion fallback with strict plan validation.
- [x] Add bounded music/ambience/transition-SFX planning and local FFmpeg mixing with source audio, speech sidechain ducking, gain limits, fades, peak limiting, and clip-duration bounds.
- [x] Integrate approved asset staging, renderer plans, shared media permit, cancellation, timeout, cleanup, and existing managed output publication.
- [x] Add synthetic catalog, rights, path, selection, renderer visual, audio mix, and render integration tests; document user-entered rights limitations and local setup.

**Batch 6 — Editing Studio Dashboard & Preview (complete):**

- [x] Add a Studio section to the existing dashboard using the real Editing Director, editing render, managed output preview, and local asset list/scan/metadata APIs.
- [x] Display the Director's registered style choice, rationale, signal availability, and rule-separation confidence without presenting it as a probability.
- [x] Add safe source-media byte-range preview and transcript timestamp seeking, with candidate selection synchronized to the source interval.
- [x] Expose registered style variants and validated per-clip session overrides while preserving the Director's original decision and rationale.
- [x] Expose canonical B-roll and sound-design plans through validated read-only inspection and completed-job snapshots, without returning absolute paths.
- [x] Preview actual completed managed Editing Engine outputs and show available output metadata separately from source preview.
- [x] Add local asset category browsing/filtering, scanning, provenance/rights metadata entry, and explicit gated approval.
- [x] Connect Studio render submissions to the existing job status, stage, editing cancellation, and completed-output workflows.
- [x] Add focused coverage for source media, transcript seeking, stale response handling, style overrides, plans, managed output preview, and asset rights workflows.
- [x] Run the full frontend suite, production build, backend suite, and whitespace checks successfully.
- No general project persistence is added. Editing style overrides and the source/transcript/highlight session are browser-session scoped; backend job history remains process-local.

**Batch 7 — Integration Testing & Performance Optimization (incomplete):**

- [x] Add opt-in synthetic FastAPI-to-Remotion integration for source upload, highlight candidates, Director/config override, actual plans, render submission, status stages, managed output, and ranged output access.
- [x] Exercise running-render cancellation followed by another successful render; verify cancellation cleanup removes the renderer lock/workspace and does not publish a partial output.
- [x] Fix Windows renderer completion-path separator mismatch and verify the resulting output is accepted, registered, playable, and retrievable.
- [x] Exercise a full synthetic layer plan with captions, footage, registered motion graphics, source audio, music, ambience, and transition SFX; separately verify pixels and invalid-input cleanup in the renderer synthetic suite.
- [x] Run full backend, frontend, and renderer contract/typecheck/synthetic-render suites; record two measured short full-layer runs.
- [ ] Run and record 20-second and maximum 90-second synthetic performance cases using `backend/scripts/benchmark_editing.ps1`.
- [ ] Measure on the specified 8 GB CPU-only Windows target; this environment denied hardware queries and is not confirmed as that machine.
- [ ] Review longer-duration throughput and sampled resource data, then make only measurements-supported optimizations while preserving the single permit and current output limits.

The two short runs measured 47.61 and 52.58 seconds from render submission to completion for a 3-second output, 831.3 MiB sampled peak working set across new Python/Node/Chrome/FFmpeg processes, and 10.16 aggregate CPU seconds. It produced a 262,661-byte 720×1280, 24 fps MP4 with 3.0-second duration and all planned synthetic layers. Cancellation cleanup took 17.75 and 19.97 seconds in the two runs. These single-run development-environment measurements do not establish an 8 GB target-machine ceiling. Batch 7 remains incomplete; Batch 7 is not marked complete until all open performance measurements and justified follow-up work are done.

Each milestone must retain the existing quick-clip and subtitle paths, use local assets by default, and document behavior only after it is implemented.

## Constraints

- Do not introduce Redis, Kafka, Celery, paid APIs, or unnecessary infrastructure.
- Prefer sequential local workloads and predictable CPU/RAM use over throughput-oriented complexity.
- Keep existing behavior intact unless a reviewed change deliberately changes it.
# Podcast clipper rebuild status

The rebuild is underway. Only the isolated SQLite schema/store and its service-level migration/persistence checks are implemented so far; application routes, worker resume/cache, new transcription/candidate behavior, FFmpeg templates, and the end-to-end UI flow remain planned. Follow [docs/REBUILD_PLAN.md](REBUILD_PLAN.md) for batch order and evidence. Existing Remotion, process-local jobs, and existing downloader behavior remain in place until replacements have regression evidence.
