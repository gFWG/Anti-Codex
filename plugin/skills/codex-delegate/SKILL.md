---
name: codex-delegate
description: Use for authorized delegation to local Codex, continuing a Codex thread, or viewing and managing this Antigravity chat's Worker queue.
---

# Codex Worker

Antigravity supplies the chat identity for all Worker tools.

## Submit or resume

Call `codex_run` with the deliverable, relevant paths, constraints and verification in `prompt`, an existing absolute `cwd`, and a short `title`. Use the project root for related edits so writers share a lock. Reviews use the default read-only sandbox. Set `sandbox="workspace-write"` only for authorized edits. Worker turns deny elevation.

Omit `model` and `effort` for the chat defaults on new threads. To continue a finished turn, pass its native `thread_id`, working directory and intended sandbox. Omitted model and effort then follow the thread. After a restart, resume an interrupted edit only when requested. Job IDs, queues and chat settings are in memory.

## Follow the job

- Use the returned Job ID with `codex_result`. Set `wait_sec` to wait up to 60 seconds per read. The chat's runtime limit starts at dispatch and is initially 24 hours. Set `timeout_sec` to override it for one job. A quiet, responsive job can keep running. Retry interrupted reads with the same Job ID.
- If a submission reply is lost, check `codex_list` before taking further action. If the outcome is unconfirmed, inspect the original thread and workspace before deciding with the user whether to continue. Check the output, error and reported changes even when the turn completes.
- Use `codex_steer` for a running turn and `codex_cancel` for a queued or active job.
- Use `codex_list` for a queue summary. Its optional `concurrency` sets the chat limit (1–8, default 2). Open `codex_monitor` when the user asks to see the queue. The panel also supports conversation history, model refresh and chat settings.
