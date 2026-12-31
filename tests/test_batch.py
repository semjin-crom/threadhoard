"""Synthetic regressions for the shared, serial batch contract."""

import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from threadhoard import batch, cli, mcp_server as mcp, thread, transport

A = "2000000000000000101"
B = "2000000000000000102"
C = "2000000000000000103"


@pytest.fixture
def budget(monkeypatch):
    actual = transport.FetchBudget()
    actual.max_requests = 10
    actual.max_bytes = 1000
    actual.max_seconds = 100
    monkeypatch.setattr(batch, "BUDGET", actual)
    monkeypatch.setattr(thread, "BUDGET", actual)
    monkeypatch.setattr(transport, "BUDGET", actual)
    return actual


def fake_post(monkeypatch, budget, failures=None):
    failures = failures or {}
    calls = []

    class Stub:
        last_error = None

        def fetch(self, post_id, no_fallback=None):
            calls.append((post_id, no_fallback))
            budget.charge(5)
            self.last_error = failures.get(post_id)
            if self.last_error == "explode":
                raise RuntimeError("synthetic transport failure")
            if self.last_error:
                return None
            return {"id_str": post_id}

    monkeypatch.setattr(batch, "SYND", Stub())
    monkeypatch.setattr(batch, "to_tweet", lambda raw: {"id": raw["id_str"]})
    monkeypatch.setattr(batch, "post_json", lambda p: {"posts": [p]})
    return calls


def test_batch_order_duplicates_and_one_reset(monkeypatch, budget):
    calls = fake_post(monkeypatch, budget)
    resets = []
    original = budget.reset

    def tracked():
        resets.append(True)
        original()

    monkeypatch.setattr(budget, "reset", tracked)
    got = batch.fetch_batch([A, B, A], no_fallback=True)
    assert got["ok"] and got["with_data"] == 3
    assert calls == [(A, True), (B, True), (A, True)]
    assert len(resets) == 1
    assert got["budget"]["requests"] == 3
    assert got["budget"]["bytes"] == 15
    assert [item["id"] for item in got["items"]] == [A, B, A]


def test_bad_target_and_fetch_error_do_not_discard_success(monkeypatch, budget):
    calls = fake_post(monkeypatch, budget, {B: "unavailable", C: "explode"})
    got = batch.fetch_batch([A, "not a post", B, C, A], no_fallback=False)
    assert not got["ok"] and got["with_data"] == 2
    assert [item["status"] for item in got["items"]] == [
        "ok", "error", "error", "error", "ok",
    ]
    assert [got["items"][i]["error"]["kind"] for i in (1, 2, 3)] == [
        "bad_target", "unavailable", "fetch_failed",
    ]
    assert calls == [(A, None), (B, None), (C, None), (A, None)]


def test_rate_limit_stops_later_targets(monkeypatch, budget):
    calls = fake_post(monkeypatch, budget, {B: "rate_limited"})
    got = batch.fetch_batch([A, B, C])
    assert calls == [(A, None), (B, None)]
    assert got["stop_reason"] == "rate_limited"
    assert got["items"][2]["status"] == "skipped"
    assert got["items"][2]["error"]["kind"] == "rate_limited"


def test_denied_does_not_stop_later_targets(monkeypatch, budget):
    # The syndication route's "denied" label also covers egress-level
    # 403 blocks, so under the fallback policy it is a per-item error,
    # not a batch stop (see batch.STOP_KINDS).
    calls = fake_post(monkeypatch, budget, {B: "denied"})
    got = batch.fetch_batch([A, B, C])
    assert calls == [(A, None), (B, None), (C, None)]
    assert got["stop_reason"] is None
    assert [item["status"] for item in got["items"]] == ["ok", "error", "ok"]
    assert got["items"][1]["error"]["kind"] == "denied"


def test_request_budget_spent_at_boundary(monkeypatch, budget):
    budget.max_requests = 2
    calls = fake_post(monkeypatch, budget)
    got = batch.fetch_batch([A, B, C])
    assert calls == [(A, None), (B, None)]
    assert got["ok_count"] == 2 and got["skipped_count"] == 1
    assert got["budget"]["requests"] == 2
    assert got["stop_reason"] == "budget_exceeded"


@pytest.mark.parametrize("failure,kind", [
    ("denied", "denied"), ("invalid_schema", "invalid_schema"),
    ("explode", "fetch_failed"), ("rate_limited", "rate_limited"),
])
def test_last_allowed_failure_keeps_its_kind(monkeypatch, budget, failure, kind):
    budget.max_requests = 1
    calls = fake_post(monkeypatch, budget, {A: failure})
    got = batch.fetch_batch([A, B])
    assert calls == [(A, None)]
    assert got["items"][0]["error"]["kind"] == kind
    stop = "rate_limited" if kind == "rate_limited" else "budget_exceeded"
    assert got["stop_reason"] == got["items"][1]["error"]["kind"] == stop
    assert got["items"][1]["status"] == "skipped"


@pytest.fixture
def http(monkeypatch, budget):
    """Queue responses below the real clients, including transport preflight."""
    calls = []
    responses = []

    def respond(status, body=b""):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        res = BytesIO(body)
        res.status, res.headers, res.will_close = status, {}, True
        responses.append(res)

    def connect(client):
        if not responses:
            pytest.fail(f"unexpected HTTP request to {client.host}")
        conn = Mock()
        conn.request.side_effect = lambda method, path, headers: calls.append(path)
        conn.getresponse.return_value = responses.pop(0)
        client.conn = conn

    monkeypatch.setattr(transport.KeepAliveHTTPS, "_open", connect)
    monkeypatch.setattr(batch.SYND, "last_error", None)
    monkeypatch.setattr(transport.time, "sleep", lambda _: pytest.fail("unexpected retry"))
    monkeypatch.delenv("THREADHOARD_NO_FALLBACK", raising=False)
    return respond, calls


@pytest.mark.parametrize("strict", [True, False])
def test_404_at_boundary_only_skips_next_target(http, budget, strict):
    respond, calls = http
    budget.max_requests = 2
    respond(200, {"id_str": A})
    respond(404)
    got = batch.fetch_batch([A, B, C], no_fallback=strict)
    assert len(calls) == 2
    assert [r["status"] for r in got["items"]] == ["ok", "error", "skipped"]
    assert got["items"][1]["error"]["kind"] == "unavailable"
    assert got["items"][2]["error"]["kind"] == got["stop_reason"] == "budget_exceeded"


def test_failure_on_final_target_does_not_invent_budget_stop(http, budget):
    respond, calls = http
    budget.max_requests = 1
    respond(404)
    got = batch.fetch_batch([A])
    assert len(calls) == 1 and got["stop_reason"] is None
    assert got["items"][0]["error"]["kind"] == "unavailable"


@pytest.mark.parametrize("route", ["start", "parent", "reply", "quote", "page", "fx_status", "fx_chain"])
def test_429_stops_every_route_and_keeps_thread(http, route):
    respond, calls = http
    start = {"id_str": B, "text": "body", "quoted_tweet": {"id_str": A, "text": "embedded"}}
    if route == "parent":
        start.update(in_reply_to_status_id_str=A, note_tweet={})
    if route.startswith("fx_"):
        respond(403)
        if route == "fx_chain":
            respond(200, {"status": {"id": B, "text": "body", "replying_to": None}})
    elif route != "start":
        respond(200, start)
        if route in ("reply", "quote"):
            respond(200, f'"rest_id":"{C}"'.encode() if route == "reply" else b"<html>")
    respond(429)
    got = batch.fetch_batch([B, C], mode="thread")
    first, skipped = got["items"]
    assert first["error"]["kind"] == got["stop_reason"] == "rate_limited"
    assert skipped["status"] == "skipped" and skipped["error"]["kind"] == "rate_limited"
    assert not got["ok"] and got["budget"]["requests"] == len(calls)
    if route in ("start", "fx_status"):
        assert first["status"] == "error" and got["with_data"] == 0
        return
    assert first["status"] == "partial" and got["with_data"] == got["partial_count"] == 1
    data = first["data"]
    assert data["posts"][0]["text"] == "body"
    diag = data["diagnostics"]
    assert not diag["budget_exceeded"]
    assert diag["walk_stopped_reason"] == ("fetch_failed" if route == "parent" else "root")
    if route != "fx_chain":
        assert data["quoted"][0]["text"] == "embedded"
        assert diag["quotes"]["embedded_only"] == 1
    if route == "parent":
        assert diag["uncompleted_longform"] == 1 and not diag["start_page_ok"]
    if route == "reply":
        assert C in calls[-1]


@pytest.mark.parametrize("code", [429, "429"])
def test_fxembed_body_429_stops_post_batch(http, code):
    respond, calls = http
    respond(403)
    respond(200, {"code": code})
    got = batch.fetch_batch([A, B])
    assert len(calls) == 2
    assert got["items"][0]["error"]["kind"] == got["stop_reason"] == "rate_limited"
    assert got["skipped_count"] == 1


def test_render_error_does_not_cancel_a_rate_limit(http, monkeypatch):
    respond, calls = http
    respond(200, {"id_str": A})
    respond(429)
    monkeypatch.setattr(batch, "to_json", Mock(side_effect=ValueError("shape changed")))
    got = batch.fetch_batch([A, B], mode="thread")
    assert got["items"][0]["error"]["kind"] == "fetch_failed"
    assert got["stop_reason"] == "rate_limited"
    assert got["skipped_count"] == 1 and len(calls) == 2


def test_fx_chain_budget_cut_does_not_retry_or_drop_data(http, budget):
    respond, calls = http
    budget.max_requests = 2
    respond(403)
    respond(200, {"status": {"id": A, "text": "body", "replying_to": None}})
    got = batch.fetch_batch([A, B], mode="thread")
    assert len(calls) == 2
    assert [row["status"] for row in got["items"]] == ["partial", "skipped"]
    assert got["items"][0]["data"]["diagnostics"]["budget_exceeded"]
    assert got["items"][0]["data"]["posts"][0]["text"] == "body"


@pytest.mark.parametrize("limit", ["requests", "bytes", "fx_bytes"])
def test_quote_budget_preserves_refetched_and_embedded_data(http, budget, limit):
    respond, calls = http
    respond(200, {"id_str": A, "text": "root", "quoted_tweet": {"id_str": B}})
    respond(200, b"<html>")
    respond(200, {"id_str": B, "text": "refetched", "quoted_tweet": {"id_str": C, "text": "inner"}})
    if limit == "requests":
        budget.max_requests = 3
    else:
        if limit == "fx_bytes":
            respond(503)
        respond(200, b"x" * budget.max_bytes)
    got = batch.fetch_batch([A], mode="thread")
    (row,) = got["items"]
    assert row["status"] == "partial" and not got["ok"]
    assert got["stop_reason"] == row["error"]["kind"] == "budget_exceeded"
    assert len(calls) == {"requests": 3, "bytes": 4, "fx_bytes": 5}[limit]
    data = row["data"]
    assert data["diagnostics"]["budget_exceeded"]
    assert data["diagnostics"]["quotes"] == {"total": 2, "refetched": 1, "embedded_only": 1}
    assert [(q["text"], q["quoted_by"]) for q in data["quoted"]] == [
        ("refetched", [A]), ("inner", [B]),
    ]


def test_thread_finishing_on_last_response_is_ok(http, budget):
    respond, calls = http
    budget.max_requests = 2
    respond(200, {"id_str": A})
    respond(200, b"<html>")
    got = batch.fetch_batch([A], mode="thread")
    assert len(calls) == 2 and got["ok"] and got["stop_reason"] is None
    assert not got["items"][0]["data"]["diagnostics"]["budget_exceeded"]


def test_byte_budget_overrun_stops_and_preserves_previous(monkeypatch, budget):
    budget.max_bytes = 7
    calls = fake_post(monkeypatch, budget)
    got = batch.fetch_batch([A, B, C])
    assert calls == [(A, None), (B, None)]
    assert got["items"][0]["status"] == "ok"
    assert got["items"][1]["error"]["kind"] == "budget_exceeded"
    assert got["items"][2]["status"] == "skipped"


def test_deadline_stops_subsequent_item(monkeypatch, budget):
    clock = [0]
    monkeypatch.setattr(transport.time, "monotonic", lambda: clock[0])
    budget.max_seconds = 1
    calls = fake_post(monkeypatch, budget)
    original = batch.post_json

    def render_then_tick(p):
        data = original(p)
        clock[0] = 2
        return data

    monkeypatch.setattr(batch, "post_json", render_then_tick)
    got = batch.fetch_batch([A, B])
    assert calls == [(A, None)]
    assert got["items"][0]["status"] == "ok"
    assert got["items"][1]["status"] == "skipped"


def test_thread_mode_partial_and_single_shared_budget(monkeypatch, budget):
    calls = []

    def build(post_id, *, no_fallback, reset_budget):
        calls.append((post_id, no_fallback, reset_budget))
        budget.charge(5)
        return SimpleNamespace(
            start_id=post_id,
            budget_exceeded=post_id == B,
        )

    monkeypatch.setattr(batch, "build", build)
    monkeypatch.setattr(
        batch, "to_json", lambda t: {"start_id": t.start_id, "diagnostics": {"budget_exceeded": t.budget_exceeded}}
    )
    got = batch.fetch_batch([A, B, C], mode="thread", no_fallback=True)
    assert calls == [(A, True, False), (B, True, False)]
    assert [row["status"] for row in got["items"]] == ["ok", "partial", "skipped"]
    assert got["items"][1]["data"]["diagnostics"]["budget_exceeded"]
    assert got["with_data"] == 2 and not got["ok"]
    assert got["budget"]["requests"] == 2


def test_real_build_reset_flag_on_early_stop(monkeypatch, budget):
    # Exercise actual build's budget reset boundary without network.
    class Unavailable:
        last_error = "unavailable"

        def fetch(self, post_id, no_fallback=None):
            budget.charge(1)
            return None

    monkeypatch.setattr(thread, "SYND", Unavailable())
    budget.charge(4)
    with pytest.raises(thread.StartUnavailable):
        thread.build(A, reset_budget=False)
    assert budget.requests == 2 and budget.bytes == 5
    with pytest.raises(thread.StartUnavailable):
        thread.build(A)
    assert budget.requests == 1 and budget.bytes == 1


@pytest.mark.parametrize("kwargs", [{"mode": "bad"}, {"no_fallback": "false"}])
def test_bad_options_rejected_before_fetch(budget, kwargs):
    with pytest.raises(ValueError):
        batch.fetch_batch([A], **kwargs)


def test_cli_and_mcp_partial_envelope(monkeypatch, capsys):
    result = {"ok": False, "with_data": 1, "items": [{"status": "ok"}, {"status": "error"}]}

    def fake(targets, **kw):
        assert targets == [A, B] and kw["mode"] == "post"
        return result

    monkeypatch.setattr(cli, "fetch_batch", fake)
    monkeypatch.setattr(mcp, "fetch_batch", fake)
    assert cli.main(["--batch", A, B]) == 4
    assert json.loads(capsys.readouterr().out) == result
    response = mcp.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "fetch_batch", "arguments": {"targets": [A, B]}},
    })
    assert response["result"]["isError"] is False
    assert json.loads(response["result"]["content"][0]["text"]) == result
    result["with_data"] = 0
    assert mcp.call_tool("fetch_batch", {"targets": [A, B]})["isError"] is True


def test_cli_batch_invalid_format_and_multiple_without_batch(capsys):
    assert cli.main(["--batch", A, B, "--format", "digest"]) == 2
    capsys.readouterr()
    assert cli.main([A, B]) == 2
    assert mcp.call_tool("fetch_batch", {"targets": [], "download_media": True})["isError"] is True


def test_transport_preflight_does_not_start_new_http(monkeypatch, budget):
    budget.max_requests = 1
    budget.charge(5)
    conn = transport.KeepAliveHTTPS("example.invalid", 1)

    def never():
        pytest.fail("network opening must not be attempted")

    monkeypatch.setattr(conn, "_open", never)
    with pytest.raises(transport.BudgetExceeded):
        conn.get("/", {})
    with pytest.raises(transport.BudgetExceeded):
        conn.get_limited("/", {}, 4)


@pytest.mark.parametrize("targets", [None, [], [A] * (batch.MAX_TARGETS + 1), A])
def test_batch_size_rejected_without_reset(monkeypatch, budget, targets):
    def fail_reset():
        pytest.fail("invalid batch must not reset the budget")
    monkeypatch.setattr(budget, "reset", fail_reset)
    with pytest.raises(ValueError):
        batch.fetch_batch(targets)
