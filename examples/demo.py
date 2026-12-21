"""A synthetic exchange via two real stdio MCP processes. No provider accounts."""

import asyncio
import json
import sys
import tempfile

from mcp import Client, StdioServerParameters


def connection(agent, home):
    return Client(
        StdioServerParameters(
            command=sys.executable,
            args=["-I", "-m", "ai_bridge", "serve"],
            env={
                "BRIDGE_HOME": home,
                "BRIDGE_AGENT": agent,
                "BRIDGE_CONFIG": home + "/config.toml",
                "BRIDGE_DB": home + "/bridge.db",
            },
        )
    )


async def call(client, name, **arguments):
    result = await client.call_tool(name, arguments)
    if result.is_error:
        raise RuntimeError(f"{name} failed in the synthetic workspace")
    data = result.structured_content
    if data is None:
        data = json.loads(result.content[0].text)
    return data.get("result", data)


async def demo():
    with tempfile.TemporaryDirectory(prefix="synthetic-bridge-") as home:
        async with connection("chatgpt", home) as sender:
            who = await call(sender, "bridge_status")
            print("Sender", who["you"])
            message = await call(
                sender,
                "bridge_send_message",
                to="claude-code",
                body="Synthetic demo. Please review the release checklist.",
            )
        async with connection("claude-code", home) as receiver:
            inbox = await call(receiver, "bridge_read_inbox")
            (first,) = inbox["messages"]
            assert first["id"] == message["id"] and first["from"] == "chatgpt"
            print("Received", first["body"])
            await call(
                receiver,
                "bridge_send_message",
                to="chatgpt",
                reply_to=first["id"],
                body="Synthetic reply. Checklist reviewed.",
            )
        async with connection("chatgpt", home) as sender:
            thread = await call(
                sender, "bridge_read_thread", thread_id=message["thread_id"]
            )
            assert [item["from"] for item in thread["messages"]] == [
                "chatgpt",
                "claude-code",
            ]
            print("Reply", thread["messages"][1]["body"])
    print("Temporary workspace removed.")


if __name__ == "__main__":
    asyncio.run(demo())
