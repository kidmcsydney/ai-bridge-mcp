import time

import pytest

from ai_bridge.store import BridgeError, fts_query


def test_fts_query_quotes_every_word():
    assert fts_query('cap "OR" NEAR(') == '"cap" AND "OR" AND "NEAR"'
    assert fts_query("loan terms", "or") == '"loan" OR "terms"'
    assert fts_query("  ... ") is None


def test_message_round_trip_marks_read(store):
    sent = store.send_message("chatgpt", "claude-code", "Synthetic hello", subject="hi")
    assert sent["thread_id"] == sent["id"]
    first = store.read_inbox("claude-code", "confidential")
    assert [m["body"] for m in first["messages"]] == ["Synthetic hello"]
    assert first["messages"][0]["from"] == "chatgpt"
    assert store.read_inbox("claude-code", "confidential")["messages"] == []
    assert (
        store.read_inbox("chatgpt", "confidential")["messages"] == []
    )  # sender does not get its own message
    assert (
        store.read_inbox("antigravity", "confidential")["messages"] == []
    )  # not addressed to it


def test_reply_joins_thread(store):
    first = store.send_message("chatgpt", "claude-code", "question")
    reply = store.send_message("claude-code", "chatgpt", "answer", reply_to=first["id"])
    assert reply["thread_id"] == first["id"]
    thread = store.read_thread("chatgpt", "confidential", first["id"])
    assert [m["body"] for m in thread] == ["question", "answer"]
    with pytest.raises(BridgeError):
        store.send_message("chatgpt", "claude-code", "x", reply_to=9999)


def test_confidential_messages_hidden_from_normal_clearance(store):
    store.send_message("claude-code", "all", "secret plan", sensitivity="confidential")
    store.send_message("claude-code", "all", "public plan", sensitivity="normal")
    muse = store.read_inbox("muse", "normal")["messages"]
    assert [m["body"] for m in muse] == ["public plan"]
    gemini = store.read_inbox("antigravity", "confidential")["messages"]
    assert [m["body"] for m in gemini] == ["secret plan", "public plan"]
    assert store.unread_count("muse", "normal") == 0


def test_note_versions_and_conflict(store):
    note = store.save_note(
        "chatgpt", "Decision", "v1 body", project="demo", tags="decision"
    )
    updated = store.update_note(
        "claude-code", "confidential", note["id"], 1, body="v2 body"
    )
    assert updated["version"] == 2
    with pytest.raises(BridgeError, match="version 2, not 1"):
        store.update_note("antigravity", "confidential", note["id"], 1, body="stale")
    got = store.get_note(note["id"], "confidential")
    assert got["body"] == "v2 body" and got["updated_by"] == "claude-code"
    history = store.query(
        "SELECT version FROM note_history WHERE note_id = ? ORDER BY version",
        [note["id"]],
    )
    assert [r["version"] for r in history] == [1, 2]


def test_confidential_note_hidden_from_normal(store):
    note = store.save_note("chatgpt", "Deal", "body", sensitivity="confidential")
    with pytest.raises(BridgeError):
        store.get_note(note["id"], "normal")
    assert store.list_notes("normal")["total"] == 0


def test_search_falls_back_to_any_word(store):
    store.save_note("chatgpt", "Zebra", "the zebra crossing", sensitivity="normal")
    strict = store.search("muse", "normal", "zebra crossing")
    assert strict["match"] == "all words" and strict["results"]
    loose = store.search("muse", "normal", "zebra unicorn")
    assert loose["match"] == "any word" and loose["results"][0]["kind"] == "note"


def test_tokens_hash_and_revoke(store):
    token_id, token = store.create_token("muse", "test")
    assert token.startswith("brg_")
    assert store.agent_for_token(token) == "muse"
    assert store.agent_for_token(token + "x") is None
    rows = store.query("SELECT token_sha256 FROM tokens")
    assert token not in rows[0]["token_sha256"]
    assert store.revoke_token(token_id)
    assert store.agent_for_token(token) is None


def test_ask_slot_is_single_flight_and_budgeted(store):
    first = store.begin_ask(
        "chatgpt", "claude-code", max_per_hour=2, stale_after_seconds=600
    )
    with pytest.raises(BridgeError, match="another ask is running"):
        store.begin_ask(
            "antigravity", "chatgpt", max_per_hour=2, stale_after_seconds=600
        )
    store.finish_ask(first, "answered", "completed")
    second = store.begin_ask(
        "antigravity", "chatgpt", max_per_hour=2, stale_after_seconds=600
    )
    store.finish_ask(second, "answered", "completed")
    with pytest.raises(BridgeError, match="hourly ask budget spent"):
        store.begin_ask(
            "chatgpt", "claude-code", max_per_hour=2, stale_after_seconds=600
        )


def test_stale_running_ask_is_released(store):
    stuck = store.begin_ask(
        "chatgpt", "claude-code", max_per_hour=5, stale_after_seconds=600
    )
    store.query(
        "UPDATE asks SET started_epoch = ? WHERE id = ?",
        [time.time() - 3600 * 2, stuck],
    )
    fresh = store.begin_ask(
        "antigravity", "chatgpt", max_per_hour=5, stale_after_seconds=600
    )
    assert fresh != stuck
    row = store.query("SELECT status, ended_by FROM asks WHERE id = ?", [stuck])[0]
    assert (row["status"], row["ended_by"]) == ("abandoned", "stale")


def test_audit_records_calls(store):
    store.audit("chatgpt", "stdio", "bridge_status", {}, True, 3)
    rows = store.list_audit(5)
    assert rows[0]["tool"] == "bridge_status" and rows[0]["ok"] == 1
