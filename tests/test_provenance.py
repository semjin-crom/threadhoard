"""Provenance and per-aspect status: the v0.2.1 regression suite.

Fixed synthetic cases, one per shape of missing-or-complete data, so
a release can prove it neither hides a gap ("missing but reported
complete") nor cries wolf ("complete but reported uncompleted" —
a false positive this suite guards against):

1. normal post, syndication route, everything confirmed
2. long-form note via the FxEmbed fallback, full text already in
   hand -> complete, NOT uncompleted
3. long-form note via syndication, page completion unavailable ->
   honestly truncated / uncompleted
4. a t.co link that could not be expanded -> reported as
   unexpanded, never silently dropped
5. reply enumeration observed 0 replies -> "observed 0, total
   unknown", never "the post has no replies"
6. start post unavailable -> build fails, CLI exit code 3

No network: both transports and the page fetch are stubbed.
"""

import json

import pytest

import threadhoard.cli as cli
import threadhoard.mcp_server as mcp
import threadhoard.thread as thread_mod
from threadhoard.fxembed import to_syndication
from threadhoard.render import render_markdown, to_json
from threadhoard.syndication import to_tweet
from threadhoard.thread import build

ALICE_PAGE = "<html><body>a plain page with no post ids</body></html>"


def synd_payload(post_id, text="hello", parent=None, note=False, urls=None):
    j = {
        "id_str": post_id,
        "user": {"screen_name": "alice"},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "favorite_count": 1,
        "text": text,
        "entities": {"urls": urls or []},
    }
    if parent:
        j["in_reply_to_status_id_str"] = parent
    if note:
        j["note_tweet"] = {}
    return j


class StubSynd:
    def __init__(self, payloads):
        self.payloads = payloads

    def fetch(self, post_id, no_fallback=None):
        return self.payloads.get(post_id)


@pytest.fixture
def stub_build(monkeypatch):
    """Wire build() to stub transports; returns a configure callable."""

    def configure(payloads, page=""):
        monkeypatch.setattr(thread_mod, "SYND", StubSynd(payloads))
        monkeypatch.setattr("threadhoard.fxembed.FX.fetch_thread", lambda pid: None)
        monkeypatch.setattr(thread_mod, "fetch_page", lambda pid, author: page)
        monkeypatch.setattr(thread_mod, "PAGE_ATTEMPTS", 1)
        monkeypatch.setattr("time.sleep", lambda s: None)

    return configure


# --- to_tweet shaping: transport / text_complete / parent_status ------


def test_to_tweet_syndication_plain():
    p = to_tweet(synd_payload("2000000000000000001"))
    assert p["transport"] == "syndication"
    assert p["text_complete"] is True
    assert p["parent_status"] == "known"


def test_to_tweet_syndication_note_not_complete():
    p = to_tweet(synd_payload("2000000000000000001", note=True))
    assert p["is_note"] is True
    assert p["text_complete"] is False  # truncated until page completion


def test_to_tweet_fxembed_note_complete_parent_unknown():
    status = {
        "id": "2000000000000000001",
        "text": "the full note body",
        "raw_text": {"text": "the full note body", "facets": []},
        "author": {"screen_name": "alice"},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "likes": 3,
        "is_note_tweet": True,
        "media": {},
    }
    p = to_tweet(to_syndication(status))
    assert p["transport"] == "fxembed"
    assert p["text_complete"] is True  # FxEmbed returns full note text
    assert p["parent_status"] == "unknown"  # no parent ID on this route
    assert p["parent"] is None


# --- case 1: normal, everything confirmed ------------------------------


def test_case_normal_complete(stub_build):
    stub_build(
        {"2000000000000000001": synd_payload("2000000000000000001")},
        page=ALICE_PAGE,
    )
    t = build("2000000000000000001")
    data = to_json(t)
    diag = data["diagnostics"]
    assert diag["transports"] == {"syndication": 1}
    assert diag["uncompleted_longform"] == 0
    # v0.2.3: the status breakdowns name every bucket explicitly,
    # including partial / unknown text and inferred parents.
    assert diag["status"]["text"] == {
        "complete": 1,
        "truncated": 0,
        "partial": 0,
        "unknown": 0,
    }
    assert diag["status"]["parents"] == {"known": 1, "inferred": 0, "unknown": 0}
    # A single syndication post with no parent is a confirmed root.
    assert diag["root_reached"] is True
    assert diag["walk_stopped_reason"] == "root"
    assert diag["chain_ok"] is True
    assert data["root_id"] == "2000000000000000001"
    assert data["posts"][0]["transport"] == "syndication"
    assert data["posts"][0]["text_status"] == "complete"
    md = render_markdown(t, "2030-01-01T00:00:00+00:00")
    assert 'transports: "syndication"' in md


# --- case 2: fallback note with full text is complete ------------------


def test_case_fxembed_note_not_uncompleted(stub_build):
    status = {
        "id": "2000000000000000001",
        "text": "a long note body that is fully present",
        "raw_text": {"text": "a long note body that is fully present", "facets": []},
        "author": {"screen_name": "alice"},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "likes": 3,
        "is_note_tweet": True,
        "media": {},
    }
    stub_build({"2000000000000000001": to_syndication(status)}, page="")
    t = build("2000000000000000001")
    data = to_json(t)
    diag = data["diagnostics"]
    # Regression guard: a complete fallback note must not be
    # reported as uncompleted just because no page completion ran.
    assert t.uncompleted_longform == 0
    assert diag["uncompleted_longform"] == 0
    assert diag["transports"] == {"fxembed": 1}
    assert diag["status"]["text"] == {
        "complete": 1,
        "truncated": 0,
        "partial": 0,
        "unknown": 0,
    }
    assert diag["status"]["parents"] == {"known": 0, "inferred": 0, "unknown": 1}
    # The fallback did not expose the parent, so "no parent in the
    # payload" must not be upgraded into a confirmed root (v0.2.3).
    assert diag["root_reached"] is False
    assert data["root_id"] is None
    assert data["earliest_observed_id"] == "2000000000000000001"
    assert data["posts"][0]["text_status"] == "complete"
    assert data["posts"][0]["parent_status"] == "unknown"
    md = render_markdown(t, "2030-01-01T00:00:00+00:00")
    assert 'transports: "fxembed"' in md
    assert "FxEmbed fallback" in md  # the route is named in Notes


# --- case 3: syndication note that could not be completed --------------


def test_case_syndication_note_uncompleted(stub_build):
    stub_build(
        {"2000000000000000001": synd_payload("2000000000000000001", note=True)},
        page="",
    )
    t = build("2000000000000000001")
    data = to_json(t)
    diag = data["diagnostics"]
    assert diag["uncompleted_longform"] == 1
    assert diag["status"]["text"] == {
        "complete": 0,
        "truncated": 1,
        "partial": 0,
        "unknown": 0,
    }
    assert data["posts"][0]["text_status"] == "truncated"
    md = render_markdown(t, "2030-01-01T00:00:00+00:00")
    assert "could not be completed" in md


# --- case 4: unexpanded t.co link is reported --------------------------


def test_case_unexpanded_link_reported(stub_build):
    stub_build(
        {
            "2000000000000000001": synd_payload(
                "2000000000000000001", text="rules here https://t.co/zzz9"
            )
        },
        page=ALICE_PAGE,
    )
    t = build("2000000000000000001")
    data = to_json(t)
    diag = data["diagnostics"]
    assert diag["tco_remaining"] == 1
    assert diag["status"]["links"] == {"expanded": 0, "unexpanded": 1}
    md = render_markdown(t, "2030-01-01T00:00:00+00:00")
    assert "could not be expanded from their t.co" in md
    assert "https://t.co/zzz9" in md  # shown as-is, not dropped


# --- case 5: 0 replies observed, total unknown -------------------------


def test_case_replies_zero_observed_total_unknown(stub_build):
    stub_build(
        {"2000000000000000001": synd_payload("2000000000000000001")},
        page=ALICE_PAGE,
    )
    t = build("2000000000000000001")
    diag = to_json(t)["diagnostics"]
    assert diag["status"]["replies"] == {"observed": 0, "total_known": False}
    md = render_markdown(t, "2030-01-01T00:00:00+00:00")
    assert "0 replies were observed" in md
    assert "total number of replies is unknown" in md


# --- case 6: start post unavailable ------------------------------------


def test_case_start_unavailable(stub_build):
    stub_build({"2000000000000000001": {"__status": 403}}, page="")
    with pytest.raises(LookupError):
        build("2000000000000000001")


def test_cli_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(cli, "SYND", StubSynd({"2000000000000000001": {"__status": 403}}))
    assert cli.main(["--mode", "post", "2000000000000000001"]) == 3
    assert cli.main(["not a url"]) == 2


# --- post mode / MCP carry the same provenance --------------------------


def test_cli_post_mode_json_provenance(monkeypatch, capsys):
    status = {
        "id": "2000000000000000001",
        "text": "single fallback post",
        "raw_text": {"text": "single fallback post", "facets": []},
        "author": {"screen_name": "alice"},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "likes": 9,
        "is_note_tweet": False,
        "media": {},
    }
    monkeypatch.setattr(
        cli, "SYND", StubSynd({"2000000000000000001": to_syndication(status)})
    )
    assert cli.main(["--mode", "post", "--format", "json", "2000000000000000001"]) == 0
    data = json.loads(capsys.readouterr().out)
    post = data["posts"][0]
    assert post["transport"] == "fxembed"
    assert post["text_status"] == "complete"
    assert post["parent_status"] == "unknown"


def test_mcp_fetch_post_provenance(monkeypatch):
    status = {
        "id": "2000000000000000001",
        "text": "single fallback post",
        "raw_text": {"text": "single fallback post", "facets": []},
        "author": {"screen_name": "alice"},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "likes": 9,
        "is_note_tweet": False,
        "media": {},
    }
    monkeypatch.setattr(
        mcp, "SYND", StubSynd({"2000000000000000001": to_syndication(status)})
    )
    r = mcp.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "fetch_post",
                "arguments": {"target": "2000000000000000001", "format": "json"},
            },
        }
    )
    assert r["result"]["isError"] is False
    post = json.loads(r["result"]["content"][0]["text"])["posts"][0]
    assert post["transport"] == "fxembed"
    assert post["parent_status"] == "unknown"


def test_mixed_transports_label(sample_thread):
    from tests.conftest import make_post

    sample_thread.posts.append(
        make_post("2000000000000000009", transport="fxembed", parent="2000000000000000002")
    )
    data = to_json(sample_thread)
    # posts(2) + ancestor(1) + reply(1) + quoted(1) are syndication;
    # the appended post is the only fallback one.
    assert data["diagnostics"]["transports"] == {"syndication": 5, "fxembed": 1}
    md = render_markdown(sample_thread, "2030-01-01T00:00:00+00:00")
    assert 'transports: "fxembed+syndication"' in md
