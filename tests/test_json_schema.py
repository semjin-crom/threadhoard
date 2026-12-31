"""Offline wire-contract tests: validate JSON serialized by the real renderers."""

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from conftest import make_post
from threadhoard.render import SCHEMA_VERSION, post_json, to_json
from threadhoard.thread import Thread

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "schema.json"
FX_FIXTURE = Path(__file__).with_name("fixtures") / "fx_thread_response.json"
EXPECTED_VERSION = "1.1.0"


@pytest.fixture(scope="module")
def validator():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def assert_archive(validator, archive):
    # Validate the serialized JSON shape, not a separately built expected dict.
    actual = json.loads(json.dumps(archive, ensure_ascii=False, allow_nan=False))
    assert actual["schema_version"] == EXPECTED_VERSION
    validator.validate(actual)
    return actual


def test_version_and_sample_thread(validator, sample_thread):
    assert SCHEMA_VERSION == EXPECTED_VERSION
    data = assert_archive(validator, to_json(sample_thread))
    assert len(data["posts"]) == 2
    assert data["posts"][1]["media"]
    assert data["ancestors"] and data["replies"] and data["quoted"]
    assert "favorite_count" not in data["replies"][0]


def test_rate_limited_thread_reports_flag(validator, sample_thread):
    sample_thread.rate_limited = True
    data = assert_archive(validator, to_json(sample_thread))
    assert data["diagnostics"]["rate_limited"] is True


def test_single_post_samples(validator, sample_thread):
    for p in sample_thread.posts + sample_thread.ancestors + sample_thread.replies:
        actual = assert_archive(validator, post_json(p, media_notes=["synthetic media note"]))
        assert len(actual["posts"]) == 1
        assert "diagnostics" not in actual


@pytest.mark.parametrize("variant", ["partial", "empty", "unknown-parent", "article"])
def test_thread_variants(validator, sample_thread, variant):
    if variant == "partial":
        sample_thread.start_page_ok = False
        sample_thread.root_reached = False
        sample_thread.walk_stopped_reason = "fetch_failed"
        sample_thread.media_notes = ["synthetic failure"]
    elif variant == "empty":
        sample_thread.posts = []
        sample_thread.ancestors = []
        sample_thread.replies = []
        sample_thread.quoted = []
        sample_thread.root_reached = False
        sample_thread.root_post_id = None
    elif variant == "unknown-parent":
        sample_thread.posts[0]["parent_status"] = None
        sample_thread.posts[0]["transport"] = None
    else:
        sample_thread.posts[0]["is_article"] = True
        sample_thread.posts[0]["article_title"] = "Synthetic article"
        sample_thread.posts[0]["text_partial"] = True
    assert_archive(validator, to_json(sample_thread))


def fx_post_for_rendering(item):
    """Deliberately fixture-only adapter, NOT a replacement for the Fx parser.

    This checks the real output renderer over every entry of the supplied
    synthetic payload without assuming a production parser API.
    The actual fetch/parse integration is exercised by the repository's
    existing Fx tests separately.
    """
    # The supplied fixture has no quoted-post payloads or media objects.
    # Fail visibly if it changes, instead of silently dropping new cases.
    assert item["quotes"] == 0 and not item["media"]
    parent_obj = item["replying_to"]
    parent = parent_obj["status"] if parent_obj else None
    return make_post(
        item["id"],
        author=item["author"]["screen_name"],
        text=item["text"],
        created_at=item["created_at"],
        favorite_count=item["likes"],
        parent=parent,
        is_note=item["is_note_tweet"],
        transport="fxembed",
        parent_status="known" if parent else "unknown",
    )


def test_all_fx_fixture_posts_and_thread(validator):
    raw = json.loads(FX_FIXTURE.read_text(encoding="utf-8"))
    entries = [raw["status"], *raw["thread"]]
    assert entries and raw["thread"]
    # This covers the start entry as well as every listed post (including
    # the entry duplicated between status and thread, if present).
    for item in entries:
        assert_archive(validator, post_json(fx_post_for_rendering(item)))

    t = Thread(raw["status"]["id"])
    t.posts = [fx_post_for_rendering(item) for item in raw["thread"]]
    t.ancestors = []
    t.replies = []
    t.quoted = []
    # No completeness claims are asserted by this shape-only adapter.
    t.start_page_ok = False
    t.root_reached = False
    t.walk_stopped_reason = "unknown"
    t.root_post_id = None
    actual = assert_archive(validator, to_json(t))
    assert len(actual["posts"]) == len(raw["thread"])


@pytest.mark.parametrize("bad_kind", ["missing", "wrong", "number"])
@pytest.mark.parametrize("mode", ["thread", "post"])
def test_rejects_invalid_version(validator, sample_thread, bad_kind, mode):
    output = to_json(sample_thread) if mode == "thread" else post_json(sample_thread.posts[0])
    broken = copy.deepcopy(output)
    if bad_kind == "missing":
        broken.pop("schema_version")
    elif bad_kind == "wrong":
        broken["schema_version"] = "999.0.0"
    else:
        broken["schema_version"] = 1
    assert not validator.is_valid(broken)


def test_rejects_malformed_structure(validator, sample_thread):
    data = to_json(sample_thread)
    for mutate in (
        lambda obj: obj["posts"][0].pop("parent"),
        lambda obj: obj["posts"][0].update(id=123),
        lambda obj: obj["replies"][0].update(favorite_count=10),
        lambda obj: obj["quoted"][0].pop("quoted_by"),
        lambda obj: obj["diagnostics"]["status"]["replies"].update(total_known=True),
        lambda obj: obj.update(unexpected="not in v1"),
    ):
        bad = copy.deepcopy(data)
        mutate(bad)
        assert not validator.is_valid(bad)

    single = post_json(sample_thread.posts[0])
    single["posts"].append(single["posts"][0])
    assert not validator.is_valid(single)


def test_readme_example_matches_schema(validator):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    start = readme.index("A partial-success JSON")
    block = readme[start:].split("\x60\x60\x60json\n", 1)[1].split("\n\x60\x60\x60", 1)[0]
    assert_archive(validator, json.loads(block))
