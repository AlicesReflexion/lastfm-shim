"""Discogs client: MusicBrainz link parsing, auth header, rate limits."""

import os
import tempfile
import threading
import unittest

from lfmshim.config import load_config
from lfmshim.upstream.discogs import discogs_links, genres_styles, page_url

from .helpers import FakeClock, FakeTransport, make_app

DG = "https://api.discogs.com"


def rel(url, ended=False):
    return {"type": "discogs", "ended": ended, "url": {"resource": url}}


def master(mid, styles, genres, **extra):
    return {"id": mid, "title": f"M{mid}", "styles": styles, "genres": genres,
            "uri": f"https://www.discogs.com/master/{mid}-Cher-M{mid}", **extra}


class LinkParsingTests(unittest.TestCase):
    def test_discogs_links(self):
        entity = {"relations": [
            rel("https://www.discogs.com/master/3334"),
            rel("https://www.discogs.com/fr/release/12-Some-Slug"),
            rel("http://discogs.com/artist/3840-Radiohead"),
            rel("https://www.discogs.com/master/3334"),          # duplicate
            rel("https://www.discogs.com/master/99", ended=True),  # ended link
            rel("https://www.discogs.com/label/5"),              # not a lookup target
            {"type": "wikidata", "url": {"resource": "https://www.discogs.com/master/7"}},
        ]}
        self.assertEqual(discogs_links(entity), [("master", 3334), ("release", 12), ("artist", 3840)])
        self.assertEqual(discogs_links(None), [])

    def test_genres_styles(self):
        styles, genres = genres_styles({"styles": ["Pop Rock", "pop rock", " ", None], "genres": ["Rock", "Pop Rock"]})
        self.assertEqual((styles, genres), (["Pop Rock"], ["Rock"]))
        self.assertEqual(genres_styles(None), ([], []))

    def test_page_url_only_trusts_matching_discogs_pages(self):
        ok = "https://www.discogs.com/master/3334-Coldplay-Parachutes"
        self.assertEqual(page_url({"uri": ok}, "master", 3334), ok)
        for bad in ("https://evil.example/master/3334", "https://www.discogs.com/master/1-Other",
                    'https://www.discogs.com/master/3334-"x', None):
            self.assertEqual(page_url({"uri": bad}, "master", 3334), "https://www.discogs.com/master/3334")


class DiscogsClientTests(unittest.TestCase):
    def test_token_header_and_rate(self):
        t = FakeTransport().add_json(f"{DG}/masters/1", master(1, ["A"], []))
        app = make_app(t, upstream={"discogs_token": "tok123"})
        self.assertEqual(app.discogs.lookup("master", 1)["styles"], ["A"])
        self.assertEqual(t.calls[0][2]["Authorization"], "Discogs token=tok123")
        self.assertAlmostEqual(app.http.limiters["discogs"].interval, 60 / 58)
        self.assertAlmostEqual(make_app().http.limiters["discogs"].interval, 60 / 24)
        self.assertNotIn("tok123", repr(app.config.upstream))

    def test_rate_limited_lookup_slows_later_requests(self):
        clock = FakeClock()
        t = FakeTransport().add(f"{DG}/masters/1", (429, b"", {"Retry-After": "30"}))
        t.add_json(f"{DG}/masters/2", master(2, ["B"], []))
        app = make_app(t, clock)
        self.assertIsNone(app.discogs.lookup("master", 1))
        self.assertEqual(app.discogs.lookup("master", 2)["styles"], ["B"])
        self.assertGreaterEqual(sum(clock.slept), 30)

    def test_burst_then_steady_pacing_and_remaining_header(self):
        clock = FakeClock()
        t = FakeTransport()
        for i in range(1, 35):
            t.add_json(f"{DG}/masters/{i}", master(i, [f"S{i}"], []))
        app = make_app(t, clock)
        # First 4 (burst=4) fire with zero sleep; 5th paces at 60/24 = 2.5s.
        timestamps: list[float] = []
        for i in range(1, 31):
            self.assertEqual(app.discogs.lookup("master", i)["styles"], [f"S{i}"])
            timestamps.append(clock())
            if i == 4:
                self.assertEqual(clock.slept, [])
            elif i == 5:
                self.assertAlmostEqual(clock.slept[0], 60 / 24, places=4)
        # Never exceed 24 requests in any sliding 60-second window (Discogs limit is 25/min).
        for idx, ts in enumerate(timestamps):
            in_window = [x for x in timestamps[:idx + 1] if x > ts - 60.0 + 1e-6]
            self.assertLessEqual(len(in_window), 24)

        # Authenticated Discogs (58/60): exhaust burst + verify zero float-precision spin
        # and strict <= 58/60s rolling-window compliance.
        clock_auth = FakeClock()
        t_auth = FakeTransport()
        for i in range(1, 66):
            t_auth.add_json(f"{DG}/masters/{i}", master(i, [f"A{i}"], []))
        app_auth = make_app(t_auth, clock_auth, upstream={"discogs_token": "tok"})
        auth_ts: list[float] = []
        for i in range(1, 65):
            self.assertEqual(app_auth.discogs.lookup("master", i)["styles"], [f"A{i}"])
            auth_ts.append(clock_auth())
        for idx, ts in enumerate(auth_ts):
            in_window = [x for x in auth_ts[:idx + 1] if x > ts - 60.0 + 1e-6]
            self.assertLessEqual(len(in_window), 58)

        # Server reporting X-Discogs-Ratelimit-Remaining: 0 pauses for the full window (~60s).
        clock2 = FakeClock()
        t2 = FakeTransport().add(f"{DG}/masters/1", (200, master(1, ["A"], []), {"X-Discogs-Ratelimit-Remaining": "0"}))
        t2.add_json(f"{DG}/masters/2", master(2, ["B"], []))
        app2 = make_app(t2, clock2)
        app2.discogs.lookup("master", 1)
        app2.discogs.lookup("master", 2)
        self.assertGreaterEqual(sum(clock2.slept), 59.9)

        # Slow response reporting Remaining: 1 caps AFTER refill; non-finite headers don't crash.
        clock3 = FakeClock()
        def slow_rem1(m, u, h, b):
            clock3.t += 10.0  # simulate 10s slow response; refill would restore full burst without cap
            return 200, master(1, ["A"], []), {"X-Discogs-Ratelimit-Remaining": "1"}
        t3 = FakeTransport()
        t3.add(f"{DG}/masters/1", slow_rem1)
        t3.add(f"{DG}/masters/2", (200, master(2, ["B"], []), {"X-Discogs-Ratelimit-Remaining": "inf"}))
        t3.add_json(f"{DG}/masters/3", master(3, ["C"], []))
        app3 = make_app(t3, clock3)
        app3.discogs.lookup("master", 1)  # remaining=1 -> 1 token left
        app3.discogs.lookup("master", 2)  # uses the 1 remaining token (0 sleep); "inf" ignored safely
        self.assertEqual(clock3.slept, [])
        app3.discogs.lookup("master", 3)  # must pace now because only 1 token was allowed
        self.assertAlmostEqual(clock3.slept[0], 60 / 24, places=4)

    def test_auth_error_trips_cooldown_and_keeps_cached_entries(self):
        clock = FakeClock()
        t = FakeTransport()
        t.add_json(f"{DG}/masters/3", master(3, ["Ambient"], ["Electronic"]))
        t.add_json(f"{DG}/masters/1", {"message": "You must authenticate to access this resource."}, status=401)
        t.add_json(f"{DG}/masters/2", master(2, ["Synth-pop"], ["Pop"]))
        app = make_app(t, clock)
        try:
            # Pre-cache master 3 before the auth error.
            self.assertEqual(app.discogs.lookup("master", 3)["styles"], ["Ambient"])
            t.calls.clear()

            # First 401 trips the service-level auth cooldown.
            self.assertIsNone(app.discogs.lookup("master", 1))
            self.assertTrue(app.discogs.in_cooldown())
            self.assertEqual(len(t.calls), 1)

            # Uncached master 2 skips the network completely without poisoning its cache entry.
            self.assertIsNone(app.discogs.lookup("master", 2))
            self.assertEqual(len(t.calls), 1)

            # Already-cached master 3 still serves from cache during cooldown.
            self.assertEqual(app.discogs.lookup("master", 3)["styles"], ["Ambient"])
            self.assertEqual(len(t.calls), 1)

            # Once cooldown expires, master 2 probes normally and succeeds.
            clock.t += app.config.upstream.failure_cache_ttl + 1
            self.assertFalse(app.discogs.in_cooldown())
            self.assertEqual(app.discogs.lookup("master", 2)["styles"], ["Synth-pop"])
            self.assertEqual(len(t.calls), 2)
        finally:
            app.close()

    def test_queued_request_bails_after_limiter_when_first_trips_cooldown(self):
        import time
        from lfmshim.upstream.http import RateLimiter

        started = threading.Event()
        release = threading.Event()

        def first_401(m, u, h, b):
            started.set()
            release.wait(timeout=3.0)
            return 401, {"message": "You must authenticate"}, {}

        t = FakeTransport()
        t.add(f"{DG}/masters/10", first_401)
        t.add_json(f"{DG}/masters/11", master(11, ["Ambient"], ["Electronic"]))
        app = make_app(t)
        # Slow single-token limiter (5s interval) with rolling window so masters/11 queues
        # behind masters/10 and must wake immediately WITHOUT waiting 5s or consuming a grant.
        limiter = RateLimiter(0.2, time.monotonic, time.sleep, burst=1, window_limit=24, window_seconds=60.0)
        app.http.limiters["discogs"] = limiter
        results: dict[int, object] = {}
        try:
            t1 = threading.Thread(target=lambda: results.__setitem__(10, app.discogs.lookup("master", 10)))
            t2 = threading.Thread(target=lambda: results.__setitem__(11, app.discogs.lookup("master", 11)))
            t1.start()
            self.assertTrue(started.wait(timeout=2.0))
            t2.start()
            # Wait until t2 is queued inside limiter._waiters (past pre-lock cooldown checks).
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with limiter._cond:
                    if limiter._waiters:
                        break
                time.sleep(0.005)
            with limiter._cond:
                self.assertEqual(len(limiter._waiters), 1)
            t0 = time.monotonic()
            release.set()
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertFalse(t1.is_alive())
            self.assertFalse(t2.is_alive())
            self.assertLess(elapsed, 1.0)  # woke immediately rather than waiting 5s for the next token
            self.assertIsNone(results[10])
            self.assertIsNone(results[11])
            self.assertEqual(t.urls(DG), [f"{DG}/masters/10"])
            self.assertTrue(app.discogs.in_auth_cooldown())
            with limiter._cond:
                self.assertEqual(len(limiter._waiters), 0)
                self.assertEqual(len(limiter._grants), 1)  # skipped caller did not consume a grant
        finally:
            release.set()
            app.close()

    def test_403_trips_auth_cooldown_immediately(self):
        clock = FakeClock()
        t = FakeTransport()
        t.add_json(f"{DG}/masters/1", {"message": "Forbidden"}, status=403)
        t.add_json(f"{DG}/masters/2", master(2, ["Ambient"], ["Electronic"]))
        app = make_app(t, clock)
        try:
            self.assertIsNone(app.discogs.lookup("master", 1))
            self.assertTrue(app.discogs.in_auth_cooldown())
            self.assertIsNone(app.discogs.lookup("master", 2))
            self.assertEqual(t.urls(DG), [f"{DG}/masters/1"])
        finally:
            app.close()

    def test_limiter_cancel_at_grant_boundary_spends_no_grant(self):
        import time
        from lfmshim.upstream.http import RateLimiter

        cancelled = [False]

        def boundary_clock() -> float:
            # Flip cancellation right when wait() checks the clock before committing the grant.
            cancelled[0] = True
            return 1000.0

        limiter = RateLimiter(1.0, boundary_clock, time.sleep, burst=1, window_limit=10, window_seconds=60.0)
        granted = limiter.wait(cancel_check=lambda: cancelled[0])
        self.assertFalse(granted)
        with limiter._cond:
            self.assertEqual(len(limiter._waiters), 0)
            self.assertEqual(len(limiter._grants), 0)
            self.assertEqual(limiter._tokens, 1.0)

    def test_fetch_reclaims_grant_when_cooldown_trips_right_after_wait(self):
        from lfmshim.upstream.http import RateLimiter

        clock = FakeClock()
        t = FakeTransport().add_json(f"{DG}/masters/0", master(0, ["Pop"], ["Pop"]))
        t.add_json(f"{DG}/masters/1", master(1, ["Ambient"], ["Electronic"]))
        app = make_app(t, clock)
        limiter = RateLimiter(0.2, clock, clock.sleep, burst=2, window_limit=24, window_seconds=60.0)
        app.http.limiters["discogs"] = limiter
        try:
            # First request records an older grant that really reached Discogs.
            older_ts = clock()
            self.assertEqual(app.discogs.lookup("master", 0)["styles"], ["Pop"])
            clock.t += 10.0

            orig_wait = limiter.wait

            def wait_then_trip_cooldown(*args, **kwargs):
                grant = orig_wait(*args, **kwargs)
                app.http.trip_service_cooldown("discogs", 60.0, "outage", kind="outage")
                return grant

            limiter.wait = wait_then_trip_cooldown
            self.assertIsNone(app.discogs.lookup("master", 1))
            self.assertEqual(t.urls(DG), [f"{DG}/masters/0"])
            with limiter._cond:
                # Only the cancelled request's grant is refunded; the older grant stays intact.
                self.assertEqual(list(limiter._grants), [older_ts])
                self.assertEqual(limiter._tokens, 2.0)
        finally:
            app.close()

    def test_stale_swr_refresh_401_preserves_stale_and_trips_cooldown(self):
        clock = FakeClock()
        t = FakeTransport()
        t.add_json(f"{DG}/masters/1", master(1, ["Synth-pop"], ["Electronic"]))
        t.add_json(f"{DG}/masters/2", master(2, ["Ambient"], ["Electronic"]))
        app = make_app(t, clock)
        try:
            self.assertEqual(app.discogs.lookup("master", 1)["styles"], ["Synth-pop"])
            # Make master 1 stale (within stale_ttl) and switch Discogs to 401.
            clock.t += app.config.upstream.cache_ttl + 10
            t.add_json(f"{DG}/masters/1", {"message": "You must authenticate"}, status=401)
            t.calls.clear()

            # Returns stale data immediately and triggers background SWR which gets 401.
            self.assertEqual(app.discogs.lookup("master", 1)["styles"], ["Synth-pop"])
            app.http.flush_revalidations()
            self.assertEqual(t.urls(DG), [f"{DG}/masters/1"])
            self.assertTrue(app.discogs.in_cooldown())

            # Stale positive entry is preserved, and another stale read during cooldown skips SWR.
            self.assertEqual(app.discogs.lookup("master", 1)["styles"], ["Synth-pop"])
            app.http.flush_revalidations()
            self.assertEqual(t.urls(DG), [f"{DG}/masters/1"])

            # Subsequent cold lookup skips the network due to the cooldown tripped by SWR.
            self.assertIsNone(app.discogs.lookup("master", 2))
            self.assertEqual(t.urls(DG), [f"{DG}/masters/1"])
        finally:
            app.close()

    def test_token_from_env_and_file(self):
        cfg = load_config(env={"LFMSHIM_UPSTREAM_DISCOGS_TOKEN": " abc "})
        self.assertEqual(cfg.upstream.resolved_discogs_token(), "abc")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "tok")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("filetok\n")
            cfg = load_config(env={"LFMSHIM_UPSTREAM_DISCOGS_TOKEN_FILE": path})
            self.assertEqual(cfg.upstream.resolved_discogs_token(), "filetok")


if __name__ == "__main__":
    unittest.main()
