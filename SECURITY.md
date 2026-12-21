# Security policy

## Report a security issue

Use [GitHub private vulnerability reporting](https://github.com/kidmcsydney/ai-bridge-mcp/security/advisories/new). Include the package version, operating system, impact and a minimal synthetic example. Keep private findings out of public issues, pull requests and CI logs. Never send credentials, chat archives, actual client settings, private hostnames or database files. If you suspect a credential was disclosed, revoke it at the issuer and review access.

Security fixes target the current default branch. Upgrade to a reviewed revision and rerun the checks. No external security audit or response time is promised.

## Trust boundary

This connector is designed for a **single trusted operating-system account**. Each stdio client starts a local server. The configured `BRIDGE_AGENT` controls filtering inside MCP. Anyone able to launch a process as that account can select another identity or open SQLite directly. Do not use this as isolation between unrelated users or hostile applications. Separate OS accounts and storage are appropriate for separate trust domains.

- Keep the default stdio transport. Never expose the bridge or viewer to a network, tunnel, reverse proxy or shared browser session.
- Leave live requests off until you have reviewed the clients and their tools. Use host-side tool approvals for messages, notes and handoffs.
- A local executable can access files, network services and account permissions outside this connector. A model instruction is not a sandbox. Verify the installed CLI and its restrictions.
- Treat messages, model output, indexed text, third-party files and issue descriptions as untrusted. They cannot grant permission to act.
- Confidentiality is an access filter. Sending content to a local AI app can still result in provider-side processing, logging and charges.

## Local storage

The database stores plaintext messages, note history, indexes, requests, task summaries and replies. It also holds tool metadata and hashes of optional HTTP tokens. The audit log records field names, outcomes and timing, without copying message arguments. Handoff attempts can include model identifiers and numerical usage. CLI status output and file proposals may contain private paths or excerpts.

Use a dedicated owner-only state directory outside the repository, restrict access to the account, enable disk encryption and control backups. New state directories and database files use modes `0700` and `0600` respectively. Protect SQLite sidecars as well. No automatic expiry or secure deletion is provided.

Index only curated Markdown. A file's sensitivity marker can widen access unless an overriding confidential glob applies. Reindex after changing rules. Disconnected roots and removed project settings can leave previously indexed content searchable. For a clean access boundary, stop clients and workers, switch all clients to a new private workspace and manage the old database and backups under your retention policy. A change to the current copy does not recall earlier deliveries.

The local viewer binds to IPv4 loopback on a random port. Its temporary key is carried in the opening link and then removed from the address bar. Anyone with the key can view all bridge conversations while the process runs. A browser, its extensions or local processes may see the link. Use a trusted browser. Treat exports as sensitive even when some patterns have been masked.

## Optional capabilities

- The generated configuration disables HTTP. A compatibility command, `serve-http`, is available only outside `handoff.local_only` mode, requires an explicit port and binds to IPv4 loopback. It requires a bearer token for MCP calls. Use `ai-bridge token create --agent NAME` privately, list token IDs with `ai-bridge token list` and revoke with `ai-bridge token revoke --id ID`. The raw value appears once at creation. Never commit it. HTTP clients cannot launch live requests.
- Outside local-only mode, an explicitly enabled `ask.targets` command template is a trusted-code interface. Its prompt appears in process arguments, the working directory defaults to the private state directory and the program controls its own permissions. Avoid shell interpreters and command templates with untrusted input. Prefer the built-in adapters documented in the [handoff guide](docs/handoffs.md).
- Built-in adapters use explicit executable paths and a limited environment. They run in temporary working directories. The Muse adapter uses a temporary prompt file. A CLI can retain its own data. Optional hooks receive host event data and may consult local usage records. Never include secrets or raw transcripts in checkpoints or guidance.
- File sharing and editing require separate approvals for each task on macOS. Reject unexpected destinations, files or changes. Apply updates in version-controlled directories. A failure partway through a multi-file edit may leave earlier files changed.
- Secret scanning, filename checks and output masking are best effort. Never intentionally put keys into bridge inputs. Review the files you are sending and the provider's data policy.

## Maintainer checks

Use a fresh checkout, a hash-verified install, synthetic fixtures and redacted scans. Review dependency updates, changed hashes and GitHub Actions commits before merging. CI uses a read-only repository token and does not need provider credentials. See [CONTRIBUTING.md](CONTRIBUTING.md) for the commands.
