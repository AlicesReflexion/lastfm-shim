"""track.getRelations: links between songs."""

import unittest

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

    def relations(self, **params):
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

    def test_xml(self):
        self.t.add_json(f"{MB}/recording/{SONG}", recording(SONG, "Song", "Artist", [
            rec_link("samples material", "forward", mbid(11), "Sampled", "A")]))
        _, xml = call(self.app, "track.getRelations", fmt=None, mbid=SONG)
        self.assertIn("<type>samples</type><name>Sampled</name>", xml)
        self.assertIn("<source><name>musicbrainz</name><status>ok</status></source>", xml)


if __name__ == "__main__":
    unittest.main()
