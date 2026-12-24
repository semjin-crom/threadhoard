"""Optional live smoke tests against a real X thread.

These are skipped unless THREADHOARD_LIVE=1 is set, and are never part of
the default test run (CI must not depend on the live endpoints). The
target is not baked into the repository: set THREADHOARD_LIVE_TARGET to
the post ID of a public self-reply thread (at least two posts) to
smoke-test against it.
"""

import os

import pytest

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("THREADHOARD_LIVE") != "1",
        reason="live tests are opt-in (set THREADHOARD_LIVE=1)",
    ),
    pytest.mark.skipif(
        not os.environ.get("THREADHOARD_LIVE_TARGET"),
        reason="no live target configured (set THREADHOARD_LIVE_TARGET)",
    ),
]

THREAD_ID = os.environ.get("THREADHOARD_LIVE_TARGET", "")


def test_live_thread_build():
    from threadhoard.thread import build

    t = build(THREAD_ID)
    assert len(t.posts) >= 2
    assert all(p["author"] == t.posts[0]["author"] for p in t.posts)
    ids = [p["id"] for p in t.posts]
    assert ids == sorted(ids, key=lambda s: (len(s), s))
    for prev, cur in zip(t.posts, t.posts[1:]):
        assert cur["parent"] == prev["id"]
