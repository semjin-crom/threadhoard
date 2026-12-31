"""Photo downloads (opt-in, --media).

Photos only: videos and animated GIFs never reach this code (the
shaping layer drops them). Downloads are the small variant; each
record also carries the medium URL so the reader can escalate on its
own. Files land under <media_dir>/<post id>/.

Save-boundary rules (the ID in a payload is remote-controlled data,
so it is treated as hostile until proven plain):

- A post ID becomes a path element only after the shared ASCII-digit
  validation; an invalid ID writes nothing and is named in a note.
- The per-post directory must resolve inside the media directory,
  and an existing symlink at that path is never used.
- An existing file is reused only after its own bytes verify as an
  image of the recorded kind; anything else is refetched.
- A download is saved only when its magic bytes identify it as a
  JPEG / PNG / GIF / WebP image, and the size cap is enforced while
  reading, not after a full download.
"""

from pathlib import Path
from urllib.parse import urlparse

from .transport import USER_AGENT, BudgetExceeded, KeepAliveHTTPS
from .util import is_valid_post_id

MEDIA_CLIENT = KeepAliveHTTPS("pbs.twimg.com", 60)

DEFAULT_MEDIA_DIR = "threadhoard-media"
MEDIA_VARIANT = "small"
MEDIA_MAX_FILES = 20
MEDIA_MAX_BYTES = 20 * 1024 * 1024


def _image_ext(body: bytes):
    """The extension for a body's magic bytes, or None when the
    bytes are not a supported image (an HTML error page served with
    a 200, say). The saved extension comes from the bytes, never
    from the URL."""
    if body.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if body.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return ".webp"
    return None


def _existing_file(post_dir: Path, index: int):
    """A previously saved file for this slot, but only if its bytes
    still verify as an image; an unverifiable file is not trusted
    and the caller refetches."""
    for path in sorted(post_dir.glob(f"{index}-{MEDIA_VARIANT}.*")):
        try:
            with open(path, "rb") as fh:
                head = fh.read(16)
            if path.stat().st_size > 0 and _image_ext(head + b"\x00" * 16) is not None:
                return path
        except OSError:
            continue
    return None


def fetch_media(posts, media_dir=DEFAULT_MEDIA_DIR) -> list:
    """Download photos for an iterable of post/quoted dicts, setting
    p["media_files"] on each that has any. Returns failure notes.
    HTTP errors, oversize bodies, non-image bodies and unsafe save
    targets degrade to notes; nothing is written for them."""
    media_dir = Path(media_dir)
    base_resolved = media_dir.resolve()
    notes = []
    failed = 0
    count = 0
    capped = False
    stopped = False
    for p in posts:
        if stopped:
            break
        files = []
        post_id = p.get("id")
        if not is_valid_post_id(post_id):
            if p.get("media"):
                notes.append(
                    f"media skipped for a post with an invalid ID "
                    f"({post_id!r}); nothing was written for it."
                )
            continue
        post_dir = media_dir / post_id
        dir_ready = False
        for i, m in enumerate(p.get("media") or []):
            if count >= MEDIA_MAX_FILES:
                capped = True
                break
            if not dir_ready:
                if post_dir.is_symlink():
                    notes.append(
                        f"media skipped for post {post_id}: the target "
                        "directory is a symbolic link and is not used."
                    )
                    break
                try:
                    post_dir.mkdir(parents=True, exist_ok=True)
                    parents = post_dir.resolve().parents
                except OSError as e:
                    notes.append(f"media directory unavailable for post {post_id}: {e}")
                    break
                if base_resolved not in parents:
                    notes.append(
                        f"media skipped for post {post_id}: the target "
                        "directory resolves outside the media directory."
                    )
                    break
                dir_ready = True
            path = _existing_file(post_dir, i + 1)
            if path is None:
                req = urlparse(m["url"]).path + f"?name={MEDIA_VARIANT}"
                try:
                    status, _h, body, truncated = MEDIA_CLIENT.get_limited(
                        req,
                        headers={"user-agent": USER_AGENT, "accept": "image/*,*/*"},
                        max_bytes=MEDIA_MAX_BYTES,
                    )
                except BudgetExceeded:
                    notes.append(
                        "media download stopped: the fetch budget was exhausted."
                    )
                    stopped = True
                    break
                except Exception:
                    failed += 1
                    continue
                if status == 429:
                    notes.append("media download stopped (rate_limited, HTTP 429).")
                    stopped = True
                    break
                ext = None if truncated else _image_ext(body)
                if status != 200 or not body or ext is None:
                    failed += 1
                    continue
                path = post_dir / f"{i + 1}-{MEDIA_VARIANT}{ext}"
                try:
                    path.write_bytes(body)
                except OSError as e:
                    notes.append(f"could not save image {i + 1} for post {post_id}: {e}")
                    continue
            count += 1
            files.append(
                {
                    "type": "photo",
                    "width": m.get("width"),
                    "height": m.get("height"),
                    "path": str(path),
                    "url": m["url"],
                    "medium_url": m["url"] + "?name=medium",
                }
            )
        if files:
            p["media_files"] = files
    if capped:
        notes.append(
            f"media download stopped after {MEDIA_MAX_FILES} files (run cap); "
            "later images were not fetched."
        )
    if failed:
        notes.append(f"{failed} image(s) could not be downloaded.")
    return notes
