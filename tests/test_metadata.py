import json
import threading
import unittest
from urllib.parse import unquote
import xml.etree.ElementTree as ET

from lfmshim.errors import UpstreamError
from lfmshim.metadata import base_title, choice_key, loose, norm

from . import fixtures as F
from .helpers import FakeClock, FakeTransport, call, make_app


class HttpClientTests(unittest.TestCase):
    def test_rate_limit_user_agent_and_cache(self):
        clock = FakeClock()
        t = FakeTransport().add_json(f"{F.MB}/artist/{F.CHER}", F.cher_artist())
        t.add_json(f"{F.MB}/artist/{F.NIRVANA_US}", F.nirvana(F.NIRVANA_US, ""))
        app = make_app(t, clock)
        app.mb.artist(F.CHER)
        app.mb.artist(F.NIRVANA_US)
        app.mb.artist(F.CHER)  # cached
        self.assertEqual(len(t.calls), 2)
        self.assertEqual(len(clock.slept), 1)  # second MB request was paced (0.9 req/s)
        self.assertAlmostEqual(clock.slept[0], 1 / 0.9, places=4)
        ua = t.calls[0][2]["User-Agent"]
        self.assertIn("lfmshim/", ua)
        self.assertIn("tests@example.invalid", ua)

    def test_503_retry_after_then_success(self):
        clock = FakeClock()
        seq = iter([(503, b"", {"Retry-After": "3"}), (200, {"id": F.CHER, "name": "Cher"})])
        t = FakeTransport().add(f"{F.MB}/artist/{F.CHER}", lambda *a: next(seq))
        app = make_app(t, clock)
        self.assertEqual(app.mb.artist(F.CHER)["name"], "Cher")
        self.assertEqual(sum(clock.slept), 3.0)

    def test_404_negative_cache_and_5xx_error(self):
        t = FakeTransport().add_json(f"{F.MB}/artist/{F.CHER}", {"error": "Not Found"}, status=404)
        app = make_app(t)
        self.assertIsNone(app.mb.artist(F.CHER))
        self.assertIsNone(app.mb.artist(F.CHER))
        self.assertEqual(len(t.calls), 1)
        t2 = FakeTransport().add_json(f"{F.MB}/artist/{F.CHER}", {}, status=500)
        with self.assertRaises(UpstreamError):
            make_app(t2).mb.artist(F.CHER)

    def test_optional_failure_is_cached_and_degrades(self):
        calls = []

        def boom(*a):
            calls.append(a)
            raise UpstreamError("api.listenbrainz.org", "network error: timed out")

        t = FakeTransport().add(f"{F.LB}/1/popularity/artist", boom, method="POST")
        app = make_app(t)
        self.assertEqual(app.lb.artist_popularity([F.CHER], 100), {})
        self.assertEqual(app.lb.artist_popularity([F.CHER], 100), {})
        self.assertEqual(len(calls), 1)  # failure cached: no stall on every request
        self.assertEqual(t.timeouts, [3.0])  # short timeout for optional data

    def test_offline_mode(self):
        app = make_app(upstream={"offline": True})
        with self.assertRaises(UpstreamError):
            app.mb.artist(F.CHER)

    def test_foreground_priority_preempts_background_waiters(self):
        import time
        from lfmshim.upstream.http import RateLimiter

        # 5 req/s (0.2s spacing), burst=1 using real monotonic clock + time.sleep.
        limiter = RateLimiter(5.0, time.monotonic, time.sleep, burst=1)
        limiter.wait(priority=0)  # consume the single token so waiters must queue

        order: list[str] = []
        fg_done = threading.Event()

        def bg_worker():
            limiter.wait(priority=1)
            order.append("bg")

        def fg_worker():
            limiter.wait(priority=0)
            order.append("fg")
            fg_done.set()

        t_bg = threading.Thread(target=bg_worker)
        t_bg.start()
        # Deterministically wait until bg_worker's ticket is queued in _waiters.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with limiter._cond:
                if any(w[0] == 1 for w in limiter._waiters):
                    break
            time.sleep(0.005)
        with limiter._cond:
            self.assertTrue(any(w[0] == 1 for w in limiter._waiters))
        t_fg = threading.Thread(target=fg_worker)
        t_fg.start()
        t_fg.join(timeout=3.0)
        t_bg.join(timeout=3.0)
        self.assertTrue(fg_done.is_set())
        self.assertFalse(t_bg.is_alive())
        self.assertEqual(order, ["fg", "bg"])

    def test_foreground_promotes_inflight_background_fetch_in_http_client(self):
        import time
        from lfmshim.app import App
        from lfmshim.store import Store
        from .helpers import make_config

        order: list[str] = []
        t = FakeTransport()
        t.add(f"{F.MB}/artist/shared", lambda *a: (order.append("shared"), (200, {"id": "shared"}))[1])
        t.add(f"{F.MB}/artist/bg_other", lambda *a: (order.append("bg_other"), (200, {"id": "bg_other"}))[1])
        t.add_json(f"{F.MB}/artist/prime", {"id": "prime"})

        cfg = make_config(upstream={"musicbrainz_rate": 5.0})  # 0.2s spacing
        app = App(cfg, store=Store(":memory:"), transport=t, clock=time.time, sleep=time.sleep)
        try:
            # Consume initial MB token.
            app.mb.artist("prime")
            lim = app.http.limiters["musicbrainz"]

            # Queue bg_other first, then shared, both at background priority (1).
            def run_bg(mbid):
                with app.http.background():
                    app.mb.artist(mbid)

            t1 = threading.Thread(target=run_bg, args=("bg_other",))
            t1.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with lim._cond:
                    if len(lim._waiters) >= 1:
                        break
                time.sleep(0.005)
            t2 = threading.Thread(target=run_bg, args=("shared",))
            t2.start()
            while time.monotonic() < deadline:
                with lim._cond:
                    if len(lim._waiters) >= 2:
                        break
                time.sleep(0.005)
            # Foreground caller joins "shared" -> promotes it ahead of "bg_other".
            t_fg = threading.Thread(target=lambda: app.mb.artist("shared"))
            t_fg.start()
            for th in (t1, t2, t_fg):
                th.join(timeout=3.0)
                self.assertFalse(th.is_alive())
            self.assertEqual(order, ["shared", "bg_other"])
        finally:
            app.close()


class PooledHttpTransportTests(unittest.TestCase):
    def _start_server(self, handler_cls):
        from http.server import ThreadingHTTPServer

        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        srv.daemon_threads = True
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, srv.server_address[1]

    def test_reuses_keepalive_connection_and_decompresses_gzip(self):
        import gzip
        from http.server import BaseHTTPRequestHandler
        from lfmshim.upstream.http import PooledHttpTransport

        peer_ports = []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def do_GET(self):
                peer_ports.append(self.client_address[1])
                raw = json.dumps({"path": self.path}).encode()
                if self.path == "/gz":
                    payload = gzip.compress(raw)
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

        srv, port = self._start_server(H)
        tr = PooledHttpTransport()
        try:
            for path in ("/a", "/b", "/gz"):
                st, _, body = tr.request("GET", f"http://127.0.0.1:{port}{path}", {"User-Agent": "t"}, None, 5.0)
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(body), {"path": path})
            # All three requests used the exact same client TCP port (single keep-alive connection).
            self.assertEqual(len(set(peer_ports)), 1)
        finally:
            tr.close()
            srv.shutdown()
            srv.server_close()

    def test_recovers_from_server_closing_idle_connection(self):
        from http.server import BaseHTTPRequestHandler
        from lfmshim.upstream.http import PooledHttpTransport

        calls = []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def do_GET(self):
                calls.append(self.client_address[1])
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                if len(calls) == 1:
                    # Drop the socket without sending Connection: close, simulating an idle timeout.
                    self.close_connection = True

        srv, port = self._start_server(H)
        tr = PooledHttpTransport()
        try:
            st1, _, b1 = tr.request("GET", f"http://127.0.0.1:{port}/1", {}, None, 5.0)
            # Give the server a moment to close the socket so it sits stale in the pool.
            threading.Event().wait(0.05)
            st2, _, b2 = tr.request("GET", f"http://127.0.0.1:{port}/2", {}, None, 5.0)
            self.assertEqual((st1, st2), (200, 200))
            self.assertEqual((json.loads(b1), json.loads(b2)), ({"ok": True}, {"ok": True}))
            self.assertEqual(len(set(calls)), 2)
        finally:
            tr.close()
            srv.shutdown()
            srv.server_close()

    def test_redirects_and_cross_origin_auth_stripping(self):
        from http.server import BaseHTTPRequestHandler
        from lfmshim.upstream.http import PooledHttpTransport

        received_auth = []
        received_method = []

        class TargetH(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def do_GET(self):
                received_method.append("GET")
                received_auth.append(self.headers.get("Authorization"))
                body = b'{"dest":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(n)
                received_method.append("POST")
                received_auth.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv2, port2 = self._start_server(TargetH)

        class OriginH(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def do_GET(self):
                if self.path == "/loop":
                    self.send_response(302)
                    self.send_header("Location", "/loop")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{port2}/final")
                self.send_header("Content-Length", "0")
                self.end_headers()
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                self.send_response(307 if self.path == "/p307" else 302)
                self.send_header("Location", f"http://127.0.0.1:{port2}/final")
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv1, port1 = self._start_server(OriginH)
        tr = PooledHttpTransport()
        try:
            st, _, body = tr.request("GET", f"http://127.0.0.1:{port1}/go",
                                     {"Authorization": "Token secret"}, None, 5.0)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body), {"dest": True})
            self.assertIsNone(received_auth[-1])  # stripped across origin (different port)

            # 307 preserves POST + body
            st, _, body = tr.request("POST", f"http://127.0.0.1:{port1}/p307",
                                     {"Content-Type": "application/json", "Authorization": "Token s"},
                                     b'{"x":1}', 5.0)
            self.assertEqual((st, received_method[-1], json.loads(body)), (200, "POST", {"x": 1}))
            self.assertIsNone(received_auth[-1])

            # 302 converts POST -> GET
            st, _, _ = tr.request("POST", f"http://127.0.0.1:{port1}/p302", {}, b"abc", 5.0)
            self.assertEqual((st, received_method[-1]), (200, "GET"))

            # Redirect loop fails cleanly
            with self.assertRaises(UpstreamError):
                tr.request("GET", f"http://127.0.0.1:{port1}/loop", {}, None, 5.0)

            # Not following: the redirect itself comes back.
            n = len(received_method)
            st, headers, _ = tr.request("GET", f"http://127.0.0.1:{port1}/go", {}, None, 5.0,
                                        follow_redirects=False)
            self.assertEqual((st, headers.get("Location")), (307, f"http://127.0.0.1:{port2}/final"))
            self.assertEqual(len(received_method), n)
            from lfmshim.upstream.http import UrllibTransport
            st, _, _ = UrllibTransport().request("GET", f"http://127.0.0.1:{port1}/go", {}, None, 5.0,
                                                 follow_redirects=False)
            self.assertEqual((st, len(received_method)), (307, n))
        finally:
            tr.close()
            srv1.shutdown()
            srv1.server_close()
            srv2.shutdown()
            srv2.server_close()

    def test_proxy_redirect_strips_credentials_and_blocks_unsafe_schemes(self):
        from http.server import BaseHTTPRequestHandler
        from unittest import mock
        from lfmshim.upstream.http import PooledHttpTransport

        seen_auth = []
        seen_methods = []

        class TargetH(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def do_GET(self):
                seen_methods.append("GET")
                seen_auth.append(self.headers.get("Authorization"))
                body = b'{"proxied":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def do_HEAD(self):
                seen_methods.append("HEAD")
                seen_auth.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv2, port2 = self._start_server(TargetH)

        class OriginH(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def do_GET(self):
                if self.path == "/ftp":
                    self.send_response(302)
                    self.send_header("Location", "ftp://example.invalid/file")
                elif self.path == "/badport":
                    self.send_response(302)
                    self.send_header("Location", "http://example.invalid:bad/path")
                else:
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{port2}/ok")
                self.send_header("Content-Length", "0")
                self.end_headers()
            def do_HEAD(self):
                self.send_response(303)
                self.send_header("Location", f"http://127.0.0.1:{port2}/ok")
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv1, port1 = self._start_server(OriginH)
        tr = PooledHttpTransport()
        try:
            # 1) Direct origin redirects to a proxied target: Authorization must remain stripped.
            with mock.patch.object(tr, "_has_proxy", side_effect=lambda s, h, p: p == port2):
                st, _, body = tr.request("GET", f"http://127.0.0.1:{port1}/go",
                                         {"Authorization": "Token secret"}, None, 5.0)
                self.assertEqual((st, json.loads(body)), (200, {"proxied": True}))
                self.assertIsNone(seen_auth[-1])

            # 2) Proxy-originated redirect shares scheme validation and credential stripping.
            with mock.patch.object(tr, "_has_proxy", return_value=True):
                st, _, body = tr.request("GET", f"http://127.0.0.1:{port1}/go",
                                         {"Authorization": "Token secret"}, None, 5.0)
                self.assertEqual((st, json.loads(body)), (200, {"proxied": True}))
                self.assertIsNone(seen_auth[-1])
                with self.assertRaises(UpstreamError):
                    tr.request("GET", f"http://127.0.0.1:{port1}/ftp", {}, None, 5.0)

            # 3) Malformed redirect port raises UpstreamError, not ValueError.
            with self.assertRaises(UpstreamError):
                tr.request("GET", f"http://127.0.0.1:{port1}/badport", {}, None, 5.0)

            # 4) HEAD -> 303 preserves HEAD.
            st, _, body = tr.request("HEAD", f"http://127.0.0.1:{port1}/head", {}, None, 5.0)
            self.assertEqual((st, seen_methods[-1], body), (200, "HEAD", b""))
        finally:
            tr.close()
            srv1.shutdown()
            srv1.server_close()
            srv2.shutdown()
            srv2.server_close()

    def test_corrupt_gzip_and_trickle_deadline_and_port_no_proxy(self):
        import gzip
        from http.server import BaseHTTPRequestHandler
        from unittest import mock
        from lfmshim.upstream.http import PooledHttpTransport

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def do_GET(self):
                if self.path == "/truncated":
                    raw = gzip.compress(b'{"hello":"world"}')[:10]
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                elif self.path == "/corrupt":
                    raw = bytearray(gzip.compress(b'{"hello":"world"}'))
                    raw[-5] ^= 0xFF
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(bytes(raw))
                elif self.path == "/trickle":
                    self.send_response(200)
                    self.send_header("Content-Length", "10")
                    self.end_headers()
                    for _ in range(10):
                        try:
                            self.wfile.write(b"a")
                            self.wfile.flush()
                            threading.Event().wait(0.08)
                        except OSError:
                            break
                else:
                    raw = gzip.compress(b'{"ok":true}')
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

        srv, port = self._start_server(H)
        tr = PooledHttpTransport()
        try:
            st, rheaders, body = tr.request("GET", f"http://127.0.0.1:{port}/ok", {}, None, 5.0)
            self.assertEqual((st, json.loads(body)), (200, {"ok": True}))
            self.assertNotIn("content-encoding", {k.lower() for k in rheaders})

            with self.assertRaises(UpstreamError):
                tr.request("GET", f"http://127.0.0.1:{port}/truncated", {}, None, 5.0)
            with self.assertRaises(UpstreamError):
                tr.request("GET", f"http://127.0.0.1:{port}/corrupt", {}, None, 5.0)
            with self.assertRaises(UpstreamError):
                tr.request("GET", f"http://127.0.0.1:{port}/trickle", {}, None, 0.25)

            # Port-qualified NO_PROXY bypasses matching port only.
            with mock.patch("urllib.request.getproxies", return_value={"http": "http://proxy.invalid:8080"}), \
                 mock.patch.dict("os.environ", {"no_proxy": "example.com:8443"}, clear=False):
                tr_p = PooledHttpTransport()
                try:
                    self.assertFalse(tr_p._has_proxy("http", "example.com", 8443))
                    self.assertTrue(tr_p._has_proxy("http", "example.com", 8444))
                finally:
                    tr_p.close()
        finally:
            tr.close()
            srv.shutdown()
            srv.server_close()

    def test_stale_get_retry_and_post_uses_fresh_connection(self):
        from http.server import BaseHTTPRequestHandler
        from unittest import mock
        from lfmshim.upstream.http import PooledHttpTransport

        ports_seen = []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def do_GET(self):
                ports_seen.append(("GET", self.client_address[1]))
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                if len(ports_seen) == 1:
                    self.close_connection = True
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                ports_seen.append(("POST", self.client_address[1]))
                body = b'{"posted":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, port = self._start_server(H)
        tr = PooledHttpTransport()
        try:
            # Force _socket_stale to return False so the reconnect-on-RemoteDisconnected path runs.
            with mock.patch.object(tr, "_socket_stale", return_value=False):
                st1, _, _ = tr.request("GET", f"http://127.0.0.1:{port}/1", {}, None, 5.0)
                threading.Event().wait(0.05)
                st2, _, _ = tr.request("GET", f"http://127.0.0.1:{port}/2", {}, None, 5.0)
                self.assertEqual((st1, st2), (200, 200))
                self.assertNotEqual(ports_seen[0][1], ports_seen[1][1])
            # POST must use a fresh connection rather than reusing the idle GET connection.
            st3, _, _ = tr.request("POST", f"http://127.0.0.1:{port}/p", {}, b"{}", 5.0)
            self.assertEqual(st3, 200)
            self.assertNotEqual(ports_seen[1][1], ports_seen[2][1])
        finally:
            tr.close()
            srv.shutdown()
            srv.server_close()


class NormalisationTests(unittest.TestCase):
    def test_norm(self):
        self.assertEqual(norm("  Simon & Garfunkel "), "simon and garfunkel")
        self.assertEqual(norm("Don’t Stop"), norm("Don't stop"))
        self.assertEqual(loose("The Beatles"), loose("beatles"))
        self.assertEqual(base_title("Believe (Remastered 2009) [Live]"), "Believe")
        self.assertEqual(base_title("Song - 2011 Remaster"), "Song")


class ArtistTests(unittest.TestCase):
    def setUp(self):
        self.t = F.install_cher(FakeTransport())
        self.app = make_app(self.t)

    def test_get_info_json(self):
        status, body = call(self.app, "artist.getInfo", artist="cher")
        self.assertEqual(status, 200)
        a = body["artist"]
        self.assertEqual((a["name"], a["mbid"]), ("Cher", F.CHER))
        self.assertEqual(a["url"], "https://www.last.fm/music/Cher")
        self.assertEqual(len(a["image"]), 6)
        self.assertEqual(a["image"][3], {"#text": "https://r2.theaudiodb.com/cher.jpg", "size": "extralarge"})
        self.assertEqual(a["stats"], {"listeners": "900000", "playcount": "25000000"})
        self.assertEqual([s["name"] for s in a["similar"]["artist"]], ["Madonna", "Kylie Minogue"])
        self.assertEqual([t["name"] for t in a["tags"]["tag"]], ["pop", "dance-pop", "dance"])
        self.assertIn("Cher is an American singer &amp; actress.", a["bio"]["summary"])
        self.assertIn("https://en.wikipedia.org/wiki/Cher", a["bio"]["summary"])
        self.assertIn("Creative Commons", a["bio"]["content"])
        self.assertEqual(a["bio"]["published"], "01 Oct 2026, 12:00")
        # Cached: a second call makes no upstream requests.
        n = len(self.t.calls)
        call(self.app, "artist.getInfo", artist="Cher")
        self.assertEqual(len(self.t.calls), n)

    def test_get_info_xml(self):
        status, body = call(self.app, "artist.getInfo", fmt=None, artist="Cher")
        root = ET.fromstring(body)
        self.assertEqual(root.get("status"), "ok")
        self.assertEqual(len(root.findall("artist/image")), 6)
        self.assertEqual(root.findtext("artist/stats/listeners"), "900000")
        self.assertEqual(root.find("artist/image[@size='mega']").text, "https://r2.theaudiodb.com/cher.jpg")

    def test_disambiguation_by_popularity(self):
        _, body = call(self.app, "artist.getInfo", artist="Nirvana")
        self.assertEqual(body["artist"]["mbid"], F.NIRVANA_US)

    def test_mbid_lookup_and_alias_and_fuzzy(self):
        _, body = call(self.app, "artist.getInfo", mbid=F.NIRVANA_UK)
        self.assertEqual(body["artist"]["mbid"], F.NIRVANA_UK)
        _, body = call(self.app, "artist.getCorrection", artist="Cherilyn Sarkisian")
        self.assertEqual(body["corrections"]["correction"]["artist"]["name"], "Cher")
        _, body = call(self.app, "artist.getCorrection", artist="Cherr")
        self.assertEqual(body["corrections"]["correction"]["artist"]["mbid"], F.CHER)
        _, body = call(self.app, "artist.getCorrection", artist="Cher")
        self.assertEqual(body["corrections"], {})

    def test_unknown_artist_is_error6_http200(self):
        status, body = call(self.app, "artist.getInfo", artist="zzzz unknown")
        self.assertEqual((status, body["error"]), (200, 6))
        self.assertEqual(body["message"], "The artist you supplied could not be found")
        status, body = call(self.app, "artist.getInfo")
        self.assertEqual((status, body["error"]), (200, 6))

    def test_similar_and_tags(self):
        _, body = call(self.app, "artist.getSimilar", artist="Cher", limit=1)
        sim = body["similarartists"]
        self.assertEqual(sim["@attr"], {"artist": "Cher"})
        self.assertEqual(sim["artist"][0]["name"], "Madonna")
        self.assertEqual(sim["artist"][0]["match"], "1")  # not "1."
        # Cold artist.getSimilar must not fetch the full MB artist record.
        self.assertEqual(self.t.urls(f"/artist/{F.CHER}"), [])
        _, body = call(self.app, "artist.getTopTags", artist="Cher")
        self.assertEqual(body["toptags"]["tag"][0], {"count": "100", "name": "pop",
                                                     "url": "https://www.last.fm/tag/pop"})
        self.assertEqual(body["toptags"]["tag"][1]["count"], "50")

    def test_summary_endpoints_skip_full_mb_lookup(self):
        t = F.install_believe(F.install_cher(FakeTransport()))
        t.add_json(f"{F.LB}/1/popularity/top-recordings-for-artist/{F.CHER}", [
            {"recording_mbid": F.BELIEVE_REC, "recording_name": "Believe", "total_listen_count": 10,
             "total_user_count": 5}])
        t.add_json(f"{F.LB}/1/popularity/top-release-groups-for-artist/{F.CHER}", [
            {"release_group_mbid": F.BELIEVE_RG, "release_group": {"name": "Believe"}, "total_listen_count": 10}])
        t.add_json(f"{F.LABS}/similar-recordings/json", [
            {"recording_mbid": "c3f6e0b2-0000-0000-0000-000000000003", "recording_name": "The Power",
             "artist_credit_name": "Cher", "artist_credit_mbids": [F.CHER], "score": 100}])
        app = make_app(t)
        try:
            _, top_tracks = call(app, "artist.getTopTracks", artist="Cher")
            self.assertEqual(top_tracks["toptracks"]["track"][0]["name"], "Believe")
            _, top_albums = call(app, "artist.getTopAlbums", artist="Cher")
            self.assertEqual(top_albums["topalbums"]["album"][0]["name"], "Believe")
            _, corr = call(app, "artist.getCorrection", artist="Cherr")
            self.assertEqual(corr["corrections"]["correction"]["artist"]["name"], "Cher")
            self.assertEqual(t.urls(f"/artist/{F.CHER}"), [])

            _, trk_sim = call(app, "track.getSimilar", artist="Cher", track="Believe")
            self.assertEqual(trk_sim["similartracks"]["track"][0]["name"], "The Power")
            _, trk_corr = call(app, "track.getCorrection", artist="cher", track="believe")
            self.assertEqual(trk_corr["corrections"]["correction"]["track"]["name"], "Believe")
            self.assertEqual(t.urls(f"/recording/{F.BELIEVE_REC}"), [])
        finally:
            app.close()

    def test_summary_honors_cached_404_and_cached_canonical_redirect(self):
        old_id = "00000000-0000-0000-0000-0000000000a9"
        old_rec = "00000000-0000-0000-0000-0000000000c9"
        t = F.install_believe(F.install_cher(FakeTransport()))
        # Case 1: full artist lookup cached a 404 -> summary must not return a stale hit.
        t.add_json(f"{F.MB}/artist/{F.CHER}", {}, status=404)
        t.add_json(f"{F.MB}/recording/{F.BELIEVE_REC}", {}, status=404)
        app = make_app(t)
        try:
            self.assertIsNone(app.mb.artist(F.CHER))
            self.assertIsNone(app.mb.recording(F.BELIEVE_REC))
            self.assertIsNone(app.resolver.artist_summary(name="Cher"))
            self.assertIsNone(app.resolver.track_summary(artist="Cher", track="Believe"))
        finally:
            app.close()

        # Case 2: full lookup already cached a canonical redirect for old_id -> summary must return canonical ID.
        t2 = F.install_believe(F.install_cher(FakeTransport()))
        rec_canon = json.loads(t2.request("GET", f"{F.MB}/recording/{F.BELIEVE_REC}", {}, None, 1)[2])
        t2.add_json(f"{F.MB}/artist", {"count": 1, "artists": [{"id": old_id, "name": "Old Cher", "score": 100}]})
        t2.add_json(f"{F.MB}/artist/{old_id}", F.cher_artist())
        t2.add_json(f"{F.MB}/recording", {"count": 1, "recordings": [
            {"id": old_rec, "title": "Believe", "score": 100,
             "artist-credit": [{"name": "Cher", "artist": {"id": F.CHER, "name": "Cher"}}]}]})
        t2.add_json(f"{F.MB}/recording/{old_rec}", rec_canon)
        app2 = make_app(t2)
        try:
            app2.mb.artist(old_id)
            app2.mb.recording(old_rec)
            self.assertEqual(app2.resolver.artist_summary(name="Old Cher"), {"id": F.CHER, "name": "Cher"})
            self.assertEqual(app2.resolver.track_summary(artist="Cher", track="Believe")["id"], F.BELIEVE_REC)
            # Invalid/missing MBID falls back to name.
            missing = "00000000-0000-0000-0000-000000000404"
            t2.add_json(f"{F.MB}/artist/{missing}", {}, status=404)
            self.assertEqual(app2.resolver.artist_summary(name="Old Cher", mbid=missing)["id"], F.CHER)
        finally:
            app2.close()

    def test_search_opensearch_xml_parses(self):
        _, body = call(self.app, "artist.search", artist="Cher", limit=2)
        res = body["results"]
        self.assertEqual(res["opensearch:totalResults"], "2")
        self.assertEqual(res["artistmatches"]["artist"][0]["listeners"], "900000")
        _, xml = call(self.app, "artist.search", fmt=None, artist="Cher", limit=2)
        root = ET.fromstring(xml)  # namespace is declared, unlike live Last.fm
        ns = {"opensearch": "http://a9.com/-/spec/opensearch/1.1/"}
        self.assertEqual(root.findtext("results/opensearch:totalResults", namespaces=ns), "2")

    def test_upstream_failure_is_reported(self):
        t = FakeTransport().add_json(f"{F.MB}/artist", {}, status=500)
        app = make_app(t)
        _, body = call(app, "artist.getInfo", artist="Cher")
        self.assertEqual(body["error"], 16)

    def test_artist_get_info_parallelises_upstream_calls(self):
        # Barrier of 4 proves mb.artist, LB popularity, TheAudioDB, and Labs similar
        # all execute concurrently right after search_artists resolves the MBID.
        t = F.install_cher(FakeTransport())
        stage1 = threading.Barrier(4, timeout=3.0)
        stage2 = threading.Barrier(2, timeout=3.0)

        def wrap(orig_data, barrier):
            def handler(m, u, h, b):
                barrier.wait()
                return 200, orig_data
            return handler

        t.add(f"{F.MB}/artist/{F.CHER}", wrap(F.cher_artist(), stage1))
        t.add(f"{F.LB}/1/popularity/artist",
              wrap([{"artist_mbid": F.CHER, "total_user_count": 900000, "total_listen_count": 25000000}], stage1),
              method="POST")
        t.add(f"{F.TADB}/artist-mb.php",
              wrap({"artists": [{"strArtist": "Cher", "strArtistThumb": "https://r2.theaudiodb.com/cher.jpg"}]}, stage1))
        t.add(f"{F.LABS}/similar-artists/json",
              wrap([{"artist_mbid": "11111111-0000-0000-0000-000000000001", "name": "Madonna", "score": 800}], stage1))
        # Stage 2: tag_sources (MB artist_albums) and wiki (Wikidata) also run in parallel.
        t.add(f"{F.MB}/release-group?type=album", wrap({"release-group-count": 0, "release-groups": []}, stage2))
        t.add("https://www.wikidata.org/w/api.php?action=wbgetentities&ids=Q12003",
              wrap({"entities": {"Q12003": {"sitelinks": {"enwiki": {"title": "Cher"}}}}}, stage2))

        app = make_app(t)
        try:
            status, body = call(app, "artist.getInfo", artist="Cher")
            self.assertEqual(status, 200)
            self.assertEqual(body["artist"]["name"], "Cher")
            self.assertEqual(body["artist"]["stats"]["listeners"], "900000")
            self.assertIn("Cher is an American singer", body["artist"]["bio"]["summary"])
        finally:
            app.close()

    def test_album_and_track_get_info_parallelise_upstream_calls(self):
        t = F.install_believe(F.install_cher(FakeTransport()))
        alb_barrier = threading.Barrier(3, timeout=3.0)
        rg_orig = json.loads(t.request("GET", f"{F.MB}/release-group/{F.BELIEVE_RG}", {}, None, 1)[2])
        caa_orig = json.loads(t.request("GET", f"{F.CAA}/release-group/{F.BELIEVE_RG}", {}, None, 1)[2])
        t.calls.clear()

        def gated(data, barrier):
            def handler(m, u, h, b):
                barrier.wait()
                return 200, data
            return handler

        t.add(f"{F.MB}/release-group/{F.BELIEVE_RG}", gated(rg_orig, alb_barrier))
        t.add(f"{F.LB}/1/popularity/release-group",
              gated([{"release_group_mbid": F.BELIEVE_RG, "total_user_count": 7000, "total_listen_count": 99000}],
                    alb_barrier),
              method="POST")
        t.add(f"{F.CAA}/release-group/{F.BELIEVE_RG}", gated(caa_orig, alb_barrier))

        trk_barrier = threading.Barrier(2, timeout=3.0)
        rec_orig = json.loads(t.request("GET", f"{F.MB}/recording/{F.BELIEVE_REC}", {}, None, 1)[2])
        t.calls.clear()
        t.add(f"{F.MB}/recording/{F.BELIEVE_REC}", gated(rec_orig, trk_barrier))

        def rec_pop(m, u, h, b):
            ids = json.loads(b)["recording_mbids"]
            if ids == [F.BELIEVE_REC]:
                trk_barrier.wait()
            counts = {F.BELIEVE_REC: (500000, 3000000), F.BELIEVE_REC_LIVE: (100, 300)}
            return 200, [{"recording_mbid": x, "total_user_count": counts.get(x, (0, 0))[0],
                          "total_listen_count": counts.get(x, (0, 0))[1]} for x in ids]

        t.add(f"{F.LB}/1/popularity/recording", rec_pop, method="POST")

        app = make_app(t)
        try:
            astatus, abody = call(app, "album.getInfo", artist="Cher", album="Believe")
            self.assertEqual(astatus, 200)
            self.assertEqual(abody["album"]["listeners"], "7000")
            self.assertEqual(abody["album"]["image"][0]["#text"], "https://coverartarchive.org/release/x/1-250.jpg")
            # Pre-seed the track choice so _search_track doesn't pre-populate per-MBID popularity;
            # mb.recording and LB popularity then run concurrently via trk_barrier.
            app.store.cache_put("resolve:" + choice_key("track", "Cher", "Believe"), F.BELIEVE_REC, 3600)
            tstatus, tbody = call(app, "track.getInfo", artist="Cher", track="Believe")
            self.assertEqual(tstatus, 200)
            self.assertEqual(tbody["track"]["listeners"], "500000")
        finally:
            app.close()

    def test_album_get_info_parallelises_stage2_with_release_lookup(self):
        def build_transport():
            t = F.install_believe(F.install_cher(FakeTransport()))
            rg_orig = json.loads(t.request("GET", f"{F.MB}/release-group/{F.BELIEVE_RG}", {}, None, 1)[2])
            rel_orig = json.loads(t.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
            rg_with_links = dict(rg_orig, relations=[
                {"type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q792341"}},
                {"type": "discogs", "url": {"resource": "https://www.discogs.com/master/69294"}},
            ])
            t.add_json(f"{F.MB}/release-group/{F.BELIEVE_RG}", rg_with_links)
            t.add_json("https://en.wikipedia.org/api/rest_v1/page/summary/Believe_%28Cher_album%29",
                       {"title": "Believe (Cher album)", "extract": "Believe is Cher's album.", "timestamp": ""})
            t.calls.clear()
            return t, rg_with_links, rel_orig

        def gated(data, barrier):
            def handler(m, u, h, b):
                barrier.wait()
                return 200, data
            return handler

        # Stage 2 (artist+album): MB release, Wikidata, and Discogs master overlap concurrently.
        t, _, rel_orig = build_transport()
        stage2 = threading.Barrier(3, timeout=3.0)
        t.add(f"{F.MB}/release/{F.BELIEVE_REL}", gated(rel_orig, stage2))
        t.add("https://www.wikidata.org/w/api.php?action=wbgetentities&ids=Q792341",
              gated({"entities": {"Q792341": {"sitelinks": {"enwiki": {"title": "Believe (Cher album)"}}}}}, stage2))
        t.add("https://api.discogs.com/masters/69294",
              gated({"id": 69294, "styles": ["Euro House"], "genres": ["Electronic"]}, stage2))
        app = make_app(t)
        try:
            status, body = call(app, "album.getInfo", artist="Cher", album="Believe")
            self.assertEqual(status, 200)
            self.assertEqual(body["album"]["tags"]["tag"][0]["name"], "euro house")
            self.assertIn("Believe is Cher's album", body["album"]["wiki"]["summary"])
        finally:
            app.close()

        # Discogs disabled: TheAudioDB album lookup overlaps with MB release and Wikidata.
        t2, _, rel_orig2 = build_transport()
        stage2_tadb = threading.Barrier(3, timeout=3.0)
        t2.add(f"{F.MB}/release/{F.BELIEVE_REL}", gated(rel_orig2, stage2_tadb))
        t2.add("https://www.wikidata.org/w/api.php?action=wbgetentities&ids=Q792341",
               gated({"entities": {"Q792341": {"sitelinks": {"enwiki": {"title": "Believe (Cher album)"}}}}},
                     stage2_tadb))
        t2.add(f"{F.TADB}/album-mb.php", gated({"album": [{"idAlbum": "2109615", "strGenre": "Dance"}]}, stage2_tadb))
        app2 = make_app(t2, upstream={"discogs_enabled": False})
        try:
            status, body = call(app2, "album.getInfo", artist="Cher", album="Believe")
            self.assertEqual(status, 200)
            self.assertEqual(body["album"]["tags"]["tag"][0]["name"], "dance")
        finally:
            app2.close()

        # Explicit release MBID: MB release-group overlaps with LB popularity and CAA cover.
        t3, rg_links3, _ = build_transport()
        caa_orig = json.loads(t3.request("GET", f"{F.CAA}/release-group/{F.BELIEVE_RG}", {}, None, 1)[2])
        t3.calls.clear()
        rel_mbid_barrier = threading.Barrier(3, timeout=3.0)
        t3.add(f"{F.MB}/release-group/{F.BELIEVE_RG}", gated(rg_links3, rel_mbid_barrier))
        t3.add(f"{F.LB}/1/popularity/release-group",
               gated([{"release_group_mbid": F.BELIEVE_RG, "total_user_count": 7000, "total_listen_count": 99000}],
                     rel_mbid_barrier),
               method="POST")
        t3.add(f"{F.CAA}/release-group/{F.BELIEVE_RG}", gated(caa_orig, rel_mbid_barrier))
        t3.add_json("https://www.wikidata.org/w/api.php?action=wbgetentities&ids=Q792341",
                    {"entities": {"Q792341": {"sitelinks": {"enwiki": {"title": "Believe (Cher album)"}}}}})
        t3.add_json("https://api.discogs.com/masters/69294",
                    {"id": 69294, "styles": ["Euro House"], "genres": ["Electronic"]})
        app3 = make_app(t3)
        try:
            status, body = call(app3, "album.getInfo", mbid=F.BELIEVE_REL)
            self.assertEqual(status, 200)
            self.assertEqual(body["album"]["listeners"], "7000")
            self.assertEqual(body["album"]["tags"]["tag"][0]["name"], "euro house")
        finally:
            app3.close()

        # Cold release-group MBID: MB release overlaps with LB popularity, Wikidata, and Discogs master.
        t4, _, rel_orig4 = build_transport()
        t4.add_json(f"{F.MB}/release/{F.BELIEVE_RG}", {}, status=404)
        rg_mbid_barrier = threading.Barrier(4, timeout=3.0)
        t4.add(f"{F.MB}/release/{F.BELIEVE_REL}", gated(rel_orig4, rg_mbid_barrier))
        t4.add(f"{F.LB}/1/popularity/release-group",
               gated([{"release_group_mbid": F.BELIEVE_RG, "total_user_count": 7000, "total_listen_count": 99000}],
                     rg_mbid_barrier),
               method="POST")
        t4.add("https://www.wikidata.org/w/api.php?action=wbgetentities&ids=Q792341",
               gated({"entities": {"Q792341": {"sitelinks": {"enwiki": {"title": "Believe (Cher album)"}}}}},
                     rg_mbid_barrier))
        t4.add("https://api.discogs.com/masters/69294",
               gated({"id": 69294, "styles": ["Euro House"], "genres": ["Electronic"]}, rg_mbid_barrier))
        app4 = make_app(t4)
        try:
            status, body = call(app4, "album.getInfo", mbid=F.BELIEVE_RG)
            self.assertEqual(status, 200)
            self.assertEqual(body["album"]["mbid"], F.BELIEVE_REL)
            self.assertEqual(body["album"]["tags"]["tag"][0]["name"], "euro house")
        finally:
            app4.close()

    def test_coverart_timeout_skips_release_fallback_while_404_overlaps_release_lookup(self):
        # 1st timeout on release-group skips release fallback for this album WITHOUT pausing the whole service.
        clock = FakeClock()
        t = F.install_believe(F.install_cher(FakeTransport()))
        other_rg = "00000000-0000-0000-0000-0000000000aa"
        third_rg = "00000000-0000-0000-0000-0000000000bb"
        fourth_rg = "00000000-0000-0000-0000-0000000000cc"

        def caa_timeout(*a):
            raise UpstreamError("archive.org", "network error: timed out", network=True)

        t.add(f"{F.CAA}/release-group/{F.BELIEVE_RG}", caa_timeout)
        t.add(f"{F.CAA}/release-group/{other_rg}", caa_timeout)
        t.add(f"{F.CAA}/release-group/{third_rg}", caa_timeout)
        t.add_json(f"{F.CAA}/release-group/{fourth_rg}", {"images": [
            {"front": True, "image": "https://coverartarchive.org/release/4/1.jpg",
             "thumbnails": {"250": "https://coverartarchive.org/release/4/1-250.jpg"}}
        ]})
        t.add_json(f"{F.CAA}/release/{F.BELIEVE_REL}", {"images": [
            {"front": True, "image": "https://coverartarchive.org/release/rel/1.jpg",
             "thumbnails": {"250": "https://coverartarchive.org/release/rel/1-250.jpg"}}
        ]})
        app = make_app(t, clock)
        try:
            status, body = call(app, "album.getInfo", artist="Cher", album="Believe")
            self.assertEqual(status, 200)
            self.assertEqual(t.urls(f"{F.CAA}/release/{F.BELIEVE_REL}"), [])
            # Single timeout must not trip service-wide outage cooldown; an unrelated album still succeeds
            # (and resets the consecutive outage streak).
            self.assertFalse(app.http.service_in_cooldown("coverart"))
            self.assertEqual(app.caa.front("release-group", fourth_rg)["250"],
                             "https://coverartarchive.org/release/4/1-250.jpg")

            # Two consecutive timeouts trip the 60s coverart outage cooldown.
            self.assertEqual(app.caa.front("release-group", other_rg), {})
            self.assertFalse(app.http.service_in_cooldown("coverart"))
            self.assertEqual(app.caa.front("release-group", third_rg), {})
            self.assertTrue(app.http.service_in_cooldown("coverart"))
            self.assertEqual(app.http.service_cooldown_kind("coverart"), "outage")

            # Lookup during cooldown skips the network without poisoning its URL.
            self.assertEqual(app.caa.front("release", F.BELIEVE_REL), {})
            self.assertEqual(t.urls(f"{F.CAA}/release/{F.BELIEVE_REL}"), [])

            # Immediately after 60s cooldown expires (well before 300s failure_cache_ttl),
            # the skipped URL fetches cleanly.
            clock.t += 61
            self.assertFalse(app.http.service_in_cooldown("coverart"))
            self.assertEqual(app.caa.front("release", F.BELIEVE_REL)["250"],
                             "https://coverartarchive.org/release/rel/1-250.jpg")

            # Both cache-only and normal album_cover / album.getInfo still serve cached release artwork
            # when release-group has a fresh cached FAILED entry (zero network calls).
            from lfmshim.api.music import album_cover
            from lfmshim.api.registry import Request
            n_before = len(t.calls)
            cached_imgs = album_cover(Request({}, app), F.BELIEVE_RG, F.BELIEVE_REL, cache_only=True)
            self.assertEqual(cached_imgs[0]["#text"], "https://coverartarchive.org/release/rel/1-250.jpg")
            normal_imgs = album_cover(Request({}, app), F.BELIEVE_RG, F.BELIEVE_REL, cache_only=False)
            self.assertEqual(normal_imgs[0]["#text"], "https://coverartarchive.org/release/rel/1-250.jpg")
            status, body = call(app, "album.getInfo", artist="Cher", album="Believe")
            self.assertEqual(status, 200)
            self.assertEqual(body["album"]["image"][0]["#text"],
                             "https://coverartarchive.org/release/rel/1-250.jpg")
            self.assertEqual(len(t.calls), n_before)
        finally:
            app.close()

        # Clean 404 arriving WHILE MB release lookup is in flight triggers release cover concurrently.
        t2 = F.install_believe(F.install_cher(FakeTransport()))
        rel_orig = json.loads(t2.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
        t2.calls.clear()
        mb_rel_started = threading.Event()
        overlap = threading.Barrier(2, timeout=3.0)

        def rg_404_during_mb_rel(m, u, h, b):
            # Hold the 404 until MB #3 has started so the callback (not a pre-MB3 check) fires fallback.
            mb_rel_started.wait(timeout=3.0)
            return 404, {}, {}

        def mb_rel_handler(m, u, h, b):
            mb_rel_started.set()
            overlap.wait()
            return 200, rel_orig

        def caa_rel_handler(m, u, h, b):
            overlap.wait()
            return 200, {"images": [
                {"front": True, "image": "https://coverartarchive.org/release/rel/1.jpg",
                 "thumbnails": {"250": "https://coverartarchive.org/release/rel/1-250.jpg"}}
            ]}

        t2.add(f"{F.CAA}/release-group/{F.BELIEVE_RG}", rg_404_during_mb_rel)
        t2.add(f"{F.MB}/release/{F.BELIEVE_REL}", mb_rel_handler)
        t2.add(f"{F.CAA}/release/{F.BELIEVE_REL}", caa_rel_handler)
        app2 = make_app(t2)
        try:
            status, body = call(app2, "album.getInfo", artist="Cher", album="Believe")
            self.assertEqual(status, 200)
            self.assertEqual(body["album"]["image"][0]["#text"],
                             "https://coverartarchive.org/release/rel/1-250.jpg")
        finally:
            app2.close()

    def test_optional_invalid_json_does_not_trip_service_cooldown(self):
        t = FakeTransport()
        t.add(f"{F.CAA}/release-group/{F.BELIEVE_RG}", (200, b"<html>not json</html>", {}))
        t.add_json(f"{F.CAA}/release/{F.BELIEVE_REL}", {"images": [
            {"front": True, "image": "https://coverartarchive.org/release/rel/1.jpg",
             "thumbnails": {"250": "https://coverartarchive.org/release/rel/1-250.jpg"}}
        ]})
        app = make_app(t)
        try:
            self.assertEqual(app.caa.front("release-group", F.BELIEVE_RG), {})
            self.assertFalse(app.http.service_in_cooldown("coverart"))
            self.assertEqual(app.caa.front("release", F.BELIEVE_REL)["250"],
                             "https://coverartarchive.org/release/rel/1-250.jpg")
        finally:
            app.close()

    def test_listenbrainz_cooldown_does_not_poison_popularity_cache(self):
        clock = FakeClock()
        t = F.install_cher(FakeTransport())
        t.add_json(f"{F.LB}/1/popularity/top-recordings-for-artist/{F.CHER}", {"error": "down"}, status=503)
        t.add_json(f"{F.LB}/1/popularity/top-release-groups-for-artist/{F.CHER}", {"error": "down"}, status=503)
        app = make_app(t, clock)
        try:
            # Pre-cache Nirvana US popularity so we can also test stale SWR cooldown-skip recovery.
            self.assertEqual(app.lb.artist_popularity([F.NIRVANA_US], 3600)[F.NIRVANA_US]["listeners"], 2000000)

            # Two consecutive 503s on unrelated optional LB endpoints trip 60s outage cooldown.
            call(app, "artist.getTopTracks", artist="Cher")
            self.assertFalse(app.http.service_in_cooldown("listenbrainz"))
            call(app, "artist.getTopAlbums", artist="Cher")
            self.assertTrue(app.http.service_in_cooldown("listenbrainz"))
            t.calls.clear()

            # Cold popularity lookup during cooldown returns empty WITHOUT writing FAILED to lbpop cache.
            self.assertEqual(app.lb.artist_popularity([F.CHER], 3600), {})
            self.assertEqual(t.urls("/1/popularity/artist"), [])

            # Immediately after 60s cooldown expires (well before 300s failure_cache_ttl), cold popularity works.
            clock.t += 61
            self.assertFalse(app.http.service_in_cooldown("listenbrainz"))
            pop = app.lb.artist_popularity([F.CHER], 3600)
            self.assertEqual(pop[F.CHER]["listeners"], 900000)

            # Stale popularity SWR skipped during cooldown must NOT install a 300s per-MBID backoff.
            clock.t += 3610  # Nirvana US is now stale (within capped stale window = 3600s)
            app.http.trip_service_cooldown("listenbrainz", 60.0, "outage", kind="outage")
            # Directly invoke _schedule_pop_swr to simulate a refresh that was already queued when cooldown started.
            app.lb._schedule_pop_swr("artist", "artist_mbid", [F.NIRVANA_US], 3600)
            app.http.flush_revalidations()
            self.assertNotIn(("artist", F.NIRVANA_US), app.lb._pop_swr_cooldown)

            # Right after the 60s service cooldown expires (NOT 300s), stale popularity refreshes cleanly.
            clock.t += 61
            t.add_json(f"{F.LB}/1/popularity/artist",
                       [{"artist_mbid": F.NIRVANA_US, "total_user_count": 2100000, "total_listen_count": 51000000}],
                       method="POST")
            stale = app.lb.artist_popularity([F.NIRVANA_US], 3600)
            self.assertEqual(stale[F.NIRVANA_US]["listeners"], 2000000)
            app.http.flush_revalidations()
            refreshed = app.lb.artist_popularity([F.NIRVANA_US], 3600)
            self.assertEqual(refreshed[F.NIRVANA_US]["listeners"], 2100000)
        finally:
            app.close()

    def test_http_swr_cooldown_skip_recovers_after_service_cooldown(self):
        clock = FakeClock()
        t = FakeTransport()
        url = f"{F.CAA}/release-group/{F.BELIEVE_RG}"
        t.add_json(url, {"images": [{"front": True, "image": "https://coverartarchive.org/release/1/v1.jpg",
                                     "thumbnails": {"250": "https://coverartarchive.org/release/1/v1-250.jpg"}}]})
        app = make_app(t, clock)
        try:
            self.assertEqual(app.caa.front("release-group", F.BELIEVE_RG)["250"],
                             "https://coverartarchive.org/release/1/v1-250.jpg")
            # Advance into stale window and update upstream to v2.
            clock.t += app.config.upstream.cache_ttl + 10
            t.add_json(url, {"images": [{"front": True, "image": "https://coverartarchive.org/release/1/v2.jpg",
                                         "thumbnails": {"250": "https://coverartarchive.org/release/1/v2-250.jpg"}}]})
            # Trip service cooldown and run a queued _revalidate_http for the stale key.
            app.http.trip_service_cooldown("coverart", 60.0, "outage", kind="outage")
            key = app.http._key("GET", url, None)
            app.http.submit_revalidation(
                key,
                lambda: app.http._revalidate_http(
                    key, "coverart", "GET", url, None, {}, 0, 5.0, app.config.upstream.cache_ttl, optional=True
                ),
            )
            app.http.flush_revalidations()
            # Must NOT install a 300s per-key SWR cooldown.
            self.assertNotIn(key, app.http._swr_cooldown)

            # Immediately after 60s service cooldown expires, stale read triggers SWR and updates to v2.
            clock.t += 61
            self.assertEqual(app.caa.front("release-group", F.BELIEVE_RG)["250"],
                             "https://coverartarchive.org/release/1/v1-250.jpg")
            app.http.flush_revalidations()
            self.assertEqual(app.caa.front("release-group", F.BELIEVE_RG)["250"],
                             "https://coverartarchive.org/release/1/v2-250.jpg")
        finally:
            app.close()

    def test_optional_cooldown_status_matrix_and_zero_failure_ttl(self):
        # 500 and 429 do not trip outage cooldown; 2 consecutive 502/503/504 within 60s do;
        # 404/200, non-outage failures (429/500), and >60s gaps all reset the streak.
        clock = FakeClock()
        t = FakeTransport()
        t.add_json(f"{F.CAA}/release-group/err500-1", {}, status=500)
        t.add_json(f"{F.CAA}/release-group/err500-2", {}, status=500)
        t.add_json(f"{F.CAA}/release-group/err429-1", {}, status=429)
        t.add_json(f"{F.CAA}/release-group/err429-2", {}, status=429)
        t.add_json(f"{F.CAA}/release-group/err502-a", {}, status=502)
        t.add_json(f"{F.CAA}/release-group/err429-mid", {}, status=429)
        t.add_json(f"{F.CAA}/release-group/err502-b", {}, status=502)
        t.add_json(f"{F.CAA}/release-group/err502-stale", {}, status=502)
        t.add_json(f"{F.CAA}/release-group/ok404", {}, status=404)
        t.add_json(f"{F.CAA}/release-group/err504", {}, status=504)
        t.add_json(f"{F.CAA}/release-group/err503", {}, status=503)
        app = make_app(t, clock)
        try:
            for slug in ("err500-1", "err500-2", "err429-1", "err429-2"):
                app.caa.front("release-group", slug)
                self.assertFalse(app.http.service_in_cooldown("coverart"))
            # 502 -> 429 -> 502 must NOT trip cooldown (intervening 429 resets consecutive streak).
            app.caa.front("release-group", "err502-a")
            app.caa.front("release-group", "err429-mid")
            app.caa.front("release-group", "err502-b")
            self.assertFalse(app.http.service_in_cooldown("coverart"))
            # Two 502s separated by >60s must NOT trip cooldown either.
            clock.t += 65
            app.caa.front("release-group", "err502-stale")
            self.assertFalse(app.http.service_in_cooldown("coverart"))
            # Clean 404 resets streak to 0; then consecutive 504 + 503 trips outage cooldown.
            app.caa.front("release-group", "ok404")
            app.caa.front("release-group", "err504")
            self.assertFalse(app.http.service_in_cooldown("coverart"))
            app.caa.front("release-group", "err503")
            self.assertTrue(app.http.service_in_cooldown("coverart"))
        finally:
            app.close()

        # failure_cache_ttl=0 disables both auth and outage cooldowns.
        t2 = FakeTransport()
        t2.add_json("https://api.discogs.com/masters/1", {"message": "auth"}, status=401)
        t2.add_json(f"{F.CAA}/release-group/a", {}, status=503)
        t2.add_json(f"{F.CAA}/release-group/b", {}, status=503)
        app2 = make_app(t2, upstream={"failure_cache_ttl": 0})
        try:
            self.assertIsNone(app2.discogs.lookup("master", 1))
            self.assertFalse(app2.discogs.in_cooldown())
            app2.caa.front("release-group", "a")
            app2.caa.front("release-group", "b")
            self.assertFalse(app2.http.service_in_cooldown("coverart"))
        finally:
            app2.close()

    def test_album_get_info_release_mbid_redirects_release_group_and_cancels_old_futures(self):
        old_rg = "00000000-0000-0000-0000-0000000000d9"
        t = F.install_believe(F.install_cher(FakeTransport()))
        rg_canon = json.loads(t.request("GET", f"{F.MB}/release-group/{F.BELIEVE_RG}", {}, None, 1)[2])
        rel_orig = json.loads(t.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
        t.calls.clear()
        # Release embeds old_rg, while MB release-group(old_rg) redirects to canonical F.BELIEVE_RG.
        rel_with_old_rg = dict(rel_orig, **{"release-group": {"id": old_rg, "title": "Believe"}})
        t.add_json(f"{F.MB}/release/{F.BELIEVE_REL}", rel_with_old_rg)
        t.add_json(f"{F.MB}/release-group/{old_rg}", rg_canon)
        t.add_json(f"{F.CAA}/release-group/{old_rg}", {}, status=404)
        t.add_json(f"{F.CAA}/release/{F.BELIEVE_REL}", {}, status=404)
        t.add_json(f"{F.TADB}/album-mb.php?i={old_rg}", {"album": [{"idAlbum": "1", "strGenre": "OldGenre"}]})
        t.add_json(f"{F.TADB}/album-mb.php?i={F.BELIEVE_RG}", {"album": [{"idAlbum": "2109615", "strGenre": "Dance"}]})
        app = make_app(t, upstream={"discogs_enabled": False})
        try:
            status, body = call(app, "album.getInfo", mbid=F.BELIEVE_REL)
            self.assertEqual(status, 200)
            self.assertEqual(body["album"]["listeners"], "7000")
            self.assertEqual(body["album"]["image"][0]["#text"],
                             "https://coverartarchive.org/release/x/1-250.jpg")
            self.assertEqual(body["album"]["tags"]["tag"][0]["name"], "dance")
        finally:
            app.close()

    def test_listenbrainz_401_on_top_tracks_does_not_block_popularity(self):
        t = F.install_cher(FakeTransport())
        t.add_json(f"{F.LB}/1/popularity/top-recordings-for-artist/{F.CHER}", {"error": "auth"}, status=401)
        app = make_app(t)
        try:
            status, body = call(app, "artist.getTopTracks", artist="Cher")
            self.assertEqual(status, 200)
            self.assertEqual(body["toptracks"]["track"], [])
            self.assertFalse(app.http.service_in_cooldown("listenbrainz"))
            # Unauthenticated popularity still works immediately.
            pop = app.lb.artist_popularity([F.CHER], 3600)
            self.assertEqual(pop[F.CHER]["listeners"], 900000)
        finally:
            app.close()

    def test_per_mbid_popularity_cache_reuses_batch_results_and_swr(self):
        clock = FakeClock()
        t = F.install_believe(F.install_cher(FakeTransport()))
        app = make_app(t, clock)
        try:
            # Cold Nirvana lookup fetches batch [NIRVANA_US, NIRVANA_UK] to disambiguate;
            # artist.getInfo must NOT make a second POST for [NIRVANA_US] alone.
            _, body = call(app, "artist.getInfo", artist="Nirvana")
            self.assertEqual(body["artist"]["mbid"], F.NIRVANA_US)
            self.assertEqual(body["artist"]["stats"]["listeners"], "2000000")
            self.assertEqual(len(t.urls("/1/popularity/artist")), 1)

            # Batch requesting [NIRVANA_US, CHER] must only POST [CHER].
            pop = app.lb.artist_popularity([F.NIRVANA_US, F.CHER], 3600)
            self.assertEqual((pop[F.NIRVANA_US]["listeners"], pop[F.CHER]["listeners"]), (2000000, 900000))
            pop_calls = [json.loads(b)["artist_mbids"] for _, u, _, b in t.calls if "/1/popularity/artist" in u]
            self.assertEqual(pop_calls[-1], [F.CHER])

            # Cold track.getInfo reuses popularity from disambiguation (only 1 POST).
            _, tbody = call(app, "track.getInfo", artist="Cher", track="Believe")
            self.assertEqual(tbody["track"]["listeners"], "500000")
            self.assertEqual(len(t.urls("/1/popularity/recording")), 1)

            # Advance clock past popularity_cache_ttl (within stale_ttl): returns stale immediately
            # and refreshes in the background without overwriting on refresh failure.
            clock.t += app.config.upstream.popularity_cache_ttl + 10
            t.add_json(f"{F.LB}/1/popularity/artist", {}, status=500, method="POST")
            stale_pop = app.lb.artist_popularity([F.CHER], app.config.upstream.popularity_cache_ttl)
            self.assertEqual(stale_pop[F.CHER]["listeners"], 900000)
            app.http.flush_revalidations()
            # Failed SWR must NOT overwrite the valid stale entry with FAILED.
            still_stale = app.lb.artist_popularity([F.CHER], app.config.upstream.popularity_cache_ttl)
            self.assertEqual(still_stale[F.CHER]["listeners"], 900000)

            # Advance past failure cooldown and serve updated count -> SWR updates cache.
            clock.t += app.config.upstream.failure_cache_ttl + 5
            t.add_json(f"{F.LB}/1/popularity/artist",
                       [{"artist_mbid": F.CHER, "total_user_count": 950000, "total_listen_count": 26000000}],
                       method="POST")
            app.lb.artist_popularity([F.CHER], app.config.upstream.popularity_cache_ttl)
            app.http.flush_revalidations()
            refreshed = app.lb.artist_popularity([F.CHER], app.config.upstream.popularity_cache_ttl)
            self.assertEqual(refreshed[F.CHER]["listeners"], 950000)
        finally:
            app.close()

    def test_http_stale_while_revalidate_and_store_lru(self):
        clock = FakeClock()
        version = [1]

        def artist_v(m, u, h, b):
            return 200, dict(F.cher_artist(), disambiguation=f"v{version[0]}")

        t = FakeTransport().add(f"{F.MB}/artist/{F.CHER}", artist_v)
        app = make_app(t, clock)
        try:
            # Verify Store LRU returns independent decoded copies (mutation-safe).
            a1 = app.mb.artist(F.CHER)
            self.assertEqual(a1["disambiguation"], "v1")
            a1["disambiguation"] = "mutated"
            self.assertEqual(app.mb.artist(F.CHER)["disambiguation"], "v1")
            self.assertEqual(len(t.calls), 1)

            # Advance past cache_ttl (30d) but within stale_ttl: serves v1 immediately and refreshes to v2.
            version[0] = 2
            clock.t += app.config.upstream.cache_ttl + 10
            stale = app.mb.artist(F.CHER)
            self.assertEqual(stale["disambiguation"], "v1")
            app.http.flush_revalidations()
            self.assertEqual(len(t.calls), 2)
            self.assertEqual(app.mb.artist(F.CHER)["disambiguation"], "v2")

            # Stale 404 is NOT served stale: once negative_cache_ttl expires, it re-fetches synchronously.
            missing = "00000000-0000-0000-0000-000000000404"
            t.add_json(f"{F.MB}/artist/{missing}", {}, status=404)
            self.assertIsNone(app.mb.artist(missing))
            clock.t += app.config.upstream.negative_cache_ttl + 10
            t.add_json(f"{F.MB}/artist/{missing}", dict(F.cher_artist(), id=missing, name="Appeared"))
            self.assertEqual(app.mb.artist(missing)["name"], "Appeared")

            # Past cache_ttl + stale_ttl, entry is too old and re-fetches synchronously.
            version[0] = 3
            clock.t += app.config.upstream.cache_ttl + app.config.upstream.stale_ttl + 10
            self.assertEqual(app.mb.artist(F.CHER)["disambiguation"], "v3")

            # Transaction rollback clears LRU so it cannot diverge from SQLite.
            try:
                with app.store.transaction():
                    app.store.cache_put("tx:key", {"v": 1}, 3600)
                    raise RuntimeError("abort")
            except RuntimeError:
                pass
            self.assertIsNone(app.store.cache_get("tx:key"))

            # Stale summary peek schedules SWR when online, and serves stale without refresh when offline.
            app.store.cache_put("resolve:" + choice_key("artist", "Cher"), F.CHER, 10**8)
            version[0] = 4
            clock.t += app.config.upstream.cache_ttl + 10
            app.config.upstream.offline = True
            n_before = len(t.calls)
            self.assertEqual(app.resolver.artist_summary(name="Cher")["id"], F.CHER)
            app.http.flush_revalidations()
            self.assertEqual(len(t.calls), n_before)
            app.config.upstream.offline = False
            self.assertEqual(app.resolver.artist_summary(name="Cher")["id"], F.CHER)
            app.http.flush_revalidations()
            self.assertEqual(len(t.calls), n_before + 1)
            self.assertEqual(app.mb.artist(F.CHER)["disambiguation"], "v4")

            # LRU byte cap evicts oldest entries cleanly.
            app.store.CACHE_LRU_MAX_BYTES = 100
            for i in range(5):
                app.store.cache_put(f"lru:{i}", {"pad": "x" * 30}, 3600)
            self.assertLessEqual(app.store._cache_lru_bytes, 100)
            self.assertEqual(app.store.cache_get("lru:0"), {"pad": "x" * 30})  # still in SQLite
        finally:
            app.close()

    def test_popularity_concurrent_coalesce_overlap_zero_and_legacy_offline(self):
        clock = FakeClock()
        # 1) Concurrent cold misses coalesce: only 1 POST even if a second would fail.
        started = threading.Event()
        release = threading.Event()
        calls = [0]

        def first_ok_second_fail(m, u, h, b):
            calls[0] += 1
            if calls[0] == 1:
                started.set()
                release.wait(timeout=3.0)
                return 200, [{"artist_mbid": F.CHER, "total_user_count": 900, "total_listen_count": 1000}]
            return 500, {}

        t = FakeTransport().add(f"{F.LB}/1/popularity/artist", first_ok_second_fail, method="POST")
        app = make_app(t, clock)
        try:
            r1: list = []
            r2: list = []
            t1 = threading.Thread(target=lambda: r1.append(app.lb.artist_popularity([F.CHER], 3600)))
            t1.start()
            self.assertTrue(started.wait(timeout=2.0))
            t2 = threading.Thread(target=lambda: r2.append(app.lb.artist_popularity([F.CHER], 3600)))
            t2.start()
            threading.Event().wait(0.03)
            release.set()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)
            self.assertEqual(calls[0], 1)
            self.assertEqual(r1[0][F.CHER]["listeners"], 900)
            self.assertEqual(r2[0][F.CHER]["listeners"], 900)
        finally:
            app.close()

        # 2) Explicit zero counts vs omitted MBIDs behave identically cold and warm;
        # overlapping stale batches [A, B] and [A] deduplicate and share cooldown per MBID.
        zero_id = "00000000-0000-0000-0000-000000000000"
        omit_id = "00000000-0000-0000-0000-000000000001"
        clock2 = FakeClock()
        t2 = FakeTransport().add_json(
            f"{F.LB}/1/popularity/artist",
            [{"artist_mbid": F.CHER, "total_user_count": 10, "total_listen_count": 20},
             {"artist_mbid": zero_id, "total_user_count": 0, "total_listen_count": 0}],
            method="POST",
        )
        app2 = make_app(t2, clock2)
        try:
            cold = app2.lb.artist_popularity([F.CHER, zero_id, omit_id], 3600)
            warm = app2.lb.artist_popularity([F.CHER, zero_id, omit_id], 3600)
            self.assertEqual(cold, warm)
            self.assertIn(zero_id, warm)
            self.assertEqual(warm[zero_id], {"listeners": 0, "playcount": 0})
            self.assertNotIn(omit_id, warm)
            self.assertEqual(len(t2.calls), 1)

            # Expire past TTL (within capped stale window = min(stale_ttl, ttl) = 3600s).
            clock2.t += 3610
            t2.add_json(f"{F.LB}/1/popularity/artist", {}, status=500, method="POST")
            # Overlapping [CHER, zero_id] fails -> puts both on per-MBID cooldown; [CHER] must NOT re-trigger.
            app2.lb.artist_popularity([F.CHER, zero_id], 3600)
            app2.http.flush_revalidations()
            n_after_fail = len(t2.calls)
            app2.lb.artist_popularity([F.CHER], 3600)
            app2.http.flush_revalidations()
            self.assertEqual(len(t2.calls), n_after_fail)
        finally:
            app2.close()

        # 3) Legacy HTTP-cached popularity batch still works offline after upgrade.
        clock3 = FakeClock()
        t3 = FakeTransport()
        app3 = make_app(t3, clock3)
        try:
            url = f"{F.LB}/1/popularity/artist"
            body = json.dumps({"artist_mbids": [F.CHER]}, separators=(",", ":")).encode()
            legacy_key = app3.http._key("POST", url, body)
            app3.store.cache_put(legacy_key, [{"artist_mbid": F.CHER, "total_user_count": 42,
                                               "total_listen_count": 99}], 3600)
            app3.config.upstream.offline = True
            res = app3.lb.artist_popularity([F.CHER], 3600)
            self.assertEqual(res[F.CHER], {"listeners": 42, "playcount": 99})
        finally:
            app3.close()

    def test_merged_mbid_refetches_enrichment_for_canonical_id(self):
        # Artist, album, and track search return an old/merged MBID, while MB
        # lookup returns the canonical MBID; enrichment must reflect the canonical ID.
        old_artist = "00000000-0000-0000-0000-0000000000a1"
        old_rg = "00000000-0000-0000-0000-0000000000b1"
        old_rec = "00000000-0000-0000-0000-0000000000c1"
        t = F.install_believe(F.install_cher(FakeTransport()))
        rg_canonical = json.loads(t.request("GET", f"{F.MB}/release-group/{F.BELIEVE_RG}", {}, None, 1)[2])
        rec_canonical = json.loads(t.request("GET", f"{F.MB}/recording/{F.BELIEVE_REC}", {}, None, 1)[2])
        t.calls.clear()

        # Artist redirect: search returns old_artist -> lookup returns Cher (F.CHER).
        t.add_json(f"{F.MB}/artist/{old_artist}", F.cher_artist())
        t.add_json(f"{F.TADB}/artist-mb.php?i={old_artist}", {"artists": None})
        t.add_json(f"{F.LABS}/similar-artists/json?artist_mbids={old_artist}", [])

        # Album redirect: lookup of old_rg returns canonical BELIEVE_RG.
        t.add_json(f"{F.MB}/release-group/{old_rg}", rg_canonical)
        t.add_json(f"{F.CAA}/release-group/{old_rg}", {}, status=404)
        t.add(f"{F.LB}/1/popularity/release-group", lambda m, u, h, b: (200, [
            {"release_group_mbid": x, "total_user_count": 7000 if x == F.BELIEVE_RG else 0,
             "total_listen_count": 99000 if x == F.BELIEVE_RG else 0}
            for x in json.loads(b)["release_group_mbids"]]), method="POST")

        # Track redirect: lookup of old_rec returns canonical BELIEVE_REC.
        t.add_json(f"{F.MB}/recording/{old_rec}", rec_canonical)

        app = make_app(t)
        try:
            app.store.cache_put("resolve:" + choice_key("artist", "Cher"), old_artist, 3600)
            app.store.cache_put("resolve:" + choice_key("album", "Cher", "Believe"), old_rg, 3600)
            app.store.cache_put("resolve:" + choice_key("track", "Cher", "Believe"), old_rec, 3600)

            _, ab = call(app, "artist.getInfo", artist="Cher")
            self.assertEqual(ab["artist"]["mbid"], F.CHER)
            self.assertEqual(ab["artist"]["stats"]["listeners"], "900000")
            self.assertEqual(ab["artist"]["image"][0]["#text"], "https://r2.theaudiodb.com/cher.jpg")
            self.assertEqual(ab["artist"]["similar"]["artist"][0]["name"], "Madonna")

            _, alb = call(app, "album.getInfo", artist="Cher", album="Believe")
            self.assertEqual(alb["album"]["listeners"], "7000")
            self.assertEqual(alb["album"]["image"][0]["#text"], "https://coverartarchive.org/release/x/1-250.jpg")

            _, trk = call(app, "track.getInfo", artist="Cher", track="Believe")
            self.assertEqual(trk["track"]["mbid"], F.BELIEVE_REC)
            self.assertEqual(trk["track"]["listeners"], "500000")
        finally:
            app.close()

    def test_parallel_error_and_404_drain_inflight_tasks(self):
        # Required MB lookup fails (500) or 404s while an optional lookup is still running;
        # response must carry the right error and settle in-flight tasks before returning.
        for mb_status, expected_err in ((500, 16), (404, 6)):
            with self.subTest(mb_status=mb_status):
                t = F.install_cher(FakeTransport())
                started = threading.Event()
                allow_finish = threading.Event()
                finished = threading.Event()

                def slow_pop(m, u, h, b):
                    started.set()
                    allow_finish.wait(timeout=3.0)
                    finished.set()
                    return 200, [{"artist_mbid": F.CHER, "total_user_count": 1, "total_listen_count": 2}]

                def fail_mb(m, u, h, b):
                    started.wait(timeout=3.0)
                    threading.Timer(0.05, allow_finish.set).start()
                    return mb_status, {}

                t.add(f"{F.LB}/1/popularity/artist", slow_pop, method="POST")
                t.add(f"{F.MB}/artist/{F.CHER}", fail_mb)
                app = make_app(t)
                try:
                    _, body = call(app, "artist.getInfo", artist="Cher")
                    self.assertEqual(body["error"], expected_err)
                    self.assertTrue(finished.is_set(), "_drain must settle in-flight futures before returning")
                finally:
                    app.close()

    def test_mbid_fallback_to_name_and_offline_parallel(self):
        t = F.install_cher(FakeTransport())
        missing_mbid = "00000000-0000-0000-0000-000000000404"
        t.add_json(f"{F.MB}/artist/{missing_mbid}", {}, status=404)
        app = make_app(t)
        try:
            _, body = call(app, "artist.getInfo", mbid=missing_mbid, artist="Cher")
            self.assertEqual(body["artist"]["mbid"], F.CHER)
            self.assertEqual(body["artist"]["stats"]["listeners"], "900000")
            # Now offline: cached response must still succeed without network.
            app.config.upstream.offline = True
            n = len(t.calls)
            _, offline_body = call(app, "artist.getInfo", artist="Cher")
            self.assertEqual(offline_body["artist"]["mbid"], F.CHER)
            self.assertEqual(len(t.calls), n)
        finally:
            app.close()

    def test_drain_does_not_hang_when_pool_shutdown_cancels_queued_work(self):
        from concurrent.futures import ThreadPoolExecutor
        from lfmshim.api.music import _drain

        gate = threading.Event()
        started = threading.Event()
        pool = ThreadPoolExecutor(max_workers=1)
        f_running = pool.submit(lambda: (started.set(), gate.wait(timeout=3.0)))
        started.wait(timeout=2.0)
        f_queued = pool.submit(lambda: 42)
        # Shutdown with cancel_futures=True cancels f_queued without notifying waiters.
        shutdown_done = threading.Event()

        def close_pool():
            pool.shutdown(wait=True, cancel_futures=True)
            shutdown_done.set()

        closer = threading.Thread(target=close_pool)
        closer.start()
        # Wait until shutdown cancels f_queued, then release the running task.
        deadline = threading.Event()
        while not f_queued.cancelled() and not deadline.is_set():
            deadline.wait(0.01)
        gate.set()
        closer.join(timeout=3.0)
        self.assertTrue(shutdown_done.is_set())

        drain_done = threading.Event()
        t_drain = threading.Thread(target=lambda: (_drain([f_running, f_queued]), drain_done.set()))
        t_drain.start()
        t_drain.join(timeout=2.0)
        self.assertTrue(drain_done.is_set(), "_drain hung on future cancelled by pool shutdown")


class AlbumTrackTests(unittest.TestCase):
    def setUp(self):
        self.t = F.install_believe(F.install_cher(FakeTransport()))
        self.app = make_app(self.t)

    def test_album_get_info(self):
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        a = body["album"]
        self.assertEqual(a["mbid"], F.BELIEVE_REL)  # earliest official release
        self.assertEqual((a["name"], a["artist"]), ("Believe", "Cher"))
        self.assertEqual(a["image"][0]["#text"], "https://coverartarchive.org/release/x/1-250.jpg")
        self.assertEqual(a["image"][4]["#text"], "https://coverartarchive.org/release/x/1-1200.jpg")
        self.assertEqual([t["name"] for t in a["tracks"]["track"]], ["Believe", "The Power"])
        # Observed live (Cher / Believe): JSON integers, not strings.
        self.assertEqual(a["tracks"]["track"][0]["duration"], 239)
        self.assertEqual(a["tracks"]["track"][1]["@attr"], {"rank": 2})
        self.assertEqual(a["listeners"], "7000")
        self.assertEqual(a["tags"]["tag"][0]["name"], "dance-pop")

    def test_album_by_release_and_rg_mbid(self):
        _, body = call(self.app, "album.getInfo", mbid=F.BELIEVE_REL)
        self.assertEqual(body["album"]["name"], "Believe")
        self.t.add_json(f"{F.MB}/release/{F.BELIEVE_RG}", {}, status=404)
        _, body = call(self.app, "album.getInfo", mbid=F.BELIEVE_RG)
        self.assertEqual(body["album"]["mbid"], F.BELIEVE_REL)

    def test_track_get_info(self):
        self.app.store.add_user("alice")
        self.app.store.love("alice", "Cher", "Believe")
        _, body = call(self.app, "track.getInfo", artist="Cher", track="Believe", username="alice")
        t = body["track"]
        self.assertEqual(t["mbid"], F.BELIEVE_REC)  # disambiguated by popularity, video excluded
        self.assertEqual(t["duration"], "239000")
        self.assertEqual(t["album"]["title"], "Believe")  # studio album beats compilation
        self.assertEqual(t["album"]["mbid"], F.BELIEVE_REL)
        self.assertEqual(t["userloved"], "1")
        self.assertEqual(t["userplaycount"], "0")
        self.assertEqual(t["listeners"], "500000")

    def test_track_search_and_correction(self):
        _, body = call(self.app, "track.search", track="Believe", artist="Cher")
        matches = body["results"]["trackmatches"]["track"]
        self.assertEqual(len(matches), 2)  # video excluded
        _, body = call(self.app, "track.getCorrection", artist="cher", track="believe")
        c = body["corrections"]["correction"]
        self.assertEqual(c["@attr"], {"index": "0", "artistcorrected": "1", "trackcorrected": "1"})

    def test_track_choice_without_popularity_prefers_studio_album(self):
        # Regression from a live check: with ListenBrainz popularity timing out,
        # MusicBrainz search order picked live/bootleg versions.
        t = F.install_cher(FakeTransport())  # provides the Nirvana artist search
        credit = [{"name": "Nirvana", "artist": {"id": F.NIRVANA_US, "name": "Nirvana"}}]
        live = {"id": "aaaaaaaa-0000-0000-0000-00000000000a", "title": "Smells Like Teen Spirit", "score": 100,
                "artist-credit": credit, "disambiguation": "live, 1991-09-16: Seattle",
                "releases": [{"id": "r-live", "status": "Bootleg", "date": "1991",
                              "release-group": {"primary-type": "Album", "secondary-types": ["Live"]}}]}
        comp = {"id": "aaaaaaaa-0000-0000-0000-00000000000b", "title": "Smells Like Teen Spirit", "score": 100,
                "artist-credit": credit,
                "releases": [{"id": "r-comp", "status": "Official", "date": "2002",
                              "release-group": {"primary-type": "Album", "secondary-types": ["Compilation"]}}]}
        studio = {"id": "aaaaaaaa-0000-0000-0000-00000000000c", "title": "Smells Like Teen Spirit", "score": 98,
                  "artist-credit": credit,
                  "releases": [{"id": "r-nev", "status": "Official", "date": "1991-09-24",
                                "release-group": {"primary-type": "Album", "secondary-types": []}}]}
        t.add_json(f"{F.MB}/recording", {"count": 3, "recordings": [live, comp, studio]})
        t.add_json(f"{F.LB}/1/popularity/recording", {}, status=500, method="POST")
        t.add_json(f"{F.MB}/recording/{studio['id']}", dict(studio, length=301000))
        app = make_app(t)
        rec = app.resolver.track(artist="Nirvana", track="Smells Like Teen Spirit")
        self.assertEqual(rec["id"], studio["id"])
        first_query = unquote(t.urls("/ws/2/recording?")[0]).replace("+", " ")
        self.assertIn(f"arid:{F.NIRVANA_US} AND status:official AND primarytype:album", first_query)

    def test_missing_params(self):
        _, body = call(self.app, "album.getInfo", artist="Cher")
        self.assertEqual(body["error"], 6)
        _, body = call(self.app, "track.getInfo", track="x")
        self.assertEqual(body["error"], 6)


class LiveShapeRegressionTests(unittest.TestCase):
    """JSON shapes observed in read-only live Last.fm probes (compat-observations.md)."""

    def setUp(self):
        self.t = F.install_believe(F.install_cher(FakeTransport()))
        self.t.add_json(f"{F.LB}/1/popularity/top-recordings-for-artist/{F.CHER}", [
            {"recording_mbid": F.BELIEVE_REC, "recording_name": "Believe", "total_listen_count": 10,
             "total_user_count": 5}])
        self.t.add_json(f"{F.LB}/1/stats/sitewide/recordings", {"payload": {
            "recordings": [{"track_name": "Song", "artist_name": "X", "artist_mbids": ["m1"],
                            "recording_mbid": "r1", "listen_count": 50}], "total_recording_count": 1}})
        self.app = make_app(self.t)

    def test_album_track_duration_and_rank_are_json_numbers(self):
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        track = body["album"]["tracks"]["track"][0]
        self.assertIs(type(track["duration"]), int)
        self.assertIs(type(track["@attr"]["rank"]), int)
        self.assertEqual(body["album"]["listeners"], "7000")  # other numbers stay strings
        _, xml = call(self.app, "album.getInfo", fmt=None, artist="Cher", album="Believe")
        root = ET.fromstring(xml)
        self.assertEqual(root.findtext("album/tracks/track/duration"), "239")
        self.assertEqual(root.find("album/tracks/track").get("rank"), "1")

    def test_album_track_unknown_duration_is_null(self):
        release = json.loads(self.t.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
        release["media"][0]["tracks"].append({"position": 3, "title": "Untimed",
                                              "recording": {"id": "c3f6e0b2-0000-0000-0000-000000000009",
                                                            "title": "Untimed"}})
        self.t.add_json(f"{F.MB}/release/{F.BELIEVE_REL}", release)
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        self.assertIsNone(body["album"]["tracks"]["track"][2]["duration"])
        _, xml = call(self.app, "album.getInfo", fmt=None, artist="Cher", album="Believe")
        self.assertIn("<duration/>", xml)

    def test_artist_top_tracks_rank_is_string(self):
        _, body = call(self.app, "artist.getTopTracks", artist="Cher", limit=1)
        self.assertEqual(body["toptracks"]["track"][0]["@attr"], {"rank": "1"})

    def test_single_item_results_are_arrays(self):
        # Observed live with limit=1: each of these returned a one-element array.
        app = self.app
        app.store.add_user("alice")
        app.store.add_scrobble("alice", {"artist": "Cher", "track": "Believe", "timestamp": app.now() - 60})
        cases = [
            (("artist.search", {"artist": "Cher"}), ("results", "artistmatches", "artist")),
            (("artist.getSimilar", {"artist": "Cher"}), ("similarartists", "artist")),
            (("artist.getTopTracks", {"artist": "Cher"}), ("toptracks", "track")),
            (("chart.getTopTracks", {}), ("tracks", "track")),
            (("user.getRecentTracks", {"user": "alice"}), ("recenttracks", "track")),
        ]
        for (name, params), path in cases:
            with self.subTest(name):
                if name == "artist.search":  # the shared fake ignores limit
                    self.t.add_json(f"{F.MB}/artist?limit=1", {"count": 38, "artists": [F.cher_artist()]})
                _, body = call(app, name, limit=1, **params)
                if name == "artist.search":
                    self.t.routes.pop(0)
                node = body
                for key in path:
                    node = node[key]
                self.assertIsInstance(node, list)
                self.assertEqual(len(node), 1)


if __name__ == "__main__":
    unittest.main()
