"""Offline regressions for page extraction. All IDs and text are synthetic."""
import json

import pytest

from threadhoard import page


MIN_ID = "2000000000000000100"
ID_A = "2000000000000000101"
ID_B = "2000000000000000102"
ID_C = "2000000000000000103"
DISTRACTOR = "2000000000000000999"


@pytest.fixture(autouse=True)
def forbid_page_fetch(monkeypatch):
    # Failing loudly if a parser accidentally attempts a real status-page request.
    class OfflineClient:
        def get(self, *_args, **_kwargs):
            pytest.fail("page fetch must not run in a parser regression test")

    monkeypatch.setattr(page, "PAGE_CLIENT", OfflineClient())


def rest(post_id, escaped=False):
    fragment = f'"rest_id":"{post_id}"'
    return fragment.replace('"', r'\"') if escaped else fragment


def embed_texts(*texts):
    # Both field name and JSON string encoding match the embedded-text grammar.
    return json.dumps(
        [{"text": text} for text in texts], ensure_ascii=False, separators=(",", ":")
    )


def test_primary_escaped_conversation_sort_dedup_and_filter():
    html = " ".join([
        rest(ID_C, escaped=True),
        f"conversationthread-{ID_B}",
        rest(ID_C),  # duplicate through a second grammar
        rest(ID_A),  # already known
        rest(MIN_ID),  # equality is not a continuation
        DISTRACTOR,  # fallback must not broaden when primary markers exist
    ])
    assert page.candidates_in(html, {ID_A}, MIN_ID) == [ID_B, ID_C]


def test_primary_all_filtered_does_not_fall_back_to_distractor():
    html = " ".join([rest(ID_A), rest(MIN_ID), DISTRACTOR])
    assert page.candidates_in(html, {ID_A}, MIN_ID) == []


@pytest.mark.parametrize("malformed", [
    '"rest_id":null',
    '"rest_id":"not-an-id"',
    rest("200000000000000010"),  # 18 digits
    rest("20000000000000001000"),  # 20 digits; do not accept a substring
    'conversationthread-not-numeric',
    '<div>no status marker in a synthetic page</div>',
    "",
])
def test_missing_or_invalid_id_shape_does_not_create_candidate(malformed):
    assert page.candidates_in(malformed, set(), MIN_ID) == []


def test_fallback_only_sort_dedup_and_filter():
    html = f"{ID_C} {MIN_ID} {ID_B} {ID_C} {ID_A}"
    assert page.candidates_in(html, {ID_A}, MIN_ID) == [ID_B, ID_C]


def test_spacing_drift_still_yields_candidate_without_claiming_membership():
    # Primary grammar currently does not accept whitespace around ':'.
    # A bare candidate is still just a candidate, not evidence of thread membership.
    html = f'"rest_id" : "{ID_B}"'
    assert page.candidates_in(html, set(), MIN_ID) == [ID_B]


@pytest.mark.parametrize("delta, accepted", [(19, False), (20, False), (21, True)])
def test_note_full_text_strict_length_boundary(delta, accepted):
    truncated = "A synthetic note opening."
    full = truncated + " " + "z" * (delta - 1)
    assert len(full) == len(truncated) + delta
    actual = page.note_full_text(embed_texts(full), truncated)
    assert actual == (full if accepted else None)


def test_note_matching_normalizes_opening_and_removes_trailing_short_link():
    truncated = "A synthetic   opening … https://t.co/fixture_only"
    full = "A synthetic opening continues. " + "z" * 80
    unrelated = "Different synthesized post. " + "x" * 150
    assert page.note_key(truncated) == "A synthetic opening"
    assert page.note_full_text(embed_texts(unrelated, full), truncated) == full


def test_note_refuses_two_distinct_matches_even_when_one_is_longest():
    common = "Invented long note introduction."
    first = common + " " + "a" * 60
    second = common + " " + "b" * 90
    assert page.note_full_text(embed_texts(first, second), common) is None


def test_note_refuses_ambiguity_beyond_120_character_prefix():
    # A common opening is not post identity even if the truncated preview
    # extends past the key. The extractor is conservative rather than guessing.
    truncated = "a" * 130
    one = truncated + "x" * 60
    other = "a" * 120 + "y" * 80
    assert page.note_key(truncated) == truncated[:120]
    assert page.note_full_text(embed_texts(one, other), truncated) is None


def test_note_repeated_normalized_candidate_does_not_false_reject():
    truncated = "Synthesized opening"
    one = truncated + " " + "z" * 60
    duplicate = truncated + "   " + "z" * 60
    assert page.norm(one) == page.norm(duplicate)
    assert page.note_full_text(embed_texts(one, duplicate), truncated) == duplicate


@pytest.mark.parametrize("html,truncated", [
    (embed_texts("A synthetic unrelated text " + "z" * 100), "Different opening"),
    (embed_texts("A synthetic long body " + "z" * 100), "… https://t.co/fixture_only"),
    ("<div>no embedded text</div>", "A synthetic opening"),
])
def test_note_reconstruction_without_matching_evidence_is_none(html, truncated):
    assert page.note_full_text(html, truncated) is None


def test_invalid_json_text_escape_is_skipped_without_losing_valid_sibling():
    html = r'{"text":"bad\q"}' + embed_texts("A synthetic valid text.")
    assert page.decode_json_strings(html) == ["A synthetic valid text."]
