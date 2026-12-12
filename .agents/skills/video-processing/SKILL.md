---
name: video-processing
description: Change or review ClipForge AI's FFmpeg and FFprobe media processing services.
---

# Video processing

Use this skill for `backend/app/services/video_service.py` and video metadata or rendering API changes.

## Workflow

1. Read the service and calling route first. Confirm the actual FFmpeg arguments and current output behavior.
2. Keep processing local through FFmpeg/FFprobe. Do not add paid media APIs or unnecessary infrastructure.
3. Build subprocess argument lists; do not form shell command strings from client input.
4. Validate clip start, duration, media duration, and output destination. Treat client-provided local paths as a security boundary to resolve explicitly.
5. Use bounded subprocess execution and clear failure handling for new or changed work. Avoid buffering unbounded output or leaving partial files after failure.
6. Prefer CPU-friendly encoding settings and predictable output dimensions. Verify any performance claims on representative hardware.
7. Keep the API and docs aligned with implemented behavior; center crop is not subject tracking.

## Review checklist

- Are FFmpeg and FFprobe availability and errors handled clearly?
- Are time bounds, codecs, pixel format, audio, and vertical crop behavior intentional?
- Can jobs exceed practical CPU/RAM limits or block for an unbounded time?
- Are generated outputs named safely and handled after failures?
