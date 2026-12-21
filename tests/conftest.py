"""Shared fixtures. All knowledge base content here is synthetic test data."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ai_bridge.config import load_settings
from ai_bridge.store import Store

CONFIG = """
auto_index = true

[projects.demo]
title = "Demo (synthetic test data)"
roots = ["{kb}"]
include = ["**/*.md"]
default_sensitivity = "confidential"
confidential_globs = ["secret/**"]
{extra}
"""


def write_kb(root: Path) -> Path:
    (root / "secret").mkdir(parents=True, exist_ok=True)
    (root / "open.md").write_text(
        "# Open plan\n\nSensitivity: normal\n\nSynthetic test data.\n\n## Launch\n\nThe panelist pilot starts in March.\n",
        encoding="utf-8",
    )
    (root / "deal.md").write_text(
        "# Deal notes\n\nSynthetic test data.\n\n## Terms\n\nThe zebra cap was about A$300k in this synthetic note.\n",
        encoding="utf-8",
    )
    (root / "secret" / "skill.md").write_text(
        "# Skill\n\nSensitivity: normal\n\nSynthetic. The glob makes this confidential despite the header.\n",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def kb(tmp_path: Path) -> Path:
    return write_kb(tmp_path / "kb")


@pytest.fixture
def home(tmp_path: Path, kb: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    (h / "config.toml").write_text(CONFIG.format(kb=kb, extra=""), encoding="utf-8")
    return h


def make_settings(home: Path, agent: str):
    return load_settings({"BRIDGE_HOME": str(home), "BRIDGE_AGENT": agent})


@pytest.fixture
def store(home: Path) -> Store:
    s = Store(home / "bridge.db")
    yield s
    s.close()


def payload(result) -> dict:
    """The tool's return value from a CallToolResult."""
    data = result.structured_content
    if data is None:
        data = json.loads(result.content[0].text)
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    return data


def error_text(result) -> str:
    return " ".join(getattr(c, "text", "") for c in result.content)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    """Never let a real client configuration redirect a subprocess during a test."""
    for key in ("BRIDGE_AGENT", "BRIDGE_DB", "BRIDGE_CONFIG", "BRIDGE_ASK_DEPTH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BRIDGE_HOME", str(tmp_path / "isolated"))
