"""work.getIncipits and composer.getIncipits."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from lfmshim.incipits import Incipits

from .helpers import FakeTransport, call, make_app
from .test_compositions import mbid

SCHEMA = """
CREATE TABLE composer(mbid TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE incipit(id INTEGER PRIMARY KEY, format TEXT, notation TEXT, voice TEXT, source TEXT, url TEXT, license TEXT);
CREATE TABLE work(mbid TEXT PRIMARY KEY, composer TEXT, place INTEGER, incipit INTEGER, of TEXT);
"""
SONATA = ("mei", "<mei/>", "", "DCML", "https://example.org/1", "CC BY-NC-SA 4.0")
ARIA = ("pae", "@clef:C-1", "soprano", "RISM", "https://rism.online/sources/2", "CC BY 3.0")


class IncipitTest(unittest.TestCase):
    def setUp(self):
        self.app = make_app(FakeTransport())
        self.addCleanup(self.app.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app.incipits = Incipits(Path(folder.name) / "incipits.db")

    def file(self, works, updated=1000):
        """works: (number, number of the opening or None, number of the work it's from)"""
        path = self.app.incipits.path
        path.unlink(missing_ok=True)
        db = sqlite3.connect(path)
        db.executescript(SCHEMA)
        db.execute("INSERT INTO composer VALUES(?,'Mozart')", (mbid(900),))
        db.executemany("INSERT INTO incipit VALUES(?,?,?,?,?,?,?)", [(1, *SONATA), (2, *ARIA)])
        db.executemany("INSERT INTO work VALUES(?,?,?,?,?)",
                       [(mbid(n), mbid(900), place, i, mbid(of) if of else "") for place, (n, i, of) in enumerate(works)])
        db.execute(f"PRAGMA user_version={updated}")
        db.commit()
        db.close()

    def ask(self, method, **params):
        status, body = call(self.app, method, **params)
        self.assertEqual(status, 200, body)
        return body["incipits"]

    def test_tells_apart_works_without_opening_and_unknown_ones(self):
        self.file([(5, 1, 0), (6, None, 0), (7, 2, 8)])
        got = self.ask("work.getIncipits", mbid=",".join(map(mbid, (7, 6, 9, 5, 7))))
        self.assertEqual(got["incipit"], [
            {"mbid": mbid(7), "status": "ok", **dict(zip(("format", "notation", "voice", "source", "url", "license"), ARIA)), "of": mbid(8)},
            {"mbid": mbid(6), "status": "none"},
            {"mbid": mbid(9), "status": "unknown"},
            {"mbid": mbid(5), "status": "ok", **{k: v for k, v in zip(("format", "notation", "voice", "source", "url", "license"), SONATA) if v}},
        ])
        self.assertEqual(got["@attr"], {"updated": "1000"})

    def test_gives_a_composer_in_pages_in_order(self):
        self.app.incipits.PER_PAGE = 2
        self.file([(9, 1, 0), (8, None, 0), (7, 2, 0), (6, 1, 0)])
        first, second = (self.ask("composer.getIncipits", mbid=mbid(900), page=p) for p in (1, 2))
        self.assertEqual([i["mbid"] for i in first["incipit"] + second["incipit"]], [mbid(9), mbid(7), mbid(6)])
        self.assertEqual(first["@attr"], {"mbid": mbid(900), "status": "ok", "page": "1", "perPage": "2",
                                          "totalPages": "2", "total": "3", "updated": "1000"})
        self.assertEqual(self.ask("composer.getIncipits", mbid=mbid(901)),
                         {"incipit": [], "@attr": {"mbid": mbid(901), "status": "unknown", "updated": "1000"}})

    def test_works_without_the_file_and_sees_a_new_one(self):
        self.assertEqual(self.ask("work.getIncipits", mbid=mbid(5))["incipit"], [{"mbid": mbid(5), "status": "unknown"}])
        self.assertEqual(self.ask("composer.getIncipits", mbid=mbid(900))["@attr"], {"mbid": mbid(900), "status": "unknown", "updated": "0"})
        for updated in (1000, 2000):
            self.file([(5, 1, 0)], updated)
            got = self.ask("work.getIncipits", mbid=mbid(5))
            self.assertEqual((got["incipit"][0]["status"], got["@attr"]["updated"]), ("ok", str(updated)))

    def test_refuses_what_is_no_mbid_and_too_many(self):
        for bad in ("x", f"{mbid(1)},x", ",", ",".join(mbid(n) for n in range(101))):
            self.assertEqual(call(self.app, "work.getIncipits", mbid=bad)[1]["error"], 6)
