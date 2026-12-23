# Overhaul progress ledger

## Gate 1 — documentation and Git checkpoint (2026-12-23)

- Command: `git -c safe.directory='Z:/Freelance/Auto Clip/part-2/clipforge-ai' diff --check` — **passed**, no output after trimming the extra final blank lines in `docs/ARCHITECTURE.md` and `docs/ROADMAP.md`.
- Command: `git -c safe.directory='Z:/Freelance/Auto Clip/part-2/clipforge-ai' status --short` — `M AGENTS.md`, `M docs/ARCHITECTURE.md`, `M docs/ROADMAP.md`, `?? backend/app/services/project_store.py`, `?? backend/tests/test_project_store.py`, `?? docs/REBUILD_PLAN.md` (before this ledger file was added).
- Command: `git -c safe.directory='Z:/Freelance/Auto Clip/part-2/clipforge-ai' diff --stat` — tracked diff: 3 files, 26 insertions, 30 deletions (untracked files are not included by `git diff --stat`).
- Exact branch error: `fatal: cannot lock ref 'refs/heads/clipforge-v2': Unable to create 'Z:/Freelance/Auto Clip/part-2/clipforge-ai/.git/refs/heads/clipforge-v2.lock': Permission denied`.
- Repository path: `Z:\Freelance\Auto Clip\part-2\clipforge-ai`. Tool filesystem policy explicitly grants `.git` read access only, while the workspace tree is writable. This is a sandbox/session mount restriction, not evidence that the Z: drive or repository ACL should be broadly changed. No permission changes were attempted. The checkout began clean on `main`; existing worktree edits are the changes listed above and remain intact.
- **Gate blocked:** no branch or checkpoint commit can be created in this session. Stop before substantial implementation. In a normal terminal with write access, run:

  ```powershell
  Set-Location 'Z:\Freelance\Auto Clip\part-2\clipforge-ai'
  git status --short --branch
  git switch -c clipforge-v2
  git add AGENTS.md docs/ARCHITECTURE.md docs/ROADMAP.md docs/REBUILD_PLAN.md docs/OVERHAUL_PROGRESS.md backend/app/services/project_store.py backend/tests/test_project_store.py
  git diff --cached --check
  git commit -m "Add initial persistent project store foundation"
  git status --short --branch
  ```

  This stages only the known overhaul files, preserving all other work. Review the staged diff before committing if any additional paths appear in `git status`.

## Backend environment baseline

- Python used: isolated `backend\.venv\Scripts\python.exe`, Python **3.12.10**. `pip 26.3.1` is present.
- The existing venv did not have pytest. Global Python 3.10 also did not have FastAPI/pytest. Previous stdlib discovery found missing imports reported as `fastapi` across 15 test-module import errors; pytest itself was unavailable, so the normal pytest suite never ran. A full dependency audit/installation and test rerun are deferred until the Git checkpoint gate is unblocked.
- No changes to `backend/requirements.txt` have been made yet. Its content is UTF-8-compatible ASCII but currently mixes runtime pins with no explicit dev/test requirements file. Runtime imports include FastAPI, Faster Whisper, yt-dlp, and dotenv; tests import FastAPI's TestClient (Starlette/httpx dependency chain). Establish a verified direct dependency manifest and test runner before changing it.
- Downloader assertion: `backend/tests/test_youtube_acquisition.py::test_maps_timeout_and_missing_executable` expects text `Go downloader executable was not found`. The implementation's `_downloader_command()` contains that exact diagnostic when resolution fails. The prior failure instead surfaced the generic acquisition message, likely because a `ytdl` executable resolved and the mocked subprocess returned a nonzero exit. This is not yet proven to be an obsolete assertion: inspect `shutil.which`, `backend/bin`, and test patch behavior in the venv. Do not change code/test until that is resolved. Existing success-path mock verifies the adapter calls the configured executable with canonical URL, `-j 1`, a 600-second timeout, validates the file, and atomically publishes it.
- Previous backend run: `python -m unittest discover -s tests -v` used global Python 3.10, ran 76 cases, and reported 15 import errors plus one failure; it is not a valid baseline. ProjectStore's focused stdlib suite passed **3/3** under global Python 3.10. Frontend baseline passed 48/48 tests and production build.

## ProjectStore vertical slice

- Current implementation is only an isolated service-level SQLite schema/store in `backend/app/services/project_store.py`, with 3 focused unit tests. It is **not connected to routes or workers**, does not deduplicate valid artifacts, and does not resume in-progress work after restart. Architecture docs explicitly describe this limitation.
- Do not mark persistence/resume acceptance complete until a route creates a project, worker transitions durable stages, cache validity is checked, and an integration test closes/reopens the app database and verifies recovery behavior.
- SQLite safety to verify in the vertical slice: foreign keys enabled on every connection, bounded `busy_timeout`, short transactions, WAL decision documented/tested, one sequential worker, and concurrent read/write smoke test.

## Benchmark fixtures and next work

- Synthetic technical fixtures can be generated locally with FFmpeg: short tone/silence audio plus generated speech-like test tones for extraction, and synthetic color/card video with test caption timing for renderer dimensions, synchronization, audio presence, output size, and speed. These do not measure Indonesian ASR quality or human-perceived editing quality.
- Real quality benchmark requires one podcast video/audio sample that the user owns or has explicit permission to process, plus a reference transcript if word-error rate is desired. Do not download a copyrighted podcast for benchmark without the user's explicit authorized link.
- Next step after Git checkpoint access: split direct runtime/dev dependencies, install into Python 3.12 venv, run all backend tests and resolve every failure including downloader behavior; only then implement the persistent route/worker vertical slice.

## Gate 2 — reproducible backend environment and baseline (checkpoint `ee8960f`)

- The working branch is `clipforge-v2`; checkpoint before this batch: `ee8960f Add initial persistent project store foundation`. No commit was attempted in the sandbox.
- `backend/requirements.txt` was UTF-16LE with BOM. It is now UTF-8 without BOM and lists direct runtime dependencies only: `fastapi==0.168.0`, `faster-whisper==1.2.1`, `python-dotenv==1.2.4`, and `uvicorn==0.56.0`. Existing pins were preserved; no package version was upgraded.
- `backend/requirements-dev.txt` (UTF-8) includes `-r requirements.txt`, `httpx==0.28.1`, and `pytest==8.4.2` for `TestClient` and the repository's pytest suite.
- Removed `yt-dlp[default]==2026.12.12`: `rg -n -i "yt.?dlp|youtube_dl" backend/app backend/tests` found no runtime/test import or invocation. The active `youtube_acquisition.py` instead resolves `CLIPFORGE_YTDL_EXECUTABLE` (default `ytdl`) and calls that executable with `subprocess.run([...])`. Docs that attributed the adapter to yt-dlp/Deno/Node were corrected; the separate `backend/bin/ytdl.exe` provenance issue remains open.
- Install command from `backend`: `.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt`. It first hit sandbox networking (`WinError 10013` on pypi.org), then succeeded after approved external package-index access. `pip check`: `.venv\Scripts\python.exe -m pip check` — `No broken requirements found.`
- Full suite command from `backend`: `.venv\Scripts\python.exe -m pytest tests -q -rs` — **287 passed, 11 skipped, 0 failed, 0 errors, 38.71 s**. Skips: 5 POSIX directory-handle/conditional-unlink tests unavailable on Windows; 1 Windows symlink privilege restriction (`WinError 1314`); 2 opt-in real Remotion render E2E tests not enabled; 2 media-asset symlink tests unavailable; 1 media-safety symlink test unavailable (`WinError 1314`). No tests were removed or newly skipped.
- Downloader test status: `tests\test_youtube_acquisition.py` — **5 passed**. Hermetic tests explicitly patch environment, `shutil.which`, `Path.is_file`, and subprocess behavior. The old failure was a test setup defect: host lookup resolved `ytdl`, so its assertion checked the wrong branch. Adapter behavior was not changed.
- Files changed for this batch: `README.md`, `backend/requirements.txt`, `backend/requirements-dev.txt`, `backend/tests/test_youtube_acquisition.py`, `docs/ARCHITECTURE.md`, `docs/REBUILD_PLAN.md`, and this ledger. `README.md`, `docs/ARCHITECTURE.md`, and `docs/REBUILD_PLAN.md` now agree that acquisition uses executable `ytdl`, not yt-dlp/Deno/Node.
- Next batch: connect ProjectStore to a project creation API and sequential worker, persist stage transitions, validate duplicate-source artifacts, and prove restart recovery with integration tests. Do not claim application-level resume until those tests pass.

## Batch 3A — ProjectStore atomic state (checkpoint `c57ae23`)

- This batch did **not** begin from a clean worktree. Initial `git status --short` showed `M backend/app/services/project_store.py`; `git diff --stat` showed 28 insertions and 1 deletion. The complete initial diff added `busy_timeout`, `list_projects`, download-only `recover_interrupted`, and `create_or_get`. These were relevant partial Batch 3A work and were retained/expanded. The global `isolation_level="IMMEDIATE"` change was removed because it would acquire write locks for every read; `BEGIN IMMEDIATE` is now scoped to claim, dedupe creation, and guarded transitions. Nothing was reset or discarded.
- ProjectStore schema is version 2. Migration adds `stages.attempts` with a default of zero; existing v1 DBs are upgraded additively and repeated migration is safe. Existing project/media rows are not deleted. Connections enable foreign keys and a 10-second SQLite busy timeout.
- New store methods: `list_projects()`, `create_or_get(source_url, source_key, options)` (serialized ID dedupe), `claim_next()` (FIFO among eligible stages; one atomic `BEGIN IMMEDIATE` transaction), `transition_stage(...)` (guarded state changes and timestamp/error/output update), `retry_stage(...)`, and `recover_interrupted()` (running stages to queued, without touching completed or failed stages).
- Dedupe uses canonical video ID as `source_key`; first project/options win even if later requests supply different clip-count options. Batch 3B should expose the policy to API callers. Claim eligibility requires all earlier stages in a project to be completed; FIFO orders eligible rows by stage `updated_at`, then row order. Attempts increment only on successful claim. Recovery is idempotent.
- Focused command: from `backend`, `.venv\Scripts\python.exe -m pytest tests\test_project_store.py -q` — **6 passed, 0 failed, 0 skipped (0.68 s)**. Covers migration from v1/empty DB and repeated migration, FIFO and eligible stage ordering, simultaneous claims through two independent store connections, valid/invalid transition, fail/retry/complete, reopen/recovery/idempotence, and same-ID dedupe.
- Full command: `.venv\Scripts\python.exe -m pytest tests -q -rs` — **290 passed, 11 skipped, 0 failed, 0 errors (36.17 s)**. Skips are the same Windows no-follow/unlink/symlink capability limits and two opt-in Remotion E2E cases recorded above.
- Scope limitation: this batch changes only ProjectStore and its tests plus this ledger. No API route or worker uses the new store yet; there is no app-level restart/resume claim. Stage `cancelled` is supported as a terminal transition from `running`, and explicit retry can queue `cancelled` stages. Batch 3B is `/projects` API and integration with the existing single worker/job manager.

## Batch 3B — persistent project metadata API (checkpoint `80f1645`)

- Starting state was clean on `clipforge-v2` at `80f1645 Add atomic project stage claiming and recovery` (user-provided `<HASH_3A>` placeholder differed from the checked-out abbreviated commit). No worker/downloader/frontend/transcription/editing code was changed.
- FastAPI lifespan now creates one ProjectStore at `CLIPFORGE_PROJECT_DB`, defaulting to `backend/storage/projects.sqlite3` relative to backend. The environment override supports test/local isolated databases. Responses omit the database path and return only managed, relative artifact references stored by ProjectStore.
- Added `backend/app/projects_api.py`: POST `/projects` (201 new / 200 duplicate), GET `/projects` (limit 1–100, offset 0–100000), GET `/projects/{project_id}` (404 missing), POST `/projects/{project_id}/retry` (404 missing, requeues earliest failed/cancelled, returns current queued/running idempotently, 409 `project_completed` when all stages complete).
- URL normalization uses the existing `normalize_youtube_url`; source key is canonical YouTube video ID, so watch/youtu.be/shorts URL variants dedupe. New projects have download queued; duplicate requests do not reset stages. A changed clip_count updates transactionally while analysis is not running/completed/waiting for approval; otherwise API returns 409 `clip_count_locked` with a safe summary. First project options are not silently replaced once analysis starts.
- `ProjectStore.update_options()` provides the transactional option update and rejects locked/missing projects. API schemas reject extra fields, invalid YouTube URLs, and clip counts outside 1–10. No download occurs in an HTTP request.
- Focused command from backend: `.venv\Scripts\python.exe -m pytest tests/test_projects_api.py tests/test_project_store.py -q` — **9 passed, 0 failed (4.59 s)**.
- Full suite command: `.venv\Scripts\python.exe -m pytest tests -q -rs` — **293 passed, 11 skipped, 0 failed, 0 errors (48.66 s)**. The same Windows capability and opt-in E2E skips remain; no skip was added.
- Important limitation: Batch 3B is metadata API only. Stage `download` is queued, retry requeues metadata, but the worker does not yet claim or execute these project stages. Resume after backend restart is not claimed at application level. Batch 3C connects these stages to the existing single `InProcessJobManager` and downloader adapter.
- Files changed: `backend/app/main.py`, `backend/app/projects_api.py`, `backend/app/services/project_store.py`, `backend/tests/test_projects_api.py`, `docs/ARCHITECTURE.md`, and this ledger. Frontend was not touched; no dashboard flow is claimed.
