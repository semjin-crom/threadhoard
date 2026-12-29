"""Synthetic regressions for the shared, serial batch contract."""

import json
from types import SimpleNamespace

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
