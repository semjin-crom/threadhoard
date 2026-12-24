"""Small shared helpers: snowflake ID ordering and debug logging."""

import os
import time


def dlog(line: str) -> None:
    """Append a debug line when X_THREAD_DEBUG=1.

    The log path defaults to /tmp/x-thread-md.log and can be changed
    with X_THREAD_LOG.
    """
    if os.environ.get("X_THREAD_DEBUG") != "1":
        return
    path = os.environ.get("X_THREAD_LOG", "/tmp/x-thread-md.log")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {line}\n")
    except OSError:
        pass


def id_cmp_key(post_id: str):
    # Snowflake IDs exceed float/int53 safety in some languages. Python
    # ints are exact, but the length-then-lexicographic rule is kept so
    # ordering matches the reference implementation bit for bit.
    return (len(post_id), post_id)


def is_valid_post_id(value) -> bool:
    """True only for a non-empty ASCII-digit string.

    Post IDs become path elements when media is saved, so anything
    that is not plain ASCII digits (path separators, dots, non-ASCII
    digits) is rejected at every route that can produce an ID.
    """
    return isinstance(value, str) and value.isascii() and value.isdigit()
