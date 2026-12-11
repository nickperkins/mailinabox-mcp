"""HTTP transport: bearer auth, Host checks and a real MCP session (no mail server needed)."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import time

import httpx
import pytest

TOKEN = "test-token-0123456789"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env(**extra: str) -> dict[str, str]:
    env = {
        **os.environ,
        "MIAB_HOST": "box.example.com",
        "MIAB_USER": "me@example.com",
        "MIAB_PASSWORD": "x",
        "MIAB_ENV_FILE": "/nonexistent",
        "MCP_TRANSPORT": "http",
    }
    for name in ("MCP_ALLOWED_HOSTS", "MCP_AUTH_TOKEN", "MCP_AUTH_TOKEN_FILE"):
        env.pop(name, None)
    return {**env, **extra}


@pytest.fixture(scope="module")
def server():
    port = _free_port()
    env = _env(MCP_HTTP_PORT=str(port), MCP_AUTH_TOKEN=TOKEN)
    with tempfile.TemporaryFile() as log:  # a file, not a pipe: nothing to drain, and the output survives a failure
        proc = subprocess.Popen([sys.executable, "-m", "mailinabox_mcp.server"], env=env, stdout=log, stderr=log)
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(f"{base}/health").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            proc.kill()
            log.seek(0)
            pytest.fail(log.read().decode())
        yield base
        proc.terminate()
        proc.wait(5)


def test_refuses_to_start_without_token() -> None:
    r = subprocess.run(
        [sys.executable, "-m", "mailinabox_mcp.server"],
        env=_env(MCP_HTTP_PORT=str(_free_port())),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode != 0
    assert "MCP_AUTH_TOKEN" in r.stderr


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
