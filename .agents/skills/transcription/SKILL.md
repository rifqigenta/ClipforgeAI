---
name: transcription
description: Work on local Faster Whisper model setup, transcription parameters, and transcript output.
---

# Transcription

Use this skill for `backend/app/services/transcription_service.py` and transcription API changes.

## Workflow

1. Inspect both the service and `/video/transcribe` request/response behavior before editing.
2. Keep inference local. Preserve CPU-only operation unless an explicit project decision changes the target hardware.
3. Treat the current setup as CPU `int8`, lazy model initialization, model default `small`, language default `id`, beam size 5, VAD, and word timestamps. Verify actual code before describing or changing any setting.
4. Keep model selection and CPU thread use understandable and configurable where the task requires it. Consider the combined memory and CPU load of concurrent requests on an 8 GB machine.
5. Declare every new package in the dependency file; the inspected environment's `faster-whisper` version is 1.2.1, but do not assume it is declared.
6. Preserve the response shape or document deliberate compatibility changes. Handle missing media and inference errors at the API boundary without returning irrelevant internal details.

## Review checklist

- Is model initialization still safe under concurrent first requests?
- Are inference workload and thread defaults suitable for CPU-only use?
- Do segment and word timestamps retain their documented shape and units?
- Are language/model assumptions explicit?
- Distinguish measured performance from expectations; do not invent benchmark results.
