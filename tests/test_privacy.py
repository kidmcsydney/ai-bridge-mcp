"""Security boundaries exercised with temporary, synthetic data only."""

import json
import os
import stat
import subprocess
import sys

import anyio
import pytest
from conftest import make_settings, payload
from mcp import Client

from ai_bridge.config import load_settings
from ai_bridge.kb import index_all
from ai_bridge.server import create_server
from ai_bridge.store import BridgeError, Store


def test_default_setup_and_generated_client(tmp_path):
    home = tmp_path / "synthetic"
    env = {**os.environ, "BRIDGE_HOME": str(home)}
    cli = [sys.executable, "-I", "-m", "ai_bridge"]
    subprocess.run([*cli, "init-config"], env=env, check=True)
    settings = load_settings(env)
    assert (
        not settings.ask.enabled and not settings.projects and not settings.auto_index
    )
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    for path in (settings.db_path, settings.config_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    client = subprocess.check_output([*cli, "client", "--agent", "muse"], env=env)
    entry = json.loads(client)["mcpServers"]["bridge"]
    assert entry["env"] == {"BRIDGE_HOME": str(home), "BRIDGE_AGENT": "muse"}
    assert entry["args"] == ["-I", "-m", "ai_bridge", "serve"]
    blocked = subprocess.run(
        [*cli, "serve-http", "--port", "1"], capture_output=True, env=env, timeout=5
    )
    assert blocked.returncode == 2 and b"HTTP is disabled" in blocked.stderr


def test_identity_and_audit_exclude_content(home, store):
    async def check():
        async with Client(
            create_server(make_settings(home, "unknown-client"), store)
        ) as unknown:
            assert payload(await unknown.call_tool("bridge_status", {}))["warning"]
            result = await unknown.call_tool("bridge_read_inbox", {})
            assert result.is_error
        async with Client(
            create_server(make_settings(home, "claude-code"), store)
        ) as sender:
            denied = await sender.call_tool(
                "bridge_send_message", {"to": "muse", "body": "synthetic_text"}
            )
            assert denied.is_error
            sent = await sender.call_tool(
                "bridge_send_message", {"to": "chatgpt", "body": "synthetic_text"}
            )
            assert not sent.is_error
            await sender.call_tool("bridge_search", {"query": "synthetic_text"})
        assert "synthetic_text" not in json.dumps(store.list_audit(10))

    anyio.run(check)


def test_no_private_thread_join_or_downgrade(store):
    message = store.send_message("chatgpt", "claude-code", "Synthetic")
    for sender, to, sensitivity in [
        ("antigravity", "chatgpt", "confidential"),
        ("claude-code", "all", "confidential"),
        ("claude-code", "chatgpt", "normal"),
    ]:
        with pytest.raises(BridgeError, match="reply_to"):
            store.send_message(
                sender, to, "Synthetic", reply_to=message["id"], sensitivity=sensitivity
            )
    note = store.save_note("chatgpt", "Synthetic", "confidential note")
    with pytest.raises(BridgeError, match="confidential"):
        store.update_note(
            "chatgpt", "confidential", note["id"], 1, sensitivity="normal"
        )


def test_no_index_escape_or_stale_classification(home, kb, store):
    outside = home / "outside.md"
    outside.write_text("Synthetic. Excluded.")
    (kb / "linked.md").symlink_to(outside)
    (kb / "hard.md").hardlink_to(outside)
    (kb / ".hidden.md").write_text("Synthetic. Excluded.")
    original = make_settings(home, "chatgpt")
    assert index_all(store, original)[0].added == 3
    assert store.list_documents("normal")["total"] == 1
    cfg = original.config_path
    cfg.write_text(cfg.read_text().replace("secret/**", "*"))
    index_all(store, make_settings(home, "chatgpt"))
    assert store.list_documents("normal")["total"] == 0
    cfg.write_text(cfg.read_text().replace("**/*.md", "../*.md"))
    with pytest.raises(ValueError, match="globs"):
        make_settings(home, "chatgpt")


def test_database_link_is_refused(tmp_path):
    target = tmp_path / "outside"
    target.write_text("Synthetic. Original.")
    path = tmp_path / "bridge.db"
    path.symlink_to(target)
    with pytest.raises(OSError):
        Store(path)
    assert target.read_text() == "Synthetic. Original."


def test_local_settings_cannot_be_redirected_by_a_project(tmp_path):
    with pytest.raises(ValueError, match="absolute paths"):
        load_settings({"BRIDGE_HOME": "relative"})
    target = tmp_path / "synthetic.toml"
    target.write_text("auto_index = true")
    cfg = tmp_path / "config.toml"
    cfg.symlink_to(target)
    with pytest.raises(ValueError, match="symbolic links"):
        load_settings({"BRIDGE_HOME": str(tmp_path)})
