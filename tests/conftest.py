"""Synthetic fixtures: post dicts in the shape produced by
threadhoard.syndication.to_tweet, so rendering can be tested without
any network access."""

import sys
from pathlib import Path

import pytest

# Exercise this checkout even if the virtualenv also contains an older wheel.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from threadhoard.thread import Thread


def make_post(
    post_id,
    author="alice",
    text="hello",
    created_at="Wed Dec 24 00:00:00 +0000 2026",
    favorite_count=None,
    parent=None,
    links=None,
    media=None,
    full_text=None,
    is_note=False,
    is_article=False,
    transport="syndication",
    text_complete=None,
    parent_status=None,
):
    if text_complete is None:
        # Mirror syndication._text_complete: fallback notes already
        # carry their full text; syndication notes and articles do not.
        text_complete = not is_article and (not is_note or transport == "fxembed")
    if parent_status is None:
        parent_status = "unknown" if transport == "fxembed" else "known"
    return {
        "id": post_id,
        "author": author,
        "created_at": created_at,
        "favorite_count": favorite_count,
        "text": text,
        "is_note": is_note,
        "is_article": is_article,
        "article_title": None,
        "article_preview": None,
        "full_text": full_text,
        "parent": parent,
        "transport": transport,
        "text_complete": text_complete,
        "parent_status": parent_status,
        "quotes": [],
        "links": links or [],
        "media": media or [],
    }


@pytest.fixture
def sample_thread():
    """A two-post thread by @alice, with a quoted post, an ancestor by
    another author, a reply by another author, and one photo."""
    t = Thread("2000000000000000002")
    first = make_post(
        "2000000000000000001",
        text="first post, see https://t.co/abc",
        favorite_count=42,
        links=[{"tco": "https://t.co/abc", "url": "https://example.com/article"}],
    )
    second = make_post(
        "2000000000000000002",
        text="second post",
        parent="2000000000000000001",
        media=[{"url": "https://pbs.twimg.com/media/XYZ.jpg", "width": 1200, "height": 675}],
    )
    second["media_files"] = [
        {
            "type": "photo",
            "width": 1200,
            "height": 675,
            "path": "threadhoard-media/2000000000000000002/1-small.jpg",
            "url": "https://pbs.twimg.com/media/XYZ.jpg",
            "medium_url": "https://pbs.twimg.com/media/XYZ.jpg?name=medium",
        }
    ]
    t.posts = [first, second]
    t.ancestors = [
        make_post(
            "2000000000000000000",
            author="bob",
            text="a post alice replied to",
            parent=None,
        )
    ]
    t.replies = [
        make_post(
            "2000000000000000003",
            author="carol",
            text="a reply by someone else",
            parent="2000000000000000002",
        )
    ]
    t.quoted = [
        {
            "id": "1999999999999999999",
            "author": "dave",
            "favorite_count": 7,
            "text": "the quoted post",
            "links": [],
            "media": [],
            "transport": "syndication",
            "quote_of": "2000000000000000001",
        }
    ]
    t.start_page_ok = True
    # The fixture stands for a fully walked thread: the up-walk
    # reached the root (the first body post), so the v0.2.3 root
    # fields say so.
    t.root_reached = True
    t.walk_stopped_reason = "root"
    t.root_post_id = "2000000000000000001"
    return t
