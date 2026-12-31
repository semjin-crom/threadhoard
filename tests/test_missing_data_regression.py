"""Missing-data diagnostics for synthetic threads assembled without fetching."""

from tests.conftest import make_post
from threadhoard.render import collect_notes, render, render_markdown, to_json
from threadhoard.thread import Thread

FIRST = "2000000000000000001"
SECOND = "2000000000000000002"


def _rooted_thread(root, *continuation):
    t = Thread(root["id"])
    t.posts = [root, *continuation]
    t.root_reached = True
    t.walk_stopped_reason = "root"
    t.root_post_id = root["id"]
    return t


def test_missing_parent():
    t = Thread(SECOND)
    t.posts = [make_post(SECOND, parent=FIRST)]
    t.root_reached = False
    t.walk_stopped_reason = "fetch_failed"

    data = to_json(t)
    diag = data["diagnostics"]
    assert diag["chain_ok"] is False
    assert diag["root_reached"] is False
    assert diag["walk_stopped_reason"] == "fetch_failed"
    assert data["root_id"] is None
    assert data["earliest_observed_id"] == SECOND
    assert f"root={SECOND}" not in render(t).splitlines()[0]
    notes = "\n".join(collect_notes(t))
    assert (
        "upward walk stopped (fetch_failed) before the root of the conversation "
        "was confirmed" in notes
    )
    md = render_markdown(t, "2030-01-01T00:00:00+00:00")
    assert 'root_id: ""' in md
    assert "earliest observed, not a confirmed root" in md


def test_uncompleted_longform():
    t = _rooted_thread(
        make_post(FIRST, is_note=True, transport="syndication"),
        make_post(SECOND, is_note=True, transport="syndication", parent=FIRST),
    )
    t.uncompleted_longform = 2

    diag = to_json(t)["diagnostics"]
    assert diag["uncompleted_longform"] == 2
    assert diag["status"]["text"]["truncated"] == 2
    assert "2 long-form post(s) could not be completed" in "\n".join(collect_notes(t))


def test_unexpanded_tco_link():
    t = _rooted_thread(make_post(FIRST, text="see https://t.co/abc", links=[]))

    diag = to_json(t)["diagnostics"]
    assert diag["tco_remaining"] == 1
    assert diag["status"]["links"]["unexpanded"] == 1
    assert "1 link(s) could not be expanded" in "\n".join(collect_notes(t))


def test_missing_start_post():
    t = Thread(SECOND)
    t.posts = [make_post(FIRST)]

    assert to_json(t)["diagnostics"]["start_included"] is False


def test_budget_exceeded():
    t = _rooted_thread(make_post(FIRST))
    t.budget_exceeded = True

    assert to_json(t)["diagnostics"]["budget_exceeded"] is True
    assert "fetch budget (requests / bytes) was exhausted" in "\n".join(collect_notes(t))


def test_missing_start_page():
    t = _rooted_thread(make_post(FIRST))
    t.start_page_ok = False

    assert to_json(t)["diagnostics"]["start_page_ok"] is False
    assert "the start post's page could not be fetched" in "\n".join(collect_notes(t))


def test_unknown_fxembed_parent():
    t = Thread(FIRST)
    t.posts = [make_post(FIRST, transport="fxembed", parent_status="unknown")]

    diag = to_json(t)["diagnostics"]
    assert diag["status"]["parents"]["unknown"] == 1
    assert "parent linkage is unknown" in "\n".join(collect_notes(t))


def test_fallback_quote_does_not_imply_known_parent(sample_thread):
    sample_thread.quoted[0].update(transport="fxembed", parent_status="unknown")
    assert "parent linkage is unknown" in "\n".join(collect_notes(sample_thread))
