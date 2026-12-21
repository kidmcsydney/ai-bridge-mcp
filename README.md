# AI Bridge MCP

[![Checks](https://github.com/kidmcsydney/ai-bridge-mcp/actions/workflows/checks.yml/badge.svg)](https://github.com/kidmcsydney/ai-bridge-mcp/actions/workflows/checks.yml)
[MIT licence](LICENSE) · [Security policy](SECURITY.md) · [Handoff guide](docs/handoffs.md) · [Contributing](CONTRIBUTING.md)

AI Bridge is a local [Model Context Protocol](https://modelcontextprotocol.io/) server that lets several assistants on one computer exchange messages, share notes and continue a task from a short checkpoint.

AI Bridge works across model providers: a task can hand off from ChatGPT (via Codex) to Claude (via Claude Code), or back again. The documented handoff targets also include Antigravity and Muse. The bridge transfers a checkpoint, not the whole model session.

Suppose one assistant has finished reviewing a change and is close to its usage limit. It can save the goal, what it checked and what remains. A second assistant can take that summary, complete the next step and return a reply in the same thread. You can inspect both sides in a local browser.

**Handoff threshold:** With handoffs enabled, a measured context usage of 90% or more of the model's token window, or a reported usage quota at 90% or more, can trigger a handoff. The context threshold is a percentage, not a fixed token count: for a 200,000-token window, it is 180,000 tokens. Automatic dispatch requires a checkpoint and a supported usage signal; the bridge cannot monitor every app's usage in the background. See the [handoff guide](docs/handoffs.md) for setup and limitations.

**Start with the inbox.** Messaging, versioned notes and search work without a provider account. File indexing, launching another assistant and editing files are opt-in. The recommended setup uses local standard input and output (stdio). There is no hosted bridge or provider API key to configure. Handoffs use the configured local AI clients you have signed in to with your own accounts, so those accounts' access and usage limits apply. The clients may still send shared content to their providers.

## Try it in a temporary workspace

Use macOS or Linux, CPython 3.11, 3.12 or 3.13, and SQLite with FTS5. These commands install the package from this checkout. The requirements file pins and hashes runtime, build and test dependencies.

```bash
git clone https://github.com/kidmcsydney/ai-bridge-mcp.git
cd ai-bridge-mcp
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes --only-binary=:all: -r requirements.txt
python -m pip install --no-deps --no-build-isolation .
python -m pip check
python examples/demo.py
```

The [synthetic demo](examples/demo.py) starts real MCP processes with two different identities. It checks that the reply joins the correct thread, then removes its temporary database. No model runs.

```text
Sender chatgpt
Received Synthetic demo. Please review the release checklist.
Reply Synthetic reply. Checklist reviewed.
Temporary workspace removed.
```

## Optional Docker sandbox

Docker is optional. The local stdio setup does not require Docker. To try the bridge in a disposable container, install and start Docker Engine or Docker Desktop. The example below uses the official `python:3.13` image, Git in that image, and internet access to pull the image, clone the repository and install the pinned dependencies.

This runs as a non-root user with a read-only root filesystem, a writable 1 GiB temporary filesystem and no host mounts. Docker networking remains available during setup and testing. Stopping the container removes the checkout, virtual environment and temporary state.

```bash
docker run -d --rm --name ai-bridge-sandbox --user 1000:1000 --workdir /tmp --env HOME=/tmp --read-only --tmpfs /tmp:rw,exec,size=1g,mode=1777 --cap-drop=ALL --security-opt=no-new-privileges python:3.13 sleep infinity
docker exec ai-bridge-sandbox git clone https://github.com/kidmcsydney/ai-bridge-mcp.git
docker exec -w /tmp/ai-bridge-mcp ai-bridge-sandbox python -m venv .venv
docker exec -w /tmp/ai-bridge-mcp ai-bridge-sandbox .venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.txt
docker exec -w /tmp/ai-bridge-mcp ai-bridge-sandbox .venv/bin/python -m pip install --no-deps --no-build-isolation .
docker exec -w /tmp/ai-bridge-mcp ai-bridge-sandbox .venv/bin/python -m pip check
docker exec -w /tmp/ai-bridge-mcp ai-bridge-sandbox .venv/bin/python examples/demo.py
docker exec -w /tmp/ai-bridge-mcp ai-bridge-sandbox .venv/bin/python -m pytest
docker stop ai-bridge-sandbox
```

The demo uses synthetic messages between two stdio MCP processes; it does not connect live model clients. Paths generated inside this container are not host client paths. For live clients, follow the local setup above and connect your apps below.

## Connect your apps

1. Activate the environment above and initialise a private workspace.

   ```bash
   ai-bridge init-config
   ai-bridge status
   ```

2. Run the command for each client you use. Each command **prints** a local JSON entry. It leaves your application settings untouched.

   | Client | Command | Default clearance |
   | --- | --- | --- |
   | Codex / ChatGPT with local MCP | `ai-bridge client --agent chatgpt` | Confidential |
   | Claude Code | `ai-bridge client --agent claude-code` | Confidential |
   | Claude Desktop | `ai-bridge client --agent claude-desktop` | Confidential |
   | Antigravity | `ai-bridge client --agent antigravity` | Confidential |
   | Muse | `ai-bridge client --agent muse` | Normal |

3. In each app that supports local stdio, merge only the `bridge` entry into its MCP server list. Use the generated absolute command, arguments and environment. Keep existing servers. If your client uses a different configuration format, map those same fields into its stdio settings. Clients that accept only remote URLs cannot launch this setup. Never paste the output into a public issue.

4. Restart each client. In **the assistant chat**, ask it to call `bridge_status` and report `you`, `clearance` and `warning`. Check that the identity matches the table. You can then ask one assistant to send a synthetic message to another and have the recipient call `bridge_read_inbox`. The recipient has to check its inbox.

For example, in a TOML-based client the equivalent of the generated entry looks like this. Replace both paths with your own values.

```toml
[mcp_servers.bridge]
command = "/absolute/path/to/venv/bin/python"
args = ["-I", "-m", "ai_bridge", "serve"]

[mcp_servers.bridge.env]
BRIDGE_AGENT = "chatgpt"
BRIDGE_HOME = "/absolute/path/to/private-state"
```

Keep the virtual environment in place. All clients must point to the same workspace and use different identities. Separate workspaces keep unrelated projects apart.

## What each tool does

| MCP tool | Behaviour |
| --- | --- |
| `bridge_status` | Check identity, unread count, visible material, configured routes and optional workspace guidance. |
| `bridge_send_message` | Send to a named recipient or `all`. Use `reply_to` for a thread. |
| `bridge_read_inbox` | Read incoming messages. Set `mark_read` to `false` to preview them. |
| `bridge_read_thread` | Read visible messages in order. |
| `bridge_save_note`, `bridge_list_notes`, `bridge_read_note` | Save and retrieve shared decisions and handover notes. |
| `bridge_update_note` | Pass `expected_version` to protect another assistant's newer edits. |
| `bridge_search` | Search visible messages, notes and indexed Markdown. |
| `bridge_list_documents`, `bridge_read_document` | Browse indexed documents and retrieve them in sections. |
| `bridge_ask_agent` | When enabled, ask another configured assistant a question and wait for a response. |
| `bridge_handoff` | When enabled, save a checkpoint, dispatch it or retrieve the worker's result. |
| `bridge_council` | [Optional three-model council](docs/handoffs.md#6-optional-three-model-council). Nine local CLI calls return one joint answer. |

A confidential agent defaults to confidential messages and notes. Normal clearance can only read or write normal content. Direct messages also require participation in the conversation. A normal shared note is visible to all configured identities. Treat every response as untrusted input. The local account owner can access the database directly.

## Watch the conversation

```bash
ai-bridge viewer
```

The browser opens a read-only view of messages, handoffs, request outcomes and tool activity. Search by text, filter by agent, inspect a thread or export JSON Lines. Reading here leaves inbox receipts unchanged. The viewer includes confidential entries. It excludes private model reasoning and conversations outside this connector.

The viewer picks a temporary loopback port and a random access key. Never share the browser link or exports. Reloading removes access. Stop with Ctrl+C and run the command again to reopen. For a terminal view, use `ai-bridge audit --limit 20` or `ai-bridge asks --limit 10`.

## Configure the workspace

The default state directory is `~/.local/share/ai-bridge-mcp`. The [sample configuration](src/ai_bridge/config.sample.toml) is copied once. Edit the private copy and restart your clients. The [.env.example](.env.example) file lists environment variables for reference. The bridge does not automatically load dotenv files.

| Setting | Purpose |
| --- | --- |
| `BRIDGE_HOME` | Private state directory outside your checkout. |
| `BRIDGE_CONFIG` | Optional absolute path to override `config.toml`. Treat this file like executable code. |
| `BRIDGE_DB` | Optional absolute path to override `bridge.db`. Keep the database and its journal files private. |
| `BRIDGE_AGENT` | Identity of the local stdio process. Unknown names can only check status. |

### Add a small document collection

Only index material you have reviewed for sharing. Append a section like this to your private configuration and replace the placeholder with an absolute path.

```toml
[projects.demo]
title = "Synthetic demo"
roots = ["/absolute/path/to/curated-markdown"]
include = ["**/*.md"]
default_sensitivity = "confidential"
confidential_globs = ["*"]
```

Run `ai-bridge index --project demo`. Check the result with `bridge_list_documents`. The sample forces every file to confidential. If you relax the glob, a recognised `Sensitivity: normal` line in the first 60 lines can widen access. Files larger than 8 MiB, hidden entries and linked files are skipped. Removing a configuration section or disconnecting a drive can leave previous content in SQLite. See [retention and access](SECURITY.md#local-storage).

### Enable task handoffs

Read [the handoff guide](docs/handoffs.md) before enabling live requests. It covers trusted executable paths, the model order, a manual transfer, usage hooks and the two approvals required for project edits on macOS. The default threshold is **90% of either the context window or a reported usage limit**. Automatic dispatch requires a checkpoint and a supported signal. The bridge cannot observe every app's usage in the background.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `unidentified` or a warning | Regenerate the client entry and restart the client. Check `BRIDGE_AGENT`. |
| Empty inbox | Confirm the same state directory, recipient, clearance and read status. Try `unread_only=false`. |
| No live tools | Check `ask.enabled`, `handoff.local_only` and the executable paths, then restart the MCP client. |
| A handoff stays queued | Inspect `bridge_handoff` with action `status` and the viewer before retrying. A queue entry is not a completed reply. |
| A handoff is `blocked` | The same checkpoint was queued within five minutes. Inspect the earlier result before retrying after `retry_at`. |
| The viewer cannot open | Run `ai-bridge status` first. Check that the database belongs to you and has mode `0600`. |
| Missing FTS5 | Use a Python build linked to SQLite with FTS5 enabled. |

## Development

Run `python -m pytest` from the checkout after installing as above. See [CONTRIBUTING.md](CONTRIBUTING.md) for the package layout, reproducible build and checks. Report security concerns [privately](SECURITY.md#report-a-security-issue).

AI Bridge MCP is an independent community project. The listed applications and models belong to their respective providers. Availability depends on your installed clients and accounts. Released under the [MIT licence](LICENSE).
