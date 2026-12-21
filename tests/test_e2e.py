"""End to end: real server processes over stdio and streamable HTTP, as the desktop clients run them."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

import anyio
import httpx2
import pytest
from conftest import payload

from mcp import Client, ClientSession, StdioServerParameters
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client


def stdio_params(home, agent: str) -> StdioServerParameters:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", ""),
        "BRIDGE_HOME": str(home),
        "BRIDGE_AGENT": agent,
    }
    return StdioServerParameters(
        command=sys.executable, args=["-m", "ai_bridge"], env=env
    )


def test_stdio_processes_share_messages_and_index(home):
    async def main():
        async with Client(stdio_params(home, "chatgpt")) as chatgpt:
            status = payload(await chatgpt.call_tool("bridge_status", {}))
            assert status["you"] == "chatgpt"
            assert status["knowledge_bases"][0]["documents"] == 3  # auto index on start
            sent = payload(
                await chatgpt.call_tool(
                    "bridge_send_message",
                    {"to": "claude-code", "body": "Synthetic: e2e ping"},
                )
            )
        async with Client(stdio_params(home, "claude-code")) as claude:
            inbox = payload(await claude.call_tool("bridge_read_inbox", {}))
            assert [(m["id"], m["from"], m["body"]) for m in inbox["messages"]] == [
                (sent["id"], "chatgpt", "Synthetic: e2e ping")
            ]
            hits = payload(
                await claude.call_tool("bridge_search", {"query": "panelist pilot"})
            )
            assert hits["results"][0]["kind"] == "document"

    anyio.run(main)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(home, *args) -> str:
    env = {**os.environ, "BRIDGE_HOME": str(home)}
    return subprocess.run(
        [sys.executable, "-m", "ai_bridge", *args],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def http_server(home):
    muse = cli(home, "token", "create", "--agent", "muse")
    gemini = cli(home, "token", "create", "--agent", "antigravity")
    cli(home, "index")
    port = free_port()
    env = {**os.environ, "BRIDGE_HOME": str(home)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "ai_bridge", "serve-http", "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError(proc.stderr.read().decode())
    yield f"http://127.0.0.1:{port}/mcp", {"muse": muse, "antigravity": gemini}
    proc.terminate()
    proc.wait(timeout=10)


async def http_call(url: str, token: str, tool: str, args: dict) -> dict:
    client = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with client:
        async with streamable_http_client(url, http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                return payload(await session.call_tool(tool, args))


def test_http_identity_comes_from_the_token(http_server):
    url, tokens = http_server

    async def main():
        muse = await http_call(url, tokens["muse"], "bridge_status", {})
        assert muse["you"] == "muse" and muse["clearance"] == "normal"
        gem = await http_call(url, tokens["antigravity"], "bridge_status", {})
        assert gem["you"] == "antigravity" and gem["clearance"] == "confidential"
        sent = await http_call(
            url,
            tokens["antigravity"],
            "bridge_send_message",
            {"to": "muse", "body": "Synthetic: hello Muse", "sensitivity": "normal"},
        )
        inbox = await http_call(url, tokens["muse"], "bridge_read_inbox", {})
        assert [(m["id"], m["from"]) for m in inbox["messages"]] == [
            (sent["id"], "antigravity")
        ]
        docs = await http_call(url, tokens["muse"], "bridge_list_documents", {})
        assert [d["rel_path"] for d in docs["documents"]] == ["open.md"]

    anyio.run(main)


def test_http_rejects_missing_or_bad_token_and_foreign_host(http_server):
    url, tokens = http_server
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    with httpx2.Client(timeout=5) as client:
        assert client.post(url, json=body, headers=headers).status_code == 401
        bad = client.post(
            url, json=body, headers={**headers, "Authorization": "Bearer brg_wrong"}
        )
        assert bad.status_code == 401
        foreign = client.post(
            url,
            json=body,
            headers={
                **headers,
                "Authorization": f"Bearer {tokens['muse']}",
                "Host": "evil.example",
            },
        )
        assert 400 <= foreign.status_code < 500 and foreign.status_code != 401
