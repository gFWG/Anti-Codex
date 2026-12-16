---
name: codex-delegate
description: Use when the user asks to delegate work to local Codex, continue a Codex thread, or manage this chat's Codex Worker jobs and settings.
---

# Codex Worker

## Submit or resume

Call `codex_run` with an existing absolute `cwd`, a short title, and a prompt covering the deliverable, constraints and verification. Use the project root for related edits. Reviews use the default read-only sandbox. Select `workspace-write` for authorized edits. For short single tasks, pass `wait_sec` (up to `120`) to wait synchronously; if it does not finish in time, `codex_run` returns the running job details without cancelling it. For parallel tasks, submit each with `wait_sec=0` and wait via `codex_result(job_ids=[...], wait_sec=120)`.

`effort` accepts any reasoning effort string reported by `codex_models` (such as `"persistent"`). Omit model and effort to use chat defaults on new threads. To continue a thread, pass its native `thread_id`, working directory and intended sandbox. Omitted model and effort then follow the thread, and the actual thread `model` and `effort` are backfilled onto the job. Chat settings and the recent 32 job indices per chat persist in `PLUGIN_DATA`; after a Worker restart, previously active jobs appear in `codex_list` as `interrupted` with their `thread_id` and are never auto-retried. Inspect the thread and workspace before resuming interrupted edits.

## Follow the job

- Read `codex_result` using `job_id` (single task) or `job_ids` (first-completed batch wait, returning `ready` details and `pending` summaries). `wait_sec` supports up to `120` seconds. Use `include_events=true` for recent activity. On single `job_id` queries, set `include_diff=true` to retrieve the bounded native unified diff and `include_commands=true` to inspect executed commands and exit codes. Check `has_shell_commands` when verifying edits: shell commands can write files outside native `fileChange` events, so inspect workspace status if needed.
- Inspect `health`, `activity`, and `last_activity_age_sec` before deciding whether to wait, sleep, steer, or cancel. Do not interrupt healthy active jobs (`health == "normal"` and `last_activity_age_sec < 60`). For multi-minute tasks (> 5 minutes), avoid repeated polling loops—prefer Antigravity's native `schedule` timer (when available) to sleep cleanly until the next check while pointing the user to the side panel.
- If submission loses its reply, check `codex_list` before resubmitting. If execution remains unconfirmed, inspect the thread and workspace before continuing.
- Use `codex_steer` to update a running turn. If confirmation is delayed, check its activity before sending another instruction. Use `codex_cancel` for queued or running work.
- Open `codex_monitor` when the user wants the side panel. `codex_list` is read-only. Use `codex_settings` to read or partially update chat defaults (`model`, `effort`, `concurrency`, `default_timeout_sec`; omit fields to keep current values, or pass `null` for `model`/`effort` to delegate to Codex), and `codex_models` for the model catalog.
