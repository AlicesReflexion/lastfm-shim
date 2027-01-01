"""composer.getInfo: who is a classical composer."""

import unittest
from urllib.parse import parse_qs, urlsplit

from lfmshim.composers import judge

from .helpers import FakeTransport, call, make_app

MB = "https://musicbrainz.org/ws/2"
WD = "https://www.wikidata.org/w/api.php"
ME = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"


def works(checked, classical=0, songs=0):
    return {"total": checked, "checked": checked, "classical": classical, "songs": songs}


class JudgeTests(unittest.TestCase):
    """Real numbers from MusicBrainz and Wikidata, 2027-01-01."""

    def check(self, expected, *args):
        self.assertEqual(judge(*args), (expected[0], list(expected[1:])))

    def test_composers(self):
        self.check(("yes", "works", "tags", "wikidata"), works(100, 74, 10), {"classical": 16, "polish": 7, "piano": 7},
                   {"movement": ["Romantic music"]})
        self.check(("yes", "tags", "wikidata"), works(98, 2, 7), {"classical": 4, "composer": 4, "french": 3},  # Satie
                   {"movement": ["avant-garde"], "genre": ["Romantic music", "Impressionism"]})
        self.check(("yes", "works", "tags", "wikidata"), works(27, 7, 1), {"classical": 1, "composer": 1, "contemporary": 1},  # Rutter
                   {"genre": ["choral music"], "occupation": ["conductor"]})
        self.check(("yes", "works"), works(35, 27, 4), {"composer": 1}, {"occupation": ["violinist"]})  # Amanda Maier

    def test_others(self):
        self.check(("no",), works(87, 0, 69), {"composer": 2, "traditional pop": 1}, {"genre": ["vaudeville", "musical play"]})  # Berlin
        self.check(("no",), works(63, 2, 28), {"jazz": 5, "swing": 3}, {"movement": ["Harlem Renaissance"]})  # Ellington
        self.check(("no", "wikidata"), works(68, 0, 68), {"rock": 5}, {"genre": ["baroque pop", "classical music"]})  # Tori Amos

    def test_in_between(self):
        self.check(("unsure", "tags"), works(93, 1, 0), {"modern classical": 6, "ambient": 4}, {"genre": ["postminimalism"]})

    def test_names_that_only_sound_classical(self):
        for name in ("baroque pop", "symphonic metal", "hindustani classical", "classical crossover", "neoclassical dark wave"):
            self.check(("no",), works(0), {name: 5}, {})

    def test_little_known(self):
        self.check(("unsure",), works(0), {}, {})
        self.check(("unsure",), works(0), {}, {"id": "Q1"})
        self.check(("unsure",), works(6, 4), {"composer": 1}, {"occupation": ["composer"]})


class MethodTests(unittest.TestCase):
    def setUp(self):
        self.t = FakeTransport()
        self.app = make_app(self.t)
        self.addCleanup(self.app.close)
        self.t.add_json(f"{MB}/artist/{ME}", {
            "id": ME, "name": "Satie", "sort-name": "Satie, Erik", "type": "Person", "life-span": {"begin": "1866", "end": "1925"},
            "tags": [{"name": "classical", "count": 4}, {"name": "french", "count": 3}], "genres": [{"name": "classical", "count": 4}],
            "relations": [{"type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q1"}}]})
        by = [{"target-type": "artist", "type": "composer", "artist": {"id": ME, "name": "Satie"}}]
        words = [{"target-type": "artist", "type": "lyricist", "artist": {"id": ME, "name": "Satie"}}]
        self.t.add_json(f"{MB}/work", {"work-count": 705, "works": [
            {"id": "w1", "title": "Sonatine, op. 5", "relations": by}, {"id": "w2", "title": "Je te veux", "type": "Song", "relations": by},
            {"id": "w3", "title": "Ballet", "type": "Ballet", "relations": by}, {"id": "w4", "title": "Mass in C major", "relations": words}]})

    def ask(self, mbid=ME):
        status, body = call(self.app, "composer.getInfo", mbid=mbid)
        self.assertEqual(status, 200)
        return body["composer"]

    def wikidata(self, method, url, headers, body):
        labels = parse_qs(urlsplit(url).query)["props"] == ["labels"]
        genre = {"mainsnak": {"datavalue": {"value": {"id": "Q2"}}}, "rank": "normal"}
        return 200, {"entities": {"Q2": {"labels": {"en": {"value": "opera"}}}} if labels else {"Q1": {"id": "Q1", "claims": {"P136": [genre]}}}}

    def test_answer(self):
        self.t.add(WD, self.wikidata)
        found = self.ask()
        self.assertEqual((found["classical"], found["sign"], found["born"]), ("yes", ["tags", "wikidata"], "1866"))
        self.assertEqual(found["works"], {"total": "705", "checked": "3", "classical": "2", "songs": "1"})
        self.assertEqual(found["tag"], [{"name": "classical", "count": "4"}, {"name": "french", "count": "3"}])
        self.assertEqual(found["wikidata"], {"id": "Q1", "genre": ["opera"]})
        self.assertEqual(found["@attr"], {"mbid": ME, "status": "ok"})
        asked = len(self.t.calls)
        self.ask()
        self.assertEqual(len(self.t.calls), asked)

    def test_classical_tags_are_always_shown(self):
        tags = {"id": ME, "name": "X", "tags": [{"name": f"a{i:02}", "count": 1} for i in range(15)] + [
            {"name": n, "count": 1} for n in ("baroque", "choral", "classical")]}
        self.t.routes.clear()
        self.t.add_json(f"{MB}/artist/{ME}", tags)
        self.t.add_json(f"{MB}/work", {"work-count": 0, "works": []})
        self.t.add_json(WD, {"query": {"search": []}})
        found = self.ask()
        self.assertEqual((found["sign"], [t["name"] for t in found["tag"]][-4:]), (["tags"], ["a11", "baroque", "choral", "classical"]))
        self.assertNotIn("born", found)

    def test_without_wikidata(self):
        self.t.add_json(WD, {}, status=500)
        found = self.ask()
        self.assertEqual((found["classical"], found["sign"], found["@attr"]["incomplete"]), ("unsure", ["tags"], "wikidata"))

    def test_does_not_wait_for_a_busy_wikidata(self):
        self.t.add(WD, self.wikidata)
        self.app.http.limiters["wikidata-bulk"].penalize(60)  # a catalogue got a 429
        slept = sum(self.app.clock.slept)
        self.assertEqual(self.ask()["@attr"]["incomplete"], "wikidata")
        self.assertLess(sum(self.app.clock.slept) - slept, 10)
        self.app.clock.sleep(61)
        self.assertEqual(self.ask()["classical"], "yes")
        self.app.http.limiters["wikidata-bulk"].penalize(60)
        self.assertEqual(self.ask()["classical"], "yes")  # what is cached is there anyway

    def test_unknown_and_failed(self):
        self.t.add_json(f"{MB}/artist/{OTHER}", {"error": "Not Found"}, status=404)
        self.assertEqual(self.ask(OTHER), {"@attr": {"mbid": OTHER, "status": "unknown"}})
        self.t.routes.clear()
        self.t.add_json(MB, {}, status=500)
        self.assertEqual(self.ask(ME)["@attr"]["status"], "failed")
