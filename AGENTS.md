# ClipForge AI agent instructions

## Product and architecture

ClipForge is a free, local-first podcast clipper for CPU-only Windows laptops. The primary flow is download/import, extract audio, transcribe, rank candidates, select/style, render, review, and explicitly approve upload. Keep media and state local; use sequential bounded work and the existing FastAPI services. The active rebuild plan and verified baseline are in [docs/REBUILD_PLAN.md](docs/REBUILD_PLAN.md). Implemented behavior belongs in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md); planned work belongs in [docs/ROADMAP.md](docs/ROADMAP.md); settled choices/open questions belong in [docs/DECISIONS.md](docs/DECISIONS.md).

## Before editing

- Read the relevant implementation and docs, then inspect `git status`; preserve user changes and never discard local data.
- Treat source as authoritative. Label partial/experimental behavior and report evidence, not aspirations.
- Do not add paid/cloud services, infrastructure, packages, or model downloads without an explicit need and license/Windows/resource review.
- Do not process media unless the user owns it or has permission. Do not bypass access restrictions or expose arbitrary filesystem paths.
- Use argument arrays with `shell=False`, timeouts, bounded inputs, sanitized errors, and atomic publication for subprocess/media work.

## Quality and operations

- Keep heavy tasks sequential by default, cancellable, resumable, and cacheable. Store durable app metadata in SQLite; keep source media and outputs in existing confined local stores.
- Do not change the working downloader until its current behavior has regression coverage. Never rely on a binary without source/provenance documentation as the long-term foundation.
- FFmpeg plus ASS/libass is the target renderer. Do not make Remotion a normal setup/runtime requirement once the replacement is verified.
- Update this file and the focused skills when workflows or commands change. Avoid duplicated documentation.
- Verify each implementation batch with the narrowest relevant tests and report actual results. Never run model downloads, external service calls, or user-media processing without explicit approval.
- Do not commit, push, alter remotes, or upload to YouTube unless explicitly authorized. Never commit secrets, `.env`, user media, models, or renders.

## Commands

From `backend`, run `python -m pytest -q` when pytest and declared dependencies are installed; stdlib-only store checks can run with `python -m unittest tests.test_project_store -v` (or discovery from `backend`). From `frontend`, use `npm.cmd test` and `npm.cmd run build` on Windows PowerShell when script execution policy blocks `npm.ps1`. Do not claim setup or lint commands work until they are verified in this checkout.
