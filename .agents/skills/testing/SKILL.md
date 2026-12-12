---
name: testing
description: Plan and run focused checks for ClipForge AI without overstating coverage or results.
---

# Testing

Use this skill when the user asks to test or verify an implementation, or when a change request explicitly includes verification.

## Workflow

1. Inspect existing test files and project configuration before choosing a command. Do not assume a test framework is installed or a test suite exists.
2. Select focused checks matching the changed behavior: request validation and response behavior for routes; mocked subprocess success/failure and argument construction for video services; mocked model initialization and transcript formatting for transcription.
3. Keep checks local and avoid downloading models, making network calls, or processing user media unless specifically requested.
4. Do not install dependencies as part of testing unless separately authorized. If required tooling is unavailable, report the limitation instead of silently installing it.
5. Distinguish static/documentation checks from executable tests. State commands and outcomes accurately, including failures and skipped checks.
6. Never alter production behavior merely to make a check pass; preserve existing user changes and inspect the diff after edits.

## Useful coverage targets

- API boundaries: invalid clip durations, missing paths, and error mapping.
- Video service: argument lists, vertical and nonvertical paths, subprocess failures, timeout/partial-output handling when implemented.
- Transcription: lazy single model initialization, parameter selection, and segment/word serialization.
- Resource controls: ensure configured limits are respected without requiring a GPU or external service.
