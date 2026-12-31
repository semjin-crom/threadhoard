"""MCP server for threadhoard (stdio, newline-delimited JSON-RPC).

Zero-dependency implementation of the Model Context Protocol subset
this tool needs: initialize, ping, tools/list, tools/call. It lets
any MCP-capable agent (Claude Code, Codex, Cursor, ...) fetch an X
post or thread as Markdown / JSON / digest text without shelling
out, with the same completeness diagnostics the CLI reports.

Tools:
  fetch_post   one post by URL or ID
  fetch_thread full thread assembly by URL or ID of any post in it
  fetch_batch  sequential list of URLs or IDs, one shared budget, JSON envelope
"""

import json
import sys
from datetime import datetime

from . import __version__
from .batch import MAX_TARGETS, fetch_batch
from .media import DEFAULT_MEDIA_DIR, fetch_media
from .render import (
    _fav_suffix,
    _media_line,
    post_json,
    post_notes,
    render,
    render_markdown,
    render_post_markdown,
    to_json,
)
from .syndication import SYND, post_text, to_tweet
from .target import status_target
from .thread import StartUnavailable, build
from .transport import BUDGET

PROTOCOL_VERSION = "2024-11-05"

_FORMAT_SCHEMA = {
    "type": "string",
    "enum": ["md", "json", "digest"],
    "default": "md",
    "description": "Output format. json includes completeness diagnostics for threads.",
}

_NO_FALLBACK_SCHEMA = {
    "type": "boolean",
    "default": False,
    "description": "Strict mode: never use the FxEmbed fallback; if the "
    "syndication endpoint fails, the fetch fails. The environment "
    "variable THREADHOARD_NO_FALLBACK=1 enables it when this is not set.",
}

TOOLS = [
    {
        "name": "fetch_post",
        "description": (
            "Fetch a single X (Twitter) post by status URL or numeric post ID "
            "and return it as Markdown (default), JSON, or a compact digest. "
            "No API key or account is needed. Quoted posts are not expanded; "
            "use fetch_thread for the full picture."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Status URL (https://x.com/<user>/status/<id>) or numeric post ID.",
                },
                "format": _FORMAT_SCHEMA,
                "no_fallback": _NO_FALLBACK_SCHEMA,
            },
            "required": ["target"],
        },
    },
    {
        "name": "fetch_thread",
        "description": (
            "Fetch a full X (Twitter) thread starting from any post in it: "
            "walks up to the root, extends the author's self-reply chain, "
            "recovers long-form note/article text, and follows quoted posts. "
            "Returns Markdown (default), JSON (with a diagnostics object "
            "stating exactly what could not be fetched), or a compact digest. "
            "No API key or account is needed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Status URL (https://x.com/<user>/status/<id>) or numeric post ID.",
                },
                "format": _FORMAT_SCHEMA,
                "download_media": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also download photos next to the output (into ./threadhoard-media/<post id>/).",
                },
                "no_fallback": _NO_FALLBACK_SCHEMA,
            },
            "required": ["target"],
        },
    },
    {
        "name": "fetch_batch",
        "description": (
            "Fetch up to 32 X post IDs/URLs in order with one shared budget. "
            "Returns a JSON envelope with per-item successes, failures and skipped items. "
            "Default mode is post; thread mode is optional. No media downloads."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "targets": {
                    "type": "array", "minItems": 1, "maxItems": MAX_TARGETS,
                    "items": {"type": "string"},
                },
                "mode": {"type": "string", "enum": ["post", "thread"], "default": "post"},
                "no_fallback": _NO_FALLBACK_SCHEMA,
            },
            "required": ["targets"],
            "additionalProperties": False,
        },
    },
]


def _fetched_at() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _text_result(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def call_tool(name: str, arguments: dict) -> dict:
    if name == "fetch_batch":
        args = arguments or {}
        if not isinstance(args, dict):
            return _text_result("error: batch arguments must be an object", is_error=True)
        if set(args) - {"targets", "mode", "no_fallback"}:
            return _text_result("error: unsupported batch option", is_error=True)
        try:
            result = fetch_batch(
                args.get("targets"), mode=args.get("mode", "post"),
                no_fallback=args.get("no_fallback"),
            )
        except ValueError as e:
            return _text_result(f"error: {e}", is_error=True)
        return _text_result(
            json.dumps(result, ensure_ascii=False, indent=2),
            is_error=result["with_data"] == 0,
        )
    target = (arguments or {}).get("target") or ""
    fmt = (arguments or {}).get("format") or "md"
    # Strict mode: an explicit argument outranks the
    # THREADHOARD_NO_FALLBACK environment variable (resolved inside
    # Syndication.fetch), so only a true value is passed down.
    no_fallback = True if (arguments or {}).get("no_fallback") else None
    parsed = status_target(str(target))
    if not parsed:
        return _text_result(f"error: bad target: {target!r}", is_error=True)
    _author, post_id = parsed
    try:
        if name == "fetch_post":
            BUDGET.reset()
            j = SYND.fetch(post_id, no_fallback=no_fallback)
            if not j or "__status" in j:
                kind = getattr(SYND, "last_error", None) or "unavailable"
                return _text_result(
                    f"error: start post unavailable ({kind})",
                    is_error=True,
                )
            p = to_tweet(j)
            if fmt == "json":
                return _text_result(
                    json.dumps(post_json(p), ensure_ascii=False, indent=2)
                )
            if fmt == "digest":
                lines = [
                    f"[threadhoard] @{p['author']} / 1 post / start={post_id}",
                    "",
                    f"1. {p['id']} · {p.get('created_at') or '?'}{_fav_suffix(p)}",
                    post_text(p),
                ]
                for f in p.get("media_files") or []:
                    lines.append(_media_line(f))
                notes = post_notes(p)
                if notes:
                    lines += ["", "[threadhoard] notes:"]
                    lines += [f"- {n}" for n in notes]
                return _text_result("\n".join(lines))
            return _text_result(render_post_markdown(p, _fetched_at(), []))
        if name == "fetch_thread":
            t = build(post_id, no_fallback=no_fallback)
            download_media = (arguments or {}).get("download_media")
            if download_media and t.rate_limited:
                t.media_notes.append("media downloads skipped (rate_limited).")
            elif download_media:
                try:
                    t.media_notes = fetch_media(
                        list(t.posts) + list(t.ancestors) + list(t.quoted),
                        DEFAULT_MEDIA_DIR,
                    )
                except Exception as e:
                    # Media failure degrades to a note; the archive
                    # itself is still returned.
                    t.media_notes = [f"media download failed: {e}"]
            if fmt == "json":
                return _text_result(
                    json.dumps(to_json(t), ensure_ascii=False, indent=2)
                )
            if fmt == "md":
                return _text_result(render_markdown(t, _fetched_at()))
            return _text_result(render(t))
    except StartUnavailable as e:
        return _text_result(f"error: {e}", is_error=True)
    except Exception as e:  # transport and friends
        return _text_result(f"error: fetch failed: {e}", is_error=True)
    return _text_result(f"error: unknown tool: {name}", is_error=True)


def handle(message: dict):
    """Dispatch one JSON-RPC message. Return a response dict or None
    (for notifications)."""
    method = message.get("method")
    msg_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "threadhoard", "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        result = call_tool(params.get("name") or "", arguments)
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    if msg_id is None:
        return None  # notification, e.g. notifications/initialized
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except Exception:
            continue
        if not isinstance(message, dict):
            continue
        try:
            response = handle(message)
        except Exception as e:
            # One malformed request must never kill the server: the
            # next well-formed request still gets its answer.
            if message.get("id") is None:
                continue
            response = {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {"code": -32603, "message": f"internal error: {e}"},
            }
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
