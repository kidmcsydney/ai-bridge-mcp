"""Exercise the owner-only log with a synthetic database and a real ephemeral listener."""

import json
import secrets
import sqlite3
from contextlib import closing
from http.client import HTTPConnection
from threading import Thread

import pytest

from ai_bridge.viewer import LOOPBACK, _connect, _feed, _LocalServer


@pytest.fixture
def viewer(store):
    with _LocalServer(store.db_path) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def fetch(viewer, path, *, authorised=True, method="GET", **headers):
    if authorised:
        headers["Authorization"] = "Bearer " + viewer.key
    with closing(HTTPConnection(*viewer.server_address, timeout=3)) as client:
        client.request(method, path, headers=headers)
        with client.getresponse() as response:
            return response.status, response.headers, response.read()


def test_viewer_protects_both_routes(viewer, store):
    store.send_message("chatgpt", "claude-code", "Synthetic confidential message")
    assert viewer.server_address[0] == LOOPBACK
    status, headers, html = fetch(viewer, "/", authorised=False)
    assert status == 200
    assert b"Synthetic confidential" not in html
    assert viewer.key.encode() not in html
    assert "nonce-" in headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    for path in ("/log", "/export"):
        assert fetch(viewer, path, authorised=False)[0] == 403
        assert (
            fetch(viewer, path, authorised=False, Authorization="Bearer example")[0]
            == 403
        )
        assert fetch(viewer, path, Host="example.invalid")[0] == 403
        assert fetch(viewer, path, Origin="https://example.invalid")[0] == 403
        assert fetch(viewer, path, **{"Sec-Fetch-Site": "cross-site"})[0] == 403
        assert fetch(viewer, path, method="POST")[0] == 405
        status, headers, body = fetch(viewer, path)
        assert status == 200 and b"Synthetic confidential message" in body
        assert "Access-Control-Allow-Origin" not in headers
        assert headers["Cache-Control"] == "no-store"
        assert fetch(viewer, path + "?tab=unknown")[0] == 400


def test_viewer_filters_thread_without_marking_read(viewer, store):
    first = store.send_message("chatgpt", "claude-code", "Synthetic first")
    store.send_message(
        "claude-code", "chatgpt", "Synthetic reply", reply_to=first["id"]
    )
    store.send_message("chatgpt", "antigravity", "Synthetic separate")
    data = json.loads(fetch(viewer, "/log?thread=" + str(first["thread_id"]))[2])
    assert [r["body"] for r in data["rows"]] == ["Synthetic first", "Synthetic reply"]
    assert data["total"] == 2
    assert data["counts"]["messages"] == 3
    assert json.loads(fetch(viewer, "/log?tab=handoffs")[2])["rows"] == []
    assert json.loads(fetch(viewer, "/log?q=reply&agent=antigravity")[2])["total"] == 0
    assert store.unread_count("claude-code", "confidential") == 1


def test_viewer_exports_masked_records_and_restricts_fields(viewer, store):
    value = secrets.token_hex(16)
    store.send_message("chatgpt", "claude-code", "Synthetic password=" + value)
    store.audit(
        "chatgpt", "stdio", "bridge_status", {"args": value}, True, 11, detail=value
    )
    request = store.begin_ask("chatgpt", "claude-code", 2, 60)
    store.finish_ask(request, "answered", "complete", duration_ms=13)
    status, headers, body = fetch(viewer, "/export?tab=all")
    assert status == 200 and "attachment" in headers["Content-Disposition"]
    assert value.encode() not in body
    rows = [json.loads(line) for line in body.splitlines()]
    assert {r["kind"] for r in rows} == {"messages", "requests", "activity"}
    assert b"[redacted]" in body
    assert value.encode() not in fetch(viewer, "/log")[2]


def test_viewer_cannot_write_or_initialise_database(store, tmp_path):
    missing = tmp_path / "missing.db"
    with pytest.raises(OSError):
        _feed(missing, {})
    assert not missing.exists()
    link = tmp_path / "link.db"
    link.symlink_to(store.db_path)
    with pytest.raises(OSError):
        _feed(link, {})
    with closing(_connect(store.db_path)) as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("INSERT INTO meta(key,value) VALUES ('synthetic','example')")


def test_viewer_shows_handoff_summary_and_usage_only(viewer, store):
    from ai_bridge import handoff

    handoff.init(store)
    marker = "synthetic-unshared"
    task = handoff.create(store, "chatgpt", session=marker)
    packet = {"summary": "Synthetic brief", "folder": marker, "sensitivity": "normal"}
    log = [
        {
            "agent": "claude-code",
            "result": "answered",
            "usage": {"output_tokens": 25},
            "private": marker,
        }
    ]
    with store.transaction() as db:
        db.execute(
            "UPDATE handoffs SET packet=?, log=?, state='answered', answer=? WHERE id=?",
            (json.dumps(packet), json.dumps(log), "Synthetic reply", task),
        )
    status, _, body = fetch(viewer, "/log?tab=handoffs")
    assert status == 200 and marker.encode() not in body
    row = json.loads(body)["rows"][0]
    assert row["body"] == "Synthetic brief\n\nSynthetic reply"
    assert row["dest"] == "claude-code"
    assert row["attempts"][0]["usage"] == {"output_tokens": 25}
