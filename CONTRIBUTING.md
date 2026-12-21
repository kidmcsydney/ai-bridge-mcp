# Contributing to AI Bridge MCP

Read the [security policy](SECURITY.md) before submitting changes. For a routine bug, include the operating system, Python version, expected outcome and a small synthetic reproduction. Do not paste private command output, exported conversations, paths, tokens or screenshots of your settings.

## Project layout

| Path | Responsibility |
| --- | --- |
| `src/ai_bridge/__main__.py` | CLI commands and transport setup |
| `src/ai_bridge/config.py`, `config.sample.toml` | Environment, identities and starter settings |
| `src/ai_bridge/server.py` | MCP tools and clearance checks |
| `src/ai_bridge/store.py`, `kb.py` | SQLite, receipts, version history and Markdown indexing |
| `src/ai_bridge/handoff.py`, `ask.py` | Local CLI adapters, routing, hooks and optional custom commands |
| `src/ai_bridge/viewer.py` | Read-only browser interface |
| `tests/`, `examples/demo.py` | Synthetic checks and a two-client exchange |

## Develop and verify

Use a fresh virtual environment on macOS or Linux. Start from the repository root.

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes --only-binary=:all: -r requirements.txt
python -m pip install --no-build-isolation --no-deps -e .
python -m pip check
python -m pytest
python examples/demo.py
python -m pip wheel --no-deps --no-build-isolation --wheel-dir dist .
```

The tests start real local MCP processes and temporary loopback servers. They use isolated SQLite databases. No provider logins, external agents or production credentials are needed. A passing test suite cannot verify a model subscription or the behaviour of an installed vendor CLI.

## Submit a change

1. Use a topic branch and keep the patch focused. Add coverage for changed behaviour using synthetic data.
2. Preserve the deny-by-default behaviour for indexing, live requests and project edits. Do not weaken existing tests or approval gates.
3. For dependency changes, check the release on [PyPI](https://pypi.org/), review the upstream advisories and refresh the exact versions and distribution hashes in `requirements.txt`. Keep direct pins in `pyproject.toml` consistent. Test installation from an empty environment.
4. Review `git diff --cached`. Keep configuration and state outside the checkout. Run [Gitleaks](https://github.com/gitleaks/gitleaks) with redaction and review the entire change for private addresses and personal data.
5. Open a pull request with the problem, solution, test results and any limits. Follow [private reporting](SECURITY.md#report-a-security-issue) for undisclosed security issues.

For the security checks below, install Gitleaks 8.30.1 and pip-audit 2.10.1 separately from the application environment.

```bash
gitleaks dir --redact --no-banner .
gitleaks git --redact --no-banner .
pip-audit --require-hashes --disable-pip -r requirements.txt
```

Contributions are licensed under the project's [MIT licence](LICENSE).
