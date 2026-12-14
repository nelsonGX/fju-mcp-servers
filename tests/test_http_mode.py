"""The server must keep working across many HTTP requests and sessions (regression: client closed after one)."""

import asyncio
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from fju_mcp_servers.common.httpauth import BearerGate
from fju_mcp_servers.common.tokenstore import TokenStore
from fju_mcp_servers.sis.client import SisClient, SisSettings
from fju_mcp_servers.sis.server import build_server

TOKEN = "test-token"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def http_server(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    hits = {"n": 0}

    def school(request: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        return httpx.Response(200, json={"result": {"items": [{"couCna": request.url.params.get("CouCna")}]}})

    client = SisClient(SisSettings(store=TokenStore(tmp_path / "s.json")), transport=httpx.MockTransport(school))
    app = BearerGate(build_server(client=client).streamable_http_app(), TOKEN)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp", hits
    server.should_exit = True
    thread.join(timeout=5)


async def _search(url: str, keyword: str) -> dict:
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {TOKEN}"}) as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()
            res = await session.call_tool("search_courses", {"keyword": keyword})
            return json.loads(res.content[0].text)


async def _search_many_in_one_session(url: str, n: int) -> list[dict]:
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {TOKEN}"}) as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()
            out = []
            for i in range(n):
                res = await session.call_tool("search_courses", {"keyword": f"k{i}"})
                out.append(json.loads(res.content[0].text))
            return out


async def test_many_sessions_and_calls_over_http(http_server):
    url, hits = http_server
    # Sequential sessions: each one used to close the shared school client on exit.
    for i in range(3):
        assert "error" not in await _search(url, f"seq{i}")
    # Several calls inside one session.
    for item in await _search_many_in_one_session(url, 3):
        assert "error" not in item
    # Concurrent sessions.
    results = await asyncio.gather(*(_search(url, f"par{i}") for i in range(5)))
    assert all("error" not in r for r in results), results
    assert hits["n"] == 11
