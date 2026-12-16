---
name: codex-delegate
description: Use when the user asks to delegate work to local Codex, continue a Codex thread, or manage this chat's Codex Worker jobs and settings.
---

# Codex Worker

## Submit or resume

Call `codex_run` with an existing absolute `cwd`, a short title, and a prompt covering the deliverable, constraints and verification. Use the project root for related edits. Reviews use the default read-only sandbox. Select `workspace-write` for authorized edits. For short single tasks, pass `wait_sec` (up to `120`) to wait synchronously; if it does not finish in time, `codex_run` returns the running job details without cancelling it. For parallel tasks, submit each with `wait_sec=0` and wait via `codex_result(job_ids=[...], wait_sec=120)`.

Worker launches Codex with `--session-source exec` when supported so regular jobs stay out of Codex desktop history while preserving full `thread_id` resume, `fork_thread_id` branching, crash recovery, and sidebar history. Pass `fork_thread_id` to branch an independent thread from an existing session (compatible with parallel read-only forks; avoid writing simultaneously with the source thread). Set `ephemeral=true` on `codex_run` for throwaway research that does not need persistence or resumption. Optionally pass `output_schema` (a JSON Schema object; include `"additionalProperties": false` in strict schemas) to constrain the final response, and `images` (up to 8 local absolute image paths) for multimodal tasks.

Use `codex_review` for native read-only code review (`target_type`: `"uncommitted_changes"`, `"base_branch"`, `"commit"`, or `"custom"`). `codex_review` defaults to `ephemeral=true` when `thread_id` is omitted; pass `ephemeral=false` if you want to follow up or fork from the review thread later. Native review jobs do not support `codex_steer`.

`effort` accepts any reasoning effort string reported by `codex_models` (such as `"persistent"`). Omit model and effort to use chat defaults on new threads. To continue or fork a thread, pass its native `thread_id` or `fork_thread_id`, working directory and intended sandbox. Omitted model and effort then follow the thread, and the actual thread `model` and `effort` are backfilled onto the job. Chat settings and the recent 32 job indices per chat persist in `PLUGIN_DATA`; after a Worker restart, previously active jobs appear in `codex_list` as `interrupted` with their `thread_id` and are never auto-retried. Inspect the thread and workspace before resuming interrupted edits (ephemeral jobs cannot be resumed).

## Follow the job

- Read `codex_result` using `job_id` (single task) or `job_ids` (first-completed batch wait, returning `ready` details and `pending` summaries). `wait_sec` supports up to `120` seconds. Use `include_events=true` for recent activity. On single `job_id` queries, set `include_diff=true` to retrieve the bounded native unified diff and `include_commands=true` to inspect executed commands and exit codes. Check `has_shell_commands` when verifying edits: shell commands can write files outside native `fileChange` events, so inspect workspace status if needed.
- Inspect `health`, `activity`, and `last_activity_age_sec` before deciding whether to wait, sleep, steer, or cancel. Do not interrupt healthy active jobs (`health == "normal"` and `last_activity_age_sec < 60`). For multi-minute tasks (> 5 minutes), avoid repeated polling loops—prefer Antigravity's native `schedule` timer (when available) to sleep cleanly until the next check while pointing the user to the side panel.
- If submission loses its reply, check `codex_list` before resubmitting. If execution remains unconfirmed, inspect the thread and workspace before continuing.
- Use `codex_steer` to update a running turn. If confirmation is delayed, check its activity before sending another instruction. Use `codex_cancel` for queued or running work.
- Open `codex_monitor` when the user wants the side panel. `codex_list` is read-only. Use `codex_settings` to read or partially update chat defaults (`model`, `effort`, `concurrency`, `default_timeout_sec`; omit fields to keep current values, or pass `null` for `model`/`effort` to delegate to Codex), and `codex_models` for the model catalog.
