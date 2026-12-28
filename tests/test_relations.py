"""track.getRelations: links between songs."""

import json
import unittest

from lfmshim.relations import merged, relation
from .helpers import FakeTransport, call, make_app

MB = "https://musicbrainz.org/ws/2"


def mbid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


ALBUM, SONG, OTHER, WORK, WORK2 = (mbid(n) for n in range(1, 6))


def recording(rid, title, artist, relations=(), **extra):
    return {"id": rid, "title": title, "relations": list(relations),
            "artist-credit": [{"name": artist, "joinphrase": "", "artist": {"id": "id-" + artist, "name": artist}}],
            **extra}


def rec_link(kind, direction, rid, title, artist):
    return {"target-type": "recording", "type": kind, "direction": direction, "attributes": [],
            "recording": recording(rid, title, artist)}


def performs(work_id, title, attributes=(), links=()):
    return {"target-type": "work", "type": "performance", "direction": "forward", "attributes": list(attributes),
            "work": {"id": work_id, "title": title, "relations": [
                {"target-type": "work", "type": k, "direction": d, "work": {"id": i, "title": t}}
                for k, d, i, t in links]}}


def performed_by(rid, title, artist, attributes=(), **extra):
    return {"target-type": "recording", "type": "performance", "direction": "backward",
            "attributes": list(attributes), "recording": recording(rid, title, artist, **extra)}


def release(*recordings):
    return {"id": ALBUM, "media": [{"tracks": [{"recording": r} for r in recordings]}]}


class RelationTests(unittest.TestCase):
    def setUp(self):
        self.t = FakeTransport()
        self.app = make_app(self.t)
        self.addCleanup(self.app.close)

    def relations(self, source="musicbrainz", **params):
        params["source"] = source
        status, body = call(self.app, "track.getRelations", **params)
        self.assertEqual(status, 200)
        return body["relations"]

    @staticmethod
    def types(result):
        return {(r["type"], r["name"]) for r in result["relation"]}

    @staticmethod
    def statuses(result):
        return {s["name"]: s["status"] for s in result["source"]}

    def test_recording_links_read_from_the_song_asked_about(self):
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Song", "Artist", [
            rec_link("samples material", "forward", mbid(11), "Sampled", "A"),
            rec_link("samples material", "backward", mbid(12), "Sampler", "B"),
            rec_link("remix", "backward", mbid(13), "Song (remix)", "C"),
            rec_link("instrumental", "forward", mbid(14), "Song (instrumental)", "Artist"),
            rec_link("karaoke", "backward", mbid(15), "Sung", "Artist"),
            rec_link("music video", "forward", mbid(16), "Song", "Artist"),
        ]))
        result = self.relations(mbid=SONG)
        self.assertEqual(self.types(result), {
            ("samples", "Sampled"), ("sampled_by", "Sampler"), ("remixed_by", "Song (remix)"),
            ("has_instrumental", "Song (instrumental)"), ("karaoke_of", "Sung")})
        self.assertEqual(result["relation"][0], {"type": "samples", "name": "Sampled", "artist": "A",
                                                 "mbid": mbid(11), "work": "", "source": ["musicbrainz"]})
        self.assertEqual(result["@attr"], {"artist": "Artist", "track": "Song", "mbid": SONG})
        self.assertEqual(self.statuses(result), {"musicbrainz": "ok"})

    def test_two_recordings_of_the_same_name_are_both_listed(self):
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Lady", "Modjo", [
            rec_link("samples material", "forward", mbid(11), "Soup for One", "Chic"),
            rec_link("samples material", "forward", mbid(12), "Soup for One", "Chic"),
            rec_link("samples material", "forward", mbid(12), "Soup for One", "Chic")]))
        self.assertEqual([r["mbid"] for r in self.relations(mbid=SONG)["relation"]], [mbid(11), mbid(12)])

    def test_an_album_costs_one_request(self):
        self.t.add_json(f"{MB}/release/{ALBUM}", release(
            recording(SONG, "One", "Artist", [rec_link("samples material", "forward", mbid(11), "Sampled", "A")]),
            recording(OTHER, "Two", "Artist")))
        self.assertEqual(self.types(self.relations(mbid=SONG, albummbid=ALBUM)), {("samples", "Sampled")})
        two = self.relations(mbid=OTHER, albummbid=ALBUM)
        self.assertEqual((two["relation"], self.statuses(two)), ([], {"musicbrainz": "ok"}))
        self.assertEqual(len(self.t.calls), 1)

    def test_song_missing_from_the_album_is_looked_up_itself(self):
        self.t.add_json(f"{MB}/release/{ALBUM}", release())
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Song", "Artist"))
        self.assertEqual(self.statuses(self.relations(mbid=SONG, albummbid=ALBUM)), {"musicbrainz": "ok"})

    def test_cover_leads_to_the_plain_recording_by_the_original_artist(self):
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Song", "Coverer", [performs(WORK, "Song", ["cover"])]))
        self.t.add_json(f"{MB}/work/{WORK}", {"relations": [
            performed_by(SONG, "Song", "Coverer", ["cover"]),
            performed_by(mbid(21), "Song", "Original", ["live"]),
            performed_by(mbid(22), "Song", "Original", disambiguation="demo"),
            performed_by(mbid(23), "Song", "Original"),
            performed_by(mbid(24), "Song", "Someone", video=True)]})
        result = self.relations(mbid=SONG)
        self.assertEqual(result["relation"], [{"type": "cover_of", "name": "Song", "artist": "Original",
                                               "mbid": mbid(23), "work": WORK, "source": ["musicbrainz"]}])
        self.assertEqual(result["work"], [{"mbid": WORK, "name": "Song", "cover": "1"}])

    def test_uncertain_original_leaves_artist_and_mbid_empty(self):
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Standard", "Coverer",
                                                          [performs(WORK, "Standard", ["cover"])]))
        self.t.add_json(f"{MB}/work/{WORK}", {"relations": [
            performed_by(mbid(21), "Standard", "One"), performed_by(mbid(22), "Standard", "Two")]})
        self.assertEqual(self.relations(mbid=SONG)["relation"],
                         [{"type": "cover_of", "name": "Standard", "artist": "", "mbid": "", "work": WORK,
                           "source": ["musicbrainz"]}])

    def test_quotations_and_adaptations_lead_to_the_older_song(self):
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Song", "Artist", [performs(WORK, "Song", links=[
            ("musical quotation", "forward", WORK2, "Quoted"),
            ("musical quotation", "backward", mbid(31), "Quoting"),
            ("based on", "backward", mbid(32), "Basis"),
            ("based on", "forward", mbid(33), "Adaptation")])]))
        self.t.add_json(f"{MB}/work/{WORK2}", {"relations": [performed_by(mbid(41), "Quoted", "Older")]})
        self.t.add_json(f"{MB}/work/{mbid(32)}", {"relations": []})
        result = self.relations(mbid=SONG)
        self.assertEqual(self.types(result), {("interpolates", "Quoted"), ("based_on", "Basis")})
        self.assertEqual(result["work"], [{"mbid": WORK, "name": "Song", "cover": "0"}])

    def test_failed_and_unknown_are_not_nothing_found(self):
        self.t.add_json(f"{MB}/recording/{SONG}", {}, status=503)
        self.t.add_json(f"{MB}/recording/{OTHER}", {}, status=404)
        self.assertEqual(self.statuses(self.relations(mbid=SONG)), {"musicbrainz": "failed"})
        self.assertEqual(self.statuses(self.relations(mbid=OTHER)), {"musicbrainz": "unknown"})
        # A failure is not cached: the next request asks again.
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Song", "Artist"))
        self.assertEqual(self.statuses(self.relations(mbid=SONG)), {"musicbrainz": "ok"})

    def test_a_failing_album_is_not_asked_again_for_each_song(self):
        self.t.add_json(f"{MB}/release/{ALBUM}", {}, status=503)
        self.assertEqual(self.statuses(self.relations(mbid=SONG, albummbid=ALBUM)), {"musicbrainz": "failed"})
        asked = len(self.t.calls)
        self.assertEqual(self.statuses(self.relations(mbid=OTHER, albummbid=ALBUM)), {"musicbrainz": "failed"})
        self.assertEqual(len(self.t.calls), asked)
        self.app.clock.sleep(60)
        self.t.add_json(f"{MB}/release/{ALBUM}", release(recording(SONG, "One", "Artist")))
        self.assertEqual(self.statuses(self.relations(mbid=SONG, albummbid=ALBUM)), {"musicbrainz": "ok"})

    def test_song_is_found_by_name_without_an_mbid(self):
        self.app.resolver.track_mbid = lambda artist, track: SONG if (artist, track) == ("Artist", "Song") else ""
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Song", "Artist"))
        self.assertEqual(self.relations(artist="Artist", track="Song")["@attr"]["mbid"], SONG)
        self.assertEqual(self.statuses(self.relations(artist="Artist", track="Other")), {"musicbrainz": "unknown"})

    def test_another_version_found_by_name_is_not_the_song(self):
        self.app.resolver.track_mbid = lambda artist, track: SONG
        for found, asked, status in [("Song (Club remix)", "Song", "unknown"), ("Song", "Song (live)", "unknown"),
                                     ("Song", "Song (feat. Guest) [2011 Remaster]", "ok"),
                                     ("Song, Part II", "Song, Pt. II", "ok")]:
            with self.subTest(asked):
                self.app.mb.recording_song_links = lambda _, t=found: {
                    "id": SONG, "title": t, "artist": "Artist", "links": [], "works": []}
                self.assertEqual(self.statuses(self.relations(artist="Artist", track=asked)), {"musicbrainz": status})

    def test_lookups_run_at_background_priority(self):
        seen = []

        def answer(*_):
            seen.append(self.app.http._current_priority())
            return 200, recording(SONG, "Song", "Artist")
        self.t.add(f"{MB}/recording/{SONG}", answer)
        self.relations(mbid=SONG)
        self.assertEqual(seen, [1])

    def test_a_song_must_be_named(self):
        for params in ({}, {"artist": "Artist"}, {"mbid": "nonsense"}):
            self.assertEqual(call(self.app, "track.getRelations", **params)[1]["error"], 6)
        for source in ("other", "genius"):
            self.assertEqual(call(self.app, "track.getRelations", mbid=SONG, source=source)[1]["error"], 6)

    def test_xml(self):
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Song", "Artist", [
            rec_link("samples material", "forward", mbid(11), "Sampled", "A")]))
        _, xml = call(self.app, "track.getRelations", fmt=None, mbid=SONG)
        self.assertIn("<type>samples</type><name>Sampled</name>", xml)
        self.assertIn("<source><name>musicbrainz</name><status>ok</status></source>", xml)


GENIUS = "https://api.genius.com"
LABS = "https://labs.api.listenbrainz.org/acr-lookup/json"


def genius_song(gid, title, artist, featured=()):
    return {"id": gid, "title": title, "primary_artist_names": artist, "primary_artist": {"name": artist},
            "primary_artists": [{"name": artist}], "featured_artists": [{"name": f} for f in featured]}


class GeniusTests(unittest.TestCase):
    statuses = staticmethod(RelationTests.statuses)

    def setUp(self):
        self.t = FakeTransport()
        self.app = make_app(self.t, upstream={"genius_token": "secret-token"})
        self.addCleanup(self.app.close)
        self.mbids = {}
        self.t.add(LABS, self.labs, method="POST")

    def labs(self, method, url, headers, body):
        return 200, [{"artist_credit_arg": q["artist_credit_name"], "recording_arg": q["recording_name"],
                      "recording_mbid": self.mbids[q["artist_credit_name"], q["recording_name"]]}
                     for q in json.loads(body) if (q["artist_credit_name"], q["recording_name"]) in self.mbids]

    def hits(self, *songs):
        self.t.add_json(f"{GENIUS}/search", {"response": {"hits": [{"type": "song", "result": s} for s in songs]}})

    def song(self, gid, **groups):
        self.t.add_json(f"{GENIUS}/songs/{gid}", {"response": {"song": {"song_relationships": [
            {"relationship_type": kind, "type": kind, "songs": songs} for kind, songs in groups.items()]}}})

    def ask(self, artist, track, source="genius", **params):
        return call(self.app, "track.getRelations", artist=artist, track=track, source=source, **params)[1]["relations"]

    def test_relations_get_the_mbid_of_an_exact_name_match(self):
        self.hits(genius_song(1, "Smile", "JAŸ-Z", ["Gloria Carter"]))
        self.song(1, samples=[genius_song(2, "Love’s in\xa0Need", "Stevie Wonder")],
                  sampled_in=[genius_song(3, "\u200bobscure", "Nobody")],
                  interpolated_by=[genius_song(4, "Mother I Sober", "Kendrick Lamar", ["Beth Gibbons"])],
                  translations=[genius_song(5, "Smile (Übersetzung)", "Genius Übersetzungen")])
        self.mbids = {("Stevie Wonder", "Love’s in Need"): mbid(51),
                      ("Kendrick Lamar feat. Beth Gibbons", "Mother I Sober"): mbid(52)}
        result = self.ask("Jay-Z", "Smile (feat. Gloria Carter)")
        self.assertEqual(result["relation"], [
            {"type": "samples", "name": "Love’s in Need", "artist": "Stevie Wonder", "mbid": mbid(51), "work": "",
             "source": ["genius"]},
            {"type": "sampled_by", "name": "obscure", "artist": "Nobody", "mbid": "", "work": "", "source": ["genius"]},
            {"type": "interpolated_by", "name": "Mother I Sober", "artist": "Kendrick Lamar", "mbid": mbid(52),
             "work": "", "source": ["genius"]}])
        self.assertEqual(self.statuses(result), {"genius": "ok"})
        # Genius is asked with the token, and the other services never see it.
        self.assertEqual({u.split("/")[2] for _, u, h, _ in self.t.calls if "secret-token" in str(h)},
                         {"api.genius.com"})

    def test_only_the_same_song_by_the_same_artist_counts(self):
        for asked, hit, same in [
            (("Beck", "Loser"), ("Loser", "Beck"), True),
            (("Beck", "Loser"), ("Loser (Remix)", "Beck"), False),
            (("Beck", "Loser"), ("Loser", "Tribute Band"), False),
            (("Pavement", "5-4=Unity"), ("5 - 4 = Unity", "Pavement"), True),
            (("Grimes", "World Princess, part II"), ("World Princess, Pt. II", "Grimes"), True),
            (("ヨルシカ", "八月"), ("八月 (August)", "ヨルシカ (Yorushika)"), True),
            (("ヨルシカ", "八月"), ("八月 (Live)", "ヨルシカ (Yorushika)"), False),
            (("Digable Planets & Guest", "Song"), ("Song", "Digable Planets"), True),
            (("The Beatles", "Song"), ("Song", "Beatles"), True),
            (("Headliner feat. Guest", "Intro"), ("Intro", "Guest"), False),
            (("Artist", "Song feat. Guest (Club Remix)"), ("Song", "Artist"), False),
            (("Future Islands", "Intro"), ("Intro", "Future"), False),
            (("Tyler, the Creator feat. Kali Uchis", "Song"), ("Song", "Tyler, The Creator"), True),
            (("Lil Nas X feat. Billy Ray Cyrus", "Song"), ("Song", "Lil Nas X"), True),
            (("Lil Nas X & Jack Harlow", "Song"), ("Song", "Lil Nas X"), True),
            (("Florence + the Machine feat. Dizzee Rascal", "Song"), ("Song", "Florence + The Machine"), True),
            (("Artist", "Song ft. Guest - Live"), ("Song", "Artist"), False),
            (("Artist", "Song ft. Guest – Live"), ("Song", "Artist"), False),
            (("Artist", "Song feat. Guest"), ("Song", "Artist"), True),
        ]:
            with self.subTest(asked=asked, hit=hit):
                self.app.genius.search = lambda _, h=hit: [
                    {"id": 1, "title": h[0], "artist": h[1], "artists": [h[1]], "featured": []}]
                self.app.genius.relations = lambda _: []
                self.assertEqual(self.statuses(self.ask(*asked)), {"genius": "ok" if same else "unknown"})

    def test_the_full_credit_is_preferred(self):
        self.hits(genius_song(1, "Kiss", "Prince"), genius_song(2, "Kiss", "Prince & The Revolution"))
        self.song(2, covered_by=[genius_song(3, "Kiss", "Tom Jones", ["Art of Noise"])])
        self.mbids = {("Tom Jones", "Kiss"): mbid(61), ("Tom Jones feat. Art of Noise", "Kiss"): mbid(62)}
        self.assertEqual([r["mbid"] for r in self.ask("Prince and the Revolution", "Kiss")["relation"]], [mbid(62)])

    def test_a_solo_song_is_preferred_over_a_collaboration(self):
        both = {**genius_song(1, "Intro", "Future & Drake"), "primary_artists": [{"name": "Future"}, {"name": "Drake"}]}
        self.hits(both, genius_song(2, "Intro", "Drake"))
        self.song(2, samples=[genius_song(3, "Old", "Older")])
        self.assertEqual([r["name"] for r in self.ask("Drake", "Intro")["relation"]], ["Old"])

    def test_an_equal_mbid_beats_an_equal_name(self):
        out = merged([relation("samples", "Soup", "Chic", mbid(1), "musicbrainz"),
                      relation("samples", "Soup", "Chic", mbid(2), "musicbrainz"),
                      relation("samples", "Soup", "Chic", mbid(2), "genius")])
        self.assertEqual([(r["mbid"], r["source"]) for r in out],
                         [(mbid(1), ["musicbrainz"]), (mbid(2), ["musicbrainz", "genius"])])

    def test_the_same_song_from_both_sources_is_one_relation(self):
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Paper Tiger", "Beck", [
            rec_link("samples material", "forward", mbid(11), "Cargo culte", "Serge Gainsbourg")]))
        self.hits(genius_song(1, "Paper Tiger", "Beck"))
        self.song(1, samples=[genius_song(2, "Cargo Culte", "Serge Gainsbourg")])
        self.mbids = {("Serge Gainsbourg", "Cargo Culte"): mbid(12)}
        # Without names in the request, Genius is asked for the ones MusicBrainz has.
        status, body = call(self.app, "track.getRelations", mbid=SONG)
        self.assertEqual(body["relations"]["relation"], [
            {"type": "samples", "name": "Cargo culte", "artist": "Serge Gainsbourg", "mbid": mbid(11), "work": "",
             "source": ["musicbrainz", "genius"]}])
        self.assertEqual(self.statuses(body["relations"]), {"musicbrainz": "ok", "genius": "ok"})

    def test_one_source_failing_keeps_the_other(self):
        self.t.add_json(f"{MB}/recording/{SONG}", {}, status=503)
        self.hits(genius_song(1, "Song", "Artist"))
        self.song(1, samples=[genius_song(2, "Old", "Older")])
        result = call(self.app, "track.getRelations", mbid=SONG, artist="Artist", track="Song")[1]["relations"]
        self.assertEqual(result["source"], [{"name": "musicbrainz", "status": "failed", "retryafter": "60"},
                                            {"name": "genius", "status": "ok"}])
        self.assertEqual([r["name"] for r in result["relation"]], ["Old"])

    def test_used_up_quota_stops_requests_until_it_is_renewed(self):
        self.t.add(f"{GENIUS}/search", (429, {}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "7200"}))
        self.assertEqual(self.ask("A", "One")["source"], [{"name": "genius", "status": "failed", "retryafter": "7200"}])
        self.app.clock.sleep(1000)
        self.assertEqual(self.ask("A", "Two")["source"], [{"name": "genius", "status": "failed", "retryafter": "6200"}])
        self.assertEqual(len(self.t.calls), 1)
        self.app.clock.sleep(6200)
        self.hits()
        self.assertEqual(self.statuses(self.ask("A", "Two")), {"genius": "unknown"})

    def test_failed_mbid_lookup_is_retried_not_stored_without_mbids(self):
        self.hits(genius_song(1, "Song", "Artist"))
        self.song(1, samples=[genius_song(2, "Old", "Older")])
        self.t.add_json(LABS, {}, status=500, method="POST")
        result = self.ask("Artist", "Song")
        self.assertEqual((result["relation"], self.statuses(result)), ([], {"genius": "failed"}))
        # ListenBrainz sends the reset as a clock time, not as seconds.
        self.t.add(LABS, (429, {}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1766900000"}), method="POST")
        self.assertEqual(self.ask("Artist", "Song")["source"][0]["retryafter"], "60")

    def test_off_without_a_token(self):
        self.app.genius.token = ""
        self.assertEqual(self.statuses(self.ask("A", "One")), {"genius": "off"})


if __name__ == "__main__":
    unittest.main()
