"""FxEmbed fallback: payload mapping and syndication integration.

No network: the FxEmbed v2 payload below mirrors the real response
shape, and both transports are stubbed.
"""

import json

from threadhoard.fxembed import FxEmbed, to_syndication
from threadhoard.syndication import Syndication, to_tweet

FX_STATUS = {
    "id": "2000000000000000002",
    "text": "second post https://t.co/abc",
    "raw_text": {
        "text": "second post https://t.co/abc",
        "facets": [
            {
                "type": "url",
                "original": "https://t.co/abc",
                "replacement": "https://example.com/article",
            },
            {"type": "mention", "original": "@alice"},
        ],
    },
    "author": {"screen_name": "alice"},
    "created_at": "Wed Dec 24 00:00:00 +0000 2026",
    "likes": 42,
    "is_note_tweet": False,
    "media": {
        "photos": [
            {"url": "https://pbs.twimg.com/media/XYZ.jpg", "width": 1200, "height": 675}
        ]
    },
    "quote": {
        "id": "1999999999999999999",
        "text": "the quoted post",
        "raw_text": {"text": "the quoted post", "facets": []},
        "author": {"screen_name": "dave"},
        "created_at": "Tue Dec 23 00:00:00 +0000 2026",
        "likes": 7,
        "is_note_tweet": False,
        "media": {},
    },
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


def test_mapping_shape():
    j = to_syndication(FX_STATUS)
    assert j["_fallback"] == "fxembed"
    assert j["id_str"] == "2000000000000000002"
    assert j["user"]["screen_name"] == "alice"
    assert j["favorite_count"] == 42
    assert j["in_reply_to_status_id_str"] is None
    assert j["entities"]["urls"] == [
        {"url": "https://t.co/abc", "expanded_url": "https://example.com/article"}
    ]
    assert j["mediaDetails"][0]["media_url_https"].endswith("XYZ.jpg")
    assert j["quoted_tweet"]["id_str"] == "1999999999999999999"


def test_mapping_feeds_to_tweet():
    p = to_tweet(to_syndication(FX_STATUS))
    assert p["author"] == "alice"
    assert p["favorite_count"] == 42
    assert p["links"] == [
        {"tco": "https://t.co/abc", "url": "https://example.com/article"}
    ]
    assert p["media"][0]["width"] == 1200
    assert p["quotes"][0]["author"] == "dave"


def test_missing_fx_text_is_unknown_for_post_and_quote():
    p = to_tweet(to_syndication({"id": "1", "quote": {"id": "2"}}))
    for item in (p, p["quotes"][0]):
        assert item["text"] == ""
        assert item["text_unknown"] and not item["text_complete"]


def test_fxembed_fetch_ok_and_mismatch():
    fx = FxEmbed(StubClient(200, {"status": FX_STATUS}))
    got = fx.fetch("2000000000000000002")
    assert got is not None and got["id_str"] == "2000000000000000002"
    assert fx.fetch("111") is None  # id mismatch -> treated as failure
    fx_down = FxEmbed(StubClient(503, {}))
    assert fx_down.fetch("2000000000000000002") is None


def test_syndication_falls_back_on_403(monkeypatch):
    import threadhoard.fxembed as fxmod

    monkeypatch.setattr(
        fxmod, "FX", FxEmbed(StubClient(200, {"status": FX_STATUS}))
    )
    synd = Syndication(StubClient(403, b'{"error":"Forbidden."}'))
    got = synd.fetch("2000000000000000002")
    assert got is not None and got.get("_fallback") == "fxembed"


def test_syndication_keeps_error_when_fallback_down(monkeypatch):
    import threadhoard.fxembed as fxmod

    monkeypatch.setattr(fxmod, "FX", FxEmbed(StubClient(503, {})))
    synd = Syndication(StubClient(403, b'{"error":"Forbidden."}'))
    assert synd.fetch("2000000000000000002") == {"__status": 403}


def test_fxembed_http200_with_error_code_is_failure():
    # FxEmbed can return HTTP 200 with the real failure in the
    # body's "code" field; that must not be read as a hit even
    # when the payload shape otherwise looks right.
    fx = FxEmbed(StubClient(200, {"code": 404, "status": FX_STATUS}))
    assert fx.fetch("2000000000000000002") is None
    fx_ok = FxEmbed(StubClient(200, {"code": 200, "status": FX_STATUS}))
    assert fx_ok.fetch("2000000000000000002") is not None


def test_fxembed_identifies_itself_by_name():
    seen = {}

    class RecordingClient(StubClient):
        def get(self, path, headers):
            seen.update(headers)
            return super().get(path, headers)

    fx = FxEmbed(RecordingClient(200, {"code": 200, "status": FX_STATUS}))
    assert fx.fetch("2000000000000000002") is not None
    assert seen["user-agent"].startswith("threadhoard/")
    assert "Mozilla" not in seen["user-agent"]
