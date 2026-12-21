"""Synthetic handoffs. No credentials, installed provider CLIs or network access needed."""

import json
import os
import time

import pytest

from ai_bridge import handoff
from ai_bridge.config import CONFIDENTIAL, NORMAL, load_settings
from ai_bridge.store import BridgeError


@pytest.fixture
def settings(home):
    project = home.parent / "project"
    project.mkdir()
    (home / "config.toml").write_text(
        "[ask]\nenabled = true\n[handoff]\nlocal_only = true\n"
        f"edit_roots = [{json.dumps(str(project.resolve()))}]\n"
    )
    return load_settings(
        {"BRIDGE_HOME": str(home.resolve()), "BRIDGE_AGENT": "chatgpt"}
    )


def test_off_by_default(home, store):
    settings = load_settings({"BRIDGE_HOME": str(home)})
    assert not handoff.local(settings)
    assert handoff.targets(settings) == []
    with pytest.raises(BridgeError, match="disabled"):
        handoff.submit(settings, store, "chatgpt", "now", summary="Synthetic example")


def test_workspace_requires_an_operator_owned_regular_file(settings):
    path = settings.home / "workspace.md"
    assert not handoff.layout(settings)
    path.write_text("Synthetic shared guidance")
    path.chmod(0o600)
    assert "Synthetic shared guidance" in handoff.layout(settings)
    path.chmod(0o666)
    with pytest.raises(BridgeError, match="owned"):
        handoff.layout(settings)
    path.unlink()
    path.symlink_to(settings.config_path)
    with pytest.raises(BridgeError, match="regular"):
        handoff.layout(settings)


def test_rules_and_quota_ordering():
    assert handoff.pressure(89.99, 89.99) == ""
    assert handoff.pressure(90, None) == "context"
    assert handoff.pressure(90, 90) == "quota"
    assert handoff.pressure(None, 100) == "quota"
    assert not handoff.pressure(101, -3)
    routes = list(handoff.routes("claude-code", "claude-fable-5-2", "quota", NORMAL))
    assert routes[0] == ("chatgpt", "gpt-6.3-astra", "ultra")
    assert not any(r[0] == "claude-code" for r in routes)
    assert [r[1] for r in routes if r[0] == "antigravity"][:3] == [
        "gemini-4-neon-xhigh",
        "gemini-4-carbon-high",
        "gemini-helium-xhigh",
    ]
    assert routes[-1][0] == "muse"
    assert not list(handoff.routes("chatgpt", "", "manual", CONFIDENTIAL, "muse"))


def test_measure_excludes_expired_or_disabled_signals():
    assert handoff.measure(
        {
            "context_window": {"used_percentage": 25},
            "rate_limits": {
                "primary": {"resets_at": time.time() - 120, "used_percent": 95},
                "secondary": {"used_percentage": 50},
            },
            "quota": {
                "gemini-synthetic": {"disabled": True, "remaining_fraction": 0.02}
            },
        }
    ) == (25, 50)
    assert handoff.measure(
        {"quota": {"gemini-synthetic": {"remaining_fraction": 0.1}}}
    ) == (None, 90)
    assert handoff.measure({"tokens": 300000}) == (None, None)


def test_checkpoint_identity_secrets_and_clearance(settings, store):
    summary = "Synthetic plan"
    result = handoff.submit(
        settings, store, "chatgpt", "checkpoint", summary=summary, context_pct=89
    )
    key = result["task_id"]
    assert result["state"] == "ready"
    with pytest.raises(BridgeError, match="No such task"):
        handoff.submit(settings, store, "claude-code", "status", key)
    with pytest.raises(BridgeError, match="Remove secrets"):
        handoff.submit(
            settings,
            store,
            "chatgpt",
            "checkpoint",
            key,
            summary="password=" + os.urandom(8).hex(),
        )
    assert (
        json.loads(handoff.job(store, "chatgpt", key)["packet"])["summary"] == summary
    )
    with pytest.raises(BridgeError, match="clearance"):
        handoff.submit(
            settings,
            store,
            "muse",
            "checkpoint",
            summary=summary,
            sensitivity=CONFIDENTIAL,
        )


def test_no_configured_clients_means_no_execution(settings, store):
    result = handoff.submit(
        settings,
        store,
        "chatgpt",
        "checkpoint",
        summary="Synthetic transfer",
        quota_pct=90,
    )
    key = result["task_id"]
    for _ in range(100):
        result = handoff.submit(settings, store, "chatgpt", "status", key)
        if result["state"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert result["state"] == "failed"
    assert result["reason"] == "quota"
    assert "No eligible target" in result["answer"]
    assert store.list_asks() == []
    assert handoff.submit(settings, store, "chatgpt", "now", key) == result


def test_edit_scope_and_links(settings):
    root = settings.home.parent / "project"
    path = root / "example.md"
    path.write_text("Synthetic")
    (root / "sub").mkdir()
    assert (
        handoff.verify_paths(settings, str(root), ["example.md", "sub/new.py"]) == root
    )
    with pytest.raises(BridgeError):
        handoff.verify_paths(settings, str(root / "sub"), ["new.py"])
    (root / "linked").symlink_to(root / "sub")
    (root / "other.txt").hardlink_to(path)
    for unsafe in (
        "example.md",
        "other.txt",
        "linked/name.md",
        "../outside",
        ".env",
        ".git/config",
        "id_rsa",
        "AGENTS.md",
        "sub/CLAUDE.md",
        "settings.json",
        "credentials.json",
        "/file",
    ):
        with pytest.raises(BridgeError):
            handoff.verify_paths(settings, str(root), [unsafe])


def test_stale_and_ambiguous_edits_do_not_write(settings):
    root = settings.home.parent / "project"
    path = root / "example.md"
    path.write_text("Synthetic text")
    packet = {"folder": str(root), "files": [path.name]}
    originals = {path.name: path.read_text()}
    for change in (
        {"path": "other.md", "before": "", "after": "text"},
        {"path": path.name, "before": "t", "after": "x"},
        {"path": path.name, "before": "text", "after": "x" * 2000},
    ):
        state, _ = handoff.apply_edits(
            settings, packet, "sample", originals, json.dumps({"edits": [change]})
        )
        assert state == "draft"
    with handoff._parent(root, path.name) as (fd, leaf):
        with pytest.raises(BridgeError, match="changed"):
            handoff._write(fd, leaf, "stale", "Unapproved replacement")
    assert path.read_text() == originals[path.name]


def test_untrusted_cli_paths_ignored(settings):
    with settings.config_path.open("a") as config:
        config.write('[handoff.executables]\nchatgpt = "codex"\nmuse = "/bin/echo"\n')
    assert handoff.targets(settings) == []


def test_hook_creates_new_task_without_storing_prompt(settings, store, capsys):
    data = {
        "session_id": "synthetic",
        "hook_event_name": "UserPromptSubmit",
        "prompt": "Private example",
    }
    handoff.hook(settings, "chatgpt", "hook", data)
    result = json.loads(capsys.readouterr().out)
    row = store.query("SELECT * FROM handoffs")[0]
    assert row["id"] in result["hookSpecificOutput"]["additionalContext"]
    assert not row["packet"]
    assert "Private example" not in str(dict(row))
    handoff.hook(settings, "chatgpt", "hook", data)
    assert handoff.job(store, "chatgpt", row["id"])["state"] == "superseded"


@pytest.mark.parametrize(
    "agent, events",
    [
        (
            "chatgpt",
            [
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Synthetic reply"},
                },
                {"type": "turn.completed", "usage": {"output_tokens": 2}},
            ],
        ),
        (
            "claude-code",
            [
                {
                    "type": "result",
                    "subtype": "success",
                    "result": "Synthetic reply",
                    "usage": {"output_tokens": 2},
                }
            ],
        ),
        (
            "antigravity",
            [
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "Synthetic reply",
                        "usage": {"output_tokens": 2},
                    },
                }
            ],
        ),
        (
            "muse",
            [
                {
                    "payload_type": "run.usage",
                    "payload": {"models": [{"output_tokens": 2}]},
                },
                {
                    "payload_type": "run.terminal.completed",
                    "payload": {"text": "Synthetic reply"},
                },
            ],
        ),
    ],
)
def test_adapter_receipts(agent, events):
    answer, usage = handoff.unpack(agent, "\n".join(map(json.dumps, events)))
    assert answer == "Synthetic reply"
    assert usage == {"output_tokens": 2}
    assert handoff.unpack(agent, "unstructured CLI message")[0] == ""


def test_meter_discards_untrusted_fields():
    assert handoff.measure(
        {
            "context_window": {"used_percentage": "Synthetic content"},
            "quota": {"gemini-synthetic": {"remaining_fraction": -1}},
            "rate_limits": {
                "primary": {"used_percent": 101},
                "secondary": {"used_percent": 91},
            },
        }
    ) == (None, 91)


def test_apply_snapshot_write_and_readback_in_temporary_folder(settings):
    root = settings.home.parent / "project"
    with handoff._parent(root, "example.md") as (fd, leaf):
        handoff._write(fd, leaf, None, "Synthetic draft")
        handoff._write(fd, leaf, "Synthetic draft", "Synthetic revision")
        assert handoff._read(fd, leaf) == "Synthetic revision"
    assert (root / "example.md").read_text() == "Synthetic revision"


def test_preserve_target_and_refuse_changes_without_a_summary(settings, store):
    result = handoff.submit(
        settings,
        store,
        "chatgpt",
        "checkpoint",
        summary="Synthetic restricted task",
        target="claude-code",
    )
    key = result["task_id"]
    handoff.submit(
        settings, store, "chatgpt", "checkpoint", key, summary="Synthetic progress"
    )
    assert (
        json.loads(handoff.job(store, "chatgpt", key)["packet"])["target"]
        == "claude-code"
    )
    for changes in (
        {"target": "muse"},
        {"sensitivity": NORMAL},
        {"folder": "example"},
        {"timeout": 30},
    ):
        with pytest.raises(BridgeError, match="fresh summary"):
            handoff.submit(settings, store, "chatgpt", "now", key, **changes)
    assert handoff.job(store, "chatgpt", key)["state"] == "ready"


def test_quota_ping_pong_is_blocked_across_agents_and_new_ids(settings, store):
    from ai_bridge.store import Store

    first = handoff.submit(
        settings,
        store,
        "chatgpt",
        "checkpoint",
        summary="Synthetic task A",
        target="claude-code",
        quota_pct=90,
    )
    assert first["state"] in ("queued", "running", "failed")
    # The real background worker finds no eligible adapter in this isolated config.
    for _ in range(100):
        first = handoff.submit(settings, store, "chatgpt", "status", first["task_id"])
        if first["state"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert first["state"] == "failed" and "No eligible target" in first["answer"]
    other = Store(settings.db_path)
    try:
        blocked = handoff.submit(
            settings,
            other,
            "claude-code",
            "checkpoint",
            summary=" Synthetic   task A\n",
            target="chatgpt",
            quota_pct=95,
        )
    finally:
        other.close()
    assert blocked["task_id"] != first["task_id"]
    assert blocked["state"] == "blocked"
    assert blocked["reason"] == "checkpoint_cooldown"
    assert "No worker started" in blocked["instruction"]
    assert (
        time.time() < blocked["retry_at"] <= time.time() + handoff.CHECKPOINT_COOLDOWN
    )
    assert blocked["attempts"] == []
    assert handoff.job(store, "claude-code", blocked["task_id"])["worker"] is None
    assert (
        handoff.submit(settings, store, "claude-code", "now", blocked["task_id"])
        == blocked
    )
    repeat = handoff.submit(
        settings, store, "antigravity", "now", summary="Synthetic task A"
    )
    assert repeat["state"] == "blocked" and repeat["retry_at"] == blocked["retry_at"]
    assert store.list_asks() == []


def test_normal_dispatch_refresh_expiry_and_distinct_scopes(settings, store):
    def save(summary, agent="chatgpt", **kwargs):
        return handoff.submit(
            settings, store, agent, "checkpoint", summary=summary, **kwargs
        )["task_id"]

    first = save("Synthetic draft")
    refreshed = handoff.submit(
        settings,
        store,
        "chatgpt",
        "checkpoint",
        first,
        summary="Synthetic revision",
        context_pct=89,
    )
    assert refreshed["state"] == "ready"
    assert not store.query("SELECT * FROM handoff_cooldowns")
    assert handoff._queue(store, "chatgpt", first, "manual")
    assert handoff.job(store, "chatgpt", first)["state"] == "queued"
    assert not handoff._queue(store, "chatgpt", first, "manual")
    assert handoff.job(store, "chatgpt", first)["state"] == "queued"
    for text in ["Synthetic draft", "Synthetic independent"]:
        assert handoff._queue(store, "chatgpt", save(text), "context")
    # Clearance boundaries must not disclose that a confidential task exists.
    normal = save("Synthetic revision", "muse")
    assert handoff._queue(store, "muse", normal, "quota")
    # Age the persisted reservations without replacing the production clock.
    store.query("UPDATE handoff_cooldowns SET expires=?", [time.time() - 1])
    fresh = save("Synthetic revision", "claude-code")
    assert handoff._queue(store, "claude-code", fresh, "quota")
    assert len(store.query("SELECT * FROM handoff_cooldowns")) == 1


def test_concurrent_dispatch_claims_one_slot_across_connections(settings, store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from ai_bridge.store import Store

    agents = ("chatgpt", "claude-code")
    keys = [
        handoff.submit(settings, store, agent, "checkpoint", summary="Synthetic race")[
            "task_id"
        ]
        for agent in agents
    ]
    barrier = Barrier(2)

    def claim(pair):
        agent, key = pair
        connection = Store(settings.db_path)
        try:
            barrier.wait(timeout=5)
            return handoff._queue(connection, agent, key, "quota")
        finally:
            connection.close()

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(claim, zip(agents, keys))) == [False, True]
    assert sorted(
        row["state"] for row in store.query("SELECT state FROM handoffs")
    ) == ["blocked", "queued"]


def test_hook_reports_block_instead_of_claiming_transfer(settings, store, capsys):
    source = handoff.submit(
        settings, store, "chatgpt", "checkpoint", summary="Synthetic hook"
    )
    assert handoff._queue(store, "chatgpt", source["task_id"], "quota")
    event = {"session_id": "synthetic-turn", "hook_event_name": "UserPromptSubmit"}
    handoff.hook(settings, "claude-code", "hook", event)
    capsys.readouterr()
    key = store.query("SELECT id FROM handoffs WHERE owner='claude-code'")[0]["id"]
    handoff.submit(
        settings, store, "claude-code", "checkpoint", key, summary="Synthetic hook"
    )
    event.update(
        hook_event_name="PostToolBatch", rate_limits={"primary": {"used_percent": 99}}
    )
    handoff.hook(settings, "claude-code", "hook", event)
    output = json.loads(capsys.readouterr().out)
    assert output["continue"] is False
    assert "blocked" in output["stopReason"] and "requested" not in output["stopReason"]
    assert (
        handoff.submit(settings, store, "claude-code", "status", key)["state"]
        == "blocked"
    )
