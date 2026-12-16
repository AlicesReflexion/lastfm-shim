import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

from lfmshim.api.music import _track_core
from lfmshim.metadata import choice_key, credited_artist, participant_mbid
from tools.repair_gonic import release_type, repair
from . import fixtures as F
from .helpers import make_app

SOLO = [{"artist": {"id": "a", "name": "Feist"}}]
DUET = [dict(SOLO[0], joinphrase=" + "),
        {"artist": {"id": "b", "name": "Benjamin Gibbard"}, "name": "Ben Gibbard"}]


class CreditTests(unittest.TestCase):
    def setUp(self):
        self.app = make_app()
        self.addCleanup(self.app.close)
        self.r = self.app.resolver

    def test_display_credit_and_single_artist_ids(self):
        self.assertEqual(credited_artist(SOLO), {"name": "Feist", "mbid": "a"})
        self.assertEqual(_track_core({"artist-credit": DUET})[1], {"name": "Feist + Ben Gibbard", "mbid": ""})
        self.assertEqual(participant_mbid("Feist + Ben Gibbard", DUET), "")
        self.assertEqual(participant_mbid("The Feist", DUET), "a")

    def test_do_not_fuzz_collaborations_or_symbols(self):
        for query, result in [("Long Artist Name + X", "Long Artist Name"), ("!!!", "???"), ("$NOT", "NOT")]:
            self.app.mb.search_artists = Mock(return_value={"artists": [{"name": result, "id": "bad", "score": 100}]})
            self.assertFalse(self.r.artist_mbid(query))
        self.assertNotEqual(choice_key("artist", "!!!"), choice_key("artist", "???"))
        self.app.store.cache_put("resolve:artist:feist", "bad", 3600)
        self.assertIsNone(self.r.artist("Feist", cache_only=True))

    def test_pin_and_explicit_mbid(self):
        for kind in ("album", "track"):
            self.app.store.cache_put("resolve:" + choice_key(kind, "Nirvana", "Song"), "wrong", 3600)
        self.app.config.upstream.artist_mbids["Nirvana"] = F.NIRVANA_US
        self.app.mb.artist = Mock(return_value={"name": "Nirvana", "id": F.NIRVANA_UK})
        self.assertEqual(self.r.artist_mbid("Nirvana"), F.NIRVANA_US)
        self.assertEqual(self.r.artist_summary("Nirvana", F.NIRVANA_UK)["id"], F.NIRVANA_UK)
        self.assertFalse(self.r.track_mbid("Nirvana", "Song", cache_only=True))
        results = [{"id": mid, "title": "Song", "artist-credit": [{"artist": {"id": mid, "name": "Nirvana"}}]}
                   for mid in [F.NIRVANA_UK, F.NIRVANA_US]]
        self.app.mb.search_release_groups = Mock(return_value={"release-groups": results})
        self.assertEqual(self.r.album_mbid("Nirvana", "Song"), F.NIRVANA_US)
        self.assertEqual(self.r._pick_track_entry("Nirvana", "Song", results)["id"], F.NIRVANA_US)

    def test_whole_credit_wins_and_participant_can_find_duet(self):
        duo = {"id": "duo", "title": "Song", "artist-credit": DUET, "releases": [{}]}
        solo = {"id": "solo", "title": "Song", "artist-credit": SOLO}
        self.assertEqual(self.r._pick_track_entry("Feist", "Song", [duo, solo]), solo)
        for name in ("Benjamin Gibbard", "Feist + Ben Gibbard", "Feist + Benjamin Gibbard", "Feist and Ben Gibbard"):
            self.assertEqual(self.r._pick_track_entry(name, "Song", [duo, solo]), duo)
        self.app.mb.search_release_groups = Mock(return_value={"release-groups": [duo]})
        self.assertEqual(self.r.album_mbid("Feist", "Song"), "")
        self.assertEqual(self.r.album_mbid("Feist + Benjamin Gibbard", "Song"), "duo")
        fuzzy = [dict(r, title="Train Song", score=95) for r in (duo, solo)]
        self.assertEqual(self.r._pick_track_entry("Feist", "Train Sng", fuzzy)["id"], "solo")

    def test_joined_canonical_search_verifies_whole_credit(self):
        # The joined name is indexed with "Ben", not "Benjamin".
        name = "Feist + Benjamin Gibbard"
        self.app.mb.search_artists = Mock(return_value={})
        self.app.mb.search = Mock(return_value={"recordings": [
            {"id": "solo", "title": "Train Song", "artist-credit": SOLO},
            {"id": "duet", "title": "Train Song", "artist-credit": DUET},
        ]})
        self.assertEqual(self.r.track_mbid(name, "Train Song"), "duet")
        self.app.mb.search.assert_called_once()
        self.assertIn('OR artistname:"Feist"', self.app.mb.search.call_args.args[1])
        self.assertEqual(self.r.track_mbid("Feist + Somebody Else", "Train Song"), "")

    def test_feature_search_goes_directly_to_recordings(self):
        self.app.mb.search_artists = Mock(side_effect=AssertionError("redundant lookup"))
        self.app.mb.search_recordings = Mock(return_value={})
        self.assertFalse(self.r.track_mbid("A feat. B", "Song"))
        self.app.mb.search_recordings.assert_called_once()

    def test_enrichment_scoped_to_play_and_album_artist(self):
        play = dict(artist="Benjamin Gibbard", track="Train Song", album="Dark Was the Night",
                    albumArtist="Various Artists", timestamp=123)
        self.r.track = Mock(return_value={"id": "rec", "artist-credit": DUET})
        self.r.album = Mock(return_value={"release": {"id": "comp"}})
        self.app.store.add_scrobble("u", play)
        self.app.store.add_scrobble("u", dict(play, timestamp=124))
        self.app.scrobbled("u", [play])
        self.app.sync.flush()
        self.r.album.assert_called_once_with(artist="Various Artists", album=play["album"])
        other, enriched = self.app.store.recent_scrobbles("u", 2)[0]
        self.assertEqual(other["track_mbid"], "")
        self.assertEqual((enriched["artist_mbid"], enriched["album_mbid"]), ("b", "comp"))
        self.assertFalse(self.app.store.top("u", "album", 1)[0][0]["artist_mbid"])


class GonicTests(unittest.TestCase):
    def test_only_recognized_character_lists(self):
        for value in ("ep", "single", "album; compilation; soundtrack", "album; dj-mix; live",
                      "album; field recording", "album; mixtape/street"):
            self.assertEqual(release_type(", ".join(value)), value.replace(";", ","))
        for raw in ("album, live", "e, p, x", "a, b", "ep", "album; compilation"):
            self.assertEqual(release_type(raw), raw)

    def test_preview_backup_credit_preservation_and_rescan(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            path = Path(tmp) / "gonic.db"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""
                    CREATE TABLE artists(id INTEGER PRIMARY KEY, name, music_brainz_id, name_u_dec);
                    CREATE TABLE artist_infos(id);
                    CREATE TABLE artist_stars(artist_id);
                    CREATE TABLE artist_ratings(artist_id);
                    CREATE TABLE albums(id INTEGER PRIMARY KEY, tag_album_artist, tag_release_type);
                    CREATE TABLE tracks(id INTEGER PRIMARY KEY, tag_track_artist);
                    CREATE TABLE album_credits(album_id, artist_id, role, credited_as);
                    CREATE TABLE track_credits(track_id, artist_id, role, credited_as);
                    INSERT INTO artists VALUES(1,'A + B','a','stale');
                    INSERT INTO artists VALUES(2,'A','','');
                    INSERT INTO artist_infos VALUES(1);
                    INSERT INTO albums VALUES(1,'A','a, l, b, u, m');
                    INSERT INTO tracks VALUES(1,'A + B'), (2,'A');
                    INSERT INTO track_credits VALUES(1,1,'artist',''), (2,2,'artist','');
                """)
                mapping = {"a": {"from": "A + B", "to": "A"}}
                with self.assertRaisesRegex(ValueError, "conflicting"):
                    repair(path, mapping, True)
                mapping["a"]["merge_id"] = True
                with self.assertRaisesRegex(ValueError, "Invalid merge_id"):
                    repair(path, mapping)
                mapping["a"]["merge_id"] = 2
                db.execute("CREATE TABLE extra(owner INTEGER REFERENCES artists(id) ON DELETE CASCADE)")
                with self.assertRaisesRegex(ValueError, "unknown references"):
                    repair(path, mapping)
                db.execute("DROP TABLE extra")
                repair(path, mapping)
                self.assertEqual(db.execute("SELECT name FROM artists").fetchone(), ("A + B",))
                repair(path, mapping, True, True)
                repair(path, mapping, True, True)
                self.assertEqual(len(list(path.parent.glob("metadata-backup-*"))), 1)
                self.assertEqual(db.execute("SELECT name, name_u_dec FROM artists").fetchall(), [("A", "")])
                self.assertEqual(db.execute("SELECT DISTINCT artist_id FROM track_credits").fetchall(), [(1,)])
                self.assertEqual(db.execute("SELECT credited_as FROM track_credits ORDER BY track_id").fetchall(),
                                 [("A + B",), ("",)])
                self.assertIsNone(db.execute("SELECT * FROM artist_infos").fetchone())
                db.execute("UPDATE albums SET tag_release_type='a, l, b, u, m'")
                db.execute("INSERT INTO albums VALUES(2,'A','a, l, b, u, m')")
                self.assertEqual(db.execute("SELECT tag_release_type FROM albums").fetchall(), [("album",)] * 2)
