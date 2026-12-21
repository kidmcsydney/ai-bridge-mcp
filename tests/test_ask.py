"""Live ask tests. The targets are harmless local programs (echo, sleep), not stand-ins for results."""

import os

import anyio
import pytest
from conftest import CONFIG, make_settings

from mcp import Client

from ai_bridge.ask import run_ask
from ai_bridge.server import create_server
from ai_bridge.store import BridgeError, Store

ASK = """
[ask]
enabled = true
timeout_seconds = 2
max_per_hour = 10

[ask.targets.chatgpt]
command = ["/bin/echo", "{prompt}"]

[ask.targets.antigravity]
command = ["/bin/sh", "-c", "sleep 30", "{prompt}"]

[ask.targets.claude-desktop]
command = ["/definitely/not/here", "{prompt}"]
"""


@pytest.fixture
def ask_home(home, kb):
    (home / "config.toml").write_text(CONFIG.format(kb=kb, extra=ASK), encoding="utf-8")
    return home


def test_ask_answered_and_logged_as_messages(ask_home):
    settings = make_settings(ask_home, "claude-code")
    store = Store(settings.db_path)
    result = anyio.run(
        run_ask,
        settings,
        store,
        "claude-code",
        "chatgpt",
        "Synthetic: what is 2 plus 2?",
    )
    assert result["status"] == "answered" and result["ended_by"] == "completed"
    assert "Synthetic: what is 2 plus 2?" in result["answer"]
    inbox = store.read_inbox("claude-code", "confidential")["messages"]
    assert (
        inbox[0]["id"] == result["answer_message_id"] and inbox[0]["from"] == "chatgpt"
    )
    row = store.list_asks(1)[0]
    assert row["status"] == "answered" and row["exit_code"] == 0
    store.close()


def test_ask_timeout_is_capped_and_process_killed(ask_home):
    settings = make_settings(ask_home, "claude-code")
    store = Store(settings.db_path)
    result = anyio.run(
        run_ask, settings, store, "claude-code", "antigravity", "Synthetic question"
    )
    assert result["status"] == "capped" and result["ended_by"] == "timeout after 2 s"
    assert result["duration_ms"] < 10000
    pid = store.list_asks(1)[0]["pid"]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    store.close()


def test_missing_command_fails_cleanly(ask_home):
    settings = make_settings(ask_home, "claude-code")
    store = Store(settings.db_path)
    result = anyio.run(
        run_ask, settings, store, "claude-code", "claude-desktop", "Synthetic"
    )
    assert result["status"] == "failed" and "command not found" in result["ended_by"]
    # the slot is released afterwards
    again = anyio.run(
        run_ask, settings, store, "claude-code", "chatgpt", "Synthetic again"
    )
    assert again["status"] == "answered"
    store.close()


def test_ask_refused_inside_an_ask_and_when_off(ask_home, home, monkeypatch):
    settings = make_settings(ask_home, "claude-code")
    store = Store(settings.db_path)
    monkeypatch.setenv("BRIDGE_ASK_DEPTH", "1")
    with pytest.raises(BridgeError, match="started by an ask"):
        anyio.run(run_ask, settings, store, "claude-code", "chatgpt", "x")
    monkeypatch.delenv("BRIDGE_ASK_DEPTH")
    with pytest.raises(BridgeError, match="ask yourself"):
        anyio.run(run_ask, settings, store, "chatgpt", "chatgpt", "x")
    store.close()


def test_ask_tool_only_listed_when_enabled(ask_home, tmp_path, kb):
    async def tools_for(home_dir):
        settings = make_settings(home_dir, "claude-code")
        store = Store(settings.db_path)
        async with Client(create_server(settings, store, "stdio")) as client:
            names = {t.name for t in (await client.list_tools()).tools}
        store.close()
        return names

    assert "bridge_ask_agent" in anyio.run(tools_for, ask_home)
    off_home = tmp_path / "off"
    off_home.mkdir()
    (off_home / "config.toml").write_text(
        CONFIG.format(kb=kb, extra=""), encoding="utf-8"
    )
    assert "bridge_ask_agent" not in anyio.run(tools_for, off_home)
