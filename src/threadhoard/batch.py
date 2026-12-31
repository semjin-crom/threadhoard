"""Sequential fetches with one aggregate budget and positional item results."""

from .render import post_json, to_json
from .syndication import SYND, to_tweet
from .target import status_target
from .thread import StartUnavailable, build
from .transport import BUDGET, BudgetExceeded

MAX_TARGETS = 32
MAX_TARGET_CHARS = 2048
STOP_KINDS = {"rate_limited"}
KNOWN_KINDS = {
    "denied",
    "rate_limited",
    "unavailable",
    "invalid_schema",
    "transport_error",
}


def _kind(value):
    return value if isinstance(value, str) and value in KNOWN_KINDS else "unavailable"


def fetch_batch(targets, *, mode="post", no_fallback=None):
    """Return JSON-compatible envelope (each row owns its diagnostics).

    No new fetch fallback, parallelism, media or cross-item cache. Direct
    callers must serialize this with other fetches (same as the existing
    singleton HTTP transport). Explicit false leaves environment strict
    mode in effect, as the existing CLI/MCP do.
    """
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS:
        raise ValueError(f"targets must be a list of 1 to {MAX_TARGETS} items")
    if mode not in ("post", "thread"):
        raise ValueError("mode must be post or thread")
    if no_fallback is not None and type(no_fallback) is not bool:
        raise ValueError("no_fallback must be boolean")
    strict = True if no_fallback else None

    BUDGET.reset()
    items = []
    stop_reason = None

    for index, target in enumerate(targets):
        row = {"index": index, "id": None}
        # Don't parse, contact, or retry later targets after a stop.
        if stop_reason is None and BUDGET.boundary_reason() is not None:
            stop_reason = "budget_exceeded"
        if stop_reason is not None:
            items.append({**row, "status": "skipped", "error": {"kind": stop_reason}})
            continue

        if not isinstance(target, str) or len(target) > MAX_TARGET_CHARS:
            items.append({**row, "status": "error", "error": {"kind": "bad_target"}})
            continue
        try:
            parsed = status_target(target)
        except (ValueError, TypeError):
            parsed = None
        if not parsed:
            items.append({**row, "status": "error", "error": {"kind": "bad_target"}})
            continue

        _, post_id = parsed
        row["id"] = post_id
        try:
            if mode == "post":
                payload = SYND.fetch(post_id, no_fallback=strict)
                if not payload or "__status" in payload:
                    raise StartUnavailable(_kind(getattr(SYND, "last_error", None)))
                row["data"] = post_json(to_tweet(payload))
                row["status"] = "ok"
            else:
                thread = build(post_id, no_fallback=strict, reset_budget=False)
                if getattr(thread, "rate_limited", False):
                    stop_reason = "rate_limited"
                elif thread.budget_exceeded:
                    stop_reason = "budget_exceeded"
                row["data"] = to_json(thread)
                if stop_reason:
                    row["status"] = "partial"
                    row["error"] = {"kind": stop_reason}
                else:
                    row["status"] = "ok"
        except BudgetExceeded:
            row.update(status="error", error={"kind": "budget_exceeded"})
            stop_reason = "budget_exceeded"
        except StartUnavailable as e:
            kind = _kind(e.kind)
            if kind in STOP_KINDS:
                # A rate limit is the operator's unambiguous "slow
                # down": no additional probes, even for later IDs.
                # "denied" deliberately does not stop the batch: the
                # syndication route reports 401/403 egress blocks
                # under that label, which the fallback policy treats
                # as a per-item failure, not a service-level stop
                # (see the README's "Where the fallback stops").
                stop_reason = kind
            # A response at the exact limit is valid. The next iteration
            # checks the budget before attempting another target.
            row.update(status="error", error={"kind": kind})
        except Exception:
            # Do not echo arbitrary provider exception messages or URLs.
            row.update(status="error", error={"kind": "fetch_failed"})
        items.append(row)

    ok_count = sum(row["status"] == "ok" for row in items)
    partial_count = sum(row["status"] == "partial" for row in items)
    return {
        "mode": mode,
        "requested": len(items),
        "ok": ok_count == len(items),
        "ok_count": ok_count,
        "partial_count": partial_count,
        "with_data": ok_count + partial_count,
        "error_count": sum(row["status"] == "error" for row in items),
        "skipped_count": sum(row["status"] == "skipped" for row in items),
        "stop_reason": stop_reason,
        "budget": BUDGET.snapshot(),
        "items": items,
    }
