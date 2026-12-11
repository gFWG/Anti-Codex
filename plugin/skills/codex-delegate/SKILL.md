---
name: codex-delegate
description: Use when the user asks to delegate work to local Codex, continue a Codex thread, or manage this chat's Codex Worker jobs and settings.
---

# Codex Worker

## Submit or resume

Call `codex_run` with an existing absolute `cwd`, a short title, and a prompt covering the deliverable, constraints and verification. Use the project root for related edits. Reviews use the default read-only sandbox. Select `workspace-write` for authorized edits.

Omit model and effort to use chat defaults on new threads. To continue a thread, pass its native `thread_id`, working directory and intended sandbox. Omitted model and effort then follow the thread. After a Worker restart, the queue and chat settings are cleared. Resume interrupted edits only when requested.

## Follow the job

- Read `codex_result` using the returned Job ID. Use `wait_sec` when awaiting completion and `include_events` for recent activity. Retry interrupted reads with the same ID. Inspect output, errors and reported file changes before reporting completion.
- If submission loses its reply, check `codex_list` before resubmitting. If execution remains unconfirmed, inspect the thread and workspace before continuing.
- Use `codex_steer` to update a running turn. If confirmation is delayed, check its activity before sending another instruction. Use `codex_cancel` for queued or running work.
- Open `codex_monitor` when the user wants the side panel. Use `codex_settings` to read or replace chat defaults and `codex_models` for the model catalog.
