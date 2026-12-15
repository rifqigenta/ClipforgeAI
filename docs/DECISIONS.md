# Architecture decisions

This log records current choices visible in the implementation and the project direction approved for the MVP. It does not imply that planned behavior has already been built.

## Adopted

### Keep the backend as a small FastAPI application

The current API and service modules are the foundation. Keep the route-to-service structure straightforward and avoid introducing a separate service platform for the MVP.

### Use a local React and TypeScript dashboard

The dashboard is a separate Vite application using React and TypeScript. It runs on loopback and proxies its `/api` requests to the local FastAPI server. The browser stores no media or transcript project database; only recent in-process job snapshots are retained in session storage to recover polling after a page reload. This keeps the UI independent from backend route modules without adding hosted services or a frontend server runtime.

### Stream explicitly selected video into the media workspace

The browser cannot safely provide a usable local filesystem path to the backend. `POST /media` accepts a user-selected file as a bounded `application/octet-stream` stream, validates the filename and video with FFprobe, and publishes it without overwriting an existing workspace file. It returns only the relative filename and byte size. The default upload cap is 1024 MiB and can be configured within a bounded 1–8192 MiB range. This avoids adding a multipart dependency, arbitrary path access, or a cloud upload service.

### Process media locally

The existing service invokes local FFmpeg/FFprobe and Faster Whisper CPU inference. The product direction is free and local-first; media processing should remain local by default and avoid paid APIs.

### Use CPU `int8` Faster Whisper with lazy initialization

The model uses CPU and `int8`, defaults to `small`, and initializes on first transcription. A lock prevents duplicate initialization. CPU threads default to at most four and no more than the detected logical CPU count; `WHISPER_CPU_THREADS` allows a validated 1–32 override. Keep the bounded default until representative target-machine measurements justify tuning it.

### Keep rendered clips as local files

The current clip routes write generated MP4s under a relative `storage/clips` directory and return only the output filename. No database is currently used to track them.

### Require persistent ownership records for managed outputs

Generated output names use 32 lowercase hexadecimal UUID4 characters plus `.mp4`, and collision reservation retries before rendering. A hidden adjacent `.<filename>.clipforge.json` sidecar is atomically published only after successful clip publication. It records the schema version and file identity metadata (filename, size, modification time, device, and file ID). Listing, preview, download, deletion, and retention require this record to parse and match the file. Existing files, including legacy names and user-created matching-pattern files, are never automatically adopted. A crash between output and record publication leaves an unmanaged orphan; a missing or inconsistent record fails closed. Reader and writer leases protect application-managed concurrent operations.

Each ownership sidecar carries an HMAC-SHA256 signature over canonicalized metadata. A persistent 32-byte key is atomically created at `storage/.clipforge-ownership.key`, outside the clips directory. POSIX creation/read restricts permissions to the owner where supported; Windows relies on inherited ACLs. If the key is missing or malformed while ownership records exist, the store fails closed and does not regenerate it; restoring the original key is required to recognize existing outputs. This authenticates against an actor who can modify clips but cannot access the key. It does not provide cryptographic protection against a malicious process running as the same OS user, which can read the key.

After a render is published, registration failure triggers best-effort removal only if the file identity still matches the identity captured at publication. Where conditional directory-relative unlink is unavailable (the current Windows fallback), or when identity cannot be verified or cleanup fails, the output is left as an unmanaged orphan. The original registration exception remains chained for internal diagnostics; API errors are sanitized. On POSIX, supported file opens and unlinks use no-follow directory-relative operations. On Windows, this implementation uses path validation and file-identity comparisons because portable equivalent directory-handle operations are unavailable. FFmpeg still receives paths on all platforms. Concurrent external replacement or mutation of the output directory is unsupported, and the directory should remain writable only by the local ClipForge user/process.

Retention uses `CLIPFORGE_CLIP_RETENTION_DAYS` and is disabled by default. A positive value enables startup cleanup and the explicit cleanup endpoint; cleanup age is based on modification time and applies only to managed complete outputs. This avoids deleting deliverables unless the user opts in.

### Rank transcript highlights with explainable local signals

`POST /video/highlights` consumes the duration and segments from the existing transcription response; transcription remains a separate operation. The v2 deterministic local ranker exposes its scoring algorithm and weights, combining punctuation, whether a question-marked segment is followed by another segment within eight seconds, lexical novelty and diversity, speaking-rate deviation, and segment density. It returns bounded candidate timestamps, component scores, reasons, and transcript excerpts. The endpoint caps bodies at 32 MiB while receiving ASGI chunks before JSON parsing. Highlight analysis, subtitle generation, and render-job admission share a one-slot transcript-request permit. Full-width punctuation is normalized and unspaced CJK text uses approximate character bigrams; lexical values are not directly comparable across language tokenization patterns. Novelty is marked unavailable below five segments or 30 tokens. Component explanations are limited to observed text and timing: the schema does not identify speakers or establish dialogue or semantic response. Content-specific keyword lists and cloud calls are avoided. The cues remain heuristic rather than semantic understanding; users must review suggestions before rendering. Candidate lengths default to 30 seconds and remain bounded by configuration, source duration, and the 90-second maximum.

### Generate subtitles and render vertical clips locally

`POST /video/subtitles` converts the existing transcription response to bounded clip-relative SRT cues, preferring aligned word timestamps and safely falling back to segment timing. The `clean`, `bold`, and `highlight` templates are implemented as escaped ASS subtitle scripts; highlight mode times phrase-context events to individual words. `POST /jobs/renders` validates an in-workspace source and selected interval, then uses the existing bounded job manager, shared media permit, clip store, ownership registration, and rollback. FFmpeg scales while preserving aspect ratio, center-crops to 720×1280, burns the selected ASS style in, and preserves audio. Keep subtitle inputs/counts/output and render duration bounded; cap rendered video at 512 MiB by monitoring the temporary output and terminate FFmpeg on overflow. The cap is configurable at startup through `CLIPFORGE_MAX_RENDER_SIZE_MB` (1–8192 MiB). Do not insert transcript text into shell or filter command strings. The font name is generic and platform font fallback is used. Real render performance and libass availability depend on the local FFmpeg build and remain unmeasured on target hardware.

### Use a bounded in-process manager for background clip jobs

Background clip rendering uses one standard-library worker with two additional admission slots by default. Admission is reserved before FFprobe validation. A process-local bounded semaphore allows one media-intensive task at a time across background clip rendering, synchronous clipping, and transcription. Shutdown waits up to 10 seconds by default; if active work remains, it retains `processing` status and its daemon worker may finish later. Job state is thread-safe and process-local, so it is lost on restart. The synchronous clip route remains available for compatibility.

### Avoid unnecessary infrastructure

For the approved MVP scope, do not add Redis, Kafka, Celery, paid APIs, or similar services. Prefer simple local coordination and bounded work.

### Keep the Telegram integration optional and separate

The Telegram integration runs as an explicitly started long-polling process and calls the existing loopback FastAPI routes. It does not participate in API startup or create another job system. The small set of Bot API calls uses the Python standard library, avoiding an additional runtime dependency for users who do not run the bot. Chat access is restricted by an explicit ID allowlist. Telegram is an external intermediary for user-sent media, so the bot is opt-in and the transfer is documented.

## AI Editing Engine foundation — Batch 1

These records capture the Batch 1 direction. The later Batch 2–7 sections below describe implementations and verification that have since landed; project persistence remains planned.

### Keep the dashboard and renderer in separate packages

The Remotion Node/React runtime is isolated in the top-level `renderer/` package with its own manifest and lockfile. Keep `frontend/` as the Vite dashboard and do not import Remotion rendering packages into the browser application. This isolates Chromium and media-render dependencies from dashboard builds and provides a single, controlled renderer entry point.

FastAPI will eventually invoke a known Node entry point as a local child process from the existing bounded job worker. It will use an argument array with `shell=False`, an executable resolved from configured/validated installation settings, and a versioned JSON configuration file in a private per-job temporary directory. The request will not supply executable names, arbitrary composition identifiers, code, or unrestricted paths. Backend validation will resolve inputs under managed workspaces; the renderer will accept only registered compositions and validate its configuration before rendering. Output will be written to a temporary file under the managed output filesystem, then passed through the existing no-overwrite publication and ownership-registration path. Do not call `npx` or download packages or browsers while handling a render request.

The renderer pins `remotion`, `@remotion/cli`, `@remotion/bundler`, and `@remotion/renderer` to `4.0.549`; React and React DOM are pinned to `19.3.1`, matching the existing dashboard lockfile, and TypeScript is `5.8.3`. Node 20 or newer is declared; development verified on Node 24.13. Remotion's official React 19 guidance requires Remotion 4.0 or later, and the package mismatch guidance requires its related Remotion packages to stay aligned. The browser is provisioned from the pinned renderer's matching Chrome Headless Shell through `npm run browser:ensure`, and renderer invocation does not download missing browsers.

Remotion is source-available under its own proprietary license and is not OSI open-source software. Its current terms allow the Free License for individuals and organizations of up to three people, with separate eligibility conditions; other organizations may require a Company License. Local rendering, commercial use, the ClipForge distribution model, organization headcount, and Remotion's current terms must be reviewed before release. Remotion licensing does not grant third-party media or codec rights. See [Remotion license and pricing](https://www.remotion.dev/pricing), [license FAQ](https://www.remotion.dev/docs/license/faq), [React 19 support](https://www.remotion.dev/docs/react-19), and [terms](https://www.remotion.dev/docs/terms).

### Use SQLite for durable editing-engine records

Batch 1 proposed a future `backend/storage/editing/clipforge.sqlite3` database for projects and editing state. Batch 5 implements only the immediately needed asset metadata catalog at `backend/storage/library/catalog.sqlite3`; project records, saved plans, and durable render history remain unimplemented. Both use Python's standard-library `sqlite3` and add no dependency or database service. The managed clip store remains authoritative for output-file ownership.

Use numbered SQL migration files and a `schema_migrations` table. Apply each migration transactionally, enable foreign-key enforcement, set a bounded busy timeout, and make one backend process the supported writer. Back up the database before migrations; test upgrades against copied databases. Delete a project through an explicit lifecycle operation that removes project-owned rows and render-plan references, but do not delete shared imported assets or managed output files implicitly. Asset removal and output retention must be explicit and preserve current clip-store guarantees. WAL mode may be enabled only after Windows backup/recovery behavior is verified; it is not a prerequisite for the initial schema.

SQLite was preferred over JSON files because projects, style preferences, assets, and render references have relationships and need transactional updates. A JSON sidecar per unrelated record would complicate atomic cross-record changes and lookup. PostgreSQL and external queues are unnecessary for the current single-user local process.

### Separate source media, reusable assets, editing state, and outputs

Keep existing source videos in `backend/storage/media` and existing managed rendered MP4 files in `backend/storage/clips`. Batch 5 implements `backend/storage/library/` with `footage/`, `music/`, `ambience/`, and `sfx/` directories plus its catalog database. Generated graphics are registered Remotion components and are not uploaded as executable assets. Per-job render scratch files stay in the renderer's isolated workspace and are removed after success, failure, or cancellation.

The Batch 5 catalog captures a stable asset ID; category and relative path; type, duration, video dimensions and size; tags/description; provenance; license name; restrictions; and explicit approval. Rights status distinguishes `commercial`, `personal_noncommercial`, `public_domain`, `restricted`, `unverified`, and `prohibited`. Unverified and prohibited assets cannot be approved; restricted assets require a license name and restriction text. Approval remains a user-entered assertion, not a legal verification. Approved status is revoked after a rescan detects file identity changes. Never bundle or import media on the assumption that it is reusable. Generated graphics are registered compositions driven by validated JSON, never executable assets.

### Serialize heavy work and cap renderer resource use

The existing one-slot `media_resource_limiter` remains the central in-process gate for Whisper, current FFmpeg work, and future Remotion render and preview work. Do not run Whisper inference, a final Remotion render, and FFmpeg finalization concurrently by default. Any engine pipeline needing multiple stages should hold the permit for its heavy stages or acquire/release it in an explicit sequential stage plan; it must not bypass the shared gate. The existing worker and queue remain bounded at one active worker plus two admitted waiting jobs.

Proposed initial Remotion limits for implementation and later measurement: one Chromium render tab; 720×1280 at 30 fps for final output; no more than 90 seconds per clip; reuse the existing 512 MiB output cap and 300-second FFmpeg timeout as initial baselines, with independently configurable renderer timeout and output cap. Preview should be a separate low-cost mode capped initially at 360×640, 15 fps, and 10 seconds, with a 256 MiB media-cache budget and one active preview. These are conservative starting values, not measured performance claims; all need representative CPU-only 8 GB Windows validation before tuning. Remotion's browser and native runtime have additional memory overhead beyond the media cache, so process memory must be observed and the render terminated on timeout/cancellation. Never infer a safe whole-process memory ceiling from the cache setting alone.

Renderer process supervision must use a finite timeout and a cooperative cancellation signal followed by terminate/kill escalation and child reaping. The current job manager has no cancellation API; cancellation support is a prerequisite to exposing user cancellation for renderer jobs. On all exits, remove the temporary plan, logs, and partial outputs; publish only complete files through `ClipOutputStore`. Keep subprocess output bounded and sanitized. Resolve paths against configured managed roots and use argument arrays, never a command string assembled from request values.

### Keep model inference local and provide deterministic fallbacks

No general-purpose local language or emotion model is installed or declared today. The existing highlight ranker is deterministic and only uses transcript text/timing; the transcript schema has no speaker identity or emotional-tone fields. Later director work must distinguish observed inputs from inferred ones, use deterministic rules when optional local inference is unavailable, and return a safe registered-style fallback. Do not add a cloud API or model dependency as part of the runtime boundary decision.

## AI Editing Engine implementation — Batch 2

### Use deterministic per-clip rules until local inference is separately selected

Batch 2 implements `POST /editing/direct` and service-level APIs without a model dependency. The director evaluates each interval independently using registered profile weights over only the signals available for that interval. Family fit is the registered prior plus `0.68` times the availability-weighted mean of known profile features and `0.10` times profile coverage, with small explicit interaction bonuses for narrow combinations such as short/high-highlight/expressive clips. Variant fit adds `0.08` times the mean of its registered selection-characteristic matches. Exact score ties follow stable family registration order and then the declared default variant/order. Confidence is `min(0.95, 0.35 + max(0, best_score - runner_up_score))`; it expresses separation between rule scores and is not a probability. Invalid normalized analysis, or no transcript and no optional selection signal, falls back to `minimal_editorial/editorial_classic` at `0.25` confidence.

The first registry contains two variants for each of the six candidate families. Preset names describe editing intent and are not tied to Remotion component names. The registry records stable IDs, descriptions, supported characteristics, tags, selection cues, and default caption/camera/motion/transition/sound/B-roll parameters. This is a small initial catalog; styling and selection characteristics can evolve without putting executable code in an editing plan.

Clip analysis reuses the existing highlight service's transcript segment normalization and caps. It distinguishes observed values, local text/timing heuristics, and unavailable signals. Pace, question density, first-person vocabulary, explanatory vocabulary, and punctuation expressiveness are heuristic only. The existing highlight score and components remain heuristic. Speaker count, emotional tone, and context are not present in the current transcript schema; they remain unavailable unless explicitly supplied by a caller, in which case they are labeled caller-provided. No analyzer claims to infer emotion or speaker identity from the existing data.

`EditingConfiguration` version 1 is the execution-only JSON contract. It validates registered style IDs and their family relationship; aspect ratio; caption animation, highlighting, placement and typography; camera preset/intensity; motion preset/enablement; transition; sound preset/enablement; and B-roll strategy. Pydantic rejects extra fields and invalid values, including arbitrary input/output paths. `EditingDecision` keeps the reasons and analysis beside (not inside) this renderer configuration. The endpoint inherits the existing 32 MiB transcript-analysis body cap and one-slot transcript-analysis permit. It does not render video, access source files, invoke Remotion, or change existing clip/subtitle routes.

## AI Editing Engine implementation — Batch 3

### Keep the Remotion renderer isolated and validate its JSON contract from Python

Batch 3 creates a separate `renderer/` Node package with an exact lockfile, one `ClipForgePodcastVertical` composition, a fixed controlled CLI, and no FastAPI invocation. The pinned set is Remotion `4.0.549` (`remotion`, `@remotion/cli`, `@remotion/bundler`, and `@remotion/renderer`), React/React DOM `19.3.1`, TypeScript `5.8.3`, and Ajv `8.17.1`. The existing frontend dependencies are unchanged. Remotion requires Node 16 or later; the renderer declares Node 20.10 or later to support its JSON import attributes, and this repository environment was Node 24.13. `npm run browser:ensure` provisions Chrome Headless Shell Chromium `158.0.8127.2` (`remotion-v3` build) locally. The fixed renderer checks that exact executable path and fails without attempting a download.

`renderer/src/generated/editing-contract.json` is a generated snapshot of the Batch 2 Pydantic schema, default configuration, and registered family/variant IDs. `npm run contract:refresh` regenerates it; `npm test` compares it to Python source and fails on drift. Runtime validation uses that schema and registry snapshot. JSON plans contain only schema version, configuration, clip timing, frame rate, and bounded caption cues. Media/config/output paths arrive only as controlled CLI arguments, are relative to dedicated renderer workspace folders, and are checked against symlink/traversal escape. The worker gets a private generated JSON payload; no code is accepted or executed from the plan.

The Batch 3 foundation implements 9:16 at 720×1280, 24/30/60 fps, and 0.1–90 second clip duration. It preserves input audio and shares composition components for caption animation/keyword emphasis, position and typography presets, subtle camera movement, transitions, and simple registered motion overlays. Batch 5 later adds B-roll, registered graphic fallback, local asset indexing, and backend audio mixing. Lightweight preview remains unimplemented. Rendering uses one Remotion tab, a 128 MiB OffthreadVideo cache, a 300-second timeout, and a 512 MiB output cap. Batch 4 adds FastAPI job management, shared media-permit coordination, cancellation supervision, validated handoff, and managed-output registration while retaining the CLI's renderer-local lock.

The Remotion browser was fetched from Remotion's official distribution host during setup; it is not checked into Git. Remotion is proprietary source-available software, not OSI open source. Its current published terms say eligible individuals and teams/organizations up to three people can qualify for its Free License, subject to terms and listed exceptions; the current Company License includes a paid Automators option for some automated video products. ClipForge distribution ownership, total involved-party headcount, and eligibility have not been determined, so release/license approval remains open. No claim that every deployment is free is made. Remotion's license does not license footage, music, fonts, or other assets.

## AI Editing Engine implementation — Batch 4

### Integrate Remotion through the existing bounded manager and shared media permit

Batch 4 adds `POST /jobs/editing`, `GET /jobs/{job_id}/output`, and `POST /jobs/{job_id}/cancel`. The submit payload accepts a `ClipOutputStore`-owned MP4 filename, source-relative start and duration (0.1–90 seconds), 24/30/60 fps, the existing strict `EditingConfiguration` version 1, and at most 200 bounded timed caption cues. Only 9:16 is accepted because that is the current registered Remotion composition. No filesystem path, executable, command option, or renderer internals are supplied by a caller. The 1 MiB request cap and route-specific validation handler keep malformed request values, including caption text, out of error responses.

`editing_render_service.py` invokes only the fixed `renderer/dist/src/cli.js` through the resolved local Node binary. It uses subprocess argument arrays with `shell=False`, an explicit renderer-root cwd, a reduced environment, generated per-job folder names under the renderer's managed roots, and Batch 3's JSON plan contract. Source clips are opened and identity-checked through `ClipOutputStore`, then hard-linked into the renderer workspace where supported; cross-device fallback copies through filesystem I/O without buffering the complete video in Python. The backend validates the CLI's bounded JSON response and probes the output before atomically linking it into a reserved `ClipOutputStore` target and recording file identity.

The existing `InProcessJobManager` remains the sole job queue/history owner. A backward-compatible controlled-job interface adds stage reporting, cancellation events, immutable terminal states, and a commit boundary after which cancellation is rejected. Existing jobs continue to use `submit`/`submit_reserved` unchanged. Queued editing cancellation marks the job cancelled before it runs. Running cancellation is polled while waiting on the shared semaphore and during subprocess supervision. The semaphore wait is a timed blocking wait on the existing manager worker thread, so it does not block FastAPI's event loop or create a second limiter. Shutdown signals active cancellable jobs; POSIX uses process groups with TERM/KILL escalation and Windows uses `taskkill /T /F` with direct-process fallback.

The backend timeout is 330 seconds around Remotion's internal 300-second timeout. Protocol stdout is capped at 64 KiB and stderr retention at 8 KiB; both streams are drained concurrently, but their raw contents are not logged or returned. The renderer's 512 MiB cap and the existing configurable FFmpeg output cap (`CLIPFORGE_MAX_RENDER_SIZE_MB`) are applied to final files. This does not enforce a total process-memory ceiling. Chromium/Node memory, CPU-only render speed, and total disk space remain unbounded by OS controls and need target-machine measurement. Preview rendering is not included.

Outputs are published only through `ClipOutputStore`; generated input, plan, and renderer output folders are cleaned per job, while registered clip files remain in managed output storage. A registration failure is surfaced as a stable sanitized job error and follows existing identity-aware rollback; the store may leave an unmanaged orphan on Windows when conditional removal cannot be proven safe. Job states remain process-local, are not durable across backend restart, and are not shared by multiple backend processes. No idempotency store exists, so retry deduplication is not provided. Existing quick-clip and subtitle routes are unchanged.

No dependency was added. Runtime use requires the separately installed/pinned Batch 3 renderer dependencies and locally provisioned browser. Remotion is proprietary source-available; Batch 4 does not resolve ClipForge's license eligibility or authorize all commercial, redistribution, or automated-use cases.

## AI Editing Engine implementation — Batch 5

### Keep local rights-described assets and rendering plans bounded

The local catalog is Python-standard-library SQLite at `backend/storage/library/catalog.sqlite3`, separate from the future project database. The API exposes only `GET /library/assets`, `POST /library/scan`, and `POST /library/metadata`; clients never supply local paths. Users copy files into category directories and explicitly record provenance, license state, restrictions, and approval. Scanning accepts only supported category formats, rejects symlinks and outside-root references, probes each file with FFprobe under a five-second timeout, and caps a request at 100 candidates, the catalog at 2,000 assets, each media file at 512 MiB, duration at two hours, and video dimensions at 16,384 pixels. Modified file identity resets approval to `unverified`. API output includes relative paths only.

B-roll planning uses supplied caption text and timing, approved asset tags/descriptions, caller preference tags, and registered style tags. Token overlap is a relevance heuristic, not visual understanding. At most two unique footage assets may be placed at distinct transcript intervals. When suitable approved footage is absent or insufficient, the renderer draws registered keyword/topic cards, a transcript-sourced timeline graphic, or an abstract shape treatment; no facts, quotations, or statistics are generated. The picture-in-picture footage window is bounded and remains under the subtitle layer.

The sound plan supports one compatible music bed, optional compatible ambience, and one transition-tagged effect for a configured non-cut transition. Music and ambience loop only to the output duration and fade; the opening transition effect starts at the matching boundary. After Remotion renders the image and source audio, the backend invokes FFmpeg with an argument array to apply bounded gains, duck music/ambience under source speech through `sidechaincompress`, mix layers, limit peaks, and stop at the planned duration. The output remains subject to the existing cap, cancellation supervision, shared single media permit, workspace cleanup, and managed clip registration. Selected staged assets share a 512 MiB per-job limit; FFmpeg mixing has a 60-second timeout.

Rights metadata is declared by the user and is not verified against an issuer. B-roll relevance is text/tag overlap only. No local visual embedding model, audio speech detector, arbitrary renderer code, generative media service, dashboard, project persistence, or preview is introduced. Synthetic tests validate the renderer visual layers and FFmpeg audio mixing; they do not establish target-machine performance. One backend process remains the supported writer.

## AI Editing Engine implementation — Batch 6

Batch 6 extends the existing React dashboard and adds only narrow validated API capabilities, with no project database. The Studio's selection context is the current browser session's upload, transcription, and highlight list. Style decisions come from `POST /editing/direct`; alternatives come from `GET /editing/styles` and are limited to registry-produced validated configurations. Per-clip overrides remain in browser memory and can be restored to the Director's original decision. Rendering uses `POST /jobs/editing` with an existing managed clip filename and the selected validated configuration, preserving the backend's allowlist and existing media permit.

Uploaded source playback uses `GET /media/{filename}/preview`, which validates a workspace upload identity and streams byte ranges without exposing a path. Timestamped transcript segments seek the source player; untimed segments do not fabricate seek positions. Source playback contains original media only. Completed rendered output playback uses the existing managed clip preview route and output identity checks; no render is launched for preview. `POST /editing/plan` inspects actual B-roll and sound-design plans using the canonical planners and existing media permit; the plan is also captured in editing-job metadata for output review. The plan is read-only and exposes relative asset paths only. Asset curation uses existing list/scan/metadata operations, and rights data remains user-declared. Durable job history and general project persistence remain unavailable.

The Studio shares existing Overview job state, status polling, cancellation, and managed output refresh. Frontend component/API tests and backend contract tests cover the new workflows. Renderer and target-machine performance remain subject to existing Batch 7 measurement work; no Batch 7 scope is marked complete here.

## AI Editing Engine verification — Batch 7 (incomplete)

A real synthetic FastAPI-to-Remotion test now covers upload, highlight generation from supplied synthetic transcript data, Director selection, a registered configuration alternative, plan inspection, cancellation during an active render, renderer lock/workspace cleanup, a subsequent successful render, and byte-range preview/download access through managed output routes. Generated footage, music, ambience, and transition SFX are indexed and approved in a temporary library; the completed render plan includes all three sound layers plus a footage placement and registered motion graphic. A Windows integration run found two concrete defects: force termination could strand the renderer lock and worker directory, and the CLI's output reference used Windows separators that failed backend validation. Cancellation now uses a managed marker plus Remotion's cancellation signal with bounded forced-process fallback, and the renderer emits slash-normalized references. The real Windows integration test verifies a later job succeeds after cancellation.

Two 3-second full-layer synthetic runs took 47.61 and 52.58 seconds from editing-job submission to completion; the sampled run's cancellation took 17.75 seconds to reach terminal cleanup. Its completed output was 262,661 bytes, 720×1280 at 24 fps, 3.0 seconds, with source audio, one footage placement, one motion graphic, and music/ambience/SFX. Sampling newly started Python, Node, Chrome, and FFmpeg process working sets at 500 ms intervals reported an 831.3 MiB peak, five-process peak, and 10.16 aggregate CPU seconds. This is a small synthetic development-environment sample, not a system-wide maximum or target-laptop guarantee. No concurrency was increased and no memory cap is implied.

The environment denied hardware queries, so its physical memory and CPU could not be confirmed. The 20-second and 90-second benchmark cases have not been run. Use `backend/scripts/benchmark_editing.ps1 -DurationSeconds 3`, `20`, or `90` to generate isolated synthetic media and sample spawned process resources. Keep Batch 7 open until the representative duration cases and the specified 8 GB CPU-only Windows target have been measured and any justified optimization is completed.

## YouTube workflow integration

Source URLs are validated and may be used for official Data API metadata lookup only. The submitted URL is never fetched and no undocumented downloader is used. YouTube Data API video metadata, caption tracks, authorized caption downloads, and source media files are distinct. Since the documented Data API does not provide general downloadable source video media, every URL intake result reports source acquisition as unsupported and directs the user to the existing local media upload. A future source adapter may only be enabled for a documented and permitted provider.

Channel uploads use the official OAuth 2.0 web-server authorization-code flow, state plus PKCE, and only `youtube.upload`. OAuth client credentials are supplied by backend environment variables; Windows tokens are DPAPI-protected for the current user. The existing managed output identity checks and bounded in-process job manager are reused. Resumable transfer uses 8 MiB chunks, user-confirmed metadata, private-by-default visibility, and process-local idempotency. YouTube acceptance is not represented as completed platform processing or public availability. Upload jobs/session URLs do not survive a backend process restart; retry and cancellation scope is limited to the current process and active transfer.

No general source downloader, cloud processing, token database, or separate job queue is added. Cross-platform encrypted token storage, durable resumable-session recovery, project-owned OAuth verification/consent compliance, and an authorized YouTube account end-to-end test remain limitations/open operational requirements.

## Known gaps (not decisions to preserve)

- Generic clip and subtitle jobs still lack cancellation and detailed stages. Editing render cancellation/stages, job history, and media limits are process-local and are lost or independently duplicated across backend restarts/processes.
- Output locking and retention coordination are process-local; run one backend process for consistent application-managed operations. Retention remains disabled unless explicitly configured. External filesystem mutation is unsupported, and sidecars do not defend against a malicious same-user process.
- Loss or corruption of the ownership key makes existing signed outputs unavailable through output APIs until the original key is restored. The application will not silently replace it when sidecars are present.
- The current default language is Indonesian (`id`) and model default is `small`; configurability and performance tuning remain planned work.

## Open

- Measured model and FFmpeg resource settings for representative target-machine hardware.
- ClipForge's applicable Remotion license category and distribution eligibility, including involved-party size and whether current use remains within Free License terms.
- Browser upgrade policy and verification cadence for a future pinned Remotion package update.
- The desired Windows installation experience for Node, the renderer build, and Remotion's provisioned browser.
- Whether to enable SQLite WAL after validating backup and recovery on Windows.
- The identity/evidence workflow for verifying an asset's license and whether restricted assets may be kept in the library for manual-only use.
