"""Thread assembly.

1. Whole tree: walk up via in_reply_to_status_id_str to the root,
   then extend down along the author's self-reply chain.
2. Replies by others, separated from the thread body.
3. Quoted posts, followed until no new quote appears.
4. Note tweets and articles: full text recovered from the page HTML.
"""

import time

from .page import (
    article_full_text,
    candidates_in,
    fetch_page,
    links_from_html,
    note_full_text,
)
from .syndication import SYND, to_tweet
from .transport import BUDGET, BudgetExceeded, DeadlineExceeded, RateLimited
from .util import dlog, id_cmp_key

MAX_HOPS = 12
PAGE_ATTEMPTS = 4


class StartUnavailable(LookupError):
    """The start post itself could not be fetched. Carries the
    failure kind (denied / rate_limited / unavailable /
    invalid_schema / transport_error) so the CLI and MCP error
    paths can name it.
    A LookupError subclass for compatibility, but build() raises
    only this type for a missing start post: internal errors
    (KeyError and friends, which are also LookupErrors) propagate
    as themselves and land on the caller's generic-error path."""

    def __init__(self, kind: str):
        super().__init__(f"start post unavailable ({kind})")
        self.kind = kind


class Thread:
    def __init__(self, start_id: str):
        self.start_id = start_id
        self.posts = []
        self.ancestors = []
        self.replies = []
        self.quoted = []
        self.excluded = 0
        self.start_page_ok = True
        self.uncompleted_longform = 0
        self.media_notes = []
        # How many post pages were actually retrieved during the
        # build. Reply enumeration reads from pages, so this decides
        # whether "0 replies" means "observed 0" or "never observed".
        self.pages_fetched = 0
        # Up-walk outcome: root_reached is True only when the walk
        # terminated at a post whose parent is authoritatively none.
        # walk_stopped_reason is one of "root", "fetch_failed",
        # "limit", "cycle", "budget", "unknown" (not built).
        self.root_reached = False
        self.walk_stopped_reason = "unknown"
        self.root_post_id = None
        self.budget_exceeded = False
        self.deadline_exceeded = False
        self.rate_limited = False
        self.quotes_refetched = 0

    @property
    def _stopped(self):
        return self.budget_exceeded or self.rate_limited

    def _record_stop(self, exc):
        self.budget_exceeded = isinstance(exc, BudgetExceeded)
        self.deadline_exceeded = isinstance(exc, DeadlineExceeded)
        self.rate_limited = isinstance(exc, RateLimited)


def _fetch_post(t, post_id, no_fallback, *, quote=False):
    """Keep the syndication failure kind until the walk can act on it."""
    j = SYND.fetch(post_id, no_fallback=no_fallback)
    if j and "__status" not in j:
        return j
    kind = getattr(SYND, "last_error", None) or "unavailable"
    if j and j.get("__status") == 429:
        kind = "rate_limited"
    if not t.posts:
        raise StartUnavailable(kind)
    if not quote:  # Failed quote refetches still have an embedded copy.
        t.excluded += 1
    if kind == "rate_limited":
        raise RateLimited
    return None


def adopt(t: Thread, post: dict, seen: set, confirmed: set) -> bool:
    """Place a fetched candidate into the body or the replies.

    Two ID sets are kept apart on purpose: `seen` holds every ID
    that was encountered (fetched, failed, or rejected), while
    `confirmed` holds only IDs that are actually in the result
    (body, ancestors, adopted replies). A reply is adopted only
    when its parent is confirmed — a post whose parent was merely
    *seen* (and possibly rejected) must not pull its children into
    the reply list."""
    seen.add(post["id"])
    if post["author"] == t.posts[0]["author"]:
        if post["parent"] and any(p["id"] == post["parent"] for p in t.posts):
            t.posts.append(post)
            confirmed.add(post["id"])
            return True
    elif post["parent"] and post["parent"] in confirmed:
        t.replies.append(post)
        confirmed.add(post["id"])
        return False
    t.excluded += 1
    return False


def probe(t: Thread, ids: list, seen: set, confirmed: set, no_fallback=None) -> int:
    added = 0
    for post_id in ids:
        j = _fetch_post(t, post_id, no_fallback)
        if not j:
            seen.add(post_id)
            continue
        if adopt(t, to_tweet(j), seen, confirmed):
            added += 1
    return added


def _merge_fx_chain(t: Thread, seen: set, confirmed: set) -> None:
    """Merge the FxEmbed thread chain into the body.

    Runs only when the fallback produced at least one post (see the
    call site in build): while syndication is healthy every post
    carries its transport and this step never runs, so the direct
    route's behaviour is unchanged and no fallback is layered over
    a chain it already assembled. The page-based down-walk below
    has nothing to read in a fallback environment (the fallback
    exposes no pages), but the fallback's own thread endpoint
    returns the author's whole self-reply chain with parent IDs,
    which is exactly what the down-walk was for.
    """
    from .fxembed import FX

    if not t.posts:
        return
    author = t.posts[0]["author"]
    anchors = [t.posts[0]["id"]]
    if t.start_id not in anchors:
        anchors.append(t.start_id)
    for anchor in anchors:
        payloads = FX.fetch_thread(anchor)
        if not payloads:
            continue
        added = 0
        for j in payloads:
            pid = str(j.get("id_str") or "")
            if not pid:
                continue
            post = to_tweet(j)
            if pid in seen:
                # Already in the result via the single-post route,
                # where the linkage may be unknown (the head post
                # is the usual case). The chain response settles
                # it — "no parent" for the head included — so
                # upgrade an unknown linkage in place.
                for existing in t.posts + t.ancestors:
                    if existing["id"] == pid and (
                        existing.get("parent_status") == "unknown"
                    ):
                        existing["parent"] = post["parent"]
                        existing["parent_status"] = post["parent_status"]
                continue
            linked = post["parent"] is None or any(
                p["id"] == post["parent"] for p in t.posts
            )
            if post["author"] != author or not linked:
                # Not the thread author's, or a link whose parent
                # is not in the body: never attach a floating post.
                t.excluded += 1
                seen.add(pid)
                continue
            t.posts.append(post)
            seen.add(pid)
            confirmed.add(pid)
            added += 1
        dlog(f"fx chain merge: anchor={anchor} added={added}")
        if added:
            break
    t.posts.sort(key=lambda p: id_cmp_key(p["id"]))


def build(start_id: str, no_fallback=None, *, reset_budget=True) -> Thread:
    """Build one thread. Batch callers own the single shared budget reset."""
    t0 = time.time()
    if reset_budget:
        BUDGET.reset()
    t = Thread(start_id)
    seen = set()
    confirmed = set()
    pages = {}

    def load_page(post_id: str, author: str) -> str:
        key = f"{author}/{post_id}"
        if key in pages:
            return pages[key]
        html = fetch_page(post_id, author)
        if html:
            pages[key] = html
            t.pages_fetched += 1
        return html

    # Up: walk to the root, recording *why* the walk stopped. The
    # root counts as reached only when the terminal post's parent is
    # authoritatively none; every other stop (a failed fetch, the
    # post cap, a cycle, the budget) leaves the earliest post merely
    # the earliest observed.
    cur = start_id
    reason = None
    while cur and cur not in seen and len(t.posts) < 500:
        seen.add(cur)
        try:
            j = _fetch_post(t, cur, no_fallback)
        except (BudgetExceeded, RateLimited) as exc:
            if not t.posts:
                raise
            t._record_stop(exc)
            reason = "budget" if t.budget_exceeded else "fetch_failed"
            break
        if not j:
            reason = "fetch_failed"
            break
        post = to_tweet(j)
        t.posts.append(post)
        confirmed.add(post["id"])
        if post["parent"] is None:
            reason = "root"
            break
        cur = post["parent"]
    if reason is None:
        if cur in seen:
            reason = "cycle"
        elif len(t.posts) >= 500:
            reason = "limit"
        else:
            reason = "root"
    t.walk_stopped_reason = reason
    if not t.posts:
        raise StartUnavailable("unavailable")
    t.posts.sort(key=lambda p: id_cmp_key(p["id"]))
    dlog(f"up-walk: start={start_id} posts={len(t.posts)} stopped={reason}")

    # Split other authors on the start path out of the body.
    root_author = t.posts[0]["author"]
    t.ancestors = [p for p in t.posts if p["author"] != root_author]
    if t.ancestors:
        t.posts = [p for p in t.posts if p["author"] == root_author]

    # Fallback chain supplement: if any post arrived via FxEmbed,
    # syndication failed somewhere along the walk, and the thread
    # endpoint of the fallback is the only route that can still
    # supply the down-chain. Skipped entirely when every post came
    # through syndication, so a healthy direct route never gets a
    # fallback layered on top of it.
    if not t._stopped and any(
        p.get("transport") == "fxembed" for p in t.posts + t.ancestors
    ):
        try:
            _merge_fx_chain(t, seen, confirmed)
        except (BudgetExceeded, RateLimited) as exc:
            t._record_stop(exc)

    # Settle the root claim now that the fallback merge had its
    # chance to upgrade unknown linkages: the terminal post of the
    # walk line must have no parent *and* a known linkage. A stop
    # that looked like "no parent" only because the route did not
    # expose the parent is a fetch failure, not a root.
    walk_line = list(t.posts) + list(t.ancestors)
    terminal = min(walk_line, key=lambda p: id_cmp_key(p["id"]))
    if t.walk_stopped_reason == "root" and not (
        terminal["parent"] is None and terminal.get("parent_status") == "known"
    ):
        t.walk_stopped_reason = "fetch_failed"
    t.root_reached = t.walk_stopped_reason == "root"
    if t.root_reached:
        t.root_post_id = terminal["id"]

    # The start page is fetched once here and reused below (down-walk
    # seed, reply enumeration and note completion all read from the
    # same cache).
    start_post = next((p for p in t.posts if p["id"] == start_id), None) or next(
        (p for p in t.ancestors if p["id"] == start_id), None
    )
    start_html = ""
    t.start_page_ok = False
    if not t._stopped:
        try:
            if start_post:
                start_html = load_page(start_id, start_post["author"])
                t.start_page_ok = bool(start_html)
            _extend_and_complete(t, seen, confirmed, load_page, start_html, no_fallback=no_fallback)
        except (BudgetExceeded, RateLimited) as exc:
            t._record_stop(exc)

    # Finalize what we have even when the walk stopped before completion.
    t.uncompleted_longform = sum(
        1 for p in t.posts
        if (p["is_note"] or p["is_article"])
        and not p["full_text"] and not p["text_complete"]
    )
    t.posts.sort(key=lambda p: id_cmp_key(p["id"]))
    t.replies.sort(key=lambda p: id_cmp_key(p["id"]))
    _collect_quotes(t, no_fallback)

    dlog(f"build total: ms={int((time.time() - t0) * 1000)}")
    return t


def _extend_and_complete(t: Thread, seen: set, confirmed: set, load_page, start_html: str, no_fallback=None) -> None:
    # Down: extend the author's self-chain to its end. A page that
    # was fetched successfully but holds no new candidates is a
    # definitive answer (no_candidates), so only a failed (empty)
    # page fetch is retried — retrying a thin page just re-reads the
    # same cache and waits.
    for hop in range(MAX_HOPS):
        if not t.posts:
            break
        newest = max(t.posts, key=lambda p: id_cmp_key(p["id"]))["id"]
        cands = []
        for attempt in range(PAGE_ATTEMPTS):
            html = load_page(newest, t.posts[0]["author"])
            cands = candidates_in(html, seen, newest)
            if cands or html:
                break
            dlog(f"page fetch failed for {newest} attempt={attempt}")
            time.sleep(1.5 * (attempt + 1))
        if not cands:
            break
        added = probe(t, cands, seen, confirmed, no_fallback=no_fallback)
        dlog(f"hop{hop}: cands={len(cands)} added={added}")
        if not added:
            break
    dlog(f"down-walk: posts={len(t.posts)} replies={len(t.replies)} excluded={t.excluded}")

    # Replies visible on the start page.
    if start_html:
        extra = candidates_in(start_html, seen, "0")
        if extra:
            probe(t, extra, seen, confirmed, no_fallback=no_fallback)

    # Complete note tweets from their pages. Article posts take the
    # parallel path (title and preview only arrive via syndication;
    # the body lives in the page's content_state blocks).
    #
    # Completion is judged per post by transport and by the actual
    # text state, not by "did a page fetch happen":
    # a note that arrived via the FxEmbed fallback already carries
    # its full text, so it is complete without any page fetch and
    # must not be counted as uncompleted. A syndication note whose
    # page completion fails stays honestly uncompleted.
    for p in t.posts:
        if p["is_article"]:
            page_html = load_page(p["id"], p["author"])
            got = article_full_text(page_html, p["article_title"], p["article_preview"])
            if got:
                full, partial = got
                p["full_text"] = full
                p["text_partial"] = partial
                p["text_complete"] = not partial
                dlog(f"article completed: {p['id']} -> {len(full)} chars partial={partial}")
            continue
        if not p["is_note"]:
            continue
        if p.get("text_complete"):
            # Fallback note: full text already in hand (see
            # syndication._text_state). Nothing to complete.
            continue
        page_html = load_page(p["id"], p["author"])
        full = note_full_text(page_html, p["text"])
        if full and len(full) > len(p["text"]):
            p["full_text"] = full
            p["text_complete"] = True
            seen_links = {l["tco"] for l in p["links"]}
            for link in links_from_html(page_html):
                if link["tco"] not in seen_links:
                    p["links"].append(link)
            dlog(f"note completed: {p['id']} {len(p['text'])} -> {len(full)}")


def _collect_quotes(t: Thread, no_fallback) -> None:
    # Follow quotes until no new quote appears. Every reference is
    # kept: when two posts quote the same post, the quoted entry
    # carries all of its quoters in quoted_by instead of letting the
    # later reference overwrite the earlier one. Whether the quoted
    # post itself could be refetched is tracked per entry, so the
    # diagnostics can separate refetched quotes from embedded-only
    # ones instead of presenting both the same way.
    post_ids = {p["id"] for p in t.posts}
    info = {}
    order = []

    def note_quote(q: dict, quoter_id: str) -> None:
        entry = info.get(q["id"])
        if entry is None:
            entry = {"q": dict(q), "quoted_by": [], "refetched": False}
            info[q["id"]] = entry
            order.append(q["id"])
        if quoter_id not in entry["quoted_by"]:
            entry["quoted_by"].append(quoter_id)

    for p in t.posts:
        for q in p["quotes"]:
            note_quote(q, p["id"])
    done = set()
    i = 0
    while not t._stopped and i < len(order):
        qid = order[i]
        i += 1
        if qid in done:
            continue
        done.add(qid)
        try:
            j = _fetch_post(t, qid, no_fallback, quote=True)
        except (BudgetExceeded, RateLimited) as exc:
            t._record_stop(exc)
            break
        if j:
            entry = info[qid]
            entry["refetched"] = True
            shaped = to_tweet(j)
            for key in (
                "author",
                "text",
                "links",
                "media",
                "transport",
                "favorite_count",
                "is_note",
                "is_article",
                "text_complete",
                "text_unknown",
                "parent_status",
            ):
                entry["q"][key] = shaped[key]
            for nq in shaped["quotes"]:
                note_quote(nq, qid)
    dlog(f"quoted walk: {len(info)} unique, {len(done)} attempted")
    for qid in order:
        if qid in post_ids or any(c["id"] == qid for c in t.quoted):
            continue
        entry = info.get(qid)
        if entry:
            q = dict(entry["q"])
            q["quote_of"] = entry["quoted_by"][0] if entry["quoted_by"] else None
            q["quoted_by"] = list(entry["quoted_by"])
            q["_refetched"] = entry["refetched"]
            t.quoted.append(q)
    t.quotes_refetched = sum(1 for q in t.quoted if q.get("_refetched"))
