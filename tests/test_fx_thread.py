"""FxEmbed thread endpoint: chain assembly under the fallback.

The fixture (tests/fixtures/fx_thread_response.json) is a synthetic
/2/thread payload in the real response shape: a 10-post self-reply
chain whose head post the tool once returned alone, because the
page-based down-walk has nothing to read while the fallback is in
use. These tests pin the fix: under the fallback the chain is
assembled from the fallback's own thread endpoint, parent IDs
included, and the diagnostics say so.

No network: the HTTP client is stubbed with the fixture bytes.
"""

import json
from pathlib import Path

import pytest

import x_thread_md.fxembed as fxmod
import x_thread_md.thread as thread_mod
from x_thread_md.fxembed import FxEmbed, to_syndication
from x_thread_md.render import to_json
from x_thread_md.syndication import to_tweet
from x_thread_md.thread import build

FIXTURE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "fx_thread_response.json")
    .read_text(encoding="utf-8")
)
ROOT_ID = "2000000000000000001"
CHAIN_IDS = [str(e["id"]) for e in FIXTURE["thread"]]

assert CHAIN_IDS[0] == ROOT_ID and len(CHAIN_IDS) == 10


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


class FlakyClient:
    """Raises for the first `failures` calls, then serves the payload."""

    def __init__(self, payload, failures):
        self.payload = payload
        self.failures = failures
        self.calls = 0

    def get(self, path, headers):
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError("cold cache")
        return 200, {}, json.dumps(self.payload).encode()


class StubSynd:
    def __init__(self, payloads):
        self.payloads = payloads

    def fetch(self, post_id, no_fallback=None):
        return self.payloads.get(post_id)


# --- parent ID extraction from replying_to ------------------------------


def test_parent_id_extracted_from_replying_to():
    status = {
        "id": "2000000000000000002",
        "text": "second post",
        "raw_text": {"text": "second post", "facets": []},
        "author": {"screen_name": "alice"},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "likes": 1,
        "is_note_tweet": False,
        "media": {},
        "replying_to": {
            "screen_name": "alice",
            "status": "2000000000000000001",
            "url": "https://x.com/alice/status/2000000000000000001",
        },
    }
    j = to_syndication(status)
    assert j["in_reply_to_status_id_str"] == "2000000000000000001"
    p = to_tweet(j)
    assert p["parent"] == "2000000000000000001"
    assert p["parent_status"] == "known"


def test_parent_stays_unknown_without_exposed_id():
    status = {
        "id": "2000000000000000002",
        "text": "second post",
        "raw_text": {"text": "second post", "facets": []},
        "author": {"screen_name": "alice"},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "likes": 1,
        "is_note_tweet": False,
        "media": {},
        "replying_to": {"screen_name": "alice"},  # no status ID exposed
    }
    p = to_tweet(to_syndication(status))
    assert p["parent"] is None
    assert p["parent_status"] == "unknown"


# --- fetch_thread against the fixture response --------------------------


def test_fetch_thread_fixture_chain():
    fx = FxEmbed(StubClient(200, FIXTURE))
    payloads = fx.fetch_thread(ROOT_ID)
    assert payloads is not None
    assert [j["id_str"] for j in payloads] == CHAIN_IDS
    assert payloads[0]["in_reply_to_status_id_str"] is None
    for prev, cur in zip(payloads, payloads[1:]):
        assert cur["in_reply_to_status_id_str"] == prev["id_str"]
    assert all(j["_parent_known"] is True for j in payloads)
    assert all(j["_fallback"] == "fxembed" for j in payloads)


def test_fetch_thread_elements_feed_to_tweet():
    fx = FxEmbed(StubClient(200, FIXTURE))
    payloads = fx.fetch_thread(ROOT_ID)
    posts = [to_tweet(j) for j in payloads]
    assert posts[0]["parent"] is None
    assert posts[0]["parent_status"] == "known"
    for prev, cur in zip(posts, posts[1:]):
        assert cur["parent"] == prev["id"]
        assert cur["parent_status"] == "known"
        assert cur["transport"] == "fxembed"
        assert cur["author"] == "alice"


def test_fetch_thread_anchor_mismatch_and_short_chain():
    fx = FxEmbed(StubClient(200, FIXTURE))
    assert fx.fetch_thread("9999999999999999999") is None  # anchor mismatch
    single = {"status": FIXTURE["status"], "thread": [FIXTURE["status"]]}
    assert FxEmbed(StubClient(200, single)).fetch_thread(ROOT_ID) is None
    no_thread = {"status": FIXTURE["status"]}
    assert FxEmbed(StubClient(200, no_thread)).fetch_thread(ROOT_ID) is None


def test_fetch_thread_retries_once_on_cold_cache(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    flaky = FlakyClient(FIXTURE, failures=1)
    fx = FxEmbed(flaky)
    payloads = fx.fetch_thread(ROOT_ID)
    assert payloads is not None and len(payloads) == 10
    assert flaky.calls == 2


def test_fetch_thread_gives_up_after_one_retry(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    flaky = FlakyClient(FIXTURE, failures=99)
    assert FxEmbed(flaky).fetch_thread(ROOT_ID) is None
    assert flaky.calls == 2  # initial attempt + exactly one retry


# --- build(): the fallback assembles the whole chain --------------------


@pytest.fixture
def fallback_env(monkeypatch):
    """Syndication down, single-post fallback up, no pages."""

    def configure(fx):
        monkeypatch.setattr(
            thread_mod,
            "SYND",
            StubSynd({ROOT_ID: to_syndication(FIXTURE["status"])}),
        )
        monkeypatch.setattr(fxmod, "FX", fx)
        monkeypatch.setattr(thread_mod, "fetch_page", lambda pid, author: "")
        monkeypatch.setattr(thread_mod, "PAGE_ATTEMPTS", 1)
        monkeypatch.setattr("time.sleep", lambda s: None)

    return configure


def test_build_assembles_full_chain_under_fallback(fallback_env):
    fallback_env(FxEmbed(StubClient(200, FIXTURE)))
    t = build(ROOT_ID)
    assert [p["id"] for p in t.posts] == CHAIN_IDS
    assert t.posts[0]["parent"] is None
    for prev, cur in zip(t.posts, t.posts[1:]):
        assert cur["parent"] == prev["id"]
    data = to_json(t)
    diag = data["diagnostics"]
    assert diag["chain_ok"] is True
    assert diag["start_included"] is True
    assert diag["transports"] == {"fxembed": 10}
    assert diag["status"]["parents"] == {"known": 10, "inferred": 0, "unknown": 0}
    # The fixture chain head carries replying_to: null (an explicit
    # "not a reply"), so the root claim is confirmed, not assumed.
    assert diag["root_reached"] is True
    assert data["root_id"] == ROOT_ID
    assert data["earliest_observed_id"] == ROOT_ID
    assert all(p["parent_status"] == "known" for p in data["posts"])


def test_build_falls_back_to_single_post_when_thread_endpoint_down(fallback_env):
    fallback_env(FxEmbed(StubClient(503, {})))
    t = build(ROOT_ID)
    assert [p["id"] for p in t.posts] == [ROOT_ID]


def test_no_fx_thread_layered_over_healthy_syndication(monkeypatch):
    class BombFX:
        def fetch_thread(self, post_id):
            raise AssertionError(
                "fallback thread must not be layered over syndication"
            )

    payload = {
        "id_str": "2000000000000000001",
        "user": {"screen_name": "alice"},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "favorite_count": 1,
        "text": "hello",
        "entities": {"urls": []},
    }
    monkeypatch.setattr(fxmod, "FX", BombFX())
    monkeypatch.setattr(thread_mod, "SYND", StubSynd({"2000000000000000001": payload}))
    monkeypatch.setattr(
        thread_mod, "fetch_page", lambda pid, author: "<html></html>"
    )
    monkeypatch.setattr(thread_mod, "PAGE_ATTEMPTS", 1)
    monkeypatch.setattr("time.sleep", lambda s: None)
    t = build("2000000000000000001")
    assert [p["id"] for p in t.posts] == ["2000000000000000001"]
    assert t.posts[0]["transport"] == "syndication"
