"""Album/artist public tags: Discogs (via MusicBrainz links), TheAudioDB, MusicBrainz."""

import json
import unittest
import xml.etree.ElementTree as ET


from . import fixtures as F
from .helpers import FakeClock, FakeTransport, call, make_app
from .test_discogs import DG, master, rel


def rg(mbid, discogs_url=None, secondary=(), date="1990"):
    return {"id": mbid, "title": mbid[-4:], "primary-type": "Album", "secondary-types": list(secondary),
            "first-release-date": date, "relations": [rel(discogs_url)] if discogs_url else []}


class AlbumTagTests(unittest.TestCase):
    def setUp(self):
        self.t = F.install_believe(F.install_cher(FakeTransport()))
        self.rg = json.loads(self.t.request("GET", f"{F.MB}/release-group/{F.BELIEVE_RG}", {}, None, 1)[2])
        self.t.calls.clear()

    def link_rg(self, url):
        self.t.add_json(f"{F.MB}/release-group/{F.BELIEVE_RG}", dict(self.rg, relations=[rel(url)]))

    def test_master_styles_then_genres(self):
        self.link_rg("https://www.discogs.com/master/3334")
        self.t.add_json(f"{DG}/masters/3334", master(3334, ["Euro House", "Synth-pop"], ["Electronic", "Pop"]))
        app = make_app(self.t)
        _, body = call(app, "album.getTopTags", artist="Cher", album="Believe")
        top = body["toptags"]
        self.assertEqual([t["name"] for t in top["tag"]], ["euro house", "synth-pop", "electronic", "pop"])
        self.assertEqual({t["count"] for t in top["tag"]}, {"100"})  # unranked attributes, equal weight
        self.assertEqual(top["tag"][0]["url"], "https://www.last.fm/tag/euro+house")  # standard meaning kept
        self.assertEqual(top["@attr"], {"artist": "Cher", "album": "Believe"})
        self.assertNotIn("source", top)  # strict shape unless opted in
        # Master link on release-group satisfied tags without fetching the full MB release.
        self.assertEqual(self.t.urls(f"/release/{F.BELIEVE_REL}"), [])
        _, body = call(app, "album.getInfo", artist="Cher", album="Believe")
        self.assertEqual([t["name"] for t in body["album"]["tags"]["tag"]],
                         ["euro house", "synth-pop", "electronic", "pop"])
        dg_calls = [c for c in self.t.calls if c[1].startswith(DG)]
        self.assertEqual(len(dg_calls), 1)  # cached after the first lookup
        self.assertNotIn("Authorization", dg_calls[0][2])  # public lookup: no token needed
        self.assertIn("lfmshim/", dg_calls[0][2]["User-Agent"])

    def test_opt_in_sources_json_and_xml(self):
        self.link_rg("https://www.discogs.com/master/3334")
        self.t.add_json(f"{DG}/masters/3334", master(3334, ["Synth-pop"], ["Electronic"]))
        app = make_app(self.t)
        _, body = call(app, "album.getTopTags", artist="Cher", album="Believe", tagsources=1)
        self.assertEqual(body["toptags"]["source"], [{"name": "Discogs", "provider": "discogs",
                                                      "url": "https://www.discogs.com/master/3334-Cher-M3334"}])
        _, body = call(app, "album.getInfo", artist="Cher", album="Believe", tagsources=1)
        self.assertEqual(body["album"]["tags"]["source"][0]["provider"], "discogs")
        _, xml = call(app, "album.getTopTags", fmt=None, artist="Cher", album="Believe", tagsources=1)
        root = ET.fromstring(xml)
        self.assertEqual(root.find("toptags").get("album"), "Believe")
        self.assertEqual(root.findtext("toptags/source/url"), "https://www.discogs.com/master/3334-Cher-M3334")
        self.assertEqual(root.findtext("toptags/tag/url"), "https://www.last.fm/tag/synth-pop")

    def test_release_link_when_group_has_none(self):
        release = json.loads(self.t.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
        release["relations"] = [rel("https://www.discogs.com/release/42")]
        self.t.add_json(f"{F.MB}/release/{F.BELIEVE_REL}", release)
        self.t.add_json(f"{DG}/releases/42", {"id": 42, "styles": [], "genres": ["Electronic"],
                                              "uri": "https://www.discogs.com/release/42-Believe"})
        app = make_app(self.t)
        _, body = call(app, "album.getTopTags", artist="Cher", album="Believe", tagsources=1)
        self.assertEqual([t["name"] for t in body["toptags"]["tag"]], ["electronic"])
        self.assertEqual(body["toptags"]["source"][0]["url"], "https://www.discogs.com/release/42-Believe")
        self.assertTrue(any("inc=" in u and "url-rels" in u for u in self.t.urls(f"/release/{F.BELIEVE_REL}")))

    def test_master_without_tags_falls_back_to_release(self):
        self.link_rg("https://www.discogs.com/master/3334")
        self.t.add_json(f"{DG}/masters/3334", master(3334, [], []))
        release = json.loads(self.t.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
        release["relations"] = [rel("https://www.discogs.com/release/42")]
        self.t.add_json(f"{F.MB}/release/{F.BELIEVE_REL}", release)
        self.t.add_json(f"{DG}/releases/42", {"id": 42, "styles": ["Vocal"], "genres": []})
        _, body = call(make_app(self.t), "album.getTopTags", artist="Cher", album="Believe", tagsources=1)
        self.assertEqual([t["name"] for t in body["toptags"]["tag"]], ["vocal"])
        self.assertEqual(body["toptags"]["source"][0]["url"], "https://www.discogs.com/release/42")

    def test_theaudiodb_then_musicbrainz_fallback(self):
        self.t.add_json(f"{F.TADB}/album-mb.php", {"album": [{"idAlbum": "2109615", "strGenre": "Dance",
                                                              "strStyle": "Pop/Rock"}]})
        _, body = call(make_app(self.t), "album.getTopTags", artist="Cher", album="Believe", tagsources=1)
        self.assertEqual(body["toptags"]["tag"], [{"count": "100", "name": "dance",
                                                   "url": "https://www.last.fm/tag/dance"}])
        self.assertEqual(body["toptags"]["source"], [{"name": "TheAudioDB", "provider": "theaudiodb",
                                                      "url": "https://www.theaudiodb.com/album/2109615"}])
        self.t.add_json(f"{F.TADB}/album-mb.php", {"album": None})
        _, body = call(make_app(self.t), "album.getTopTags", artist="Cher", album="Believe", tagsources=1)
        self.assertEqual([t["name"] for t in body["toptags"]["tag"]], ["dance-pop", "pop"])
        self.assertEqual(body["toptags"]["source"][0]["url"], f"https://musicbrainz.org/release-group/{F.BELIEVE_RG}")

    def test_discogs_failure_degrades_and_disable_flag(self):
        self.link_rg("https://www.discogs.com/master/3334")
        self.t.add_json(f"{DG}/masters/3334", {"message": "boom"}, status=500)
        _, body = call(make_app(self.t), "album.getTopTags", artist="Cher", album="Believe")
        self.assertEqual([t["name"] for t in body["toptags"]["tag"]], ["dance-pop", "pop"])
        self.t.calls.clear()
        app = make_app(self.t, upstream={"discogs_enabled": False})
        call(app, "album.getTopTags", artist="Cher", album="Believe")
        self.assertEqual(self.t.urls(DG), [])
        self.assertEqual(self.t.urls(f"/release/{F.BELIEVE_REL}"), [])

    def test_album_warm_does_not_probe_release_endpoint_with_rg_mbid(self):
        self.link_rg("https://www.discogs.com/master/3334")
        self.t.add_json(f"{DG}/masters/3334", master(3334, ["Synth-pop"], ["Electronic"]))
        app = make_app(self.t, upstream={"discogs_request_budget": 0})
        try:
            call(app, "album.getTopTags", artist="Cher", album="Believe")
            # Zero budget must not fetch the full MB release during the request.
            self.assertEqual(self.t.urls(f"/release/{F.BELIEVE_REL}"), [])
            self.assertEqual(app.sync.flush(), 1)
            self.assertEqual(self.t.urls(f"/release/{F.BELIEVE_RG}"), [])
            # Master supplied tags during warming, so the warmer must not fetch the release either.
            self.assertEqual(self.t.urls(f"/release/{F.BELIEVE_REL}"), [])
            _, body = call(app, "album.getTopTags", artist="Cher", album="Believe", tagsources=1)
            self.assertEqual(body["toptags"]["source"][0]["provider"], "discogs")
        finally:
            app.close()

    def test_album_get_top_tags_preserves_release_edition_warm_and_attrs(self):
        # Edition 2 has a Discogs release link, while the canonical release has none.
        rel_later = {
            "id": F.BELIEVE_REL_LATER, "title": "Believe (Deluxe)", "status": "Official", "date": "2000-01-01",
            "artist-credit": self.rg["artist-credit"], "release-group": {"id": F.BELIEVE_RG, "title": "Believe"},
            "relations": [rel("https://www.discogs.com/release/777")],
        }
        self.t.add_json(f"{F.MB}/release/{F.BELIEVE_REL_LATER}", rel_later)
        self.t.add_json(f"{DG}/releases/777", {"id": 777, "styles": ["Club"], "genres": ["Electronic"]})
        app = make_app(self.t, upstream={"discogs_request_budget": 0})
        try:
            _, body = call(app, "album.getTopTags", mbid=F.BELIEVE_REL_LATER)
            self.assertEqual(body["toptags"]["@attr"], {"artist": "Cher", "album": "Believe (Deluxe)"})
            self.assertEqual(app.sync.flush(), 1)
            _, body = call(app, "album.getTopTags", mbid=F.BELIEVE_REL_LATER, tagsources=1)
            self.assertEqual([t["name"] for t in body["toptags"]["tag"]], ["club", "electronic"])
            self.assertEqual(body["toptags"]["source"][0]["provider"], "discogs")
        finally:
            app.close()

        # Missing release-group title/artist-credit falls back to release attributes.
        rg_blank = dict(self.rg, title="", **{"artist-credit": []}, relations=[rel("https://www.discogs.com/master/3334")])
        self.t.add_json(f"{F.MB}/release-group/{F.BELIEVE_RG}", rg_blank)
        self.t.add_json(f"{DG}/masters/3334", master(3334, ["Synth-pop"], ["Electronic"]))
        app2 = make_app(self.t)
        try:
            _, body = call(app2, "album.getTopTags", artist="Cher", album="Believe")
            self.assertEqual(body["toptags"]["@attr"], {"artist": "Cher", "album": "Believe"})
        finally:
            app2.close()

    def test_discogs_401_skips_second_link_release_fetch_and_warm(self):
        self.link_rg("https://www.discogs.com/master/3334")
        self.t.add_json(f"{DG}/masters/3334", {"message": "You must authenticate"}, status=401)
        release = json.loads(self.t.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
        release["relations"] = [rel("https://www.discogs.com/release/42")]
        self.t.add_json(f"{F.MB}/release/{F.BELIEVE_REL}", release)
        self.t.add_json(f"{DG}/releases/42", {"id": 42, "styles": ["Club"], "genres": []})
        self.t.calls.clear()
        app = make_app(self.t, upstream={"discogs_request_budget": 1})
        try:
            _, body = call(app, "album.getTopTags", artist="Cher", album="Believe", tagsources=1)
            self.assertEqual(body["toptags"]["source"][0]["provider"], "musicbrainz")
            self.assertEqual(self.t.urls(DG), [f"{DG}/masters/3334"])
            # Must not fetch the MB release or enqueue background warming while Discogs is auth-blocked.
            self.assertEqual(self.t.urls(f"/release/{F.BELIEVE_REL}"), [])
            self.assertEqual(app.store.outbox_items(), [])
            self.assertIsNone(app.store.cache_get(f"tagwarm:album:{F.BELIEVE_RG}"))
        finally:
            app.close()

    def test_personal_tags_untouched(self):
        self.link_rg("https://www.discogs.com/master/3334")
        self.t.add_json(f"{DG}/masters/3334", master(3334, ["Synth-pop"], ["Electronic"]))
        app = make_app(self.t)
        app.store.add_user("alice")
        app.store.add_tags("alice", "album", "Cher", "Believe", ["mine"])
        _, body = call(app, "album.getTags", artist="Cher", album="Believe", user="alice", tagsources=1)
        self.assertEqual(body["tags"]["tag"], [{"name": "mine", "url": "https://www.last.fm/tag/mine"}])
        self.assertEqual(self.t.urls(DG), [])


class ArtistTagTests(unittest.TestCase):
    RG = ["aaaaaaaa-0000-0000-0000-00000000000%d" % i for i in range(1, 7)]

    def setUp(self):
        self.clock = FakeClock()
        self.t = F.install_cher(FakeTransport())
        cher = dict(F.cher_artist(), relations=F.cher_artist()["relations"] + [
            rel("https://www.discogs.com/artist/96076-Cher")])
        self.t.add_json(f"{F.MB}/artist/{F.CHER}", cher)
        self.t.add_json(f"{F.MB}/release-group?type=album", {"release-group-count": 6, "release-groups": [
            rg(self.RG[0], "https://www.discogs.com/master/1", date="1998"),
            rg(self.RG[1], "https://www.discogs.com/master/2", date="1987"),
            rg(self.RG[2], "https://www.discogs.com/master/3", secondary=["Compilation"]),  # excluded
            rg(self.RG[3], "https://www.discogs.com/release/9"),  # a pressing of master 1: not counted twice
            rg(self.RG[4], "https://www.discogs.com/master/2"),   # same master as RG[1]
            rg(self.RG[5]),                                         # no Discogs link
        ]})
        listeners = {self.RG[0]: 900, self.RG[1]: 50, self.RG[3]: 10}
        self.t.add(f"{F.LB}/1/popularity/release-group", lambda m, u, h, b: (200, [
            {"release_group_mbid": x, "total_user_count": listeners.get(x, 0), "total_listen_count": 1}
            for x in json.loads(b)["release_group_mbids"]]), method="POST")
        self.t.add_json(f"{DG}/masters/1", master(1, ["Euro House", "Synth-pop"], ["Electronic", "Pop"]))
        self.t.add_json(f"{DG}/masters/2", master(2, ["Synth-pop", "Soft Rock"], ["Rock", "Electronic"]))
        self.t.add_json(f"{DG}/masters/3", master(3, ["Ballad"], ["Pop"]))
        self.t.add_json(f"{DG}/releases/9", {"id": 9, "master_id": 1, "styles": ["Euro House"],
                                             "genres": ["Electronic"]})

    def app(self, budget=10, **upstream):
        return make_app(self.t, self.clock, upstream={"discogs_request_budget": budget, **upstream})

    def test_counts_once_per_distinct_album(self):
        _, body = call(self.app(), "artist.getTopTags", artist="Cher", tagsources=1)
        top = body["toptags"]
        self.assertEqual([(t["name"], t["count"]) for t in top["tag"]], [
            ("synth-pop", "100"), ("euro house", "50"), ("soft rock", "50"),  # styles by album count
            ("electronic", "100"), ("pop", "50"), ("rock", "50")])            # then genres
        self.assertEqual([s["url"] for s in top["source"]], [
            "https://www.discogs.com/artist/96076", "https://www.discogs.com/master/1-Cher-M1",
            "https://www.discogs.com/master/2-Cher-M2"])
        self.assertEqual(top["@attr"], {"artist": "Cher"})
        self.assertNotIn(f"{DG}/masters/3", self.t.urls(DG))  # compilation skipped
        self.assertEqual(self.t.urls(DG).count(f"{DG}/masters/2"), 1)

    def test_in_budget_discogs_lookups_run_in_parallel_without_sleep(self):
        import threading

        barrier = threading.Barrier(2, timeout=3.0)
        m1 = master(1, ["Euro House", "Synth-pop"], ["Electronic", "Pop"])
        m2 = master(2, ["Synth-pop", "Soft Rock"], ["Rock", "Electronic"])
        self.t.add(f"{DG}/masters/1", lambda *a: (barrier.wait(), (200, m1))[1])
        self.t.add(f"{DG}/masters/2", lambda *a: (barrier.wait(), (200, m2))[1])
        app = self.app(budget=2)
        try:
            _, body = call(app, "artist.getTopTags", artist="Cher")
            self.assertEqual([t["name"] for t in body["toptags"]["tag"]],
                             ["synth-pop", "euro house", "soft rock", "electronic", "pop", "rock"])
            # Burst of 2 Discogs lookups needed zero Discogs sleep.
            self.assertLess(sum(self.clock.slept), 2.5)
        finally:
            app.close()

    def test_discogs_prefetch_does_not_starve_app_pool_and_handles_shutdown(self):
        import threading

        gate = threading.Event()
        started = threading.Event()
        m1 = master(1, ["Euro House"], ["Electronic"])
        m2 = master(2, ["Soft Rock"], ["Rock"])
        self.t.add(f"{DG}/masters/1", lambda *a: (started.set(), gate.wait(timeout=3.0), (200, m1))[2])
        self.t.add(f"{DG}/masters/2", lambda *a: (gate.wait(timeout=3.0), (200, m2))[1])
        app = self.app(budget=2)
        try:
            res: list = []
            th = threading.Thread(target=lambda: res.append(call(app, "artist.getTopTags", artist="Cher")))
            th.start()
            self.assertTrue(started.wait(timeout=2.0))
            # Unrelated work on app.pool completes immediately even while Discogs prefetch is blocked.
            self.assertEqual(app.pool.submit(lambda: "fast").result(timeout=1.0), "fast")
            gate.set()
            th.join(timeout=3.0)
            self.assertEqual(res[0][0], 200)
        finally:
            app.close()

        # Shutting down discogs_pool falls back cleanly instead of raising RuntimeError.
        app2 = self.app(budget=2)
        self.t.add_json(f"{DG}/masters/1", m1)
        self.t.add_json(f"{DG}/masters/2", m2)
        try:
            app2.discogs_pool.shutdown(wait=True)
            status, body = call(app2, "artist.getTopTags", artist="Cher")
            self.assertEqual(status, 200)
            self.assertIn("euro house", [t["name"] for t in body["toptags"]["tag"]])
        finally:
            app2.close()

    def test_get_info_uses_same_tags(self):
        app = self.app()
        _, body = call(app, "artist.getInfo", artist="Cher")
        self.assertEqual([t["name"] for t in body["artist"]["tags"]["tag"]],
                         ["synth-pop", "euro house", "soft rock", "electronic", "pop"])
        self.assertNotIn("source", body["artist"]["tags"])

    def test_album_limit_and_popularity_order(self):
        _, body = call(self.app(discogs_artist_albums=1), "artist.getTopTags", artist="Cher")
        # Only the most-listened album (RG[0] -> master 1) is sampled.
        self.assertEqual([t["name"] for t in body["toptags"]["tag"]], ["euro house", "synth-pop", "electronic", "pop"])
        self.assertEqual(self.t.urls(DG), [f"{DG}/masters/1"])

    def test_budget_defers_and_background_warms(self):
        app = self.app(budget=1)
        _, body = call(app, "artist.getTopTags", artist="Cher")
        self.assertEqual([t["name"] for t in body["toptags"]["tag"]], ["euro house", "synth-pop", "electronic", "pop"])
        self.assertEqual(len(self.t.urls(DG)), 1)  # bounded: one uncached Discogs lookup
        queued = [json.loads(r["payload"]) for r in app.store.outbox_items()]
        self.assertEqual(queued, [{"task": "tags", "kind": "artist", "mbid": F.CHER}])
        call(app, "artist.getTopTags", artist="Cher")
        self.assertEqual(len(app.store.outbox_items()), 1)  # not queued twice
        self.assertEqual(len(self.t.urls(DG)), 2)  # each call gets its own budget of one lookup
        self.assertEqual(app.sync.flush(), 1)
        self.assertEqual(len(self.t.urls(DG)), 3)  # masters 1, 2 and release 9
        n = len(self.t.calls)
        _, body = call(app, "artist.getTopTags", artist="Cher")
        self.assertEqual(body["toptags"]["tag"][0], {"count": "100", "name": "synth-pop",
                                                     "url": "https://www.last.fm/tag/synth-pop"})
        self.assertEqual(len(self.t.calls), n)  # fully cached now

    def test_zero_budget_falls_back_then_warms(self):
        app = self.app(budget=0)
        _, body = call(app, "artist.getTopTags", artist="Cher", tagsources=1)
        self.assertEqual(body["toptags"]["source"][0]["provider"], "musicbrainz")
        self.assertEqual([t["name"] for t in body["toptags"]["tag"]][:2], ["pop", "dance-pop"])
        self.assertEqual(self.t.urls(DG), [])
        app.sync.flush()
        _, body = call(app, "artist.getTopTags", artist="Cher", tagsources=1)
        self.assertEqual(body["toptags"]["source"][0]["provider"], "discogs")

    def test_theaudiodb_artist_genre_fallback(self):
        self.t.add_json(f"{F.MB}/release-group?type=album", {"release-group-count": 0, "release-groups": []})
        self.t.add_json(f"{F.TADB}/artist-mb.php", {"artists": [{"idArtist": "111279", "strGenre": "Pop",
                                                                 "strArtistThumb": "https://r2.theaudiodb.com/c.jpg"}]})
        app = self.app()
        _, body = call(app, "artist.getTopTags", artist="Cher", tagsources=1)
        self.assertEqual([t["name"] for t in body["toptags"]["tag"]], ["pop"])
        self.assertEqual(body["toptags"]["source"][0]["url"], "https://www.theaudiodb.com/artist/111279")
        n = len(self.t.urls("artist-mb.php"))
        call(app, "artist.getInfo", artist="Cher")
        self.assertEqual(len(self.t.urls("artist-mb.php")), n)  # images reuse the same cached lookup

    def test_discogs_auth_cooldown_skips_uncached_artist_albums_and_warm(self):
        self.t.add_json(f"{DG}/masters/1", {"message": "You must authenticate"}, status=401)
        app = self.app(budget=2)
        try:
            # Trip Discogs auth cooldown beforehand.
            self.assertIsNone(app.discogs.lookup("master", 1))
            self.t.calls.clear()
            _, body = call(app, "artist.getTopTags", artist="Cher", tagsources=1)
            self.assertEqual(body["toptags"]["source"][0]["provider"], "musicbrainz")
            # Must not browse MB artist albums, call LB popularity, hit Discogs, or queue warm.
            self.assertEqual(self.t.urls("type=album"), [])
            self.assertEqual(self.t.urls("/1/popularity/release-group"), [])
            self.assertEqual(self.t.urls(DG), [])
            self.assertEqual(app.store.outbox_items(), [])
        finally:
            app.close()

    def test_cached_artist_keeps_popularity_ranked_tags_during_discogs_cooldown(self):
        # RG[1] (master 2, 1987) has higher listeners than RG[0] (master 1, 1998);
        # date order alone would pick RG[1] differently if reversed, so invert dates vs listeners:
        # RG[0] has later date (1998) and 50 listeners; RG[1] has 9000 listeners and earlier date (1987),
        # while RG[0] has 9000 listeners in default setUp -> use default setUp where RG[0] (1998) has 900
        # listeners and RG[1] (1987) has 50 listeners, so date-ascending would wrongly pick RG[1] (1987)!
        app = self.app(budget=10, discogs_artist_albums=1)
        try:
            _, baseline = call(app, "artist.getTopTags", artist="Cher", tagsources=1)
            self.assertEqual([t["name"] for t in baseline["toptags"]["tag"]],
                             ["euro house", "synth-pop", "electronic", "pop"])
            self.assertEqual(baseline["toptags"]["source"][-1]["url"],
                             "https://www.discogs.com/master/1-Cher-M1")

            # Trip Discogs 401 cooldown on an unrelated master.
            self.t.add_json(f"{DG}/masters/999", {"message": "You must authenticate"}, status=401)
            self.assertIsNone(app.discogs.lookup("master", 999))
            self.assertTrue(app.discogs.in_cooldown())
            self.t.calls.clear()

            # Cached artist must keep the exact same popularity-ranked album (master 1) and attribution.
            _, during = call(app, "artist.getTopTags", artist="Cher", tagsources=1)
            self.assertEqual(during["toptags"]["tag"], baseline["toptags"]["tag"])
            self.assertEqual(during["toptags"]["source"], baseline["toptags"]["source"])
            self.assertEqual(self.t.calls, [])
        finally:
            app.close()

    def test_discogs_outage_cooldown_defers_to_warm_unlike_auth_cooldown(self):
        clock = FakeClock()
        self.t.add_json(f"{DG}/masters/998", {"message": "down"}, status=503)
        self.t.add_json(f"{DG}/masters/999", {"message": "down"}, status=503)
        app = make_app(self.t, clock, upstream={"discogs_request_budget": 2})
        try:
            # Two consecutive 503s trip transient outage cooldown (NOT auth cooldown).
            self.assertIsNone(app.discogs.lookup("master", 998))
            self.assertFalse(app.discogs.in_cooldown())
            self.assertIsNone(app.discogs.lookup("master", 999))
            self.assertTrue(app.discogs.in_cooldown())
            self.assertFalse(app.discogs.in_auth_cooldown())
            self.t.calls.clear()

            # During transient outage, artist tags skip Discogs network AND queue background warm.
            _, body = call(app, "artist.getTopTags", artist="Cher", tagsources=1)
            self.assertEqual(body["toptags"]["source"][0]["provider"], "musicbrainz")
            self.assertEqual(self.t.urls(DG), [])
            queued = [json.loads(r["payload"]) for r in app.store.outbox_items()]
            self.assertEqual(queued, [{"task": "tags", "kind": "artist", "mbid": F.CHER}])

            # Flushing while outage cooldown is STILL active must keep the warm job pending (not delete it).
            self.assertEqual(app.sync.flush(), 0)
            self.assertEqual(self.t.urls(DG), [])
            remaining = app.store.outbox_items()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["attempts"], 1)

            # Once the 60s outage cooldown (and 30s retry backoff) expires, flush warms Discogs tags.
            clock.t += 61
            self.assertFalse(app.discogs.in_cooldown())
            self.assertEqual(app.sync.flush(), 1)
            self.assertEqual(app.store.outbox_items(), [])
            _, warmed = call(app, "artist.getTopTags", artist="Cher", tagsources=1)
            self.assertEqual(warmed["toptags"]["source"][0]["provider"], "discogs")
        finally:
            app.close()

    def test_discogs_mid_flight_outage_defers_both_prefetch_and_sync_paths(self):
        import threading
        import time
        from lfmshim.upstream.http import RateLimiter

        # 1) Artist Discogs prefetch: master 1 hits the 2nd consecutive 503 while master 2 is queued
        # in the rate limiter -> master 2 gets COOLDOWN_SKIP, result is incomplete, and warm is queued.
        started = threading.Event()
        release = threading.Event()

        def first_503(m, u, h, b):
            started.set()
            release.wait(timeout=3.0)
            return 503, {"message": "down"}, {}

        self.t.add_json(f"{DG}/masters/998", {"message": "down"}, status=503)
        self.t.add(f"{DG}/masters/1", first_503)
        app = self.app(budget=2)
        limiter = RateLimiter(0.2, time.monotonic, time.sleep, burst=1, window_limit=24, window_seconds=60.0)
        try:
            # Prime outage streak to 1, then install the fresh 1-token limiter so masters/1 gets the
            # sole token immediately and masters/2 queues in limiter._waiters.
            self.assertIsNone(app.discogs.lookup("master", 998))
            app.http.limiters["discogs"] = limiter

            res_holder: list = []
            a = app.resolver.artist(name="Cher")
            th = threading.Thread(target=lambda: res_holder.append(app.tag_sources.artist(a, app.tag_sources.budget())))
            th.start()
            self.assertTrue(started.wait(timeout=2.0))
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with limiter._cond:
                    if limiter._waiters:
                        break
                time.sleep(0.005)
            release.set()
            th.join(timeout=3.0)
            self.assertFalse(th.is_alive())
            self.assertFalse(res_holder[0].complete)
            self.assertEqual(self.t.urls(f"{DG}/masters/2"), [])
            queued = [json.loads(r["payload"]) for r in app.store.outbox_items()]
            self.assertEqual(queued, [{"task": "tags", "kind": "artist", "mbid": F.CHER}])
        finally:
            release.set()
            app.close()

        # 2) Synchronous _discogs(): cooldown starts right after precheck -> COOLDOWN_SKIP sets deferred=True.
        t2 = F.install_cher(FakeTransport())
        app2 = make_app(t2, upstream={"discogs_request_budget": 2})
        try:
            orig_get_json = app2.http.get_json

            def trip_then_get(*args, **kwargs):
                app2.http.trip_service_cooldown("discogs", 60.0, "outage", kind="outage")
                return orig_get_json(*args, **kwargs)

            app2.http.get_json = trip_then_get
            data, deferred = app2.tag_sources._discogs("master", 1, app2.tag_sources.budget())
            self.assertIsNone(data)
            self.assertTrue(deferred)
            self.assertEqual(t2.urls(DG), [])
        finally:
            app2.close()

    def test_warm_preserves_job_when_final_lookup_trips_outage_or_hits_cached_failed(self):
        clock = FakeClock()
        app = make_app(self.t, clock, upstream={"discogs_request_budget": 1})
        try:
            # Foreground request caches master 1 and enqueues warm for the remaining lookups.
            call(app, "artist.getTopTags", artist="Cher")
            self.assertEqual(len(app.store.outbox_items()), 1)

            # Warm pass fails on master 2 (streak 1) and release 9 (final lookup, streak 2 -> trips outage).
            self.t.add_json(f"{DG}/masters/2", {"message": "down"}, status=503)
            self.t.add_json(f"{DG}/releases/9", {"message": "down"}, status=503)
            self.assertEqual(app.sync.flush(), 0)
            self.assertTrue(app.discogs.in_cooldown())
            self.assertEqual(len(app.store.outbox_items()), 1)

            # After 60s cooldown expires, FAILED cache entries (300s TTL) are still fresh;
            # retry must NOT treat them as complete and delete the warm job.
            clock.t += 61
            self.assertFalse(app.discogs.in_cooldown())
            self.assertEqual(app.sync.flush(), 0)
            self.assertEqual(len(app.store.outbox_items()), 1)

            # Once failure_cache_ttl expires and Discogs recovers, warm completes and caches all tags.
            self.t.add_json(f"{DG}/masters/2", master(2, ["Soft Rock", "Synth-pop"], ["Rock", "Electronic"]))
            self.t.add_json(f"{DG}/releases/9", {"id": 9, "master_id": 2, "styles": ["Soft Rock"], "genres": ["Rock"]})
            clock.t += app.config.upstream.failure_cache_ttl + 1
            self.assertEqual(app.sync.flush(), 1)
            self.assertEqual(app.store.outbox_items(), [])
            _, body = call(app, "artist.getTopTags", artist="Cher", tagsources=1)
            self.assertEqual(body["toptags"]["tag"][0]["name"], "synth-pop")
            self.assertEqual(body["toptags"]["source"][0]["provider"], "discogs")
        finally:
            app.close()

        # A warm job that stays blocked expires cleanly with WARM_MARK_TTL instead of retrying forever.
        clock2 = FakeClock()
        t2 = F.install_cher(FakeTransport())
        t2.add_json(f"{F.MB}/release-group?type=album", {"release-group-count": 1, "release-groups": [
            rg("b0000000-0000-0000-0000-000000000001", "https://www.discogs.com/master/1"),
        ]})
        t2.add_json(f"{DG}/masters/1", {"message": "down"}, status=503)
        app2 = make_app(t2, clock2, upstream={"discogs_request_budget": 0})
        try:
            call(app2, "artist.getTopTags", artist="Cher")
            self.assertEqual(len(app2.store.outbox_items()), 1)
            clock2.t += 3601
            self.assertEqual(app2.sync.flush(), 0)
            self.assertEqual(app2.store.outbox_items(), [])
        finally:
            app2.close()

        # Transient MusicBrainz release failure during album warm preserves the job for retry.
        clock3 = FakeClock()
        t3 = F.install_believe(F.install_cher(FakeTransport()))
        rel_orig = json.loads(t3.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
        rel_with_dg = dict(rel_orig, relations=[rel("https://www.discogs.com/release/9")])
        t3.add_json(f"{F.MB}/release/{F.BELIEVE_REL}", {}, status=503)
        t3.add_json(f"{DG}/releases/9", {"id": 9, "styles": ["Euro House"], "genres": ["Electronic"]})
        t3.calls.clear()
        app3 = make_app(t3, clock3, upstream={"discogs_request_budget": 0})
        try:
            call(app3, "album.getTopTags", artist="Cher", album="Believe")
            self.assertEqual(len(app3.store.outbox_items()), 1)
            self.assertEqual(app3.sync.flush(), 0)
            self.assertEqual(len(app3.store.outbox_items()), 1)
            t3.add_json(f"{F.MB}/release/{F.BELIEVE_REL}", rel_with_dg)
            clock3.t += app3.config.listenbrainz.retry_interval + 1
            self.assertEqual(app3.sync.flush(), 1)
            self.assertEqual(app3.store.outbox_items(), [])
            _, warmed = call(app3, "album.getTopTags", artist="Cher", album="Believe", tagsources=1)
            self.assertEqual(warmed["toptags"]["source"][0]["provider"], "discogs")
        finally:
            app3.close()

    def test_album_uses_prefetched_discogs_master_without_re_fetching(self):
        self.t.add_json(f"{F.TADB}/album-mb.php", {"album": None})
        app = self.app(budget=1)
        try:
            rg_data = rg(F.BELIEVE_RG, "https://www.discogs.com/master/1")
            # Prefetched hit is used directly without cache, transport calls, or extra budget.
            budget = app.tag_sources.budget()
            res = app.tag_sources.album(
                {"release_group": rg_data, "release": {}},
                budget=budget,
                prefetched={("master", 1): master(1, ["Euro House"], ["Electronic"])},
            )
            self.assertEqual(res.provider, "discogs")
            self.assertEqual([name for name, _ in res.tags], ["Euro House", "Electronic"])
            self.assertEqual(self.t.urls(DG), [])
            self.assertEqual(budget.left, 1)

            # Prefetched miss does not re-fetch masters/1 or spend budget either.
            res_miss = app.tag_sources.album(
                {"release_group": rg_data, "release": {}},
                budget=budget,
                prefetched={("master", 1): None},
            )
            self.assertEqual(res_miss.provider, "musicbrainz")
            self.assertEqual(self.t.urls(DG), [])
            self.assertEqual(budget.left, 1)
        finally:
            app.close()

    def test_offline_uses_cache_only(self):
        app = self.app(budget=1)
        call(app, "artist.getTopTags", artist="Cher")  # caches master 1 (and the MB data)
        app.config.upstream.offline = True
        app.store.outbox_delete([r["id"] for r in app.store.outbox_items()])
        n = len(self.t.calls)
        _, body = call(app, "artist.getTopTags", artist="Cher")
        self.assertEqual([t["name"] for t in body["toptags"]["tag"]], ["euro house", "synth-pop", "electronic", "pop"])
        self.assertEqual(len(self.t.calls), n)
        self.assertEqual(app.store.outbox_items(), [])  # nothing queued while offline


if __name__ == "__main__":
    unittest.main()
