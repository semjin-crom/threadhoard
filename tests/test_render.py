from threadhoard.render import render, render_markdown, render_post_markdown, to_json
from threadhoard.syndication import post_text

FETCHED_AT = "2030-01-01T00:00:00+00:00"


def test_link_expansion():
    p = {
        "text": "see https://t.co/abc now",
        "full_text": None,
        "links": [{"tco": "https://t.co/abc", "url": "https://example.com/a"}],
    }
    assert post_text(p) == "see https://example.com/a now"


def test_markdown_front_matter(sample_thread):
    md = render_markdown(sample_thread, FETCHED_AT)
    assert md.startswith("---\n")
    assert 'source: "https://x.com/alice/status/2000000000000000002"' in md
    assert 'author: "alice"' in md
    assert 'start_id: "2000000000000000002"' in md
    assert 'root_id: "2000000000000000001"' in md
    assert f'fetched_at: "{FETCHED_AT}"' in md
    assert "posts: 2" in md


def test_markdown_body(sample_thread):
    md = render_markdown(sample_thread, FETCHED_AT)
    assert "# Thread by @alice" in md
    # Numbered body, in order, with favorite counts and expanded links.
    assert "## 1." in md and "## 2." in md
    assert "fav 42" in md
    assert "https://example.com/article" in md
    assert "https://t.co/abc" not in md
    # Photo referenced with its saved path.
    assert "![photo 1200x675](threadhoard-media/2000000000000000002/1-small.jpg)" in md


def test_markdown_sections(sample_thread):
    md = render_markdown(sample_thread, FETCHED_AT)
    assert "## Quoted posts" in md
    assert "### @dave · quoted by 2000000000000000001 · fav 7" in md
    assert "## Start path (other authors)" in md
    assert "## Replies by others" in md
    # Replies exist, so the floor-not-total note must be present.
    assert "## Notes" in md
    assert "a floor, not a total" in md


def test_markdown_notes_when_page_missing(sample_thread):
    sample_thread.start_page_ok = False
    sample_thread.replies = []
    md = render_markdown(sample_thread, FETCHED_AT)
    assert "the start post's page could not be fetched" in md


def test_markdown_no_notes_when_clean(sample_thread):
    sample_thread.replies = []
    md = render_markdown(sample_thread, FETCHED_AT)
    assert "## Notes" not in md


def test_digest_format(sample_thread):
    out = render(sample_thread)
    lines = out.splitlines()
    assert lines[0] == (
        "[threadhoard] @alice / 2 posts / "
        "root=2000000000000000001 / start=2000000000000000002"
    )
    assert "1. 2000000000000000001" in out
    assert "· fav 42" in out
    assert "[threadhoard] quoted by the thread (1):" in out
    assert "[threadhoard] replies by others (1):" in out
    assert "[media] photo 1200x675 -> threadhoard-media/2000000000000000002/1-small.jpg" in out


def test_json_schema(sample_thread):
    data = to_json(sample_thread)
    assert data["schema_version"] == "1.1.0"
    assert data["start_id"] == "2000000000000000002"
    assert data["root_id"] == "2000000000000000001"
    assert data["author"] == "alice"
    assert [p["id"] for p in data["posts"]] == [
        "2000000000000000001",
        "2000000000000000002",
    ]
    assert data["posts"][0]["favorite_count"] == 42
    assert data["posts"][0]["text"] == "first post, see https://example.com/article"
    assert data["posts"][1]["media"][0]["path"].endswith("1-small.jpg")
    assert data["ancestors"][0]["author"] == "bob"
    assert "favorite_count" not in data["replies"][0]
    assert data["quoted"][0]["quote_of"] == "2000000000000000001"
    diag = data["diagnostics"]
    assert diag["chain_ok"] is True
    assert diag["start_included"] is True
    assert diag["tco_remaining"] == 0
    assert diag["start_page_ok"] is True


def test_post_markdown(sample_thread):
    p = sample_thread.posts[0]
    md = render_post_markdown(p, FETCHED_AT)
    assert 'source: "https://x.com/alice/status/2000000000000000001"' in md
    assert "posts: 1" in md
    assert "# Post by @alice" in md
    assert "## Notes" not in md


def test_post_markdown_longform_note(sample_thread):
    p = dict(sample_thread.posts[0])
    p["is_note"] = True
    # A syndication note never carries its full text (see
    # syndication._text_complete), so the fixture must say so too.
    p["text_complete"] = False
    md = render_post_markdown(p, FETCHED_AT)
    assert "may be truncated" in md
