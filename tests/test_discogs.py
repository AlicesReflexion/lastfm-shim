"""Discogs client: MusicBrainz link parsing, auth header, rate limits."""

import os
import tempfile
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
