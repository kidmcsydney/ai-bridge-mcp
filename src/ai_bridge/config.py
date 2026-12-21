"""Settings for ai-bridge.

Everything comes from environment variables and one optional TOML file.
No secrets live in the TOML file: HTTP tokens are stored hashed in the database.

Environment variables
    BRIDGE_HOME    state folder (default: ~/.local/share/ai-bridge-mcp)
    BRIDGE_CONFIG  path of the TOML config (default: $BRIDGE_HOME/config.toml)
    BRIDGE_DB      path of the SQLite file (default: $BRIDGE_HOME/bridge.db)
    BRIDGE_AGENT   name of the client this stdio process serves, for example "chatgpt"
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

CONFIDENTIAL = "confidential"
NORMAL = "normal"
SENSITIVITIES = (NORMAL, CONFIDENTIAL)

AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")
UNIDENTIFIED = "unidentified"
EVERYONE = "all"


def default_home() -> Path:
    return Path.home() / ".local" / "share" / "ai-bridge-mcp"


@dataclass(frozen=True)
class AgentSpec:
    name: str
    label: str
    clearance: str = NORMAL


@dataclass(frozen=True)
class ProjectSpec:
    name: str
    title: str
    roots: tuple[Path, ...]
    include: tuple[str, ...] = ("**/*.md",)
    default_sensitivity: str = CONFIDENTIAL
    confidential_globs: tuple[str, ...] = ()


@dataclass(frozen=True)
class AskTarget:
    name: str
    command: tuple[str, ...]
    cwd: str | None = None


@dataclass(frozen=True)
class AskSpec:
    enabled: bool = False
    timeout_seconds: int = 180
    max_per_hour: int = 6
    targets: Mapping[str, AskTarget] = field(default_factory=dict)


@dataclass(frozen=True)
class Settings:
    home: Path
    db_path: Path
    config_path: Path
    agent: str
    agents: Mapping[str, AgentSpec]
    projects: Mapping[str, ProjectSpec]
    ask: AskSpec
    auto_index: bool = False

    def agent_spec(self, name: str) -> AgentSpec:
        spec = self.agents.get(name)
        if spec is not None:
            return spec
        return AgentSpec(name=name, label=name, clearance=NORMAL)

    def clearance_of(self, name: str) -> str:
        return self.agent_spec(name).clearance


DEFAULT_AGENTS: dict[str, AgentSpec] = {
    "claude-desktop": AgentSpec("claude-desktop", "Claude desktop app", CONFIDENTIAL),
    "claude-code": AgentSpec("claude-code", "Claude Code", CONFIDENTIAL),
    "chatgpt": AgentSpec("chatgpt", "ChatGPT desktop app and Codex", CONFIDENTIAL),
    "antigravity": AgentSpec("antigravity", "Google Antigravity", CONFIDENTIAL),
    "muse": AgentSpec("muse", "Meta Muse", NORMAL),
}


def normalise_agent(raw: str | None) -> str:
    """Return a safe agent name. Anything missing or malformed becomes "unidentified"."""
    if not raw:
        return UNIDENTIFIED
    name = raw.strip().lower()
    if name == EVERYONE or not AGENT_NAME_RE.match(name):
        return UNIDENTIFIED
    return name


def _sensitivity(value: object, where: str) -> str:
    if value not in SENSITIVITIES:
        raise ValueError(f"{where}: expected one of {SENSITIVITIES}, got {value!r}")
    return str(value)


def _str_tuple(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{where}: expected a list of strings")
    return tuple(value)


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build Settings from the environment and the optional TOML file."""
    env = os.environ if env is None else env
    home = Path(env.get("BRIDGE_HOME") or default_home()).expanduser()
    config_path = Path(env.get("BRIDGE_CONFIG") or home / "config.toml").expanduser()
    db_path = Path(env.get("BRIDGE_DB") or home / "bridge.db").expanduser()

    if not all(p.is_absolute() for p in (home, config_path, db_path)):
        raise ValueError(
            "BRIDGE_HOME, BRIDGE_CONFIG and BRIDGE_DB must use absolute paths"
        )
    raw: dict = {}
    if config_path.is_symlink():
        raise ValueError("Use a regular configuration file without symbolic links")
    if config_path.is_file():
        info = config_path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022 or info.st_nlink != 1:
            raise ValueError(
                "Use an operator-owned configuration file that others cannot change"
            )
        with open(config_path, "rb") as handle:
            raw = tomllib.load(handle)

    agents = dict(DEFAULT_AGENTS)
    for name, body in (raw.get("agents") or {}).items():
        safe = normalise_agent(name)
        if safe == UNIDENTIFIED:
            raise ValueError(
                f"agents.{name}: names use lowercase letters, digits and hyphens"
            )
        base = agents.get(safe, AgentSpec(safe, safe, NORMAL))
        agents[safe] = AgentSpec(
            name=safe,
            label=str(body.get("label", base.label)),
            clearance=_sensitivity(
                body.get("clearance", base.clearance), f"agents.{name}.clearance"
            ),
        )

    projects: dict[str, ProjectSpec] = {}
    for name, body in (raw.get("projects") or {}).items():
        if not re.match(r"^[a-z0-9][a-z0-9-]{0,31}$", name):
            raise ValueError(
                f"projects.{name}: names use lowercase letters, digits and hyphens"
            )
        roots = tuple(
            Path(item).expanduser()
            for item in _str_tuple(body.get("roots", []), f"projects.{name}.roots")
        )
        projects[name] = ProjectSpec(
            name=name,
            title=str(body.get("title", name)),
            roots=roots,
            include=_str_tuple(
                body.get("include", ["**/*.md"]), f"projects.{name}.include"
            ),
            default_sensitivity=_sensitivity(
                body.get("default_sensitivity", CONFIDENTIAL),
                f"projects.{name}.default_sensitivity",
            ),
            confidential_globs=_str_tuple(
                body.get("confidential_globs", []),
                f"projects.{name}.confidential_globs",
            ),
        )

    ask_raw = raw.get("ask") or {}
    targets: dict[str, AskTarget] = {}
    for name, body in (ask_raw.get("targets") or {}).items():
        safe = normalise_agent(name)
        if safe == UNIDENTIFIED:
            raise ValueError(f"ask.targets.{name}: not a valid agent name")
        command = _str_tuple(body.get("command", []), f"ask.targets.{name}.command")
        if not command or not any("{prompt}" in part for part in command):
            raise ValueError(
                f"ask.targets.{name}.command: needs a program and a {{prompt}} placeholder"
            )
        if (
            safe not in agents
            or not Path(command[0]).is_absolute()
            or "{prompt}" in command[0]
        ):
            raise ValueError(
                "ask targets require a known agent and a fixed absolute executable"
            )
        targets[safe] = AskTarget(name=safe, command=command, cwd=body.get("cwd"))
    ask = AskSpec(
        enabled=bool(ask_raw.get("enabled", False)),
        timeout_seconds=int(ask_raw.get("timeout_seconds", 180)),
        max_per_hour=int(ask_raw.get("max_per_hour", 6)),
        targets=targets,
    )

    if ask.timeout_seconds < 1 or ask.max_per_hour < 1:
        raise ValueError("ask timeout and hourly budget must be positive")
    if not isinstance(ask_raw.get("enabled", False), bool) or not isinstance(
        raw.get("auto_index", False), bool
    ):
        raise ValueError("enabled and auto_index must be TOML booleans")
    for spec in projects.values():
        if any(not root.is_absolute() for root in spec.roots):
            raise ValueError("project roots must be absolute paths")
        if any(
            Path(pattern).is_absolute() or ".." in Path(pattern).parts
            for pattern in spec.include
        ):
            raise ValueError("project globs must stay within their root")
    return Settings(
        home=home,
        db_path=db_path,
        config_path=config_path,
        agent=normalise_agent(env.get("BRIDGE_AGENT")),
        agents=agents,
        projects=projects,
        ask=ask,
        auto_index=bool(raw.get("auto_index", False)),
    )
