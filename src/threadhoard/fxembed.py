"""FxEmbed (api.fxtwitter.com) fallback transport for post bodies.

Why this exists: the syndication endpoint is a single point of
failure. It can refuse a whole egress network (for example, HTTP
403 for every post ID from some networks, while the same posts
stay reachable through FxEmbed). FxEmbed is a hosted service
(Cloudflare Worker) that fetches posts through its own transports
and credential pools and republishes them as JSON, so a
client-side syndication block does not affect it.

This module maps one FxEmbed v2 status object into the syndication
payload shape that syndication.to_tweet already understands, so the
fallback is transparent to thread assembly.

Parent linkage: a v2 status carries ``replying_to`` as an object
whose ``status`` field is the parent post ID (the shape the
/2/thread endpoint returns), so the parent ID is mapped into
in_reply_to_status_id_str and the payload is marked _parent_known. Where a status carries a replying_to
without an ID, or none at all outside a thread response, the
linkage stays honestly unknown: the single-status route cannot
distinguish "no parent" from "parent not exposed".

Thread chains: the fallback also has a thread endpoint,
``/2/thread/{id}``, whose ``thread`` array is the author's whole
self-reply chain in order, every element with its replying_to
link. fetch_thread returns that array mapped to syndication
shape, with the chain order used to fill any missing parent link,
and thread.py merges it into the body when the fallback is in
use. That endpoint can be slow while the service's read cache is
cold (a cold-cache call can take tens of seconds, while a warm
one answers in about a second), so it gets a longer timeout and
one application-level retry; the single-post fetch keeps its
original short timeout and behaviour.

Remaining degradations of the fallback, by design of the API:

- No article body/title fields, and no conversation page data, so
  enumerating replies by other people still relies on the page
  fetch and stays a floor while the fallback is in use.
"""

import json
import time

from . import __version__
from .transport import BudgetExceeded, KeepAliveHTTPS, RateLimited
from .util import dlog

FX_HOST = "api.fxtwitter.com"
# The fallback route identifies itself by name instead of sending a
# browser user-agent: the service is a public API, and an honest UA
# keeps the tool's traffic recognizable to its operator.
FX_USER_AGENT = (
    f"threadhoard/{__version__} "
    "(+https://github.com/semjin-crom/threadhoard)"
)
FX_TIMEOUT = 15
FX_THREAD_TIMEOUT = 45

FX_CLIENT = KeepAliveHTTPS(FX_HOST, FX_TIMEOUT)
FX_THREAD_CLIENT = KeepAliveHTTPS(FX_HOST, FX_THREAD_TIMEOUT)


def _urls_of(status: dict) -> list:
    out = []
    raw = status.get("raw_text") or {}
    for facet in raw.get("facets") or []:
        if not isinstance(facet, dict) or facet.get("type") != "url":
            continue
        if facet.get("original") and facet.get("replacement"):
            out.append(
                {"url": facet["original"], "expanded_url": facet["replacement"]}
            )
    return out


def _media_of(status: dict) -> list:
    out = []
    media = status.get("media") or {}
    for photo in media.get("photos") or []:
        if not isinstance(photo, dict) or not photo.get("url"):
            continue
        out.append(
            {
                "type": "photo",
                "media_url_https": photo["url"],
                "original_info": {
                    "width": photo.get("width"),
                    "height": photo.get("height"),
                },
            }
        )
    return out


def _author_of(status: dict) -> dict:
    author = status.get("author") or {}
    return {"screen_name": author.get("screen_name") or "?"}


def _parent_id_of(status: dict):
    """The parent post ID from a v2 status's replying_to, or None.

    replying_to is an object with a ``status`` field holding the
    parent post ID when the API exposes it; anything else (missing,
    a bare screen name, a non-numeric value) yields None, and the
    caller keeps the linkage marked unknown."""
    replying_to = status.get("replying_to")
    if isinstance(replying_to, dict):
        parent = replying_to.get("status")
        if parent is not None and str(parent).isdigit():
            return str(parent)
    return None


def to_syndication(status: dict, depth: int = 0) -> dict:
    """Map an FxEmbed v2 status object to the syndication shape."""
    raw = status.get("raw_text") or {}
    parent_id = _parent_id_of(status)
    # The linkage counts as supplied in two cases: replying_to exposed
    # a parent ID, or replying_to is present and explicitly null —
    # the API stating "this post is not a reply", which settles
    # "no parent" just as authoritatively. A replying_to object
    # without an ID, or no replying_to at all, settles nothing.
    parent_known = parent_id is not None or (
        "replying_to" in status and status.get("replying_to") is None
    )
    out = {
        "id_str": str(status.get("id") or ""),
        "user": _author_of(status),
        "created_at": status.get("created_at"),
        "favorite_count": status.get("likes")
        if isinstance(status.get("likes"), int)
        else None,
        # Preserve missing text until syndication._text_state classifies it.
        "text": raw.get("text") or status.get("text", raw.get("text")),
        "in_reply_to_status_id_str": parent_id,
        "entities": {"urls": _urls_of(status)},
        "mediaDetails": _media_of(status),
        "_fallback": "fxembed",
        "_parent_known": parent_known,
    }
    if status.get("is_note_tweet"):
        out["note_tweet"] = {}
    quote = status.get("quote")
    if isinstance(quote, dict) and quote.get("id") and depth < 1:
        out["quoted_tweet"] = to_syndication(quote, depth + 1)
    return out


class FxEmbed:
    def __init__(self, client=None, thread_client=None):
        self.client = client or FX_CLIENT
        self.thread_client = thread_client or client or FX_THREAD_CLIENT

    def _get_json(self, client, path: str):
        """One GET parsed as JSON. Stop signals propagate without a retry.

        FxEmbed can answer HTTP 200 with a failure recorded in the
        body's own ``code`` field, so a present, non-200 ``code``
        also counts as failure here (the payload-shape and ID
        checks downstream stay in place as well).
        """
        try:
            status, _headers, body = client.get(
                path,
                headers={"user-agent": FX_USER_AGENT, "accept": "application/json"},
            )
        except BudgetExceeded:
            raise
        except Exception:
            return None
        if status == 429:
            raise RateLimited
        if status != 200:
            return None
        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        code = data.get("code")
        if code in (429, "429"):
            raise RateLimited
        if code is not None and code not in (200, "200"):
            return None
        return data

    def fetch(self, post_id: str):
        """Return a syndication-shaped dict, or None on ordinary failure."""
        data = self._get_json(self.client, f"/2/status/{post_id}")
        if data is None:
            return None
        inner = data.get("status")
        if not isinstance(inner, dict) or str(inner.get("id") or "") != str(post_id):
            return None
        dlog(f"fxembed fallback hit: {post_id}")
        return to_syndication(inner)

    def fetch_thread(self, post_id: str):
        """Return the author's self-reply chain containing post_id,
        as a list of syndication-shaped dicts in chain order, or
        None when the endpoint yields no usable chain.

        The /2/thread response carries ``status`` (the anchor post)
        and ``thread`` (the chain). A chain of fewer than two posts
        adds nothing over fetch(), so it is reported as None. The
        endpoint is slow on a cold cache, so a failed attempt is
        retried once before giving up."""
        data = None
        for attempt in range(2):
            data = self._get_json(self.thread_client, f"/2/thread/{post_id}")
            if data is not None:
                break
            if attempt == 0:
                dlog(f"fxembed thread retry: {post_id}")
                time.sleep(1)
        if data is None:
            return None
        anchor = data.get("status")
        if not isinstance(anchor, dict) or str(anchor.get("id") or "") != str(post_id):
            return None
        thread = data.get("thread")
        if not isinstance(thread, list):
            return None
        elements = [
            e
            for e in thread
            if isinstance(e, dict) and str(e.get("id") or "").isdigit()
        ]
        if len(elements) < 2:
            return None
        # Validate the chain instead of trusting the array blindly:
        # - the requested post must itself be in the array, or the
        #   response is not the chain that was asked for;
        # - an element whose exposed parent ID is not the previous
        #   element contradicts the array order and is not adopted;
        # - an element claiming "no parent" after the head does the
        #   same;
        # - a parent link that was not exposed is filled from the
        #   previous element but marked _parent_inferred, so the
        #   output reports it as inferred, never as known.
        out = []
        prev_id = None
        for element in elements:
            j = to_syndication(element)
            if prev_id is not None:
                explicit = j["in_reply_to_status_id_str"]
                if explicit is not None:
                    if explicit != prev_id:
                        continue
                elif j["_parent_known"]:
                    continue
                else:
                    j["in_reply_to_status_id_str"] = prev_id
                    j["_parent_inferred"] = True
            out.append(j)
            prev_id = j["id_str"]
        if len(out) < 2 or str(post_id) not in [j["id_str"] for j in out]:
            return None
        dlog(f"fxembed thread hit: {post_id} chain={len(out)}")
        return out


FX = FxEmbed()
