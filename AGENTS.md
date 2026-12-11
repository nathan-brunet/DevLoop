# DevLoop conventions

- Keep the project dependency-free: use only Python's standard library unless the scope changes explicitly.
- Use typed public APIs and immutable dataclasses for data exchanged between modules.
- Invoke Codex through `CodexClient`; never assemble a shell command or interpolate a prompt into one.
- On Windows, the default executable is `codex.cmd`. Pass prompts through standard input using the `-` marker.
- Every Codex run must be isolated in `runs/<unique-id>/` and retain prompt, JSONL events, stderr, final response, and metadata. Never record environment variables, credentials, or tokens.
- Default to the least permissive sandbox that fulfills the task. Do not use `danger-full-access` unless a future, explicit requirement authorizes it.
- Tests must mock subprocess execution. Do not make nested real Codex calls in automated tests.
- Keep user-facing documentation in French unless a task requests another language.
- The Developer Agent must receive an explicit, clean Git target distinct from this repository; keep its run logs outside that target.
- The Reviewer Agent may inspect a dirty Git target distinct from this repository; it always uses read-only sandboxing and keeps its run logs outside that target.
- Local TestRunner execution is explicitly opt-in and is not a system sandbox; use it only with trusted or experimental projects. Its reports are DevLoop-generated evidence, never agent-supplied evidence.
- Orchestrated runs require a clean initial target and use an advisory DevLoop lock. External concurrent changes remain detectable, not preventable; never clean, reset, stash, or commit the target automatically.
- Repair mode protects the original task and the target's pre-existing `tests/` tree during corrections; a violation stops the workflow without undoing target changes.
- Reviewer acceptance criteria are identified by generated `AC-###` IDs; validation must reject unknown, duplicate, or missing IDs while retaining invalid-review audit evidence.
- Protected paths take precedence over generic test-improvement instructions. Generated artifacts remain integrity-visible; never automatically delete user or generated files.
- Worktree runs use a dedicated `devloop/<run-id>` branch under DevLoop-managed `workspaces/`; never remove, force-update, merge, or push these workspaces automatically.
- Checkpoints are orchestrator-only commits for approved worktrees. Disable hooks and commit signing for deterministic checkpoints, never invent Git identity, and never stage ignored, sensitive, or agent-declared paths blindly.
- Resume is worktree-only and must validate the durable state, task, protected files, branch, HEAD and project fingerprint before any action. Never resume an interrupted Developer operation, recreate a missing worktree, remove a lock, or create a duplicate checkpoint.
