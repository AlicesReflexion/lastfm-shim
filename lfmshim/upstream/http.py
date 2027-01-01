"""Polite upstream HTTP: User-Agent, per-service rate limits, retries, and a
persistent response cache (including negative caching of 404s)."""

from __future__ import annotations

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
import gzip
import hashlib
import heapq
import http.client
import json
import logging
import math
import select
import ssl
import threading
import time
import urllib.error
import urllib.request
import zlib
from typing import Any, Callable
from urllib.parse import urlencode, urljoin, urlsplit

from .. import __version__
from ..errors import UpstreamError

log = logging.getLogger("lfmshim.upstream")

NOT_FOUND = {"__lfmshim_not_found__": True}
FAILED = {"__lfmshim_failed__": True}
_FETCH_CANCELLED = object()

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    ConnectionResetError,
    BrokenPipeError,
    ConnectionAbortedError,
)


class UrllibTransport:
    """Fallback transport using urllib (used when an OS/env proxy is configured)."""

    def __init__(self):
        self._no_redirect_opener = urllib.request.build_opener(_NoRedirectHandler())

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float,
                follow_redirects: bool = True):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        open_url = urllib.request.urlopen if follow_redirects else self._no_redirect_opener.open
        try:
            with open_url(req, timeout=timeout) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, dict(exc.headers.items()) if exc.headers else {}, exc.read() or b""
            finally:
                exc.close()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise UpstreamError(url.split("/")[2], f"network error: {getattr(exc, 'reason', exc)}", network=True) from None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PooledHttpTransport:
    """Thread-safe HTTP/1.1 keep-alive connection pool built on stdlib http.client.

    Reuses TCP/TLS connections across upstream calls, shares one SSLContext,
    follows redirects safely (stripping Authorization/Cookie on cross-origin
    hops), enforces an overall request deadline, and negotiates gzip responses.
    """

    MAX_REDIRECTS = 5
    READ_CHUNK_BYTES = 65536

    def __init__(self, *, max_per_host: int = 4, max_hosts: int = 32, max_idle: float = 30.0,
                 ssl_context: ssl.SSLContext | None = None):
        self.max_per_host = max_per_host
        self.max_hosts = max_hosts
        self.max_idle = max_idle
        self._ssl_context = ssl_context or ssl.create_default_context()
        self._lock = threading.Lock()
        self._pools: dict[tuple[str, str, int], list[tuple[http.client.HTTPConnection, float]]] = {}
        self._closed = False
        self._proxies = urllib.request.getproxies()
        self._proxy_opener = urllib.request.build_opener(
            _NoRedirectHandler(),
            urllib.request.HTTPSHandler(context=self._ssl_context),
        )

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pools = self._pools
            self._pools = {}
        for conns in pools.values():
            for conn, _ in conns:
                self._safe_close(conn)

    @staticmethod
    def _safe_close(conn: http.client.HTTPConnection) -> None:
        try:
            conn.close()
        except Exception:
            pass

    @staticmethod
    def _socket_stale(conn: http.client.HTTPConnection) -> bool:
        sock = conn.sock
        if sock is None:
            return True
        try:
            if hasattr(select, "poll"):
                poller = select.poll()
                poller.register(sock, select.POLLIN | select.POLLHUP | select.POLLERR)
                return bool(poller.poll(0))
            readable, _, _ = select.select([sock], [], [], 0)
            return bool(readable)
        except (OSError, ValueError):
            return True

    @staticmethod
    def _parse_url(url: str, err_host: str = "") -> tuple[str, str, int, str]:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname or ""
        if scheme not in ("http", "https") or not host:
            raise UpstreamError(err_host or host or url, f"unsupported URL scheme: {scheme}")
        try:
            port = parts.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise UpstreamError(err_host or host, f"invalid URL port: {exc}") from None
        if not (1 <= port <= 65535):
            raise UpstreamError(err_host or host, f"invalid URL port: {port}")
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        return scheme, host, port, target

    def _checkout(self, key: tuple[str, str, int], timeout: float, allow_reuse: bool
                  ) -> tuple[http.client.HTTPConnection, bool]:
        if allow_reuse:
            now = time.monotonic()
            while True:
                with self._lock:
                    bucket = self._pools.get(key)
                    if not bucket:
                        break
                    conn, last_used = bucket.pop()
                    if not bucket:
                        self._pools.pop(key, None)
                if now - last_used > self.max_idle or self._socket_stale(conn):
                    self._safe_close(conn)
                    continue
                conn.timeout = timeout
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        self._safe_close(conn)
                        continue
                return conn, True
        return self._new_conn(key, timeout), False

    def _new_conn(self, key: tuple[str, str, int], timeout: float) -> http.client.HTTPConnection:
        scheme, host, port = key
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_context)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _checkin(self, key: tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
        to_close: list[http.client.HTTPConnection] = []
        with self._lock:
            if self._closed or conn.sock is None:
                to_close.append(conn)
            else:
                bucket = self._pools.setdefault(key, [])
                if len(bucket) >= self.max_per_host:
                    to_close.append(conn)
                else:
                    bucket.append((conn, time.monotonic()))
                    if len(self._pools) > self.max_hosts:
                        oldest_key = min(
                            (k for k in self._pools if k != key and self._pools[k]),
                            key=lambda k: self._pools[k][-1][1],
                            default=None,
                        )
                        if oldest_key is not None:
                            for old_conn, _ in self._pools.pop(oldest_key):
                                to_close.append(old_conn)
        for c in to_close:
            self._safe_close(c)

    def _has_proxy(self, scheme: str, host: str, port: int) -> bool:
        if not self._proxies.get(scheme):
            return False
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        return not urllib.request.proxy_bypass(authority)

    def _read_body_until(self, resp: http.client.HTTPResponse, sock: Any, deadline: float, host: str) -> bytes:
        chunks: list[bytes] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out reading response body")
            if sock is not None and getattr(sock, "fileno", lambda: -1)() != -1:
                sock.settimeout(remaining)
            chunk = resp.read(self.READ_CHUNK_BYTES)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    def _send_via_proxy(self, method: str, url: str, headers: dict[str, str], body: bytes | None,
                        deadline: float, host: str) -> tuple[int, dict[str, str], bytes]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UpstreamError(host, "network error: timed out", network=True)
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with self._proxy_opener.open(req, timeout=remaining) as resp:
                raw_sock = getattr(getattr(resp, "fp", None), "raw", None)
                sock = getattr(raw_sock, "_sock", None)
                data = self._read_body_until(resp, sock, deadline, host)
                return resp.status, dict(resp.headers.items()), data
        except urllib.error.HTTPError as exc:
            try:
                raw_sock = getattr(getattr(exc, "fp", None), "raw", None)
                sock = getattr(raw_sock, "_sock", None)
                data = self._read_body_until(exc, sock, deadline, host) if exc.fp is not None else b""
                return exc.code, dict(exc.headers.items()) if exc.headers else {}, data
            except (TimeoutError, OSError) as read_exc:
                raise UpstreamError(host, f"network error: {read_exc}", network=True) from None
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise UpstreamError(host, f"network error: {getattr(exc, 'reason', exc)}", network=True) from None

    def _send_once(self, key: tuple[str, str, int], method: str, target: str,
                   headers: dict[str, str], body: bytes | None, deadline: float
                   ) -> tuple[int, dict[str, str], bytes]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UpstreamError(key[1], "network error: timed out", network=True)
        allow_reuse = method in _IDEMPOTENT_METHODS
        conn, reused = self._checkout(key, remaining, allow_reuse=allow_reuse)
        for attempt in range(2):
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out")
                conn.timeout = remaining
                if conn.sock is not None:
                    conn.sock.settimeout(remaining)
                conn.request(method, target, body=body, headers=headers)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out")
                if conn.sock is not None:
                    conn.sock.settimeout(remaining)
                resp = conn.getresponse()
                data = self._read_body_until(resp, conn.sock, deadline, key[1])
                rheaders = dict(resp.headers.items())
                status = resp.status
                will_close = resp.will_close
            except _STALE_CONN_ERRORS as exc:
                self._safe_close(conn)
                remaining = deadline - time.monotonic()
                if reused and attempt == 0 and allow_reuse and remaining > 0:
                    conn, reused = self._new_conn(key, remaining), False
                    continue
                raise UpstreamError(key[1], f"network error: {exc}", network=True) from None
            except (http.client.HTTPException, TimeoutError, OSError) as exc:
                self._safe_close(conn)
                raise UpstreamError(key[1], f"network error: {exc}", network=True) from None
            except ValueError:
                # An unsendable request (non-ASCII URL): not a network fault,
                # but the connection may be mid-request, so do not pool it.
                self._safe_close(conn)
                raise

            if will_close:
                self._safe_close(conn)
            else:
                self._checkin(key, conn)
            return status, rheaders, data
        raise UpstreamError(key[1], "network error: connection closed", network=True)

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float,
                follow_redirects: bool = True):
        cur_method = method.upper()
        cur_url = url
        cur_body = body
        cur_headers = dict(headers)
        if not any(k.lower() == "accept-encoding" for k in cur_headers):
            cur_headers["Accept-Encoding"] = "gzip"
        deadline = time.monotonic() + timeout

        for _ in range(self.MAX_REDIRECTS + 1):
            scheme, host, port, target = self._parse_url(cur_url)
            if time.monotonic() >= deadline:
                raise UpstreamError(host, "network error: timed out", network=True)
            key = (scheme, host, port)
            if self._has_proxy(scheme, host, port):
                status, rheaders, data = self._send_via_proxy(cur_method, cur_url, cur_headers, cur_body,
                                                              deadline, host)
            else:
                status, rheaders, data = self._send_once(key, cur_method, target, cur_headers, cur_body, deadline)

            if status in _REDIRECT_STATUSES and follow_redirects:
                location = next((v for k, v in rheaders.items() if k.lower() == "location"), None)
                if location:
                    next_url = urljoin(cur_url, location)
                    next_scheme, next_host, next_port, _ = self._parse_url(next_url, err_host=host)
                    next_key = (next_scheme, next_host, next_port)
                    if next_key != key:
                        cur_headers = {k: v for k, v in cur_headers.items()
                                       if k.lower() not in ("authorization", "cookie")}
                    if (status == 303 and cur_method != "HEAD") or (status in (301, 302) and cur_method == "POST"):
                        cur_method = "GET"
                        cur_body = None
                        cur_headers = {k: v for k, v in cur_headers.items()
                                       if k.lower() not in ("content-type", "content-length")}
                    cur_url = next_url
                    if time.monotonic() >= deadline:
                        raise UpstreamError(host, "network error: timed out following redirects", network=True)
                    continue

            encoding_key = next((k for k in rheaders if k.lower() == "content-encoding"), None)
            if data and encoding_key and "gzip" in rheaders[encoding_key].lower():
                try:
                    data = gzip.decompress(data)
                except (OSError, EOFError, zlib.error) as exc:
                    raise UpstreamError(host, f"invalid gzip response: {exc}") from None
                rheaders = {k: v for k, v in rheaders.items()
                            if k.lower() not in ("content-encoding", "content-length")}
            return status, rheaders, data

        raise UpstreamError(urlsplit(cur_url).hostname or cur_url, "network error: too many redirects")


_TOKEN_EPS = 1e-6


class RateLimiter:
    """Thread-safe token-bucket + rolling-window rate limiter with priority ordering.

    Foreground requests (priority=0) jump ahead of queued background enrichment
    (priority=1), and waiting tickets can be promoted in place when a foreground
    caller joins an in-flight background fetch. Services that tolerate rolling-window
    bursts (Discogs, TheAudioDB, ListenBrainz) get burst > 1 while an optional
    rolling window enforces the per-minute upstream ceiling.
    """

    def __init__(self, per_second: float, clock, sleep, *, burst: int = 1,
                 window_limit: int | None = None, window_seconds: float = 60.0):
        self.rate = float(per_second) if per_second > 0 else 0.0
        self.interval = 1.0 / self.rate if self.rate > 0 else 0.0
        self.burst = max(1, int(burst))
        self.window_limit = int(window_limit) if window_limit and window_limit > 0 else None
        self.window_seconds = float(window_seconds) if self.window_limit else 0.0
        self.clock, self.sleep = clock, sleep
        self._tokens = float(self.burst)
        self._last: float | None = None
        self._blocked_until = 0.0
        self._grants: deque[float] = deque()
        self._cond = threading.Condition()
        self._waiters: list[list[Any]] = []  # min-heap of [priority, seq]
        self._seq = 0

    def _refill(self, now: float) -> None:
        if self._last is None:
            self._last = now
            return
        if now > self._last:
            self._tokens = min(float(self.burst), self._tokens + (now - self._last) * self.rate)
            self._last = now

    def _prune_grants(self, now: float) -> None:
        if not self.window_limit:
            return
        cutoff = now - self.window_seconds
        while self._grants and self._grants[0] <= cutoff + _TOKEN_EPS:
            self._grants.popleft()

    def _delay_for_token(self, now: float) -> float:
        self._refill(now)
        self._prune_grants(now)
        block_delay = max(0.0, self._blocked_until - now)
        if self._tokens >= 1.0 - _TOKEN_EPS:
            token_delay = 0.0
        else:
            missing = 1.0 - self._tokens
            base = max(0.0, (self._last or now) - now)
            token_delay = base + missing / self.rate
        window_delay = 0.0
        if self.window_limit and len(self._grants) >= self.window_limit:
            window_delay = max(0.0, (self._grants[0] + self.window_seconds) - now)
        delay = max(block_delay, token_delay, window_delay)
        return 0.0 if delay <= _TOKEN_EPS else delay

    def promote(self, ticket: list[Any], priority: int = 0) -> None:
        """Raise the priority of a queued waiter in place."""
        with self._cond:
            if ticket in self._waiters and priority < ticket[0]:
                ticket[0] = priority
                heapq.heapify(self._waiters)
                self._cond.notify_all()

    def wake_all(self) -> None:
        """Wake all queued waiters (e.g. so optional callers can abort when cooldown starts)."""
        with self._cond:
            self._cond.notify_all()

    def reclaim(self, grant: tuple[float] | None = None) -> None:
        """Refund one unused grant (e.g. caller cancelled right after wait() returned)."""
        if not self.interval:
            return
        with self._cond:
            self._tokens = min(self.burst, self._tokens + 1.0)
            if self.window_limit and self._grants:
                if grant is not None:
                    try:
                        self._grants.remove(grant[0])
                    except ValueError:
                        pass
                else:
                    self._grants.pop()
            self._cond.notify_all()

    def _drop_locked(self, ticket: list[Any]) -> None:
        if ticket in self._waiters:
            self._waiters.remove(ticket)
            heapq.heapify(self._waiters)
        self._cond.notify_all()

    def wait(self, priority: int = 0, on_ticket: Any = None, cancel_check: Any = None,
             max_wait: float | None = None) -> tuple[float] | None:
        """Block until a request may be sent; returns the grant, or None when cancelled.

        With ``max_wait``, gives up (returns None, spending nothing) as soon as
        the grant is known to come later than ``max_wait`` seconds from now,
        counting the waiters queued ahead as served first.
        """
        if not self.interval:
            return None if (cancel_check is not None and cancel_check()) else (0.0,)
        with self._cond:
            if cancel_check is not None and cancel_check():
                return None
            deadline = None if max_wait is None else self.clock() + max(0.0, max_wait)
            self._seq += 1
            ticket: list[Any] = [priority, self._seq]
            heapq.heappush(self._waiters, ticket)
            if on_ticket is not None:
                on_ticket(ticket)
            if self._waiters[0] is ticket:
                self._cond.notify_all()
            try:
                while True:
                    if cancel_check is not None and cancel_check():
                        self._drop_locked(ticket)
                        return None
                    if self._waiters[0] is not ticket:
                        if deadline is not None:
                            now = self.clock()
                            left = deadline - now
                            # The waiters ahead go first, so the next free token
                            # is the earliest this one could be granted.
                            if left <= 0 or now + self._delay_for_token(now) > deadline + _TOKEN_EPS:
                                self._drop_locked(ticket)
                                return None
                            # A test clock does not advance while waiting; recheck on wake-up only.
                            self._cond.wait(timeout=left if self.sleep is time.sleep else None)
                        else:
                            self._cond.wait()
                        continue
                    now = self.clock()
                    delay = self._delay_for_token(now)
                    if delay <= 0.0:
                        if cancel_check is not None and cancel_check():
                            self._drop_locked(ticket)
                            return None
                        heapq.heappop(self._waiters)
                        self._tokens = max(0.0, self._tokens - 1.0)
                        if self.window_limit:
                            self._grants.append(now)
                        self._cond.notify_all()
                        return (now,)
                    # Checked only while a wait remains: a token that is ready
                    # is granted even if timer slack woke us past the deadline.
                    if deadline is not None and now + delay > deadline + _TOKEN_EPS:
                        self._drop_locked(ticket)
                        return None
                    if self.sleep is time.sleep:
                        self._cond.wait(timeout=delay)
                    else:
                        # Custom sleep (used with injected test clocks) cannot be interrupted by wake_all();
                        # cancel_check runs immediately on re-entry.
                        self._cond.release()
                        try:
                            self.sleep(delay)
                        finally:
                            self._cond.acquire()
            except BaseException:
                self._drop_locked(ticket)
                raise

    def penalize(self, seconds: float) -> None:
        with self._cond:
            now = self.clock()
            until = max(self._blocked_until, now + max(0.0, float(seconds)))
            self._blocked_until = until
            self._tokens = 0.0
            if self.interval:
                self._last = max(self._last or now, until - self.interval)
            else:
                self._last = until
            self._cond.notify_all()

    def observe(self, headers: dict[str, str]) -> None:
        """Adjust available tokens from server-reported rate-limit headers."""
        if not headers or not self.interval:
            return
        lowered = {k.lower(): v for k, v in headers.items()}
        rem_raw = lowered.get("x-discogs-ratelimit-remaining") or lowered.get("x-ratelimit-remaining")
        if rem_raw is None:
            return
        try:
            rem_f = float(rem_raw)
        except ValueError:
            return
        if not math.isfinite(rem_f):
            return
        remaining = int(rem_f)
        if remaining <= 0:
            reset_raw = lowered.get("x-ratelimit-reset-in") or lowered.get("retry-after")
            reset_s: float | None = None
            if reset_raw:
                try:
                    parsed = float(reset_raw)
                    if math.isfinite(parsed):
                        reset_s = min(60.0, max(self.interval, parsed))
                except ValueError:
                    pass
            if reset_s is None:
                with self._cond:
                    now = self.clock()
                    self._prune_grants(now)
                    if self.window_limit and self._grants:
                        reset_s = min(60.0, max(self.interval, (self._grants[0] + self.window_seconds) - now))
                    else:
                        reset_s = min(60.0, self.window_seconds or self.interval)
            self.penalize(reset_s)
            return
        with self._cond:
            self._refill(self.clock())
            self._tokens = min(self._tokens, float(remaining))


class HttpClient:
    # Requests/second per service host. MusicBrainz: 1/s average per IP (strict spacing).
    # TheAudioDB free key: 30/min rolling window (cap at 29/60s).
    # ListenBrainz: ~2/s (headers report exact window).
    # Discogs: 25/min without a token (cap at 24/60s), 60/min with one (cap at 58/60s).
    # Bandcamp: album pages, no API; one page a second is plenty for descriptions.
    DEFAULT_RATES = {"musicbrainz": 1.0, "theaudiodb": 0.5, "listenbrainz": 2.0, "labs": 1.0,
                     "coverart": 5.0, "wikipedia": 5.0, "wikidata": 5.0, "discogs": 24 / 60, "bandcamp": 1.0,
                     "genius": 1.0, "wikidata-bulk": 1.0, "wikipedia-bulk": 1.0}
    DEFAULT_BURSTS = {"musicbrainz": 1, "theaudiodb": 3, "listenbrainz": 5, "labs": 2,
                      "coverart": 5, "wikipedia": 5, "wikidata": 5, "discogs": 4, "bandcamp": 2}
    DEFAULT_WINDOWS: dict[str, tuple[int, float]] = {"theaudiodb": (29, 60.0), "discogs": (24, 60.0)}
    DISCOGS_TOKEN_RATE = 58 / 60
    DISCOGS_TOKEN_WINDOW = (58, 60.0)

    def __init__(self, app: Any):
        self.app = app
        cfg = app.config.upstream
        self.cfg = cfg
        self.transport = app.transport or PooledHttpTransport()
        contact = cfg.contact or "no contact configured"
        self.user_agent = f"lfmshim/{__version__} ( {contact} )"
        rates = dict(self.DEFAULT_RATES)
        windows = dict(self.DEFAULT_WINDOWS)
        rates["musicbrainz"] = cfg.musicbrainz_rate
        if cfg.discogs_rate > 0:
            rates["discogs"] = cfg.discogs_rate
            windows["discogs"] = (max(1, int(cfg.discogs_rate * 60)), 60.0)
        elif cfg.resolved_discogs_token():
            rates["discogs"] = self.DISCOGS_TOKEN_RATE
            windows["discogs"] = self.DISCOGS_TOKEN_WINDOW
        # Use monotonic time in production so wall-clock adjustments cannot stall
        # limiters; keep the injected clock when tests supply a FakeClock.
        limiter_clock = time.monotonic if app.clock is time.time else app.clock
        self.limiters = {}
        for k, v in rates.items():
            win_limit, win_sec = windows.get(k, (None, 60.0))
            self.limiters[k] = RateLimiter(
                v, limiter_clock, app.sleep, burst=self.DEFAULT_BURSTS.get(k, 1),
                window_limit=win_limit, window_seconds=win_sec,
            )
        self._priority = threading.local()
        self._inflight: dict[str, threading.Lock] = {}
        self._inflight_wait: dict[str, tuple[RateLimiter, list[Any]]] = {}
        self._inflight_fg: dict[str, int] = {}
        self._inflight_lock = threading.Lock()
        self._cooldown_lock = threading.Lock()
        self._service_cooldown: dict[str, tuple[float, str]] = {}
        self._service_outage_streak: dict[str, tuple[int, float]] = {}
        self._swr_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="lfmshim-swr")
        self._swr_lock = threading.Lock()
        self._swr_inflight: set[str] = set()
        self._swr_futures: set[Future[Any]] = set()
        self._swr_cooldown: dict[str, float] = {}
        self._closed = False

    @contextmanager
    def background(self):
        """Mark upstream calls on this thread as lower-priority background work."""
        prev = getattr(self._priority, "value", 0)
        self._priority.value = 1
        try:
            yield
        finally:
            self._priority.value = prev

    @contextmanager
    def with_priority(self, priority: int):
        prev = getattr(self._priority, "value", 0)
        self._priority.value = priority
        try:
            yield
        finally:
            self._priority.value = prev

    def _current_priority(self) -> int:
        return getattr(self._priority, "value", 0)

    def close(self) -> None:
        with self._swr_lock:
            self._closed = True
        self._swr_pool.shutdown(wait=True, cancel_futures=True)
        if hasattr(self.transport, "close"):
            self.transport.close()

    def flush_revalidations(self, timeout: float = 5.0) -> None:
        """Wait for any currently queued background SWR refreshes to finish."""
        deadline = time.monotonic() + timeout
        while True:
            with self._swr_lock:
                pending = list(self._swr_futures)
            if not pending:
                return
            for f in pending:
                rem = max(0.0, deadline - time.monotonic())
                try:
                    f.result(timeout=rem)
                except BaseException:
                    pass
                if time.monotonic() >= deadline:
                    return

    def _prune_swr_cooldown(self, now: float) -> None:
        if len(self._swr_cooldown) > 512:
            self._swr_cooldown = {k: v for k, v in self._swr_cooldown.items() if v > now}
            while len(self._swr_cooldown) > 512:
                self._swr_cooldown.pop(next(iter(self._swr_cooldown)))

    def submit_revalidation(self, dedupe_key: str, fn: Any) -> bool:
        """Schedule one deduplicated background refresh if not already running or cooling down."""
        now = self.app.clock()
        with self._swr_lock:
            if self._closed or self.cfg.offline or dedupe_key in self._swr_inflight:
                return False
            until = self._swr_cooldown.get(dedupe_key, 0.0)
            if until > now:
                return False
            self._prune_swr_cooldown(now)
            self._swr_inflight.add(dedupe_key)

        def _run() -> None:
            res: Any = False
            try:
                with self.background():
                    res = fn()
            except Exception as exc:
                log.info("background revalidation %s failed: %s", dedupe_key, exc)
                res = False
            finally:
                with self._swr_lock:
                    self._swr_inflight.discard(dedupe_key)
                    if res is False:
                        now_end = self.app.clock()
                        self._prune_swr_cooldown(now_end)
                        self._swr_cooldown[dedupe_key] = now_end + self.cfg.failure_cache_ttl
                    elif res:
                        self._swr_cooldown.pop(dedupe_key, None)

        try:
            fut = self._swr_pool.submit(_run)
        except RuntimeError:
            with self._swr_lock:
                self._swr_inflight.discard(dedupe_key)
            return False
        with self._swr_lock:
            self._swr_futures.add(fut)
        fut.add_done_callback(lambda f: self._discard_swr_future(f))
        return True

    def submit_background(self, fn: Any) -> bool:
        """Submit a background refresh task managed by the SWR pool without key deduplication."""
        with self._swr_lock:
            if self._closed or self.cfg.offline:
                return False

        def _run() -> None:
            try:
                with self.background():
                    fn()
            except Exception as exc:
                log.info("background task failed: %s", exc)

        try:
            fut = self._swr_pool.submit(_run)
        except RuntimeError:
            return False
        with self._swr_lock:
            self._swr_futures.add(fut)
        fut.add_done_callback(lambda f: self._discard_swr_future(f))
        return True

    def _discard_swr_future(self, fut: Future[Any]) -> None:
        with self._swr_lock:
            self._swr_futures.discard(fut)

    def _key(self, method: str, url: str, body: bytes | None) -> str:
        h = hashlib.sha256((method + " " + url).encode() + (body or b"")).hexdigest()
        return "http:" + h

    def _lock_for(self, key: str) -> threading.Lock:
        with self._inflight_lock:
            return self._inflight.setdefault(key, threading.Lock())

    @staticmethod
    def _full_url(url: str, params: dict[str, Any] | None) -> str:
        if params:
            url = url + ("&" if "?" in url else "?") + urlencode({k: v for k, v in params.items() if v is not None})
        return url

    def _stale_window(self, ttl: int | None) -> int:
        if self.cfg.stale_ttl <= 0:
            return 0
        eff_ttl = self.cfg.cache_ttl if ttl is None else ttl
        return min(self.cfg.stale_ttl, max(0, eff_ttl))

    def is_cached(self, url: str, params: dict[str, Any] | None = None, method: str = "GET",
                  *, ttl: int | None = None) -> bool:
        """True when a GET would be answered from the cache (including fresh
        404s/failures or stale-while-revalidate positive entries)."""
        hit, is_stale = self.app.store.cache_get_with_stale(
            self._key(method, self._full_url(url, params), None), self._stale_window(ttl)
        )
        if hit is None:
            return False
        return not is_stale or hit not in (NOT_FOUND, FAILED)

    def cache_peek(self, url: str, params: dict[str, Any] | None = None, method: str = "GET",
                   *, ttl: int | None = None) -> tuple[bool, Any | None, bool]:
        """Return (is_hit, value, is_stale) without touching the network."""
        hit, is_stale = self.app.store.cache_get_with_stale(
            self._key(method, self._full_url(url, params), None), self._stale_window(ttl)
        )
        if hit is None:
            return False, None, False
        if hit in (NOT_FOUND, FAILED):
            return (False, None, False) if is_stale else (True, None, False)
        return True, hit, is_stale

    OUTAGE_FAILURE_THRESHOLD = 2
    OUTAGE_STREAK_WINDOW = 60.0

    def _set_service_cooldown_locked(self, service: str, now: float, seconds: float, kind: str) -> bool:
        """Record a service cooldown under ``_cooldown_lock``. Returns True if newly activated."""
        until = now + float(seconds)
        prev_entry = self._service_cooldown.get(service)
        prev_until, prev_kind = prev_entry if prev_entry is not None else (0.0, "")
        already_active = prev_until > now
        if until > prev_until or (already_active and kind == "auth" and prev_kind != "auth"):
            eff_kind = "auth" if (kind == "auth" or (already_active and prev_kind == "auth")) else kind
            self._service_cooldown[service] = (max(until, prev_until), eff_kind)
        self._service_outage_streak.pop(service, None)
        return not already_active

    def _notify_cooldown_tripped(self, service: str, seconds: float, reason: str, newly_active: bool) -> None:
        limiter = self.limiters.get(service)
        if limiter is not None:
            limiter.wake_all()
        if newly_active:
            detail = f" ({reason})" if reason else ""
            log.info("pausing optional %s lookups for %ds%s", service, int(round(seconds)), detail)

    def _record_optional_success(self, service: str) -> None:
        with self._cooldown_lock:
            self._service_outage_streak.pop(service, None)

    def _record_optional_failure(self, service: str, exc: UpstreamError, *, trip_on_auth_error: bool = False) -> None:
        if self.cfg.failure_cache_ttl <= 0:
            return
        now = self.app.clock()
        tripped: tuple[float, str, bool] | None = None
        with self._cooldown_lock:
            if trip_on_auth_error and exc.status in (401, 403):
                secs = float(self.cfg.failure_cache_ttl)
                newly_active = self._set_service_cooldown_locked(service, now, secs, "auth")
                tripped = (secs, f"HTTP {exc.status}", newly_active)
            elif exc.network or exc.status in (502, 503, 504):
                prev_count, prev_ts = self._service_outage_streak.get(service, (0, 0.0))
                streak = (prev_count + 1) if (prev_count and now - prev_ts <= self.OUTAGE_STREAK_WINDOW) else 1
                if streak >= self.OUTAGE_FAILURE_THRESHOLD:
                    secs = min(60.0, float(self.cfg.failure_cache_ttl))
                    newly_active = self._set_service_cooldown_locked(service, now, secs, "outage")
                    tripped = (secs, str(exc), newly_active)
                else:
                    self._service_outage_streak[service] = (streak, now)
            else:
                # Non-outage failure (e.g. 429, 500, invalid JSON) breaks a consecutive outage streak.
                self._service_outage_streak.pop(service, None)
        if tripped is not None:
            self._notify_cooldown_tripped(service, tripped[0], tripped[1], tripped[2])

    def _revalidate_http(self, key: str, service: str, method: str, url: str, body: bytes | None,
                         headers: dict[str, str], retries: int, timeout: float, ttl: int,
                         *, optional: bool = False, trip_on_auth_error: bool = False,
                         parse: Callable[[bytes], Any] | None = None, follow_redirects: bool = True) -> bool | None:
        with self._lock_for(key):
            # Another thread may already have refreshed this key.
            if self.app.store.cache_get(key) is not None:
                return True
            if optional and self.service_in_cooldown(service):
                return None  # skipped due to cooldown: do not install a long per-key SWR backoff
            try:
                value = self._fetch(
                    service, method, url, body, headers, retries, timeout, inflight_key=key, optional=optional,
                    parse=parse, follow_redirects=follow_redirects,
                )
            except UpstreamError as exc:
                log.info("SWR refresh for %s failed: %s", service, exc)
                if optional:
                    self._record_optional_failure(service, exc, trip_on_auth_error=trip_on_auth_error)
                # Keep the existing stale positive entry intact rather than overwriting with FAILED.
                return False
            if value is _FETCH_CANCELLED:
                return None
            if optional:
                self._record_optional_success(service)
            if value is None:
                self.app.store.cache_put(key, NOT_FOUND, min(ttl, self.cfg.negative_cache_ttl))
            else:
                self.app.store.cache_put(key, value, ttl)
            return True

    def service_cooldown_kind(self, service: str) -> str | None:
        """Return 'auth' or 'outage' while optional lookups to ``service`` are paused, else None."""
        now = self.app.clock()
        with self._cooldown_lock:
            entry = self._service_cooldown.get(service)
            if entry is not None:
                until, kind = entry
                if until > now:
                    return kind
                self._service_cooldown.pop(service, None)
            return None

    def service_in_cooldown(self, service: str) -> bool:
        """True while optional lookups to ``service`` are paused after an outage or auth failure."""
        return self.service_cooldown_kind(service) is not None

    def trip_service_cooldown(self, service: str, seconds: float, reason: str = "", *, kind: str = "outage") -> None:
        """Pause optional network requests to ``service`` for ``seconds``."""
        if seconds <= 0:
            return
        now = self.app.clock()
        with self._cooldown_lock:
            newly_active = self._set_service_cooldown_locked(service, now, seconds, kind)
        self._notify_cooldown_tripped(service, seconds, reason, newly_active)

    def get_json(self, service: str, url: str, params: dict[str, Any] | None = None, *, ttl: int | None = None,
                 method: str = "GET", json_body: Any = None, headers: dict[str, str] | None = None,
                 cache: bool = True, cache_only: bool = False, retries: int = 2,
                 optional: bool = False, trip_on_auth_error: bool = False,
                 cooldown_default: Any = None, error_default: Any = None,
                 parse: Callable[[bytes], Any] | None = None, follow_redirects: bool = True,
                 max_wait: float | None = None) -> Any | None:
        """Fetch JSON. Returns None for 404/empty (negatively cached).

        ``parse`` replaces JSON decoding (for HTML pages): it turns the body
        into the value to cache, None meaning "nothing here"; anything it
        raises counts as a failed fetch. With ``follow_redirects=False`` a
        redirect counts as "nothing here".

        ``max_wait`` skips the fetch, returning ``cooldown_default`` (raising
        UpstreamError unless ``optional``) and caching nothing, when the service's
        rate limiter would hold it longer than that many seconds. It does not
        bound waiting for another caller's in-flight fetch of the same URL.

        ``optional`` marks enrichment data (popularity, images, wikis): it uses
        a short timeout, and a failure is cached briefly and reported as
        ``error_default`` (None by default) so one slow service cannot stall
        every request. Consecutive network/gateway outages (and auth errors when
        ``trip_on_auth_error=True``) also trip a service-level cooldown so
        subsequent optional calls degrade immediately (returning
        ``cooldown_default``) while still serving cached entries.
        """
        url = self._full_url(url, params)
        body = json.dumps(json_body, separators=(",", ":")).encode() if json_body is not None else None
        ttl = self.cfg.cache_ttl if ttl is None else ttl
        key = self._key(method, url, body)
        store = self.app.store
        if cache:
            hit, is_stale = store.cache_get_with_stale(key, self._stale_window(ttl))
            if hit is not None:
                if hit == NOT_FOUND:
                    if not is_stale:
                        return None
                elif hit == FAILED:
                    if not is_stale:
                        return error_default
                else:
                    if is_stale and not cache_only and not self.cfg.offline and not (
                        optional and self.service_in_cooldown(service)
                    ):
                        req_timeout = min(self.cfg.timeout, self.cfg.optional_timeout) if optional else self.cfg.timeout
                        req_headers = dict(headers) if headers else {}
                        req_retries = 0 if optional else retries
                        self.submit_revalidation(
                            key,
                            lambda: self._revalidate_http(
                                key, service, method, url, body, req_headers, req_retries, req_timeout, ttl,
                                optional=optional, trip_on_auth_error=trip_on_auth_error,
                                parse=parse, follow_redirects=follow_redirects,
                            ),
                        )
                    return hit
        if cache_only:
            return None
        if self.cfg.offline:
            raise UpstreamError(service, "offline mode")
        if optional and self.service_in_cooldown(service):
            return cooldown_default
        prio = self._current_priority()
        if prio == 0:
            with self._inflight_lock:
                self._inflight_fg[key] = self._inflight_fg.get(key, 0) + 1
                waiting = self._inflight_wait.get(key)
            if waiting is not None:
                waiting[0].promote(waiting[1], priority=0)
        try:
            with self._lock_for(key):  # collapse concurrent identical fetches
                if cache:
                    hit = store.cache_get(key)
                    if hit is not None:
                        if hit == NOT_FOUND:
                            return None
                        if hit == FAILED:
                            return error_default
                        return hit
                if optional and self.service_in_cooldown(service):
                    return cooldown_default
                timeout = min(self.cfg.timeout, self.cfg.optional_timeout) if optional else self.cfg.timeout
                try:
                    value = self._fetch(
                        service, method, url, body, headers or {}, 0 if optional else retries,
                        timeout, inflight_key=key, optional=optional, parse=parse,
                        follow_redirects=follow_redirects, max_wait=max_wait,
                    )
                except UpstreamError as exc:
                    if not optional:
                        raise
                    log.info("optional %s data unavailable: %s", service, exc)
                    if cache:
                        store.cache_put(key, FAILED, self.cfg.failure_cache_ttl)
                    self._record_optional_failure(service, exc, trip_on_auth_error=trip_on_auth_error)
                    return error_default
                if value is _FETCH_CANCELLED:
                    if not optional:
                        raise UpstreamError(service, "busy")
                    return cooldown_default
                if optional:
                    self._record_optional_success(service)
                if cache:
                    if value is None:
                        store.cache_put(key, NOT_FOUND, min(ttl, self.cfg.negative_cache_ttl))
                    else:
                        store.cache_put(key, value, ttl)
                return value
        finally:
            if prio == 0:
                with self._inflight_lock:
                    rem = self._inflight_fg.get(key, 0) - 1
                    if rem <= 0:
                        self._inflight_fg.pop(key, None)
                    else:
                        self._inflight_fg[key] = rem

    def _fetch(self, service: str, method: str, url: str, body: bytes | None, extra: dict[str, str],
               retries: int, timeout: float, *, inflight_key: str | None = None,
               optional: bool = False, parse: Callable[[bytes], Any] | None = None,
               follow_redirects: bool = True, max_wait: float | None = None) -> Any | None:
        limiter = self.limiters.get(service)
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        headers.update(extra)
        attempt = 0
        cancel_check = (lambda: self.service_in_cooldown(service)) if optional else None
        while True:
            if cancel_check is not None and cancel_check():
                return _FETCH_CANCELLED
            if limiter:
                eff_prio = self._current_priority()

                def _register(ticket: list[Any]) -> None:
                    if inflight_key is not None:
                        with self._inflight_lock:
                            self._inflight_wait[inflight_key] = (limiter, ticket)
                            if self._inflight_fg.get(inflight_key, 0) > 0 and ticket[0] > 0:
                                ticket[0] = 0
                                heapq.heapify(limiter._waiters)

                try:
                    granted = limiter.wait(
                        priority=eff_prio,
                        on_ticket=_register if inflight_key else None,
                        cancel_check=cancel_check,
                        max_wait=max_wait,
                    )
                finally:
                    if inflight_key is not None:
                        with self._inflight_lock:
                            self._inflight_wait.pop(inflight_key, None)
                if granted is None:
                    if max_wait is not None and not (cancel_check is not None and cancel_check()):
                        log.info("skipping %s lookup: rate limit would hold it over %.1fs", service, max_wait)
                    return _FETCH_CANCELLED
                if cancel_check is not None and cancel_check():
                    limiter.reclaim(granted)
                    return _FETCH_CANCELLED
            try:
                status, rheaders, data = self.transport.request(method, url, headers, body, timeout,
                                                                follow_redirects=follow_redirects)
            except ValueError as exc:
                # A URL http.client cannot send (non-ASCII, say): a failed
                # lookup, not a crash of the API call that wanted it.
                raise UpstreamError(service, f"unsendable request: {exc}") from None
            if limiter and status not in (429, 503):
                limiter.observe(rheaders)
            if status in (429, 503) and attempt >= retries and limiter:
                # Out of retries (always, for optional data): still slow down,
                # so the next request to this service does not hit the limit too.
                limiter.penalize(_retry_after(rheaders, default=2.0 * (attempt + 1)))
            if status in (429, 503) and attempt < retries:
                attempt += 1
                retry_after = _retry_after(rheaders, default=2.0 * attempt)
                log.info("%s throttled (HTTP %d); backing off %.1fs", service, status, retry_after)
                if limiter:
                    limiter.penalize(retry_after)
                else:
                    self.app.sleep(retry_after)
                continue
            if status == 404 or status == 204 or (not follow_redirects and status in _REDIRECT_STATUSES):
                return None
            if status >= 400:
                raise UpstreamError(service, f"HTTP {status}", status,
                                    retry_after=_genius_quota_reset(rheaders) if service == "genius" else None)
            if not data.strip():
                return None
            if parse is None:
                try:
                    value = json.loads(data)
                except ValueError:
                    raise UpstreamError(service, "invalid JSON") from None
                return value
            try:
                value = parse(data)
            except Exception as exc:  # a custom parser's bug must not escape an optional lookup
                raise UpstreamError(service, f"unparseable response: {exc!r}") from None
            return value


def _genius_quota_reset(headers: dict[str, str]) -> float | None:
    """Seconds until a used-up daily quota is renewed. (Other services send a clock time here.)"""
    lowered = {k.lower(): v for k, v in headers.items()}
    try:
        if float(lowered["x-ratelimit-remaining"]) <= 0:
            return min(max(1.0, float(lowered["x-ratelimit-reset"])), 86400.0)
    except (KeyError, ValueError):
        pass
    return None


def _retry_after(headers: dict[str, str], default: float) -> float:
    lowered = {k.lower(): v for k, v in headers.items()}
    for name in ("retry-after", "x-ratelimit-reset-in"):
        raw = lowered.get(name)
        if raw:
            try:
                return max(0.0, min(float(raw), 60.0))
            except ValueError:
                pass
    return default
