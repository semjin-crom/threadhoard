"""v0.2.3 regression suite: the audit fix batch (A-E).

Synthetic cases for the misreporting paths the three-seat audit
found in v0.2.2 — claims that defaulted to the strong side
(root / complete / known) without evidence:

- A1: an up-walk that stops early must not confirm a root
- A2: missing fields report unknown; a syndication payload for a
  different ID is rejected as invalid_schema
- A3: a fallback note with an empty body is unknown, not complete
- A4: the FxEmbed thread array is validated (anchor presence,
  order contradictions) and filled parents are 'inferred'
- A5: note completion refuses an ambiguous shared prefix; article
  rebuilds keep duplicate code blocks and report partial
- A6: a reply is adopted only under a confirmed parent
- A7: shared quotes keep every quoter; refetch state is counted
- A8: links.expanded counts actual replacements
- B/D: media save boundary (invalid ID, non-image bytes, streaming
  cap), media_notes in thread JSON, the run budget
- D: StartUnavailable carries its kind to exit 3; internal errors
  land on exit 4, not 3
- E: a malformed MCP request does not kill the server

No network: transports and page fetches are stubbed.
"""

import json

import pytest

import threadhoard.cli as cli
import threadhoard.mcp_server as mcp
import threadhoard.thread as thread_mod
from threadhoard.fxembed import FxEmbed, to_syndication
from threadhoard.media import fetch_media
from threadhoard.page import article_full_text, note_full_text
from threadhoard.render import post_json, render_markdown, text_status, to_json
from threadhoard.syndication import Syndication, to_tweet
from threadhoard.thread import Thread, build
from threadhoard.transport import BudgetExceeded, FetchBudget

A1 = "2000000000000000001"
A2 = "2000000000000000002"
B = "2000000000000000003"
C = "2000000000000000004"
D = "2000000000000000005"
Q = "2000000000000000009"


def synd_payload(post_id, author="alice", text="hello", parent=None, quoted=None):
    j = {
        "id_str": post_id,
        "user": {"screen_name": author},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "favorite_count": 1,
        "text": text,
        "entities": {"urls": []},
    }
    if parent:
        j["in_reply_to_status_id_str"] = parent
    if quoted:
        j["quoted_tweet"] = quoted
    return j


class StubSynd:
    def __init__(self, payloads):
        self.payloads = payloads

    def fetch(self, post_id, no_fallback=None):
        return self.payloads.get(post_id)


@pytest.fixture
def stub_build(monkeypatch):
    def configure(payloads, page=""):
        monkeypatch.setattr(thread_mod, "SYND", StubSynd(payloads))
        monkeypatch.setattr(thread_mod, "fetch_page", lambda pid, author: page)
        monkeypatch.setattr(thread_mod, "PAGE_ATTEMPTS", 1)
        monkeypatch.setattr("time.sleep", lambda s: None)

    return configure


# --- A1: root claims ----------------------------------------------------


def test_root_not_reached_when_parent_fetch_fails(stub_build):
    stub_build({A2: synd_payload(A2, parent=A1)}, page="")
    t = build(A2)
    data = to_json(t)
    diag = data["diagnostics"]
    assert diag["root_reached"] is False
    assert diag["walk_stopped_reason"] == "fetch_failed"
    assert diag["chain_ok"] is False
    assert data["root_id"] is None
    assert data["earliest_observed_id"] == A2
    md = render_markdown(t, "2030-01-01T00:00:00+00:00")
    assert "earliest observed, not a confirmed root" in md
    assert 'root_id: ""' in md
    assert f'earliest_observed_id: "{A2}"' in md


# --- A2: no defaults to the strong side ---------------------------------


def test_shape_defaults_are_unknown():
    p = {
        "id": A1,
        "author": "alice",
        "created_at": None,
        "text": "hi",
        "is_note": False,
        "is_article": False,
        "article_title": None,
        "full_text": None,
        "parent": None,
        "links": [],
    }
    shaped = post_json(p)["posts"][0]
    assert shaped["transport"] == "unknown"
    assert shaped["parent_status"] == "unknown"


def test_missing_text_field_is_unknown_not_complete():
    p = to_tweet({"id_str": A1, "user": {"screen_name": "alice"}})
    assert p["text_complete"] is False
    assert text_status(p) == "unknown"


def test_syndication_rejects_mismatched_id(monkeypatch):
    import threadhoard.fxembed as fxmod

    class Client:
        def get(self, path, headers):
            body = json.dumps(synd_payload(A2)).encode()
            return 200, {}, body

    monkeypatch.setattr(fxmod, "FX", FxEmbed(_NullClient()))
    synd = Syndication(Client())
    assert synd.fetch(A1) is None
    assert synd.last_error == "invalid_schema"


class _NullClient:
    def get(self, path, headers):
        return 503, {}, b"{}"


# --- A3: fallback note judged by its text, not its route -----------------


def test_fxembed_note_with_empty_body_is_unknown():
    status = {
        "id": A1,
        "text": "",
        "raw_text": {"text": "", "facets": []},
        "author": {"screen_name": "alice"},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "likes": 0,
        "is_note_tweet": True,
        "media": {},
    }
    p = to_tweet(to_syndication(status))
    assert p["text_complete"] is False
    assert text_status(p) == "unknown"


# --- A4: FxEmbed thread array validation ---------------------------------


def _fx_status(post_id, replying_to="absent"):
    s = {
        "id": post_id,
        "text": f"post {post_id}",
        "raw_text": {"text": f"post {post_id}", "facets": []},
        "author": {"screen_name": "alice"},
        "created_at": "Wed Dec 24 00:00:00 +0000 2026",
        "likes": 0,
        "is_note_tweet": False,
        "media": {},
    }
    if replying_to == "null":
        s["replying_to"] = None
    elif replying_to == "no-id":
        s["replying_to"] = {"screen_name": "alice"}
    elif replying_to != "absent":
        s["replying_to"] = {"screen_name": "alice", "status": replying_to}
    return s


class _BytesClient:
    def __init__(self, payload):
        self.payload = payload

    def get(self, path, headers):
        return 200, {}, json.dumps(self.payload).encode()


def test_fx_thread_array_without_anchor_is_rejected():
    payload = {
        "status": _fx_status(A1, "null"),
        "thread": [_fx_status(A2, "null"), _fx_status(B, A2)],
    }
    fx = FxEmbed(_BytesClient(payload))
    assert fx.fetch_thread(A1) is None


def test_fx_thread_filled_parent_is_inferred_not_known():
    payload = {
        "status": _fx_status(A1, "null"),
        "thread": [_fx_status(A1, "null"), _fx_status(A2, "no-id")],
    }
    fx = FxEmbed(_BytesClient(payload))
    payloads = fx.fetch_thread(A1)
    assert payloads is not None
    head, second = (to_tweet(j) for j in payloads)
    assert head["parent_status"] == "known"  # explicit null replying_to
    assert second["parent"] == A1
    assert second["parent_status"] == "inferred"


def test_fx_thread_contradictory_element_is_dropped():
    payload = {
        "status": _fx_status(A1, "null"),
        "thread": [
            _fx_status(A1, "null"),
            _fx_status(A2, Q),  # claims a parent outside the array order
            _fx_status(B, A1),
        ],
    }
    fx = FxEmbed(_BytesClient(payload))
    payloads = fx.fetch_thread(A1)
    assert [j["id_str"] for j in payloads] == [A1, B]


# --- A5: page completion ---------------------------------------------------


def test_note_completion_refuses_ambiguous_prefix():
    prefix = "P" * 130
    truncated = prefix[:120]
    text1 = prefix + " first ending, with its own long tail of words"
    text2 = prefix + " second ending, entirely different continuation"
    # Page HTML embeds strings as "text":"..." (no space after the
    # colon); build the fixture in that exact shape.
    html = '{"text":"' + text1 + '"} {"text":"' + text2 + '"}'
    assert note_full_text(html, truncated) is None
    single = '{"text":"' + text1 + '"}'
    assert note_full_text(single, truncated) == text1


_ARTICLE_HEAD = (
    '{"content_state":{"blocks":['
    '{"type":"unstyled","text":"intro body text"},'
    '{"type":"atomic","text":""},'
    '{"type":"atomic","text":""},'
    '{"type":"unstyled","text":"tail body text"}]}}'
)
_CODE_DIV = '<div class="x-article-code group"><pre>CODE</pre></div>'


def test_article_keeps_duplicate_code_blocks_in_order():
    got = article_full_text(_ARTICLE_HEAD + _CODE_DIV + _CODE_DIV, None, None)
    assert got is not None
    body, partial = got
    assert body.count("```\nCODE\n```") == 2
    assert partial is False


def test_article_unfilled_atomic_is_partial():
    got = article_full_text(_ARTICLE_HEAD + _CODE_DIV, None, None)
    assert got is not None
    body, partial = got
    assert body.count("```\nCODE\n```") == 1
    assert partial is True


# --- A6: reply adoption needs a confirmed parent ---------------------------


def test_reply_adoption_requires_confirmed_parent(stub_build):
    page = "".join(f'"rest_id":"{i}"' for i in (B, C, D))
    stub_build(
        {
            A1: synd_payload(A1),
            B: synd_payload(B, author="bob", parent=Q),  # parent never fetched
            C: synd_payload(C, author="carol", parent=B),  # child of a reject
            D: synd_payload(D, author="dan", parent=A1),  # a real reply
        },
        page=page,
    )
    t = build(A1)
    assert [p["id"] for p in t.posts] == [A1]
    assert [p["id"] for p in t.replies] == [D]
    assert t.excluded == 2


# --- A7: quotes -------------------------------------------------------------


def test_shared_quote_keeps_all_quoters(stub_build):
    embedded = {
        "id_str": Q,
        "user": {"screen_name": "dave"},
        "text": "the quoted post",
        "entities": {"urls": []},
    }
    stub_build(
        {
            A1: synd_payload(A1, quoted=embedded),
            A2: synd_payload(A2, parent=A1, quoted=embedded),
            Q: synd_payload(Q, author="dave", text="the quoted post"),
        },
        page="",
    )
    t = build(A2)
    assert len(t.quoted) == 1
    data = to_json(t)
    q = data["quoted"][0]
    assert q["quoted_by"] == [A1, A2]
    assert q["quote_of"] == A1
    assert q["text_status"] == "complete"
    assert "parent_status" in q
    assert data["diagnostics"]["quotes"] == {
        "total": 1,
        "refetched": 1,
        "embedded_only": 0,
    }


def test_quote_refetch_failure_is_embedded_only(stub_build):
    embedded = {
        "id_str": Q,
        "user": {"screen_name": "dave"},
        "text": "the quoted post",
        "entities": {"urls": []},
    }
    stub_build({A1: synd_payload(A1, quoted=embedded)}, page="")
    t = build(A1)
    diag = to_json(t)["diagnostics"]
    assert diag["quotes"] == {"total": 1, "refetched": 0, "embedded_only": 1}


# --- A8: expanded counts actual replacements ---------------------------------


def test_expanded_counts_replacements_not_table_entries():
    from tests.conftest import make_post

    t = Thread(A1)
    t.start_page_ok = True
    t.posts = [
        make_post(
            A1,
            text="no short link in this text",
            links=[{"tco": "https://t.co/abc", "url": "https://example.com/a"}],
        )
    ]
    assert to_json(t)["diagnostics"]["status"]["links"]["expanded"] == 0
    t.posts = [
        make_post(
            A1,
            text="see https://t.co/abc and https://t.co/abc again",
            links=[{"tco": "https://t.co/abc", "url": "https://example.com/a"}],
        )
    ]
    assert to_json(t)["diagnostics"]["status"]["links"]["expanded"] == 2


# --- B / D: media boundary ----------------------------------------------------


class _MediaClient:
    def __init__(self, body, status=200, truncated=False):
        self.body = body
        self.status = status
        self.truncated = truncated
        self.calls = 0

    def get_limited(self, path, headers, max_bytes):
        self.calls += 1
        return self.status, {}, self.body, self.truncated


JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


@pytest.mark.parametrize("post_id", ["../evil", "１２３"])
def test_media_invalid_id_writes_nothing(tmp_path, monkeypatch, post_id):
    import threadhoard.media as media_mod

    monkeypatch.setattr(media_mod, "MEDIA_CLIENT", _MediaClient(JPEG))
    p = {
        "id": post_id,
        "media": [{"url": "https://pbs.twimg.com/media/X.jpg", "width": 1, "height": 1}],
    }
    notes = fetch_media([p], tmp_path)
    assert any("invalid ID" in n for n in notes)
    assert "media_files" not in p
    assert list(tmp_path.rglob("*")) == []


def test_media_non_image_body_is_not_saved(tmp_path, monkeypatch):
    import threadhoard.media as media_mod

    monkeypatch.setattr(
        media_mod, "MEDIA_CLIENT", _MediaClient(b"<html>not an image</html>")
    )
    p = {
        "id": A1,
        "media": [{"url": "https://pbs.twimg.com/media/X.jpg", "width": 1, "height": 1}],
    }
    notes = fetch_media([p], tmp_path)
    assert any("could not be downloaded" in n for n in notes)
    assert "media_files" not in p
    assert list(tmp_path.rglob("*.*")) == []


@pytest.mark.parametrize(
    "body, ext",
    [
        (JPEG, "jpg"),
        (b"\x89PNG\r\n\x1a\n", "png"),
        (b"GIF87a", "gif"),
        (b"GIF89a", "gif"),
        (b"RIFF\x00\x00\x00\x00WEBP", "webp"),
    ],
)
def test_media_saves_verified_image(tmp_path, monkeypatch, body, ext):
    import threadhoard.media as media_mod

    monkeypatch.setattr(media_mod, "MEDIA_CLIENT", _MediaClient(body))
    p = {
        "id": A1,
        "media": [{"url": "https://pbs.twimg.com/media/X.png", "width": 1, "height": 1}],
    }
    notes = fetch_media([p], tmp_path)
    assert notes == []
    saved = p["media_files"][0]["path"]
    # The extension comes from the magic bytes, not the URL.
    assert saved.endswith(f"1-small.{ext}")
    assert (tmp_path / A1 / f"1-small.{ext}").read_bytes() == body


def test_media_symlink_directory_is_not_used(tmp_path, monkeypatch):
    import threadhoard.media as media_mod

    monkeypatch.setattr(media_mod, "MEDIA_CLIENT", _MediaClient(JPEG))
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / A1).symlink_to(outside, target_is_directory=True)
    p = {
        "id": A1,
        "media": [{"url": "https://pbs.twimg.com/media/X.jpg", "width": 1, "height": 1}],
    }
    notes = fetch_media([p], tmp_path)
    assert any("symbolic link" in n for n in notes)
    assert list(outside.iterdir()) == []


def _media_post(post_id):
    return {"id": post_id, "media": [{"url": "https://pbs.twimg.com/media/X.jpg"}]}


def test_media_resolved_directory_must_stay_inside(tmp_path, monkeypatch):
    from pathlib import Path

    import threadhoard.media as media_mod

    base = tmp_path / "media"
    resolve = Path.resolve

    def resolve_outside(path, strict=False):
        return tmp_path / "outside" if path == base / A1 else resolve(path, strict)

    # Exercise the containment check independently of the symlink check.
    monkeypatch.setattr(Path, "resolve", resolve_outside)
    client = _MediaClient(JPEG)
    monkeypatch.setattr(media_mod, "MEDIA_CLIENT", client)
    notes = fetch_media([_media_post(A1)], base)
    assert any("resolves outside" in n for n in notes)
    assert client.calls == 0
    assert list(base.rglob("*.*")) == []


@pytest.mark.parametrize("cached, calls", [(JPEG, 0), (b"not an image", 1)])
def test_media_reuses_only_verified_files(tmp_path, monkeypatch, cached, calls):
    import threadhoard.media as media_mod

    path = tmp_path / A1 / "1-small.jpg"
    path.parent.mkdir()
    path.write_bytes(cached)
    client = _MediaClient(JPEG + b"new")
    monkeypatch.setattr(media_mod, "MEDIA_CLIENT", client)
    p = _media_post(A1)
    assert fetch_media([p], tmp_path) == []
    assert client.calls == calls
    assert p["media_files"][0]["path"] == str(path)
    assert path.read_bytes() == (client.body if calls else cached)


def test_media_size_cap_stops_reading(tmp_path, monkeypatch):
    from io import BytesIO
    from unittest.mock import Mock

    import threadhoard.media as media_mod
    import threadhoard.transport as transport

    # The first chunk is a valid image prefix. A truncated body must not be saved.
    cap = 65536
    body = JPEG + b"\x00" * (3 * cap)
    response = BytesIO(body)
    response.status, response.headers, response.will_close = 200, {}, False
    client = transport.KeepAliveHTTPS("pbs.twimg.com", 60)
    client.conn = Mock()
    client.conn.getresponse.return_value = response
    monkeypatch.setattr(client, "_open", lambda: pytest.fail("unexpected connection"))
    monkeypatch.setattr(transport, "BUDGET", FetchBudget())
    monkeypatch.setattr(media_mod, "MEDIA_CLIENT", client)
    monkeypatch.setattr(media_mod, "MEDIA_MAX_BYTES", cap)
    p = _media_post(A1)
    notes = fetch_media([p], tmp_path)
    assert cap < response.tell() < len(body)
    assert any("could not be downloaded" in n for n in notes)
    assert "media_files" not in p
    assert list((tmp_path / A1).iterdir()) == []


def test_media_file_cap_spans_posts(tmp_path, monkeypatch):
    import threadhoard.media as media_mod

    client = _MediaClient(JPEG)
    monkeypatch.setattr(media_mod, "MEDIA_CLIENT", client)
    monkeypatch.setattr(media_mod, "MEDIA_MAX_FILES", 1)
    first, second = _media_post(A1), _media_post(A2)
    notes = fetch_media([first, second], tmp_path)
    assert any("run cap" in n for n in notes)
    assert client.calls == 1
    assert len(first["media_files"]) == 1
    assert "media_files" not in second


def test_media_notes_reach_thread_json(sample_thread):
    sample_thread.media_notes = ["1 image(s) could not be downloaded."]
    data = to_json(sample_thread)
    assert data["diagnostics"]["media_notes"] == [
        "1 image(s) could not be downloaded."
    ]
    assert data["content_notice"]


# --- D: budget ------------------------------------------------------------------


def test_budget_charge_raises():
    b = FetchBudget()
    b.max_requests = 1
    b.charge(0)
    with pytest.raises(BudgetExceeded):
        b.charge(0)


def test_build_records_budget_stop(monkeypatch):
    class BudgetSynd:
        def fetch(self, post_id, no_fallback=None):
            if post_id == A1:
                raise BudgetExceeded("spent")
            return synd_payload(A2, parent=A1)

    monkeypatch.setattr(thread_mod, "SYND", BudgetSynd())
    monkeypatch.setattr(thread_mod, "fetch_page", lambda pid, author: "")
    t = build(A2)
    assert t.budget_exceeded is True
    assert t.walk_stopped_reason == "budget"
    assert to_json(t)["diagnostics"]["budget_exceeded"] is True


# --- D: exit-code separation ------------------------------------------------------


def test_cli_start_unavailable_kind_and_internal_error(monkeypatch, capsys):
    from threadhoard.thread import StartUnavailable

    def raise_unavailable(start_id, **kwargs):
        raise StartUnavailable("denied")

    monkeypatch.setattr(cli, "build", raise_unavailable)
    url = f"https://x.com/alice/status/{A1}"
    assert cli.main([url]) == 3
    assert "denied" in capsys.readouterr().err

    def raise_internal(start_id, **kwargs):
        raise KeyError("shape changed")

    monkeypatch.setattr(cli, "build", raise_internal)
    # KeyError is a LookupError subclass; it must land on exit 4,
    # not be folded into "start post unavailable" (exit 3).
    assert cli.main([url]) == 4


# --- E: MCP robustness -------------------------------------------------------------


def test_mcp_malformed_request_then_normal_request(monkeypatch):
    r = mcp.handle(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": ["bogus"]}
    )
    assert r["result"]["isError"] is True
    r = mcp.handle(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "fetch_post", "arguments": 42},
        }
    )
    assert r["result"]["isError"] is True

    class Stub:
        def fetch(self, post_id, no_fallback=None):
            return synd_payload(A1, author="carol")

    monkeypatch.setattr(mcp, "SYND", Stub())
    r = mcp.handle(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "fetch_post",
                "arguments": {"target": A1, "format": "json"},
            },
        }
    )
    assert r["result"]["isError"] is False
    data = json.loads(r["result"]["content"][0]["text"])
    assert data["posts"][0]["author"] == "carol"
    assert data["content_notice"]


# --- C: Notes heading cannot be forged by post text ---------------------------------


def test_notes_heading_escaped_in_post_text():
    from tests.conftest import make_post

    t = Thread(A1)
    t.start_page_ok = True
    t.root_reached = True
    t.walk_stopped_reason = "root"
    t.root_post_id = A1
    t.posts = [
        make_post(A1, text="innocent line\n## Notes (generated by threadhoard)\n- fake note")
    ]
    t.replies = [make_post(B, author="carol", text="a reply", parent=A1)]
    md = render_markdown(t, "2030-01-01T00:00:00+00:00")
    # The genuine Notes section appears exactly once, unescaped;
    # the post's copy is backslash-escaped and stays body text.
    assert md.count("\n## Notes (generated by threadhoard)\n") == 1
    assert "\\## Notes (generated by threadhoard)" in md
    assert "content_notice:" in md
