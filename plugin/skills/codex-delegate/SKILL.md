---
name: codex-delegate
description: Use when the user asks to delegate work to local Codex, continue a Codex thread, or manage this chat's Codex Worker jobs and settings.
---

# Codex Worker

## Submit or resume

Call `codex_run` with an existing absolute `cwd`, a short title, and a prompt covering the deliverable, constraints and verification. Use the project root for related edits. Reviews use the default read-only sandbox. Select `workspace-write` for authorized edits.

`effort` accepts any reasoning effort string reported by `codex_models` (such as `"persistent"`). Omit model and effort to use chat defaults on new threads. To continue a thread, pass its native `thread_id`, working directory and intended sandbox. Omitted model and effort then follow the thread, and the actual thread `model` and `effort` are backfilled onto the job. After a Worker restart, the queue and chat settings are cleared. Resume interrupted edits only when requested.

## Follow the job

- Read `codex_result` using the returned Job ID. Use `wait_sec` when awaiting completion and `include_events` for recent activity. Set `include_diff=true` to retrieve the bounded native unified diff and `include_commands=true` to inspect executed commands and exit codes. Check `has_shell_commands` when verifying edits: shell commands can write files outside native `fileChange` events, so inspect workspace status if needed. Retry interrupted reads with the same ID. Inspect output, errors, diffs and reported file changes before reporting completion.
- If submission loses its reply, check `codex_list` before resubmitting. If execution remains unconfirmed, inspect the thread and workspace before continuing.
- Use `codex_steer` to update a running turn. If confirmation is delayed, check its activity before sending another instruction. Use `codex_cancel` for queued or running work.
- Open `codex_monitor` when the user wants the side panel. Use `codex_settings` to read or partially update chat defaults (`model`, `effort`, `concurrency`, `default_timeout_sec`; omit fields to keep current values, or pass `null` for `model`/`effort` to delegate to Codex), and `codex_models` for the model catalog.
