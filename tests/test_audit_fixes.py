"""Offline regressions for stop conditions and their diagnostics."""

from pathlib import Path
from unittest.mock import Mock

import pytest

import threadhoard.fxembed as fxmod
import threadhoard.media as media
import threadhoard.thread as thread_mod
from threadhoard.render import collect_notes
from threadhoard.syndication import Syndication
from threadhoard.transport import BudgetExceeded, FetchBudget, KeepAliveHTTPS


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
    assert "fetch budget (time)" in " ".join(collect_notes(t))


@pytest.mark.parametrize("limited", [False, True])
def test_429_with_broken_body_is_not_retried(monkeypatch, limited):
    client = KeepAliveHTTPS("example.invalid", 1)
    conn = client.conn = Mock()
    response = conn.getresponse.return_value
    response.status = 429
    response.read.side_effect = OSError("body interrupted")
    budget = FetchBudget()
    monkeypatch.setattr("threadhoard.transport.BUDGET", budget)
    monkeypatch.setattr(client, "_open", lambda: pytest.fail("retry after 429"))
    result = client.get_limited("/", {}, 32) if limited else client.get("/", {})
    assert result[0] == 429 and client.conn is None
    assert budget.requests == 1 and conn.request.call_count == 1


def test_media_429_stops_across_posts(monkeypatch, tmp_path):
    get = Mock(return_value=(429, {}, b"", False))
    monkeypatch.setattr(media.MEDIA_CLIENT, "get_limited", get)
    photo = {"url": "https://pbs.twimg.com/media/X.jpg"}
    posts = [{"id": pid, "media": [photo, photo]} for pid in ("1", "2")]
    notes = media.fetch_media(posts, tmp_path)
    assert get.call_count == 1
    assert any("rate_limited" in note for note in notes)
    assert all("media_files" not in post for post in posts)


def test_media_save_failure_keeps_prior_files_and_notes(monkeypatch, tmp_path):
    photo = {"url": "https://pbs.twimg.com/media/X.jpg"}
    post = {"id": "12345", "media": [photo, photo]}
    get = Mock(return_value=(200, {}, b"\xff\xd8\xff", False))
    monkeypatch.setattr(media.MEDIA_CLIENT, "get_limited", get)
    monkeypatch.setattr(Path, "write_bytes", Mock(side_effect=[3, OSError("disk full")]))
    notes = media.fetch_media([{"id": "invalid", "media": [photo]}, post], tmp_path)
    assert any("invalid ID" in note for note in notes)
    assert any("disk full" in note for note in notes)
    assert [f["path"] for f in post["media_files"]] == [str(tmp_path / "12345" / "1-small.jpg")]


def test_media_directory_error_keeps_other_notes(tmp_path):
    photo = {"url": "https://pbs.twimg.com/media/X.jpg"}
    (tmp_path / "12345").write_text("occupied")
    posts = [{"id": pid, "media": [photo]} for pid in ("invalid", "12345")]
    notes = media.fetch_media(posts, tmp_path)
    assert any("invalid ID" in note for note in notes)
    assert any("12345" in note and "directory" in note for note in notes)
