---
name: backend-development
description: Implement and review ClipForge AI's FastAPI routes, request models, and service integration.
---

# Backend development

Use this skill for changes to `backend/app/main.py` or backend API behavior.

## Workflow

1. Read the current route and the service it calls before editing. Check `git status` and preserve unrelated work.
2. Keep HTTP concerns in the FastAPI layer and media/transcription operations in `backend/app/services/` unless a small change clearly fits better elsewhere.
3. Validate request values with Pydantic fields and explicit path/media checks. Do not assume arbitrary local paths are safe; follow the project's workspace/import policy when one is implemented.
4. Keep expensive synchronous work and its error behavior clear. Do not add a queue, Redis, Celery, or external API for routine local processing.
5. If imports or runtime packages change, update the declared dependency source in the same approved implementation batch. Never infer dependencies from the ignored virtual environment alone.
6. Update API documentation only to match code that has actually been implemented.

## Review checklist

- Are status codes and client-facing errors appropriate and free of accidental sensitive details?
- Are duration, path, and output constraints explicit?
- Could the change make CPU/RAM use unbounded on an 8 GB CPU-only machine?
- Does it preserve existing route behavior unless a change is intentional?
- Report exactly which checks were run; do not claim unrun tests.
