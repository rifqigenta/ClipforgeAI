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

## Known gaps (not decisions to preserve)

- Jobs and media-intensive work are bounded within one process. Jobs still lack cancellation and progress reporting, and multiple application processes would each have their own limits.
- Output locking and retention coordination are process-local; run one backend process for consistent application-managed operations. Retention remains disabled unless explicitly configured. External filesystem mutation is unsupported, and sidecars do not defend against a malicious same-user process.
- Loss or corruption of the ownership key makes existing signed outputs unavailable through output APIs until the original key is restored. The application will not silently replace it when sidecars are present.
- The current default language is Indonesian (`id`) and model default is `small`; configurability and performance tuning remain planned work.

## Open

- Whether media is selected through a bounded folder or copied into an application-managed workspace.
- Measured model and FFmpeg resource settings for representative target-machine hardware.
