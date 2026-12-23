# ClipForge rebuild work plan

This is the active implementation log for the local-first podcast clipper rebuild. `docs/ARCHITECTURE.md` remains the source of truth for behavior that is implemented; `docs/ROADMAP.md` remains the source of truth for work not yet complete.

## Audit baseline — 2026-12-23

- Working tree was clean on `main`. The checkout's `.git` metadata is read-only in this environment, so creating a branch or commit is blocked; source files under the workspace remain writable.
- Python 3.10 is on PATH. The backend `.venv` exists but does not contain pytest; global Python has no pytest or FastAPI. The existing suite therefore cannot run through its documented pytest command here. `unittest` discovery ran 76 cases: 60 passed, 15 import errors due to missing FastAPI/dependencies, and one downloader expectation failure (test expects a Go executable diagnostic while current adapter reports a generic acquisition failure).
- Frontend Vitest: 3 files, 48 tests passed. Production TypeScript/Vite build passed.
- FFmpeg/FFprobe, Node 24, and npm are available. No representative user-authorized podcast fixture or installed Whisper model was selected for a quality benchmark.
- Implemented today: FastAPI upload/clip/transcription/highlight/render and YouTube OAuth/upload routes, yt-dlp-based acquisition adapter, local asset catalog, React dashboard, and an experimental Remotion editing path. Not implemented: durable projects/jobs, end-to-end restart resume, target-laptop benchmark, or complete dashboard/Telegram flow for the requested pipeline.
- Risks: `backend/bin/ytdl.exe` provenance/build source is not present in tracked files; current acquisition's executable discovery and tests disagree. Existing job state is process-local. Remotion and its licensing/runtime burden remain in the default editing path. Requirements contain a resolved-style dependency list, not a small direct-dependency manifest.

## Implementation batches

1. **Persistent foundation:** add a versioned SQLite project/stage store and migration tests; then connect job submission and resume/cache behavior to it. Keep the current downloader untouched until regression coverage describes its actual behavior and executable provenance is resolved.
2. **Transcription:** persist normalized word/segment output and build reproducible CPU benchmark tooling. Select defaults only from measured samples; model downloads and real user media require a supplied/authorized fixture.
3. **Candidate analysis:** strengthen bounded multi-signal explainable ranking and verify candidate boundaries/deduplication with fixtures.
4. **FFmpeg renderer:** implement ASS-based template rendering with synthetic fixtures, inspect output frames/metadata/audio, compare performance, then remove Remotion from the normal path once parity is verified.
5. **Product flow:** connect persistent API and dashboard project workflow, then align Telegram to the same service/database.
6. **Approval/upload:** persist approval metadata and upload reconciliation while retaining explicit per-render consent and private defaults.
7. **Hardening:** Windows setup/doctor, lint/CI, security checks, benchmark reporting, and docs cleanup.

Each batch must record exact checks and blockers here. No local commit can be created while repository metadata remains unavailable for writes.
