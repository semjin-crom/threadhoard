"""The syndication endpoint client and payload shaping.

Post bodies come from cdn.syndication.twimg.com/tweet-result, a public
unauthenticated endpoint. It is unofficial and undocumented: X can
change or retire it without notice, so a sudden failure should be
treated as an upstream change before suspecting local setup.
"""

import json
import os

from . import transport
from .transport import USER_AGENT, BudgetExceeded, KeepAliveHTTPS, RateLimited

CDN_HOST = "cdn.syndication.twimg.com"
SYND_TIMEOUT = 10

SYND_CLIENT = KeepAliveHTTPS(CDN_HOST, SYND_TIMEOUT)


def env_no_fallback() -> bool:
    """Strict mode requested through the environment
    (THREADHOARD_NO_FALLBACK=1). An explicit per-call / per-run
    argument outranks this; see Syndication.fetch."""
    return os.environ.get("THREADHOARD_NO_FALLBACK", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


class Syndication:
    def __init__(self, client=None, no_fallback=False):
        self.client = client or SYND_CLIENT
        self.no_fallback = no_fallback
        # Kind of the most recent failure, one of "denied",
        # "rate_limited", "unavailable", "invalid_schema",
        # "transport_error"; None after a success. Kept apart from
        # the return value so the start-post error path can name
        # *why* nothing was fetched instead of collapsing every
        # failure into "unavailable".
        self.last_error = None

    def _strict(self, no_fallback) -> bool:
        """Resolve strict mode: an explicit argument wins, then the
        instance default, then the THREADHOARD_NO_FALLBACK environment
        variable."""
        if no_fallback is not None:
            return bool(no_fallback)
        return bool(self.no_fallback) or env_no_fallback()

    def fetch(self, post_id: str, no_fallback=None):
        """Return the tweet JSON dict, {'__status': ...} for HTTP
        errors, or None for transport/parse failures.

        On a syndication failure, fall back to the FxEmbed API
        (see fxembed.py): a syndication block is usually egress-wide,
        while FxEmbed fetches through its own infrastructure. A
        successful fallback is returned in the same payload shape,
        marked with _fallback='fxembed'.

        Two failures never fall back (the v0.2.4 policy, see the
        README's "Fallback transport" section):
        - HTTP 429: a rate limit is the operator saying "slow
          down"; the fetch stops as rate_limited instead of asking
          another provider.
        - Strict mode (no_fallback): the caller opted out of the
          fallback entirely, so any syndication failure is final.

        A payload whose id_str does not match the requested ID is
        rejected (invalid_schema): shaping some other post under the
        requested ID would be a false archive, not a degradation."""
        strict = self._strict(no_fallback)
        path = f"/tweet-result?id={post_id}&lang=en&token=0"
        try:
            status, _headers, body = self.client.get(
                path,
                headers={"user-agent": USER_AGENT, "accept": "application/json"},
            )
        except BudgetExceeded:
            raise
        except Exception:
            self.last_error = "transport_error"
            return self._fallback(post_id, None, strict)
        if status != 200:
            if status == 429:
                self.last_error = "rate_limited"
                return {"__status": status}
            self.last_error = "denied" if status in (401, 403) else "unavailable"
            return self._fallback(post_id, {"__status": status}, strict)
        text = body.decode("utf-8", "replace")
        if len(text) <= 2:
            self.last_error = "unavailable"
            return self._fallback(post_id, {"__status": "empty"}, strict)
        try:
            data = json.loads(text)
        except Exception:
            self.last_error = "invalid_schema"
            return self._fallback(post_id, None, strict)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("id_str"), str)
            or not data["id_str"].isdigit()
            or data["id_str"] != str(post_id)
        ):
            self.last_error = "invalid_schema"
            return self._fallback(post_id, None, strict)
        self.last_error = None
        return data

    def _fallback(self, post_id: str, failure, strict=False):
        # Keep a completed response's failure if no fallback can start.
        # A budget overrun during a fallback still propagates.
        if strict or transport.BUDGET.boundary_reason() is not None:
            return failure
        from .fxembed import FX

        try:
            got = FX.fetch(post_id)
        except RateLimited:
            self.last_error = "rate_limited"
            return {"__status": 429}
        if got is not None:
            self.last_error = None
        return got if got is not None else failure


SYND = Syndication()


# --- payload shaping ---------------------------------------------------------


def links_of(j) -> list:
    out = []
    entities = (j or {}).get("entities") or {}
    for e in list(entities.get("urls") or []) + list(entities.get("media") or []):
        if not isinstance(e, dict):
            continue
        expanded = e.get("expanded_url") or e.get("media_url_https")
        if e.get("url") and expanded:
            out.append({"tco": e["url"], "url": expanded})
    return out


def photos_of(j) -> list:
    """Photo attachments of a syndication payload, as download descriptors.

    Only type "photo" entries are returned. Videos and animated GIFs
    are dropped here, at the shaping boundary, so they never reach the
    media download or the output at all: videos and GIFs are not
    supported.
    """
    out = []
    for m in (j or {}).get("mediaDetails") or []:
        if not isinstance(m, dict) or m.get("type") != "photo":
            continue
        url = m.get("media_url_https")
        if not url:
            continue
        info = m.get("original_info") or {}
        out.append(
            {"url": url, "width": info.get("width"), "height": info.get("height")}
        )
    return out


def expand_links(text: str, links: list) -> str:
    out = text
    for link in sorted(links, key=lambda l: -len(l["tco"])):
        if link["tco"] in out:
            out = out.replace(link["tco"], link["url"])
    return out


def count_expansions(text: str, links: list) -> int:
    """How many t.co occurrences the expansion actually replaces in
    this text. A link-table entry whose short URL never appears in
    the text expands nothing and must not be counted (the v0.2.2
    diagnostics reported the table size instead)."""
    n = 0
    out = text
    for link in sorted(links, key=lambda l: -len(l["tco"])):
        c = out.count(link["tco"])
        if c:
            n += c
            out = out.replace(link["tco"], link["url"])
    return n


def transport_of(j) -> str:
    """Which route produced this payload: the syndication endpoint
    itself, or the FxEmbed fallback (marked _fallback by fxembed.py)."""
    return "fxembed" if (j or {}).get("_fallback") else "syndication"


def _text_state(j, transport: str, is_note: bool, is_article: bool):
    """(text_complete, text_unknown) for a payload's text field.

    - Ordinary posts: the text is the whole post on both routes.
    - Note tweets via syndication: the text field is truncated by
      design; the full body only arrives through page completion
      (thread.py flips this to True when completion succeeds).
    - Note tweets via FxEmbed: the API returns the full note text in
      the body field already, so there is nothing to complete. But
      the route name alone is not evidence: an empty
      body gives no basis for a completeness claim, so the state is
      unknown, not complete.
    - Articles: syndication carries title and preview only, never the
      body, on either route.
    - A payload with no text field at all has an unknown body state;
      it must not default to complete.
    """
    if is_article:
        return False, False
    if (j or {}).get("text") is None:
        return False, True
    if is_note:
        if transport == "fxembed":
            has_text = bool(str(j.get("text") or "").strip())
            return has_text, not has_text
        return False, False
    return True, False


def _parent_status(j, transport: str) -> str:
    """Whether the parent post ID is known. Syndication exposes it
    (None then authoritatively means 'no parent'). FxEmbed exposes
    the parent ID through replying_to on a status and through its
    thread endpoint, and fxembed.py marks the payload _parent_known
    when that linkage was actually supplied; a parent filled in from
    thread-array order is marked _parent_inferred and reported as
    'inferred', never upgraded to 'known'. A fallback payload with
    neither mark keeps the linkage honestly 'unknown', because the
    single-status route cannot distinguish 'no parent' from 'parent
    not exposed'."""
    if transport == "fxembed":
        if (j or {}).get("_parent_inferred"):
            return "inferred"
        return "known" if (j or {}).get("_parent_known") else "unknown"
    return "known"


def to_tweet(j) -> dict:
    transport = transport_of(j)
    quoted = (j or {}).get("quoted_tweet") or {}
    quotes = []
    if quoted.get("id_str"):
        q_transport = transport_of(quoted)
        q_article = quoted.get("article") or {}
        q_is_note = "note_tweet" in quoted
        q_is_article = bool(q_article)
        q_complete, q_unknown = _text_state(
            quoted, q_transport, q_is_note, q_is_article
        )
        quotes.append(
            {
                "id": str(quoted["id_str"]),
                "author": (quoted.get("user") or {}).get("screen_name") or "?",
                "favorite_count": quoted.get("favorite_count")
                if isinstance(quoted.get("favorite_count"), int)
                else None,
                "text": quoted.get("text") or "",
                "is_note": q_is_note,
                "is_article": q_is_article,
                "full_text": None,
                "text_complete": q_complete,
                "text_unknown": q_unknown,
                "parent_status": _parent_status(quoted, q_transport),
                "links": links_of(quoted),
                "media": photos_of(quoted),
                "transport": q_transport,
            }
        )
    article = (j or {}).get("article") or {}
    is_note = "note_tweet" in j
    is_article = bool(article)
    text_complete, text_unknown = _text_state(j, transport, is_note, is_article)
    return {
        "id": j["id_str"],
        "author": (j.get("user") or {}).get("screen_name") or "?",
        "created_at": j.get("created_at"),
        "favorite_count": j.get("favorite_count")
        if isinstance(j.get("favorite_count"), int)
        else None,
        "text": j.get("text") or "",
        "is_note": is_note,
        "is_article": is_article,
        "article_title": article.get("title"),
        "article_preview": article.get("preview_text"),
        "full_text": None,
        "parent": j.get("in_reply_to_status_id_str") or None,
        "transport": transport,
        "text_complete": text_complete,
        "text_unknown": text_unknown,
        "text_partial": False,
        "parent_status": _parent_status(j, transport),
        "quotes": quotes,
        "links": links_of(j),
        "media": photos_of(j),
    }


def post_text(p: dict) -> str:
    return expand_links(p.get("full_text") or p["text"], p["links"])
