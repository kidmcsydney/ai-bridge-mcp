"""In-process MCP tests: real MCPServer instances and the SDK client, sharing one database file."""

import anyio
from conftest import error_text, make_settings, payload

from mcp import Client

from ai_bridge.kb import index_all
from ai_bridge.server import create_server
from ai_bridge.store import Store

TOOLS = {
    "bridge_status",
    "bridge_send_message",
    "bridge_read_inbox",
    "bridge_read_thread",
    "bridge_search",
    "bridge_list_documents",
    "bridge_read_document",
    "bridge_save_note",
    "bridge_read_note",
    "bridge_update_note",
    "bridge_list_notes",
}


def server_for(home, agent):
    settings = make_settings(home, agent)
    store = Store(settings.db_path)
    return create_server(settings, store, "stdio"), store, settings


def test_tool_list_and_annotations(home):
    async def main():
        server, store, _ = server_for(home, "chatgpt")
        async with Client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) == TOOLS
            assert tools["bridge_search"].annotations.read_only_hint is True
            assert tools["bridge_send_message"].annotations.read_only_hint is False
            assert "bridge_read_inbox" in (client.instructions or "")
        store.close()

    anyio.run(main)


def test_message_passes_between_two_clients(home):
    async def main():
        a, sa, _ = server_for(home, "chatgpt")
        b, sb, _ = server_for(home, "claude-code")
        c, sc, _ = server_for(home, "antigravity")
        async with Client(a) as ca, Client(b) as cb, Client(c) as cc:
            sent = payload(
                await ca.call_tool(
                    "bridge_send_message",
                    {
                        "to": "claude-code",
                        "subject": "sync",
                        "body": "Synthetic: build 42 passed.",
                    },
                )
            )
            assert sent["sensitivity"] == "confidential"
            inbox = payload(await cb.call_tool("bridge_read_inbox", {}))
            assert [m["body"] for m in inbox["messages"]] == [
                "Synthetic: build 42 passed."
            ]
            assert inbox["messages"][0]["from"] == "chatgpt"
            assert (
                payload(await cb.call_tool("bridge_read_inbox", {}))["messages"] == []
            )
            assert (
                payload(await cc.call_tool("bridge_read_inbox", {}))["messages"] == []
            )
            reply = payload(
                await cb.call_tool(
                    "bridge_send_message",
                    {"to": "chatgpt", "body": "Thanks", "reply_to": sent["id"]},
                )
            )
            thread = payload(
                await ca.call_tool(
                    "bridge_read_thread", {"thread_id": sent["thread_id"]}
                )
            )
            assert [m["from"] for m in thread["messages"]] == ["chatgpt", "claude-code"]
            assert reply["thread_id"] == sent["thread_id"]
        for s in (sa, sb, sc):
            s.close()

    anyio.run(main)


def test_errors_come_back_as_tool_errors(home):
    async def main():
        server, store, _ = server_for(home, "chatgpt")
        async with Client(server) as client:
            bad = await client.call_tool(
                "bridge_send_message", {"to": "nobody", "body": "x"}
            )
            assert bad.is_error and "unknown recipient" in error_text(bad)
            self_send = await client.call_tool(
                "bridge_send_message", {"to": "chatgpt", "body": "x"}
            )
            assert self_send.is_error
        audit = store.list_audit(5)
        assert audit[0]["ok"] == 0 and "chatgpt" == audit[0]["agent"]
        store.close()

    anyio.run(main)


def test_muse_sees_only_normal_items(home):
    async def main():
        settings = make_settings(home, "claude-code")
        store = Store(settings.db_path)
        index_all(store, settings)
        store.close()
        cc, s1, _ = server_for(home, "claude-code")
        mu, s2, _ = server_for(home, "muse")
        async with Client(cc) as c1, Client(mu) as c2:
            await c1.call_tool(
                "bridge_save_note", {"title": "Deal", "body": "Synthetic zebra terms"}
            )
            await c1.call_tool(
                "bridge_save_note",
                {
                    "title": "Plan",
                    "body": "Synthetic zebra launch",
                    "sensitivity": "normal",
                },
            )
            found = payload(await c2.call_tool("bridge_search", {"query": "zebra"}))
            kinds = sorted((r["kind"], r["title"]) for r in found["results"])
            assert kinds == [("note", "Plan")]
            docs = payload(await c2.call_tool("bridge_list_documents", {}))
            assert [d["rel_path"] for d in docs["documents"]] == ["open.md"]
            denied = await c2.call_tool("bridge_read_document", {"path": "deal.md"})
            assert denied.is_error
            refused = await c2.call_tool(
                "bridge_save_note",
                {"title": "x", "body": "y", "sensitivity": "confidential"},
            )
            assert refused.is_error and "clearance is normal" in error_text(refused)
            status = payload(await c2.call_tool("bridge_status", {}))
            assert status["you"] == "muse" and status["clearance"] == "normal"
        s1.close()
        s2.close()

    anyio.run(main)


def test_read_document_in_windows(home):
    async def main():
        settings = make_settings(home, "claude-code")
        store = Store(settings.db_path)
        index_all(store, settings)
        server = create_server(settings, store, "stdio")
        async with Client(server) as client:
            hit = payload(
                await client.call_tool(
                    "bridge_search", {"query": "zebra cap", "kinds": ["documents"]}
                )
            )["results"][0]
            part = payload(
                await client.call_tool(
                    "bridge_read_document", {"document_id": hit["id"], "max_chars": 500}
                )
            )
            assert part["path"] == "deal.md" and "zebra cap" in part["text"]
            assert part["has_more"] is False
        store.close()

    anyio.run(main)


def test_unidentified_client_is_flagged(home):
    async def main():
        settings = make_settings(home, "")
        store = Store(settings.db_path)
        server = create_server(settings, store, "stdio")
        async with Client(server) as client:
            status = payload(await client.call_tool("bridge_status", {}))
            assert (
                status["you"] == "unidentified" and "BRIDGE_AGENT" in status["warning"]
            )
        store.close()

    anyio.run(main)
