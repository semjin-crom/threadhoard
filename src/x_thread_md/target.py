"""Parse a user-supplied target into (author, post_id).

Accepted inputs: x.com and twitter.com status URLs (including www.,
mobile. and m. hosts and the /statuses/ form), fxtwitter.com and
vxtwitter.com mirror URLs, publish.twitter.com oEmbed URLs that wrap a
status URL, and a bare numeric post ID.
"""

import re
from urllib.parse import parse_qs, urlparse

STATUS_URL = re.compile(
    r"https?://(?:www\.|mobile\.|m\.)?(?:x|twitter)\.com/([^/]+)/status(?:es)?/(\d+)"
)
MIRROR_HOST = re.compile(r"^(?:api\.)?(?:fxtwitter|vxtwitter)\.com$")


def status_target(url: str):
    """Return (author, start_id) for direct, mirror and oembed URLs.

    The author is None when the target is a bare post ID. Returns None
    when the target is not a recognizable status URL or post ID.
    """
    m = STATUS_URL.search(url)
    if m:
        return m.group(1), m.group(2)
    try:
        u = urlparse(url)
    except ValueError:
        return None
    if u.hostname and MIRROR_HOST.match(u.hostname):
        m = re.match(r"^/([^/]+)/status(?:es)?/(\d+)", u.path)
        if m:
            return m.group(1), m.group(2)
        return None
    if u.hostname == "publish.twitter.com":
        inner = parse_qs(u.query).get("url", [None])[0]
        if inner:
            m = STATUS_URL.search(inner)
            if m:
                return m.group(1), m.group(2)
    if re.fullmatch(r"\d{5,25}", url.strip()):
        return None, url.strip()
    return None
