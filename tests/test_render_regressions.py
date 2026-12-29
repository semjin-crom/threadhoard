"""Offline regressions for quote attribution, note status and Markdown escaping."""
import json

import pytest

from threadhoard.render import (
    NOTES_HEADING,
    _escape_notes_heading,
    _yaml_str,
    post_json,
    render_markdown,
    render_post_markdown,
    to_json,
)


FETCHED_AT = "2030-01-01T00:00:00+00:00"
OUTER_ID = "2000000000000000111"
INNER_ID = "2000000000000000112"


def quote(post_id, author, text, quote_of, **extra):
    """Synthetic shaped quoted-item input, no actual fetched post."""
    return {
        "id": post_id,
        "author": author,
        "favorite_count": None,
        "text": text,
        "links": [],
        "media": [],
        "transport": "syndication",
        "quote_of": quote_of,
        **extra,
    }


def test_nested_quote_keeps_immediate_parent_and_multiple_quoted_by(sample_thread):
    first, second = [p["id"] for p in sample_thread.posts]
    sample_thread.quoted = [
        quote(
            OUTER_ID, "fixture_outer", "Synthetic outer quote.", first,
            quoted_by=[first, second],
        ),
        quote(INNER_ID, "fixture_inner", "Synthetic inner quote.", OUTER_ID),
    ]

    result = to_json(sample_thread)
    assert [p["id"] for p in result["posts"]] == [first, second]
    assert result["root_id"] == first
    assert result["diagnostics"]["chain_ok"] is True
    assert result["diagnostics"]["quotes"]["total"] == 2
    assert [q["id"] for q in result["quoted"]] == [OUTER_ID, INNER_ID]
    outer, inner = result["quoted"]
    assert outer["quote_of"] == first
    assert outer["quoted_by"] == [first, second]
    assert inner["quote_of"] == OUTER_ID  # nested quote, not the root/body post
    assert inner["quoted_by"] == [OUTER_ID]  # legacy single-reference fallback

    md = render_markdown(sample_thread, FETCHED_AT)
    outer_heading = f"### @fixture_outer · quoted by {first}"
    inner_heading = f"### @fixture_inner · quoted by {OUTER_ID}"
    assert md.splitlines().count("## Quoted posts") == 1
    assert md.splitlines().count(outer_heading) == 1
    assert md.splitlines().count(inner_heading) == 1
    assert md.index(outer_heading) < md.index(inner_heading)
    assert f"### @fixture_inner · quoted by {first}" not in md


def assert_one_generated_notes(md, escaped_count):
    lines = md.splitlines()
    assert lines.count(NOTES_HEADING) == 1
    assert lines.count("\\" + NOTES_HEADING) == escaped_count


def test_generated_notes_heading_escaped_in_every_thread_body_section(sample_thread):
    payload = (
        "Synthetic first line.\n"
        + NOTES_HEADING + "\n"
        + "## ordinary heading remains\n"
        + "**ordinary emphasis remains**\n"
        + r"ordinary \ path"
    )
    # One body post, one quote (constructed), one ancestor, one reply.
    for p in (sample_thread.posts[0], sample_thread.ancestors[0], sample_thread.replies[0]):
        p.update(text=payload, full_text=None, links=[])
    sample_thread.quoted = [
        quote(OUTER_ID, "fixture_quote", payload, sample_thread.posts[0]["id"]),
    ]
    md = render_markdown(sample_thread, FETCHED_AT)

    # The generated Notes section is present due to the observed reply; the
    # four body copies must remain visibly escaped and distinct from it.
    assert_one_generated_notes(md, escaped_count=4)
    assert md.splitlines().count("## ordinary heading remains") == 4
    assert md.splitlines().count("**ordinary emphasis remains**") == 4
    assert md.splitlines().count(r"ordinary \ path") == 4
    assert "a floor, not a total" in md


def test_generated_notes_heading_escaped_in_single_post(sample_thread):
    p = dict(sample_thread.posts[0])
    p.update(text=f"Synthetic text.\n{NOTES_HEADING}\nAfter.", full_text=None, links=[])
    md = render_post_markdown(p, FETCHED_AT, extra_notes=["synthetic diagnostic"])
    assert_one_generated_notes(md, escaped_count=1)
    assert f"{NOTES_HEADING}\n\n- synthetic diagnostic" in md


def test_exact_heading_escape_preserves_whitespace_and_other_markdown():
    body = f"before\n  {NOTES_HEADING}  \n## another heading\nend"
    expected = f"before\n\\  {NOTES_HEADING}  \n## another heading\nend"
    assert _escape_notes_heading(body) == expected


def test_yaml_double_quote_and_backslash_are_escaped():
    # Single-line synthetic metadata only. Compare its exact encoded scalar.
    value = 'synthetic "quoted" path \\ demo'
    assert _yaml_str(value) == json.dumps(value, ensure_ascii=False)
    assert _yaml_str(None) == '""'


@pytest.mark.parametrize("full_text,partial,unknown,want", [
    (None, False, False, "truncated"),
    ("A longer synthetic note body.", False, False, "complete"),
    ("A partial synthetic reconstruction.", True, False, "partial"),
    (None, False, True, "unknown"),
])
def test_note_text_status_not_inferred_from_preview(
    sample_thread, full_text, partial, unknown, want
):
    p = dict(sample_thread.posts[0])
    p.update(
        text="A synthetic preview…",
        links=[],
        is_note=True,
        text_complete=False,
        full_text=full_text,
        text_partial=partial,
        text_unknown=unknown,
    )
    shaped = post_json(p)["posts"][0]
    assert shaped["text_status"] == want
    assert shaped["note_completed"] is bool(full_text)
    assert shaped["text"] == (full_text or p["text"])
