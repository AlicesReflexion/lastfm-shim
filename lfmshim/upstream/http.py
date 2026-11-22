"""Polite upstream HTTP: User-Agent, per-service rate limits, retries, and a
persistent response cache (including negative caching of 404s)."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import logging
import select
import ssl
import threading
import time
import urllib.error
import urllib.request
import zlib
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit

from .. import __version__
from ..errors import UpstreamError

log = logging.getLogger("lfmshim.upstream")

NOT_FOUND = {"__lfmshim_not_found__": True}
FAILED = {"__lfmshim_failed__": True}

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

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()) if exc.headers else {}, exc.read() or b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise UpstreamError(url.split("/")[2], f"network error: {getattr(exc, 'reason', exc)}") from None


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
            raise UpstreamError(host, "network error: timed out")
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
                raise UpstreamError(host, f"network error: {read_exc}") from None
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise UpstreamError(host, f"network error: {getattr(exc, 'reason', exc)}") from None

    def _send_once(self, key: tuple[str, str, int], method: str, target: str,
                   headers: dict[str, str], body: bytes | None, deadline: float
                   ) -> tuple[int, dict[str, str], bytes]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UpstreamError(key[1], "network error: timed out")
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
                raise UpstreamError(key[1], f"network error: {exc}") from None
            except (http.client.HTTPException, TimeoutError, OSError) as exc:
                self._safe_close(conn)
                raise UpstreamError(key[1], f"network error: {exc}") from None

            if will_close:
                self._safe_close(conn)
            else:
                self._checkin(key, conn)
            return status, rheaders, data
        raise UpstreamError(key[1], "network error: connection closed")

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float):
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
                raise UpstreamError(host, "network error: timed out")
            key = (scheme, host, port)
            if self._has_proxy(scheme, host, port):
                status, rheaders, data = self._send_via_proxy(cur_method, cur_url, cur_headers, cur_body,
                                                              deadline, host)
            else:
                status, rheaders, data = self._send_once(key, cur_method, target, cur_headers, cur_body, deadline)

            if status in _REDIRECT_STATUSES:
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
                        raise UpstreamError(host, "network error: timed out following redirects")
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


class RateLimiter:
    """Minimum interval between requests to one service (thread-safe)."""

    def __init__(self, per_second: float, clock, sleep):
        self.interval = 1.0 / per_second if per_second > 0 else 0.0
        self.clock, self.sleep = clock, sleep
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        if not self.interval:
            return
        with self._lock:
            now = self.clock()
            delay = self._next - now
            if delay > 0:
                self.sleep(delay)
                now = self.clock()
            self._next = max(now, self._next) + self.interval

    def penalize(self, seconds: float) -> None:
        with self._lock:
            self._next = max(self._next, self.clock() + seconds)


class HttpClient:
    # Requests/second per service host. MusicBrainz: 1/s average per IP.
    # TheAudioDB free key: 30/min. ListenBrainz: be polite (~1/s; headers tell us more).
    # Discogs: 25/min without a token, 60/min with one (X-Discogs-Ratelimit); a
    # small margin is kept because Discogs counts over a moving 60 s window.
    DEFAULT_RATES = {"musicbrainz": 1.0, "theaudiodb": 0.5, "listenbrainz": 2.0, "labs": 1.0,
                     "coverart": 5.0, "wikipedia": 5.0, "wikidata": 5.0, "discogs": 24 / 60}
    DISCOGS_TOKEN_RATE = 58 / 60

    def __init__(self, app: Any):
        self.app = app
        cfg = app.config.upstream
        self.cfg = cfg
        self.transport = app.transport or PooledHttpTransport()
        contact = cfg.contact or "no contact configured"
        self.user_agent = f"lfmshim/{__version__} ( {contact} )"
        rates = dict(self.DEFAULT_RATES)
        rates["musicbrainz"] = cfg.musicbrainz_rate
        if cfg.discogs_rate > 0:
            rates["discogs"] = cfg.discogs_rate
        elif cfg.resolved_discogs_token():
            rates["discogs"] = self.DISCOGS_TOKEN_RATE
        self.limiters = {k: RateLimiter(v, app.clock, app.sleep) for k, v in rates.items()}
        self._inflight: dict[str, threading.Lock] = {}
        self._inflight_lock = threading.Lock()

    def close(self) -> None:
        if hasattr(self.transport, "close"):
            self.transport.close()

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

    def is_cached(self, url: str, params: dict[str, Any] | None = None, method: str = "GET") -> bool:
        """True when a GET would be answered from the cache (including cached
        404s and failures), i.e. without any network request."""
        return self.app.store.cache_get(self._key(method, self._full_url(url, params), None)) is not None

    def cache_peek(self, url: str, params: dict[str, Any] | None = None, method: str = "GET"
                   ) -> tuple[bool, Any | None]:
        """Return (is_hit, value) without touching the network; cached 404/failure is (True, None)."""
        hit = self.app.store.cache_get(self._key(method, self._full_url(url, params), None))
        if hit is None:
            return False, None
        return True, (None if hit in (NOT_FOUND, FAILED) else hit)

    def get_json(self, service: str, url: str, params: dict[str, Any] | None = None, *, ttl: int | None = None,
                 method: str = "GET", json_body: Any = None, headers: dict[str, str] | None = None,
                 cache: bool = True, cache_only: bool = False, retries: int = 2,
                 optional: bool = False) -> Any | None:
        """Fetch JSON. Returns None for 404/empty (negatively cached).

        ``optional`` marks enrichment data (popularity, images, wikis): it uses
        a short timeout, and a failure is cached briefly and reported as None so
        one slow service cannot stall every request.
        """
        url = self._full_url(url, params)
        body = json.dumps(json_body, separators=(",", ":")).encode() if json_body is not None else None
        ttl = self.cfg.cache_ttl if ttl is None else ttl
        key = self._key(method, url, body)
        store = self.app.store
        if cache:
            hit = store.cache_get(key)
            if hit is not None:
                return None if hit in (NOT_FOUND, FAILED) else hit
        if cache_only:
            return None
        if self.cfg.offline:
            raise UpstreamError(service, "offline mode")
        with self._lock_for(key):  # collapse concurrent identical fetches
            if cache:
                hit = store.cache_get(key)
                if hit is not None:
                    return None if hit in (NOT_FOUND, FAILED) else hit
            timeout = min(self.cfg.timeout, self.cfg.optional_timeout) if optional else self.cfg.timeout
            try:
                value = self._fetch(service, method, url, body, headers or {}, 0 if optional else retries,
                                    timeout)
            except UpstreamError as exc:
                if not optional:
                    raise
                log.info("optional %s data unavailable: %s", service, exc)
                if cache:
                    store.cache_put(key, FAILED, self.cfg.failure_cache_ttl)
                return None
            if cache:
                if value is None:
                    store.cache_put(key, NOT_FOUND, min(ttl, self.cfg.negative_cache_ttl))
                else:
                    store.cache_put(key, value, ttl)
            return value

    def _fetch(self, service: str, method: str, url: str, body: bytes | None, extra: dict[str, str],
               retries: int, timeout: float) -> Any | None:
        limiter = self.limiters.get(service)
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        headers.update(extra)
        attempt = 0
        while True:
            if limiter:
                limiter.wait()
            status, rheaders, data = self.transport.request(method, url, headers, body, timeout)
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
            if status == 404 or status == 204:
                return None
            if status >= 400:
                raise UpstreamError(service, f"HTTP {status}", status)
            if not data.strip():
                return None
            try:
                value = json.loads(data)
            except ValueError:
                raise UpstreamError(service, "invalid JSON") from None
            return value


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
