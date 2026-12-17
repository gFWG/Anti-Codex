---
name: codex-delegate
description: Use when the user asks to delegate work to local Codex, continue a Codex thread, or manage this chat's Codex Worker jobs and settings.
---

# Codex Worker

## Submit or resume

Call `codex_run` with an existing absolute `cwd`, a short `title`, and a `prompt` covering the deliverable, constraints, and verification. Use the project root for related edits. Tasks follow the chat `default_sandbox` (initially `"read-only"`) when `sandbox` is omitted; select `"workspace-write"` only for authorized edits. `timeout_sec` (1–86400s) is the job's hard execution limit; `wait_sec` (0–120s) only controls how long this call blocks before returning (timing out returns running details without cancelling). For parallel tasks, submit each with `wait_sec=0` and wait via `codex_result(job_ids=[...], wait_sec=120)`.

Worker launches Codex with `--session-source exec` when supported so regular jobs stay out of Codex desktop history while preserving `thread_id` resume, `fork_thread_id` branching, crash recovery, and sidebar history. Pass `thread_id` to continue an existing session, or `fork_thread_id` to branch an independent thread (mutually exclusive; avoid writing simultaneously with the source thread). Check `resumable` (`bool(thread_id) and not ephemeral`) before resuming or forking. Omit `ephemeral` to use chat `default_ephemeral` (initially `false`) on new/forked threads, or pass `ephemeral=true` for throwaway research that should not persist. Optionally pass `output_schema` (a JSON Schema object; include `"additionalProperties": false` in strict schemas) and `images` (1–8 local absolute image paths).

Use `codex_review` for native read-only code review (`review/start`) with `target_type`:
- `"uncommitted_changes"` (default): no target fields allowed.
- `"base_branch"`: requires `branch`.
- `"commit"`: requires `sha`; optional `commit_title`.
- `"custom"`: requires `instructions`.

`codex_review` follows chat `review_ephemeral` (initially `true`) when `thread_id` and `ephemeral` are omitted so throwaway reviews do not persist; pass `ephemeral=false` (or configure `review_ephemeral=false`) to keep the review thread for follow-up or forking. Native review jobs do not support `codex_steer` and may report `token_usage` as `null`.

`effort` accepts any reasoning effort string reported by `codex_models` (such as `"persistent"`). Omit `model` and `effort` to use chat defaults on new threads (`service_tier` also follows chat settings on new/forked threads); call `codex_settings` to see `effective_model`, `effective_effort`, and `effective_service_tier` (which resolve `null` overrides against local Codex config). When continuing or forking a thread, omitted `model` and `effort` follow the thread and actual values are backfilled onto the job. Chat settings and the recent 32 non-ephemeral job indices per chat persist in `PLUGIN_DATA` (finished ephemeral jobs stay in memory only for the current process and are removed from `state.db` on completion); after a Worker restart, active jobs appear in `codex_list` as `interrupted` with `thread_id` and are never auto-retried. Inspect the thread and workspace before resuming interrupted edits.

## Follow the job

- Read `codex_result` using `job_id` (single task) or `job_ids` (first-completed batch wait returning `ready` details and `pending` summaries). `wait_sec` supports up to `120` seconds. On single `job_id` queries, use `include_events=true` for recent bounded events (`events`, `next_event_index`, and `events_omitted`), `since_event_index` (passing back `next_event_index`) for incremental events, or `tail_events` for the latest N events; set `include_diff=true` for the bounded native unified diff and `include_commands=true` for executed commands (`actions` classifies `"read"`, `"listFiles"`, `"search"`, or `"unknown"`). Check `has_shell_commands` when verifying edits: shell commands can write files outside native `fileChange` events.
- `status`, `health`, and `job_kind` are stable English enums; `activity` and `events[].text` are localized UI display strings. `health` values:
  - `"normal"`: healthy; wait if `last_activity_age_sec < 60` (avoid interrupting).
  - `"retrying"`: transient reconnect or upstream retry in progress; wait for recovery.
  - `"quiet"`: no native events for ≥ 5 minutes while Codex still reports active; inspect sidebar/events before deciding whether to wait or cancel.
  - `"checking"`: probing/reconciling saved turn result after a silent or dropped connection; wait briefly before acting.
- For multi-minute tasks (> 5 minutes), avoid repeated polling loops—prefer Antigravity's native `schedule` timer (when available) to sleep cleanly until the next check while pointing the user to the side panel.
- If submission loses its reply, check `codex_list` before resubmitting. If execution remains unconfirmed, inspect the thread and workspace before continuing.
- Use `codex_steer` to update a running `turn` job (one pending steer at a time; 30s acknowledgement timeout). Use `codex_cancel` with `job_id` (single summary returning `cancelled` and `already_terminal` booleans) or `job_ids` (concurrent batch cancel returning `cancelled` and `already_terminal` lists) for queued or running work.
- Open `codex_monitor` when the user wants the side panel (`aux_pane`) with a summary in `content` and queue snapshot in `structuredContent`. `codex_list` is read-only and supports optional `statuses`, `job_kind`, `order` (`"asc"`/`"desc"`), `offset`, and `limit` filtering/slicing. Use `codex_models` (`refresh=true` live, `refresh=false` cache; inspect `cached` boolean) for available models and reasoning efforts.
