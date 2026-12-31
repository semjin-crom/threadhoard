"""The public status page: candidate IDs, note and article full text.

The unauthenticated x.com status page HTML is used only as an ID
index and as the source for long-form full text. Raw HTML never
leaves this module; only the extracted pieces do.
"""

import html as htmlmod
import json
import re

from .transport import USER_AGENT, BudgetExceeded, KeepAliveHTTPS, RateLimited
from .util import id_cmp_key

PAGE_TIMEOUT = 20

PAGE_CLIENT = KeepAliveHTTPS("x.com", PAGE_TIMEOUT)

REST_ID_RE = re.compile(r'\\?"rest_id\\?":\\?"(\d{19})\\?"')
CONVERSATION_RE = re.compile(r"conversationthread-(\d{19})")
FALLBACK_ID_RE = re.compile(r"\b2\d{18}\b")
TEXT_RE = re.compile(r'"text":"((?:[^"\\]|\\.)*)"')
EXPANDED_RE = re.compile(
    r'"expanded_url":"((?:[^"\\]|\\.)*)"[^{}]{0,240}?"url":"((?:[^"\\]|\\.)*)"'
)


def fetch_page(post_id: str, author: str) -> str:
    """Return the public status page or '' on a retryable failure."""
    path = f"/{author}/status/{post_id}"
    try:
        status, headers, body = PAGE_CLIENT.get(
            path,
            headers={
                "user-agent": USER_AGENT,
                "accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "accept-language": "en",
            },
        )
    except BudgetExceeded:
        raise
    except Exception:
        return ""
    if status == 429:
        raise RateLimited
    if status != 200:
        return ""
    ct = (headers.get("content-type") or "").lower()
    if ct and "html" not in ct:
        return ""
    return body.decode("utf-8", "replace")


def candidates_in(html: str, known: set, min_id: str) -> list:
    primary = REST_ID_RE.findall(html) + CONVERSATION_RE.findall(html)
    found = list(dict.fromkeys(primary))
    if found:
        return sorted(
            (c for c in found if id_cmp_key(c) > id_cmp_key(min_id) and c not in known),
            key=id_cmp_key,
        )
    return sorted(
        (
            c
            for c in dict.fromkeys(FALLBACK_ID_RE.findall(html))
            if id_cmp_key(c) > id_cmp_key(min_id) and c not in known
        ),
        key=id_cmp_key,
    )


# --- note full text ----------------------------------------------------------

_norm_re = re.compile(r"\s+")


def norm(s: str) -> str:
    return _norm_re.sub(" ", s).strip()


def json_str(raw: str):
    try:
        v = json.loads(f'"{raw}"')
        return v if isinstance(v, str) else None
    except Exception:
        return None


def decode_json_strings(html: str) -> list:
    unescaped = html.replace('\\"', '"').replace("\\\\", "\\")
    out = []
    for m in TEXT_RE.finditer(unescaped):
        v = json_str(m.group(1))
        if v is not None:
            out.append(v)
    return out


def note_key(text: str) -> str:
    normalized = norm(text)
    normalized = re.sub(r"\s*https?://t\.co/\w+\s*$", "", normalized, flags=re.I)
    normalized = re.sub(r"…\s*$", "", normalized).strip()
    return normalized[:120]


def note_full_text(html: str, truncated: str):
    texts = [t for t in decode_json_strings(html) if len(t) > len(truncated) + 20]
    if not texts:
        return None
    key = note_key(truncated)
    if not key:
        return None
    starts = [t for t in texts if norm(t).startswith(key)]
    if not starts:
        return None
    # A shared opening is not identity: two different posts can begin
    # with the same stock introduction. When more than one distinct
    # candidate matches the prefix, none of them can be tied to this
    # post, so the completion is refused (the caller keeps the post
    # honestly uncompleted) instead of adopting the longest stranger.
    distinct = {norm(t) for t in starts}
    if len(distinct) > 1:
        return None
    return max(starts, key=len)


def links_from_html(html: str) -> list:
    un = html.replace('\\"', '"').replace("\\\\", "\\")
    out, seen = [], set()
    for m in EXPANDED_RE.finditer(un):
        url = json_str(m.group(1))
        tco = json_str(m.group(2))
        if url is None or tco is None or not tco.startswith("https://t.co/"):
            continue
        if tco in seen:
            continue
        seen.add(tco)
        out.append({"tco": tco, "url": url})
    return out


# --- article full text -------------------------------------------------------
# Article posts carry only a title and preview in the syndication
# payload. The page HTML embeds the article as Draft.js style
# content_state blocks, so the body can be rebuilt exactly, block by
# block, in order.


def _extract_json_array(text: str, start: int):
    """Return the JSON array starting at text[start] == '[', bracket
    matched with string awareness, or None."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : i + 1])
                except Exception:
                    return None
    return None


def article_code_blocks(page_html: str) -> list:
    """Code blocks in an article render as x-article-code divs in the
    page HTML, outside content_state. Extract their plain text in
    order. Identical blocks are kept as many times as they appear:
    the same code pasted twice is two blocks, not one."""
    un = page_html.replace('\\"', '"').replace("\\\\", "\\")
    codes = []
    for m in re.finditer(r'class="x-article-code group', un):
        pre_start = un.find("<pre", m.start())
        if pre_start < 0:
            continue
        pre_end = un.find("</pre>", pre_start)
        if pre_end < 0:
            continue
        text = htmlmod.unescape(re.sub(r"<[^>]+>", "", un[pre_start:pre_end])).strip()
        if text:
            codes.append(text)
    return codes


def article_full_text(html: str, title, preview):
    """Rebuild an article body from the page, as (body, partial).

    Returns None when no body can be tied to the post at all.
    partial is True when the rebuild could not represent everything:
    atomic blocks are placeholders for embedded content (code,
    images, media); a code block is spliced into an atomic position
    in order, and any atomic left unfilled, or any code block left
    over, means the result is a partial reconstruction and must not
    be reported as the complete article."""
    un = html.replace('\\"', '"').replace("\\\\", "\\")
    idx = un.find('"content_state"')
    if idx < 0:
        return None
    bidx = un.find('"blocks":', idx)
    if bidx < 0:
        return None
    start = un.find("[", bidx)
    if start < 0:
        return None
    blocks = _extract_json_array(un, start)
    if not blocks:
        return None
    parts = []  # ("text", str) or ("atomic", None) placeholders, in order
    for b in blocks:
        if not isinstance(b, dict):
            continue
        btype = b.get("type") or "unstyled"
        text = b.get("text") or ""
        if btype == "atomic":
            parts.append(("atomic", None))
            continue
        if not text.strip():
            continue
        parts.append(("text", f"## {text}" if btype.startswith("header") else text))
    texts = [v for kind, v in parts if kind == "text"]
    if not texts:
        return None
    if preview:
        plain = re.sub(r"^## ", "", "\n\n".join(texts), flags=re.M)
        if not norm(plain).startswith(norm(preview)[:40]):
            return None
    # Splice code blocks into the atomic placeholders in order. Any
    # placeholder left unfilled (an embed this rebuild cannot
    # represent) or any code block left over (its position could not
    # be determined) makes the reconstruction partial.
    codes = article_code_blocks(html)
    atomic_at = [i for i, (kind, _) in enumerate(parts) if kind == "atomic"]
    partial = False
    used = 0
    for pos in atomic_at:
        if used < len(codes):
            parts[pos] = ("text", f"```\n{codes[used]}\n```")
            used += 1
        else:
            partial = True
    for code in codes[used:]:
        parts.append(("text", f"```\n{code}\n```"))
        partial = True
    body = "\n\n".join(v for kind, v in parts if kind == "text")
    if title and norm(title) not in norm(body):
        body = f"# {title}\n\n{body}"
    return body, partial
