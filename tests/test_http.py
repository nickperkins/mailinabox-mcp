"""HTTP transport: bearer auth, Host checks and a real MCP session (no mail server needed)."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest

TOKEN = "test-token-0123456789"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server():
    port = _free_port()
    env = {
        **os.environ,
        "MIAB_HOST": "box.example.com",
        "MIAB_USER": "me@example.com",
        "MIAB_PASSWORD": "x",
        "MIAB_ENV_FILE": "/nonexistent",
        "MCP_TRANSPORT": "http",
        "MCP_HTTP_PORT": str(port),
        "MCP_AUTH_TOKEN": TOKEN,
    }
    env.pop("MCP_ALLOWED_HOSTS", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "mailinabox_mcp.server"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/health").status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail(proc.stdout.read().decode())
    yield base
    proc.terminate()
    proc.wait(5)


def test_requires_token(server: str) -> None:
    assert httpx.post(f"{server}/mcp", json={}).status_code == 401
    assert httpx.post(f"{server}/mcp", json={}, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert httpx.get(f"{server}/health").json() == {"status": "ok"}


def test_rejects_unknown_host(server: str) -> None:
    r = httpx.post(f"{server}/mcp", json={}, headers={"Authorization": f"Bearer {TOKEN}", "Host": "evil.test"})
    assert r.status_code == 421


def test_mcp_session_over_http(server: str) -> None:
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    async def run() -> set[str]:
        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as http,
            Client(streamable_http_client(f"{server}/mcp", http_client=http)) as c,
        ):
            return {t.name for t in (await c.list_tools()).tools}

    names = asyncio.run(run())
    assert {"search_emails", "list_events", "search_contacts", "send_email"} <= names
