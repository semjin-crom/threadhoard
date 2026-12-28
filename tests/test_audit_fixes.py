"""Run-wide deadline regressions with a fake clock and no network."""

import pytest

import threadhoard.fxembed as fxmod
import threadhoard.thread as thread_mod
from threadhoard.syndication import Syndication
from threadhoard.transport import BudgetExceeded, FetchBudget


def test_budget_deadline_and_reset(monkeypatch):
    now = 100
    monkeypatch.setattr("time.monotonic", lambda: now)
    monkeypatch.setenv("THREADHOARD_MAX_SECONDS", "5")
    budget = FetchBudget()
    now += 4
    budget.charge(10)
    now += 2
    with pytest.raises(BudgetExceeded):
        budget.charge(20)

    budget.reset()
    now += 4
    budget.charge(1)
    assert (budget.requests, budget.bytes) == (1, 1)


@pytest.mark.parametrize("fallback", [False, True])
def test_deadline_on_parent_fetch_stops_build(monkeypatch, fallback):
    now = 100
    monkeypatch.setattr("time.monotonic", lambda: now)
    budget = FetchBudget()
    monkeypatch.setattr(thread_mod, "BUDGET", budget)

    class Client:
        def get(self, path, headers):
            nonlocal now
            if "id=2&" in path:
                return 200, {}, b'{"id_str":"2","in_reply_to_status_id_str":"1"}'
            if fallback and "id=1&" in path:
                return 503, {}, b""
            if not fallback and path.startswith("/2/"):
                pytest.fail("fallback after the deadline")
            now += budget.max_seconds + 1
            budget.charge()
            pytest.fail("charge should have stopped the fetch")

    client = Client()
    monkeypatch.setattr(thread_mod, "SYND", Syndication(client))
    monkeypatch.setattr(fxmod, "FX", fxmod.FxEmbed(client))
    monkeypatch.setattr(thread_mod, "fetch_page", lambda *args: pytest.fail("page fetch"))
    t = thread_mod.build("2")
    assert [p["id"] for p in t.posts] == ["2"]
    assert t.budget_exceeded is True
    assert t.walk_stopped_reason == "budget"
