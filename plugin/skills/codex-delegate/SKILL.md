---
name: codex-delegate
description: Delegate a coding, editing, or review task to a local Codex worker, continue a Codex thread, or show and control this Antigravity chat's task queue. Use when the user asks to use Codex or has authorized background delegation.
---

# Codex Worker

Use the tools from the **Codex Worker** plugin. Antigravity supplies the chat identity. Jobs can keep running while you work on other parts of the user's request.

## Submit a task

1. Choose an independent piece of work with a checkable deliverable. Give Codex the relevant paths, requirements, constraints and verification steps. Use the user's actual absolute working directory, including for projects without Git.
2. Call `codex_run` with `prompt`, `cwd` and a short informative `title`. Leave `model` and `effort` unset to use Codex defaults unless the user asks for a specific setting. Use the default read-only sandbox for analysis and reviews. Set `sandbox="workspace-write"` only for edits the user authorized. Worker turns deny elevation.
3. Record the returned Job ID. Per-chat concurrency defaults to two; call `codex_list(concurrency=...)` to change it from one to four. For edit jobs use the project root as cwd so related writers share a lock. Keep independent reviewers read-only.

## Follow work to completion

- Use `codex_list` for compact status. Use `codex_result(job_id=..., wait_sec=...)` to wait up to 60 seconds at a time. Read the final output, error and reported file changes. Set `include_events=true` when recent tool events help explain a failure.
- Use `codex_steer` to add an instruction to a running Turn. Use `codex_cancel` to stop a queued or active job. For follow-up work after a Turn ends, submit a new Job with its native `thread_id`, cwd and intended sandbox. A completed Turn can report that its task failed; inspect the answer and verify requested changes.
- Call `codex_monitor` when the user asks to see the queue. The panel polls independently and can cancel tasks, adjust concurrency, show results and copy native session IDs.
- After a restart use a known native Thread ID to continue intentionally. The queue and its Job IDs are in-memory. Do not automatically replay an interrupted edit.
