"""threadhoard command line interface.

Usage:
  threadhoard <status-url | post-id> [--format md|json|digest]
          [--mode thread|post] [--media] [--media-dir DIR]
          [--no-fallback] [--output PATH]

  threadhoard --batch <target> [<target> ...] [--mode post|thread]
          [--no-fallback] [--output PATH]
Batch returns one JSON envelope, even when individual items fail.
Exit codes: 0 ok, 2 bad target/arguments, 3 start post unavailable (single),
4 fetch failed or batch not fully successful.
"""

import argparse
import json
import os
import sys
from datetime import datetime

from .batch import fetch_batch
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


def _fetched_at() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _emit(text: str, output) -> None:
    if output:
        with open(output, "w", encoding="utf-8") as fh:
            fh.write(text if text.endswith("\n") else text + "\n")
    else:
        print(text)


def _debug_dump(digest: str, start_id: str) -> None:
    if os.environ.get("X_THREAD_DEBUG") != "1":
        return
    path = os.environ.get("X_THREAD_RENDER", "/tmp/threadhoard-render.txt")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"\n########## start={start_id} ##########\n{digest}\n")
    except OSError:
        pass


def _run_post_mode(args, start_id: str) -> int:
    BUDGET.reset()
    try:
        j = SYND.fetch(start_id, no_fallback=True if args.no_fallback else None)
    except Exception as e:
        print(f"error: fetch failed: {e}", file=sys.stderr)
        return 4
    if not j or "__status" in j:
        kind = getattr(SYND, "last_error", None) or "unavailable"
        print(f"error: post {start_id} unavailable ({kind})", file=sys.stderr)
        return 3
    p = to_tweet(j)
    media_notes = []
    if args.media:
        try:
            media_notes = fetch_media([p], args.media_dir)
        except Exception as e:
            # A media failure must not discard an archive that was
            # already fetched: it degrades to a note instead.
            media_notes = [f"media download failed: {e}"]

    if args.format == "json":
        _emit(
            json.dumps(post_json(p, media_notes), ensure_ascii=False, indent=2),
            args.output,
        )
    elif args.format == "md":
        _emit(render_post_markdown(p, _fetched_at(), media_notes), args.output)
    else:  # digest
        lines = [
            f"[threadhoard] @{p['author']} / 1 post / start={start_id}",
            "",
            f"1. {p['id']} · {p.get('created_at') or '?'}{_fav_suffix(p)}",
            post_text(p),
        ]
        for f in p.get("media_files") or []:
            lines.append(_media_line(f))
        notes = post_notes(p) + list(media_notes)
        if notes:
            lines += ["", "[threadhoard] notes:"]
            lines += [f"- {n}" for n in notes]
        _emit("\n".join(lines), args.output)
    return 0


def _run_thread_mode(args, start_id: str) -> int:
    try:
        t = build(start_id, no_fallback=True if args.no_fallback else None)
    except StartUnavailable as e:
        # Only a genuinely unfetchable start post is exit 3. Internal
        # errors (KeyError is a LookupError too) must not be folded
        # into "unavailable"; they fall through to exit 4 below.
        print(f"error: start post {start_id} unavailable ({e.kind})", file=sys.stderr)
        return 3
    except Exception as e:
        print(f"error: fetch failed: {e}", file=sys.stderr)
        return 4

    if args.media:
        try:
            t.media_notes = fetch_media(
                list(t.posts) + list(t.ancestors) + list(t.quoted),
                args.media_dir,
            )
        except Exception as e:
            # Media failure degrades to a note; the archive itself
            # is still written.
            t.media_notes = [f"media download failed: {e}"]

    if args.format == "json":
        _emit(json.dumps(to_json(t), ensure_ascii=False, indent=2), args.output)
    elif args.format == "md":
        _emit(render_markdown(t, _fetched_at()), args.output)
    else:  # digest
        digest = render(t)
        _emit(digest, args.output)
        _debug_dump(digest, start_id)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="threadhoard",
        description="Fetch an X post/thread without a browser and archive it as Markdown or JSON.",
    )
    ap.add_argument(
        "target",
        nargs="+",
        help="status URL (x/twitter/fxtwitter/vxtwitter/oembed) or bare post ID; multiple require --batch",
    )
    ap.add_argument("--batch", action="store_true", help="sequential JSON batch (up to 32 targets, one shared budget)")
    ap.add_argument(
        "--format",
        choices=["md", "json", "digest"],
        default=None,
        help="output format: md = archive Markdown with YAML front matter (single default), "
        "json = structured JSON, digest = compact plain-text digest",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="alias for --format json",
    )
    ap.add_argument(
        "--mode",
        choices=["thread", "post"],
        default=None,
        help="thread builds the whole author thread (single default). post reads only the "
        "one post via syndication, with no page fetch.",
    )
    ap.add_argument(
        "--media",
        action="store_true",
        help="also download photo attachments (small variant) under "
        "<media-dir>/<post id>/ and reference the saved paths in the output. "
        "Videos and GIFs are not supported.",
    )
    ap.add_argument(
        "--media-dir",
        default=DEFAULT_MEDIA_DIR,
        help=f"directory for downloaded photos (default: {DEFAULT_MEDIA_DIR})",
    )
    ap.add_argument(
        "--no-fallback",
        action="store_true",
        help="strict mode: never use the FxEmbed fallback; if the "
        "syndication endpoint fails, the fetch fails. Can also be "
        "enabled with THREADHOARD_NO_FALLBACK=1.",
    )
    ap.add_argument(
        "--output",
        help="write the output to this file instead of stdout",
    )
    args = ap.parse_args(argv)
    if args.json:
        args.format = "json"

    if args.batch:
        if args.format not in (None, "json") or args.media:
            print("error: batch supports JSON output only and no media downloads", file=sys.stderr)
            return 2
        try:
            batch = fetch_batch(
                args.target, mode=args.mode or "post",
                no_fallback=True if args.no_fallback else None,
            )
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        _emit(json.dumps(batch, ensure_ascii=False, indent=2), args.output)
        return 0 if batch["ok"] else 4
    if len(args.target) != 1:
        print("error: multiple targets require --batch", file=sys.stderr)
        return 2
    args.format = args.format or "md"
    args.mode = args.mode or "thread"
    single = args.target[0]
    target = status_target(single)
    if target is None:
        print(f"error: not an X status URL or post ID: {single}", file=sys.stderr)
        return 2
    _author_hint, start_id = target

    if args.mode == "post":
        return _run_post_mode(args, start_id)
    return _run_thread_mode(args, start_id)


if __name__ == "__main__":
    sys.exit(main())
