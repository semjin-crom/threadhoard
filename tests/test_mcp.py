"""MCP server: protocol dispatch and tool calls with stubbed fetch."""

import json

import threadhoard.mcp_server as mcp


def test_initialize_and_tools_list():
    r = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert r["result"]["serverInfo"]["name"] == "threadhoard"
    assert r["result"]["protocolVersion"] == mcp.PROTOCOL_VERSION
    r = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = [t["name"] for t in r["result"]["tools"]]
    assert names == ["fetch_post", "fetch_thread", "fetch_batch"]
    for t in r["result"]["tools"][:2]:
        assert t["inputSchema"]["required"] == ["target"]
    assert r["result"]["tools"][2]["inputSchema"]["required"] == ["targets"]


def test_notification_and_unknown_method():
    assert mcp.handle({"method": "notifications/initialized"}) is None
    r = mcp.handle({"jsonrpc": "2.0", "id": 9, "method": "nope"})
    assert r["error"]["code"] == -32601
    r = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "ping"})
    assert r["result"] == {}


CAROL_PAYLOAD = {
    "id_str": "2000000000000000001",
    "user": {"screen_name": "carol"},
    "created_at": "Wed Dec 24 00:00:00 +0000 2026",
    "favorite_count": 5,
    "text": "a single post",
    "entities": {"urls": []},
}


def test_fetch_post_tool(monkeypatch):
    class Stub:
        def fetch(self, post_id, no_fallback=None):
            return CAROL_PAYLOAD

    monkeypatch.setattr(mcp, "SYND", Stub())
    r = mcp.handle(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "fetch_post",
                "arguments": {
                    "target": "https://x.com/carol/status/2000000000000000001",
                    "format": "json",
                },
            },
        }
    )
    assert r["result"]["isError"] is False
    data = json.loads(r["result"]["content"][0]["text"])
    assert data["posts"][0]["author"] == "carol"


def test_fetch_thread_tool(monkeypatch, sample_thread):
    monkeypatch.setattr(mcp, "build", lambda start_id, **kwargs: sample_thread)
    r = mcp.handle(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "fetch_thread",
                "arguments": {"target": "2000000000000000002", "format": "json"},
            },
        }
    )
    assert r["result"]["isError"] is False
    data = json.loads(r["result"]["content"][0]["text"])
    assert data["diagnostics"]["chain_ok"] is True
    assert len(data["posts"]) == 2


def test_bad_target_is_error_result():
    r = mcp.handle(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "fetch_post", "arguments": {"target": "not a url"}},
        }
    )
    assert r["result"]["isError"] is True
    assert "bad target" in r["result"]["content"][0]["text"]
