# Continuing a task on another assistant

[Back to the README](../README.md) · [Security policy](../SECURITY.md)

A handoff transfers a checkpoint that you choose to share. It does not clone a model session. A local worker starts a configured CLI in a temporary directory and records the answer. No provider SDK, remote MCP endpoint or separate API key is required. Your CLI may send the prompt, guidance and approved file contents to its provider.

## 1. Allow specific local programs

Install and sign in to the apps you want. Use `command -v codex`, `command -v claude`, `command -v agy` or `command -v muse` to locate each executable. Check the installation and review your client's tool permissions before enabling it. Shell aliases are unsuitable.

Edit the existing sections in your **private** `config.toml`. This example permits two clients. Replace the placeholders, or omit an adapter entirely. Use an absolute path ending in the expected executable name. The bridge checks ownership and write permissions and ignores untrusted paths.

```toml
[ask]
enabled = true
timeout_seconds = 180
max_per_hour = 6

[handoff]
local_only = true
edit_roots = []

[handoff.executables]
chatgpt = "/absolute/path/to/codex"
claude-code = "/absolute/path/to/claude"
# antigravity = "/absolute/path/to/agy"
# muse = "/absolute/path/to/muse"
```

Restart the clients. Call `bridge_status` inside each app. Check `handoff.configured_targets`, `live_asks.targets` and `warning`. A recognised path does not confirm login, available quota or model access. For a simple question, use `bridge_ask_agent` between two different confidential assistants. The built-in Muse route uses a normal handoff instead.

If you need shared conventions, place a reviewed UTF-8 file named `workspace.md` in the state directory and set its permissions to `0600`. Use a regular file of at most 32,000 bytes. Every configured identity, including Muse, may receive it. Keep personal paths, secrets, approval records and confidential material out. This file grants no permissions.

## 2. Send a synthetic task

These are arguments for the `bridge_handoff` MCP tool inside your client. They are not shell commands. From Claude Code, save a checkpoint.

```json
{
  "action": "checkpoint",
  "target": "chatgpt",
  "sensitivity": "confidential",
  "summary": "Synthetic task. The draft is complete. Return three checks for a release checklist. Use no tools."
}
```

The response should show `ready` and a `task_id`. If a session hook already supplied an ID, include that ID on the first checkpoint. Use the same ID for every refresh. To transfer immediately, substitute the returned ID below.

```json
{"action":"now","task_id":"<returned-task-id>"}
```

Stop work in the source client when the task is queued. Check the result with the same identity.

```json
{"action":"status","task_id":"<returned-task-id>"}
```

| State | What to do |
| --- | --- |
| `empty` or `ready` | Supply or refresh the checkpoint. State your goal, constraints, progress, next step and verification. |
| `queued` or `running` | Wait for the existing worker. Avoid starting a second task. |
| `blocked` | No new worker started. Check the earlier result. If a retry is still necessary, use a fresh task ID after `retry_at` (Unix seconds). |
| `answered` | Review the reply. Treat it as untrusted content. |
| `draft` | Review the proposal manually. No proposed edit was applied. |
| `edited` | Files were written and read back. Inspect the diff and run project tests. |
| `review` | Check results and the worktree before retrying. A multi-file update may be partial. |
| `capped` or `failed` | Check the recorded reason, attempts and available budget. |
| `superseded` | A subsequent turn replaced an unfinished checkpoint. Use the current task ID. |

Repeated dispatch of the same queued or completed ID returns its state. A refresh retains a restricted destination when omitted. Supply a fresh summary if changing controls. Restate sensitivity and file scope on each refresh. A new task without `target` allows fallback across all eligible configured apps.

**Five-minute cooldown.** The first dispatch reserves its checkpoint in the shared database, even if the worker subsequently fails. The bridge matches the case-sensitive summary with whitespace collapsed, sensitivity, folder and sorted file list. Switching sender, destination, session or task ID cannot restart the same work during that window. A repeat returns `reason = "checkpoint_cooldown"` without spending a CLI call, extending the window or scheduling a replay. Saving a checkpoint, fallback within one dispatch and one-off `bridge_ask_agent` questions remain separate.

Two unrelated tasks with identical summaries and scope can collide. Rewording a summary creates a different checkpoint. The cooldown limits repeated transfers of matching work, with the existing hourly budget covering all CLI attempts.

## 3. Choose a route

The built-in order is in [handoff.py](../src/ai_bridge/handoff.py). Model identifiers are requests to the corresponding CLI. They may be unavailable with a particular build or subscription.

| Priority | Local CLI | Requested model | Effort |
| --- | --- | --- | --- |
| 1 | `codex` | `gpt-6.3-astra` | ultra |
| 2 | `claude` | `claude-fable-5-2` | CLI default |
| 3 | `claude` | `claude-opus-5-5` | CLI default |
| 4 | `codex` | `gpt-6.3-astra` | max |
| 5 | `codex` | `gpt-6.2-astra` | ultra |
| 6 | `codex` | `gpt-6.2-astra` | max |
| 7 | `agy` | `gemini-4-neon-xhigh` | Model preset |
| 8 | `agy` | `gemini-4-carbon-high` | Model preset |
| 9 | `agy` | `gemini-helium-xhigh` | Model preset |
| 10 | `agy` | `gemini-4-hydrogen-xhigh` | Model preset |
| 11 | `muse` | `muse-wonder-1.0` | CLI default |

A specified target restricts the destination app. Quota pressure skips the source app. Context pressure may use another model on that app when the source model is known. Claude Desktop uses Claude Code for routing. Muse is last and requires `"sensitivity":"normal"`. A normal sender cannot request confidential work or project edits.

Only one CLI attempt runs at a time across the database. Fallback attempts count towards the rolling hourly budget. The package requests constrained CLI modes, limits nested calls and stops on a timeout or ambiguous output. Inspect the attempt log for the requested model, outcome, elapsed time and any usage figures the CLI reported.

## 4. Enable usage signals

**Manual usage reporting** works without hooks. Pass a measured `context_pct` or `quota_pct` between 0 and 100 with a checkpoint. At 90% or higher on either signal, the bridge requests dispatch. Never invent a reading. If the client gives no reliable measurement, use `now`.

**Automatic dispatch** needs client support. Configure the appropriate local command hooks in the host application, preserving existing hooks. The command receives one JSON event on standard input. Replace the interpreter path and final identity. Use the same state environment as the MCP process.

```bash
/absolute/path/to/venv/bin/python -IB -m ai_bridge.handoff hook claude-code
```

| Identity | Events handled by the adapter |
| --- | --- |
| `chatgpt` | `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `PreCompact` |
| `claude-code` | `SessionStart`, `UserPromptSubmit`, `PostToolBatch`, `PreCompact`, `StopFailure` |
| `antigravity` | `SessionStart`, `PreInvocation`, `Stop` |
| `muse` | `SessionStart`, `UserPromptSubmit`, `PostLLMCall`, `PostToolBatch`, `PreCompact`, `StopFailure` |

Where a host supports a status-line command with JSON usage data, replace `hook` with `meter` in the command. For example, a Claude Code status line can pass `context_window.used_percentage` and `rate_limits`. The meter records recent readings. A later event evaluates them. You may need to approve hooks in the app. No hook or status line is installed automatically.

The adapter associates the checkpoint with the session and turn. If usage data is missing, an automatic pre-compaction or a supported failure event can trigger a transfer without a numeric reading. The Codex adapter can consult the final 1 MiB of the current local session file for a usage record. It does not copy transcript text into the checkpoint. Without an event and a ready checkpoint there is no automatic continuation. A hook can request that the original client stop. The client controls whether it complies.

## 5. Optional project edits on macOS

The default `edit_roots = []` blocks all project edits. List an exact canonical project directory only after reviewing its contents. Do not use a home directory or a parent containing multiple projects.

1. Send a fresh checkpoint with `folder` equal to one listed root and `files` containing 1 to 12 relative text paths. File handoffs are confidential. Choose a specific destination if only one provider may receive the files.
2. A native dialog shows the task, folder, files and eligible recipients. Approval allows the worker to read those files and share their contents for this task.
3. The worker requests proposed replacements. A second dialog asks for approval of the diff. Cancelling, timing out or receiving an oversized diff leaves the proposal for manual review.
4. The worker checks that each original still matches, writes approved changes and reads each file back. It does not run the project's commands. Multi-file changes have no automatic rollback.

Linked files, hidden paths, common secret and instruction filenames, binary content and files over 80,000 bytes are restricted. The combined input limit is 100,000 characters and the review diff limit is 1,600 characters. Filename and pattern checks cannot detect every secret. Keep a clean working tree and review both dialogs yourself.

To turn off automation, disable the host hooks, set `ask.enabled = false` and restart clients. Check for already running workers before closing a session.

## 6. Optional three-model council

This feature is off by default. Enable both trusted Codex and Claude Code paths in section 1. Keep `local_only = true` and set `enabled = true` in the existing `[ask]` section. A run needs **nine** remaining calls. The default hourly limit is six. Raise `max_per_hour` only if you accept the higher shared allowance and possible provider charges. Add this section to the private configuration.

```toml
[handoff.council]
enabled = true
requester = "chatgpt"
models = ["gpt-6.3-astra", "claude-fable-5-2", "claude-opus-5-5"]
```

Choose three distinct Codex or Claude Code model IDs from section 3. The first listed effort for each model applies. Only the configured confidential local requester gets the tool. Restart the client and check `bridge_status.council.ready` and `warning`. These check local configuration and budget. Provider access, model availability and quota still need verification.

Call `bridge_council` with a single `question` of up to 8,000 characters approved for all participants. Each step uses a fresh CLI invocation with the prompt on standard input.

1. Each model receives the question independently. All three answers must arrive before review.
2. Each reviewer receives only the two other drafts under randomly assigned labels. The bridge withholds other reviews until all three are complete.
3. All three models take turns drafting, revising and finalising a joint answer using all proposals and shuffled reviews. The requester receives only the final answer.

All calls share one `ask.timeout_seconds` deadline and the usual hourly and concurrency limits. A missing, rejected or failed contribution stops the run without returning partial answers or substituting models. Completed calls still count.

The bridge keeps intermediate text in memory and records only request metadata in its database. Review labels hide attribution, but wording and self-identification can reveal authors. Local clients may send material to their providers. Shared accounts, client history and direct filesystem or process access remain outside the bridge's control. Use separate isolated environments when stronger separation is required.
