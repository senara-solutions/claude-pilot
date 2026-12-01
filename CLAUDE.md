# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**claude-pilot** is a Python CLI that wraps Claude Code using `claude-agent-sdk` (PyPI). It runs Claude Code headlessly and intercepts tool permission requests and questions via the SDK's `can_use_tool` callback, forwarding them to an external agent (e.g. `mika --agent mika-dev ask`) for automated decision-making.

This is a port of the archived TypeScript implementation at `senara-solutions/claude-pilot-ts`. The port was motivated by reproducible Node ESM loader failures (see `senara-solutions/mika-platform#31`). All external contracts are preserved: CLI flags, relay protocol, `.claude/claude-pilot.json` shape, and stdout `ResultJson`.

## Commands

```bash
uv sync --all-extras       # Install dev dependencies
uv run pytest              # Run tests
uv run ruff check          # Lint
uv run mypy src            # Type check
uv tool install --force .  # Install the claude-pilot binary on PATH
```

## Architecture

```
src/claude_pilot/cli.py          → Entry point: argparse, config loading, signal handling, asyncio.run
src/claude_pilot/agent.py        → ClaudeSDKClient wrapper, message streaming, ResultJson emission
src/claude_pilot/permissions.py  → can_use_tool: tier1 short-circuit, relay, retry, interactive fallback
src/claude_pilot/tier1.py        → Auto-approval filter: deny-list, safe command patterns, path safety
src/claude_pilot/transport.py    → asyncio.create_subprocess_exec transport with Pydantic validation
src/claude_pilot/guardrails.py   → Stall / empty / idle-timeout detection with pausable idle timer
src/claude_pilot/inbox_writer.py → mika#1189 side-channel handoff to mika-gateway orchestrator inbox
src/claude_pilot/transcript_writer.py → cpp#165 side-channel JSONL transcript into $ANTHROPIC_LOG_FILE (read by mika)
src/claude_pilot/ui.py           → Stderr log renderer (ANSI colors)
src/claude_pilot/types.py        → Pydantic models: PilotConfig, PilotEvent, PilotResponse, ResultJson
src/claude_pilot/logger.py       → File + stderr sink with ANSI stripping
src/claude_pilot/ipython/        → Optional %claude / %%claude IPython magics ([ipython] extra, cpp#81)
```

**Flow:** CLI → `ClaudeSDKClient(options={can_use_tool})` → on tool permission needed → format `PilotEvent` → invoke external command via `asyncio.create_subprocess_exec` (stdin JSON) → validate response with Pydantic → map to SDK `PermissionResultAllow`/`Deny` → return to SDK.

**Key design decisions:**

- External agent is a **black box** — claude-pilot sends events and waits. If the agent escalates internally (e.g. asks a human via Telegram), it just takes longer to respond.
- Response contract is minimal: `{"action": "allow"}`, `{"action": "deny"}`, `{"action": "answer", "answers": {...}}`.
- Malformed JSON triggers one retry with error feedback, then falls back to interactive user prompt.
- Non-interactive mode (no TTY) auto-denies on failure.
- `asyncio.create_subprocess_exec` (not shell) prevents injection.
- Sensitive env vars (`KEY`, `SECRET`, `TOKEN`, `AUTH`, `PRIVATE`, `DATABASE_URL`, `DSN`, etc.) are scrubbed before spawning the relay subprocess.
- **Session guardrails** detect degenerate loops (stall, empty responses, idle) and terminate cleanly with structured `ResultJson` output. SDK-native `max_turns` and `max_budget_usd` (cpp#197) are passed through to the SDK; the dollar cap is enforced by the CLI against its own cost ledger, with no application-level cost guard behind it. Idle timer pauses during `can_use_tool` to avoid false positives from slow relay agents.
- **Pipeline slash commands bypass relay approval.** The `Skill` tool invocations for `/mika`, `/ce:*`, `/compound-engineering:resolve_todo_parallel`, and `/mika-doc-audit` are auto-approved at Tier 1. These are the agent's own orchestration steps — routing them through the relay exposes them to LLM-driven denials that rationalize fabricated rejections. The allow-list is in `TIER1_SAFE_SKILLS` in `src/claude_pilot/tier1.py`.
- **Relay payload prefix.** Events are written to relay stdin as `[claude-pilot] <PilotEvent JSON>`. The prefix is load-bearing — LLM-backed relay agents key on it to distinguish claude-pilot events from user prose and webhook notifications.
- **System prompt is preset+append, never a plain string (mika#1409).** `agent.py` sets `ClaudeAgentOptions.system_prompt` to a `SystemPromptPreset` — `{"type": "preset", "preset": "claude_code", "append": DENIED_BASH_PATTERNS_HINT}`. The preset+append shape is load-bearing: a plain-string `system_prompt` would REPLACE the Claude Code preset and break the headless `/mika` + `/ce:*` pipeline that depends on it. The appended hint (defined in `tier1.py` next to the deny-list patterns it mirrors, so it cannot drift) names the most-commonly-denied Bash patterns (`find … -exec`, non-safe-listed tools like `md5sum`, `sed -i`, `>` redirects) and their auto-approved native-tool substitutes, so the model avoids reaching for a policy-denied command. Post-cpp#128 a denial no longer halts the session by default — `interrupt=True` is reserved for a destination veto that leaves the worktree or cannot be proven contained (since cpp#323, a veto whose every vetoed destination is in the worktree and on the cpp#42 control plane is refused but survivable) and tier3-dangerous Bash (`sed -i`, `eval`, `bash -c`, `sh -c`, and a `>` redirect whose target is NOT a contained working file — see cpp#154 below), so of the patterns the hint names, `find … -exec` and `md5sum` are refused without ending the run. The recoverable-denial half asked for in mika#1410 shipped with cpp#128; the hint remains worthwhile because a reach that never happens costs no turn at all.
- **A survivable refusal no longer ends the run either (cpp#151).** cpp#128 split the *decision* from the *lethality* and drove a refusal's measured lethality from 100% to 32% — but not to 0. The residue: a refusal `_denial_is_terminal` classified NON-terminal, handed to the model as a `tool_result`, followed by an `error_during_execution` from the SDK's own bundled `claude` binary (`stop_reason=tool_use`, `last_content_type=n/a`). Three additive pieces close it, and none of them relaxes a permission. (1) **Lethality is now logged**: `ui.log_policy_deny` takes a required keyword-only `terminal` and renders `(terminal)` / `(non-terminal)`, so the population "sessions that took a survivable refusal" is readable from `/var/log/claude-pilot/*.stderr` instead of being a retrospective guess; the same verdict rides the cm#99 audit wire as a seventh field. (2) **`guardrails.note_policy_deny`** arms one of two sticky session markers — `nonterminal_policy_deny` for a survivable refusal, `terminal_policy_deny` for a deliberately lethal one. (3) **`agent._DenyResumeController`** spends a bounded, always-logged budget (`CLAUDE_PILOT_MAX_DENY_RESUMES`, default 2, ceiling 5, `0` disables) on the SDK's **session-resume** path — a NEW `ClaudeSDKClient` carrying `ClaudeAgentOptions.resume=<session id>`, opened by the session loop in `_run_agent_inner`, given a follow-up prompt that restates the refusal stands. It is emphatically *not* a second `query()` on the same client: when the CLI emits an error result *"it then exits non-zero on purpose"* (`claude_agent_sdk/_internal/query.py`), and the reader queues the trailing `ResultError` for whoever reads next — so `_merge_stream` must never read past a `ResultMessage`, and does not. When the resume declines, is spent, or fails to come up, the death is named `error_during_execution:after_deny` rather than sharing a line with every other SDK-loop failure. **Two independent vetoes protect the lethal classes:** a sticky `guardrails.terminal_policy_deny` (any deliberately lethal refusal disqualifies the run permanently) and the SDK's own `ResultMessage.terminal_reason in {aborted_tools, aborted_streaming}`. Both are needed because the survivable marker is *sticky*: without the veto, one harmless early refusal would have made every later containment kill resumable. Tests pin both directions.
- **A denial that only writes a working file is survivable (cpp#154).** cpp#130 removed ONE redirect target from the lethal class — the inert `/dev/null` sink. cpp#154 removed the rest of the contained ones. A refusal whose CAUSE is pure FORM (a chain `_bash_allow_is_chain_safe` cannot honour) no longer ends the run merely because the command writes a file: `is_tier3_dangerous_for_lethality` now blanks any redirect whose LITERAL target is under `/tmp/` or relative to the worktree (no `..` anywhere, no leading `~` or `$`) before the tier3 pattern test. The refusal is untouched — `is_tier3_dangerous` has no diff — and `_denial_is_terminal` remains the single consumer, per cpp#151 B0. Evidence: three pilots on mika#2158 died in one day (2026-09-04) on this class, the last after 155 turns and 8 pushed commits with the PR one call away. **Two guards keep AC2 intact and both are load-bearing.** The lexical test is cwd-free by design (it must be: cpp#143 broke the cpp#38 symlink tests by resolving in order to GRANT an exemption), so it structurally cannot tell `> notes.txt` from `> .git/hooks/pre-commit` or from `> esc/x` through a symlink — until cpp#154 the blanket `>` pattern covered both by accident. `permissions._redirect_destination_veto_reason` restores them on purpose, on the lethality path ONLY, by resolving to WITHHOLD lethality rather than to grant an exemption. Since cpp#323 the control-plane half no longer kills on its own: a write whose every vetoed destination is contained in the worktree and on the cpp#42 control plane stays refused but is survivable, and only an escaping or unprovable destination (or a link creator, a `cd`, a `mv` source out, an unmodelled writer next to it) keeps the refusal terminal. That grant resolves paths in the exempting direction, which cpp#143 warns against; it is acceptable here only because the write is refused either way, so a symlink swapped after the decision cannot turn it into a write. It is deliberately not a `_segment_write_kind` entry: that function is also consulted on the ALLOWED path, where a redirect write-kind would veto `cat > /tmp/x <<'EOF'` and regress `bash-cat-heredoc-tmp` (deferred as claude-pilot#155).
- **Pilot-transcript side-channel (cpp#165 / mika#2040).** One JSONL line per COMPLETE SDK message (`AssistantMessage`, `ResultMessage`), appended to `$ANTHROPIC_LOG_FILE` by `transcript_writer.record_sdk_message`. The hook is a single call at the **top** of `agent.py`'s `_merge_stream` loop, before every type branch: the `ResultMessage` branch can `break` early on cpp#151's deny-resume, so a writer inside it would lose precisely the sessions that died on a refusal. `StreamEvent` is excluded on purpose — it carries the same tokens as the turn-closing `AssistantMessage`, and recording both would double-count. **This is one third of a cross-repo contract**: mika `skills/executor.rs` injects the env var and mounts the directory (mika#1705), and mika `crates/mika-agent/src/task_engine/pilot_transcript.rs` reads the lines back and is the sole source of truth for the format (mika#2040 / PR#2240). `schema_version: "v1"` is mandatory on every line and an unknown version is refused wholesale on the mika side, so bumping it means shipping the reader's dual-accept release first. `request_body` stays null: the outbound HTTP body is not exposed at the SDK consumption point despite the env var's name. Fails open like the inbox writer — an unwritable path logs once, disarms for the session, and never changes the exit code.
- **Orchestrator inbox side-channel (mika#1189).** On the success path, after `_emit_result(result)` in `agent.py`, the session calls `inbox_writer.post_handoff(result)` — a best-effort HTTP POST to `${MIKA_GATEWAY_URL}/orchestrator/inbox/{MIKA_ORCHESTRATOR_ID}/message`. Dual-write with the mika-platform#100 filesystem inbox; filesystem write remains canonical. Gated by `MIKA_ORCHESTRATOR_INBOX_ENABLED=1` AND a valid `MIKA_ORCHESTRATOR_ID`. Failures are logged to stderr but never change the exit code. The function returns `False` (silent no-op) when env is incomplete OR the gateway responds 404 (its own feature flag off). See `inbox_writer.py` constants and the gateway plan: `mika/docs/plans/2026-05-17-003-feat-1189-mika-gateway-orchestrator-inbox-v2-plan.md`.

## Environment Variables

Place a `.env` file in the package root (alongside `pyproject.toml`). Values do NOT override existing `os.environ` entries. See `.env.example` for available variables.

The `.env` file is gitignored and not copied to worktrees. Autonomous sessions inherit env vars from the parent process.

**Note:** Variables matching sensitive patterns (`TOKEN`, `KEY`, `SECRET`, `AUTH`, etc.) are scrubbed from the relay child process by `scrub_env()` in `transport.py`, but remain visible to the Claude Code SDK subprocess — by design. Claude Code needs tokens like `GH_TOKEN` to operate; the relay agent should not see them.

### Pilot transcript (cpp#165)

- `ANTHROPIC_LOG_FILE` — absolute path to the session's JSONL transcript, injected per dispatch by mika as `~/.mika/data/pilot-transcripts/<task-id>.jsonl`. Unset or blank → the writer is a silent no-op, which is the normal state outside a mika dispatch.

### Orchestrator inbox (mika#1189)

The inbox writer reads four env vars at call time — all four must be set for the side-channel post to fire:

- `MIKA_ORCHESTRATOR_INBOX_ENABLED` — `1` / `true` (case-insensitive) enables; `0`, `2`, `false`, empty, or unset disables. The `2` (gateway-only cutover) value is reserved for a future ticket and currently treated as disabled to avoid silent partial cutover.
- `MIKA_ORCHESTRATOR_ID` — orchestrator session id (1-128 chars, `[A-Za-z0-9_-]`). Exported by `scripts/mika-platform-spawn` from a cached id at `~/.mika/orchestrator/id`.
- `MIKA_GATEWAY_URL` — base URL of the mika-gateway (e.g. `https://gateway.example`). Trailing slash is normalised away.
- `MIKA_INTERNAL_TOKEN` — bearer token shared with the gateway (already known to claude-pilot for other paths).

`MIKA_SPAWN_ID` is read opportunistically to populate the `spawn_id` correlation field; absent → null in the envelope.

## Key SDK Types

From `claude_agent_sdk`:

- `can_use_tool(tool_name: str, tool_input: dict, ctx: ToolPermissionContext) -> PermissionResult` — async callback, blocks tool execution until it resolves.
- `PermissionResultAllow(updated_input=...)` / `PermissionResultDeny(message=..., interrupt=False)`.
- `AskUserQuestion` — intercepted via `can_use_tool` when `tool_name == "AskUserQuestion"`; response requires `PermissionResultAllow(updated_input={"questions": ..., "answers": ...})`.
- `ClaudeSDKClient(options=ClaudeAgentOptions(...))` — bidirectional client; `can_use_tool` is NOT supported on the one-shot `query()` entrypoint.

## Documented Solutions

`docs/solutions/` — documented solutions to past problems (bugs, security findings, workflow patterns), organized by category with YAML frontmatter (`module`, `tags`, `problem_type`). Relevant when implementing or debugging in documented areas — e.g. the permission classifier (`policy.py`/`permissions.py`/`tier1.py`) has a load-bearing learning on command-string allow-rule safety.

Subsystem docs (non-solution):

- `docs/permission-mode.md` — `MIKA_PERMISSION_POLICY_MODE` selector between the classic tier1/policy Bash evaluator and the `per_spawn` bashlex evaluator (mika#1708).
- `docs/permissions-interactive-fallback.md` — the interactive fallback in `permissions.py` (`--no-relay` / relay-double-fault path). Documents trigger conditions, prompt shape, transport, and its current unreachability under the default policy-enabled posture. Read before extending interactive functionality (cpp#69).

## Planning Documents

- Plan: `senara-solutions/mika-platform/docs/plans/2026-04-14-001-feat-port-claude-pilot-to-python-plan.md`
- Originating issue: `senara-solutions/mika-platform#31`
