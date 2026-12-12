# ClipForge AI coding instructions

## Project goals

- Keep ClipForge AI local-first, free to run, and practical on a Windows machine with about 8 GB RAM and no dedicated GPU.
- Prefer small, understandable changes and the existing FastAPI backend.
- Do not add Redis, Kafka, Celery, paid APIs, cloud services, or other infrastructure without an explicit project decision.
- Keep documentation clear about what is implemented today versus planned.

## Before changing code

- Read the relevant implementation and documentation first. Treat the Python source as the authority for current behavior.
- Check `git status` and preserve existing user changes.
- Do not claim an endpoint, dependency, test result, or feature exists unless the repository verifies it.
- Do not change application behavior as part of documentation-only work.

## Implementation guidance

- Preserve the FastAPI app in `backend/app/main.py` and the service boundaries in `backend/app/services/` unless a reviewed change calls for a refactor.
- Keep CPU use and memory predictable. Make expensive work configurable or bounded where practical; avoid defaulting to unbounded parallel processing.
- Use local processing and local storage by default. Do not send media to external services.
- Only process media the user owns or has permission to use. Respect copyright and applicable platform terms, especially when importing or uploading content.
- Keep request validation and error handling explicit. Avoid exposing arbitrary host filesystem access as the product workflow.
- Keep dependencies minimal and declared. Do not install packages unless specifically requested; update dependency files only as part of an approved implementation batch.

## Documentation and skills

- `docs/ARCHITECTURE.md` records implemented architecture only.
- `docs/ROADMAP.md` records planned work and must not describe plans as implemented.
- `docs/DECISIONS.md` records settled choices and their reasons; mark open questions as open.
- Follow the focused, actionable instructions in `.agents/skills/` when the task matches a skill. Skills supplement these repository instructions and should not copy this file.

## Verification

- After implementation changes, run relevant, focused tests when tests are available and safe to run.
- Do not run tests that download models, access external services, or process user media without explicit approval.
- For documentation-only changes, use lightweight documentation checks such as inspecting paths, headings, links, and Git diffs without importing application code or installing dependencies.
- Report checks run and any limitations accurately. Do not commit unless explicitly asked.
