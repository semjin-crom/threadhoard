"""HTTP transport: one keep-alive HTTPS connection per host.

Syndication calls are chained over a single persistent connection, and
pages arrive over one connection to x.com, so a whole thread costs
about two TCP connections (NAT-friendly by design). urllib has no
connection pool (every urlopen is a fresh TCP+TLS session), so this
module keeps one http.client connection per host instead. Calls stay
serialized, one at a time, in order.

A proxy configured in the environment (http_proxy / https_proxy) is
honored with an explicit CONNECT tunnel. With no proxy configured the
same code connects directly.
"""

import base64
import http.client
import os
import time
import urllib.request
from urllib.parse import urlparse

from .util import dlog

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class RateLimited(Exception):
    """The provider requested a stop. Do not retry or switch routes."""


class BudgetExceeded(Exception):
    """The run-wide fetch budget (requests / received bytes / time) is spent."""


class DeadlineExceeded(BudgetExceeded):
    """The run has no time left for a fallback or retry."""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


class FetchBudget:
    """One budget for a whole run, covering HTTP requests, received
    bytes and elapsed seconds across every route (syndication,
    fallback, pages, media). The defaults guard against runaway runs.
    THREADHOARD_MAX_REQUESTS, THREADHOARD_MAX_BYTES and
    THREADHOARD_MAX_SECONDS override them.
    A run resets the budget when it starts (thread build, or a
    single-post fetch)."""

    def __init__(self):
        self.max_requests = _env_int("THREADHOARD_MAX_REQUESTS", 2000)
        self.max_bytes = _env_int("THREADHOARD_MAX_BYTES", 512 * 1024 * 1024)
        self.max_seconds = _env_int("THREADHOARD_MAX_SECONDS", 900)
        self.reset()

    def reset(self):
        self.requests = 0
        self.bytes = 0
        self._started = time.monotonic()

    def boundary_reason(self):
        """Return why another fetch cannot start, or None.

        Reaching a limit exactly does not invalidate an already read response.
        As before, bytes are charged after reading, and transport failures
        before a response are not counted as completed requests.
        """
        if time.monotonic() - self._started >= self.max_seconds:
            return "time"
        if self.requests >= self.max_requests:
            return "requests"
        if self.bytes >= self.max_bytes:
            return "bytes"
        return None

    def snapshot(self):
        return {
            "requests": self.requests,
            "bytes": self.bytes,
            "elapsed_seconds": round(time.monotonic() - self._started, 3),
            "max_requests": self.max_requests,
            "max_bytes": self.max_bytes,
            "max_seconds": self.max_seconds,
            "boundary_reason": self.boundary_reason(),
        }

    def check_available(self):
        """Prevent a further request once a budget boundary is known."""
        reason = self.boundary_reason()
        if reason == "time":
            raise DeadlineExceeded("time budget exhausted")
        if reason is not None:
            raise BudgetExceeded(f"{reason} budget exhausted")

    def charge(self, nbytes: int = 0):
        self.requests += 1
        self.bytes += nbytes
        if time.monotonic() - self._started >= self.max_seconds:
            raise DeadlineExceeded(
                f"time budget exhausted ({self.max_seconds} seconds)"
            )
        if self.requests > self.max_requests:
            raise BudgetExceeded(
                f"request budget exhausted ({self.max_requests} requests)"
            )
        if self.bytes > self.max_bytes:
            raise BudgetExceeded(f"byte budget exhausted ({self.max_bytes} bytes)")


BUDGET = FetchBudget()


class KeepAliveHTTPS:
    """One reusable HTTPS connection to a single host, proxy-aware."""

    def __init__(self, host: str, timeout: float):
        self.host = host
        self.timeout = timeout
        self.conn = None

    def _open(self):
        proxy = None
        if not urllib.request.proxy_bypass(self.host):
            proxies = urllib.request.getproxies()
            proxy = proxies.get("https") or proxies.get("http")
        if proxy:
            pu = urlparse(proxy if "://" in proxy else f"http://{proxy}")
            conn = http.client.HTTPSConnection(
                pu.hostname, pu.port or 80, timeout=self.timeout
            )
            headers = {}
            if pu.username:
                raw = f"{pu.username}:{pu.password or ''}".encode()
                headers["Proxy-Authorization"] = (
                    "Basic " + base64.b64encode(raw).decode()
                )
            conn.set_tunnel(self.host, 443, headers=headers)
        else:
            conn = http.client.HTTPSConnection(
                self.host, 443, timeout=self.timeout
            )
        conn.connect()
        dlog(f"connect {self.host}")
        self.conn = conn

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def get(self, path: str, headers: dict):
        """GET path on this host. Return (status, headers, body bytes).

        Same-host redirects are followed (up to 5). Raises on transport
        failure after one retry on a fresh connection, which also
        covers stale keep-alive connections dropped by the server.
        """
        for _hop in range(6):
            status, resp_headers, body = self._get_once(path, headers)
            location = resp_headers.get("location") if resp_headers else None
            if status not in (301, 302, 303, 307, 308) or not location:
                return status, resp_headers, body
            lu = urlparse(location)
            if lu.hostname and lu.hostname != self.host:
                return status, resp_headers, body
            path = lu.path or "/"
            if lu.query:
                path += "?" + lu.query
        return status, resp_headers, body

    def _request(self, path: str, headers: dict):
        BUDGET.check_available()
        if self.conn is None:
            self._open()
        self.conn.request("GET", path, headers=headers)
        res = self.conn.getresponse()
        if res.status == 429:
            # The headers are conclusive. Never retry a rate-limited
            # request just because the error body could not be read.
            self.close()
            BUDGET.charge()
        return res

    def _get_once(self, path: str, headers: dict):
        for attempt in range(2):
            try:
                res = self._request(path, headers)
                if res.status == 429:
                    return res.status, res.headers, b""
                body = res.read()
                out = (res.status, res.headers, body)
                if res.will_close:
                    self.close()
                BUDGET.charge(len(body))
                return out
            except BudgetExceeded:
                raise
            except Exception:
                self.close()
                if attempt == 1:
                    raise
        raise RuntimeError("unreachable")

    def get_limited(self, path: str, headers: dict, max_bytes: int):
        """GET with the body read capped at max_bytes, enforced while
        reading (not after a full download). Returns (status, headers,
        body, truncated); a truncated body is incomplete and the
        connection is dropped, since its unread remainder would poison
        the keep-alive stream. Redirects are not followed here: media
        hosts serve files directly, and anything else degrades to a
        failure at the caller."""
        for attempt in range(2):
            try:
                res = self._request(path, headers)
                if res.status == 429:
                    return res.status, res.headers, b"", False
                chunks = []
                total = 0
                truncated = False
                while True:
                    chunk = res.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        truncated = True
                        break
                    chunks.append(chunk)
                status, resp_headers = res.status, res.headers
                if truncated or res.will_close:
                    self.close()
                BUDGET.charge(total)
                return status, resp_headers, b"".join(chunks), truncated
            except BudgetExceeded:
                raise
            except Exception:
                self.close()
                if attempt == 1:
                    raise
        raise RuntimeError("unreachable")
