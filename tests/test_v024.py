"""v0.2.4 regression suite: the fallback policy (audit item F,
middle form).

- A 429 from syndication is a rate limit: the fetch stops as
  rate_limited and the FxEmbed fallback is never consulted.
- A 403 still falls back, as before.
- Strict mode (--no-fallback / MCP no_fallback / the
  THREADHOARD_NO_FALLBACK environment variable) makes any syndication
  failure final; an explicit argument outranks the environment.
- The failure kind reaches the CLI exit-3 line, the MCP error
  text, and StartUnavailable.

No network: both transports are stubbed, and the FxEmbed stub
counts its calls so "never consulted" is directly observable.
"""

import json

import pytest

import threadhoard.cli as cli
import threadhoard.fxembed as fxmod
import threadhoard.mcp_server as mcp
import threadhoard.thread as thread_mod
from threadhoard.fxembed import FxEmbed
from threadhoard.syndication import Syndication
from threadhoard.thread import StartUnavailable, build

POST_ID = "2000000000000000002"

FX_STATUS = {
    "id": POST_ID,
    "text": "second post",
    "raw_text": {"text": "second post", "facets": []},
    "author": {"screen_name": "alice"},
    "created_at": "Wed Dec 24 00:00:00 +0000 2026",
    "likes": 1,
    "is_note_tweet": False,
    "media": {},
}


class StubClient:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    def get(self, path, headers):
        body = (
            self.payload
            if isinstance(self.payload, bytes)
            else json.dumps(self.payload).encode()
        )
        return self.status, {}, body


class CountingFx(FxEmbed):
    def __init__(self, client):
        super().__init__(client)
        self.calls = 0

    def fetch(self, post_id):
        self.calls += 1
        return super().fetch(post_id)


@pytest.fixture
def fx_counting(monkeypatch):
    fx = CountingFx(StubClient(200, {"status": FX_STATUS}))
    monkeypatch.setattr(fxmod, "FX", fx)
    return fx


# --- 429: stop, never fall back -----------------------------------------


def test_429_never_falls_back(fx_counting):
    synd = Syndication(StubClient(429, b'{"error":"rate limited"}'))
    got = synd.fetch(POST_ID)
    assert got == {"__status": 429}
    assert synd.last_error == "rate_limited"
    assert fx_counting.calls == 0


def test_429_start_post_kind_reaches_build(monkeypatch, fx_counting):
    monkeypatch.setattr(
        thread_mod, "SYND", Syndication(StubClient(429, b"{}"))
    )
    with pytest.raises(StartUnavailable) as excinfo:
        build(POST_ID)
    assert excinfo.value.kind == "rate_limited"
    assert fx_counting.calls == 0


# --- 403: the fallback still applies ------------------------------------


def test_403_still_falls_back(fx_counting):
    synd = Syndication(StubClient(403, b'{"error":"Forbidden."}'))
    got = synd.fetch(POST_ID)
    assert got is not None and got.get("_fallback") == "fxembed"
    assert fx_counting.calls == 1


# --- strict mode ---------------------------------------------------------


def test_no_fallback_argument_blocks_403_fallback(fx_counting):
    synd = Syndication(StubClient(403, b'{"error":"Forbidden."}'))
    got = synd.fetch(POST_ID, no_fallback=True)
    assert got == {"__status": 403}
    assert synd.last_error == "denied"
    assert fx_counting.calls == 0


def test_no_fallback_env_blocks_403_fallback(monkeypatch, fx_counting):
    monkeypatch.setenv("THREADHOARD_NO_FALLBACK", "1")
    synd = Syndication(StubClient(403, b'{"error":"Forbidden."}'))
    got = synd.fetch(POST_ID)
    assert got == {"__status": 403}
    assert fx_counting.calls == 0


def test_explicit_argument_outranks_env(monkeypatch, fx_counting):
    # The argument wins over the environment: no_fallback=False
    # re-enables the fallback even with the variable set.
    monkeypatch.setenv("THREADHOARD_NO_FALLBACK", "1")
    synd = Syndication(StubClient(403, b'{"error":"Forbidden."}'))
    got = synd.fetch(POST_ID, no_fallback=False)
    assert got is not None and got.get("_fallback") == "fxembed"
    assert fx_counting.calls == 1


# --- CLI -----------------------------------------------------------------


def test_cli_no_fallback_flag(monkeypatch, fx_counting):
    monkeypatch.setattr(
        cli, "SYND", Syndication(StubClient(403, b'{"error":"Forbidden."}'))
    )
    rc = cli.main([POST_ID, "--mode", "post", "--no-fallback"])
    assert rc == 3
    assert fx_counting.calls == 0


def test_cli_without_flag_still_falls_back(monkeypatch, fx_counting, capsys):
    monkeypatch.setattr(
        cli, "SYND", Syndication(StubClient(403, b'{"error":"Forbidden."}'))
    )
    rc = cli.main([POST_ID, "--mode", "post", "--format", "json"])
    assert rc == 0
    assert fx_counting.calls == 1


def test_cli_429_reports_rate_limited(monkeypatch, fx_counting, capsys):
    monkeypatch.setattr(cli, "SYND", Syndication(StubClient(429, b"{}")))
    rc = cli.main([POST_ID, "--mode", "post"])
    assert rc == 3
    assert "rate_limited" in capsys.readouterr().err
    assert fx_counting.calls == 0


# --- MCP -----------------------------------------------------------------


def test_mcp_no_fallback_argument(monkeypatch, fx_counting):
    monkeypatch.setattr(
        mcp, "SYND", Syndication(StubClient(403, b'{"error":"Forbidden."}'))
    )
    result = mcp.call_tool(
        "fetch_post", {"target": POST_ID, "no_fallback": True}
    )
    assert result["isError"] is True
    assert "denied" in result["content"][0]["text"]
    assert fx_counting.calls == 0


def test_mcp_429_reports_rate_limited(monkeypatch, fx_counting):
    monkeypatch.setattr(mcp, "SYND", Syndication(StubClient(429, b"{}")))
    result = mcp.call_tool("fetch_post", {"target": POST_ID})
    assert result["isError"] is True
    assert "rate_limited" in result["content"][0]["text"]
    assert fx_counting.calls == 0


def test_mcp_tools_declare_no_fallback():
    schemas = {tool["name"]: tool["inputSchema"] for tool in mcp.TOOLS}
    for name in ("fetch_post", "fetch_thread"):
        prop = schemas[name]["properties"]["no_fallback"]
        assert prop["type"] == "boolean"
        assert prop["default"] is False
