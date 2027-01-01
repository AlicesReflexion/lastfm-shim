"""work.getInfo, work.getDescription and album.getPerformers."""

import unittest
from urllib.parse import parse_qs, urlsplit

from .helpers import FakeTransport, call, make_app

MB = "https://musicbrainz.org/ws/2"
WD = "https://www.wikidata.org/w/api.php"
WP = "https://en.wikipedia.org/api/rest_v1/page/summary"


def mbid(n):
    return f"00000000-0000-4000-8000-{n:012}"


CHOPIN = {"id": mbid(900), "name": "Fryderyk Chopin", "sort-name": "Chopin, Fryderyk", "type": "Person"}


def rel(target, kind, direction="backward", attributes=(), **more):
    return {"target-type": target, "type": kind, "direction": direction, "attributes": list(attributes), **more}


def part_of(n, title, order, kind=""):
    return rel("work", "parts", attributes=[kind] if kind else [], work={"id": mbid(n), "title": title}, **{"ordering-key": order})


def has_part(n, title, order, **more):
    return rel("work", "parts", "forward", work={"id": mbid(n), "title": title, **more}, **{"ordering-key": order})


class Case(unittest.TestCase):
    def setUp(self):
        self.t = FakeTransport()
        self.app = make_app(self.t)
        self.addCleanup(self.app.close)

    def work(self, n, title, *relations, by=CHOPIN, **more):
        composer = [rel("artist", "composer", artist=by)] if by else []
        self.t.add_json(f"{MB}/work/{mbid(n)}", {"id": mbid(n), "title": title, "relations": composer + list(relations), **more})

    def ask(self, method, n):
        status, body = call(self.app, method, mbid=mbid(n))
        self.assertEqual(status, 200)
        return next(iter(body.values()))

    def sonata(self):
        self.work(1, "Piano Sonata no. 2 in B-flat minor, op. 35", has_part(2, "Piano Sonata no. 2 in B-flat minor, op. 35: I. Grave", 1),
                  has_part(3, "Piano Sonata no. 2 in B-flat minor, op. 35: III. Lento", 3), type="Sonata")
        self.work(3, "Piano Sonata no. 2 in B-flat minor, op. 35: III. Lento", part_of(1, "Piano Sonata no. 2 in B-flat minor, op. 35", 3))


class InfoTests(Case):
    def test_movement_and_its_piece(self):
        self.sonata()
        found = self.ask("work.getInfo", 3)
        self.assertEqual(found["composer"], {"mbid": CHOPIN["id"], "name": "Fryderyk Chopin"})
        self.assertEqual([(w["mbid"], w["kind"], w.get("parent")) for w in found["work"]],
                         [(mbid(1), "piece", None), (mbid(3), "movement", mbid(1))])
        self.assertEqual((found["work"][1]["numeral"], found["work"][1]["position"]), ("III", "2"))
        self.assertEqual(found["@attr"], {"mbid": mbid(3), "status": "ok"})

    def test_without_a_composer(self):
        self.work(1, "Songs", has_part(2, "Songs: I. Spring", 1), by=None)
        self.work(2, "Songs: I. Spring", part_of(1, "Songs", 1), by=None)
        found = self.ask("work.getInfo", 2)
        self.assertEqual((len(found["work"]), found["composer"]), (2, {"mbid": "", "name": ""}))

    def test_arrangement_names_its_original(self):
        self.work(1, "Nocturne in E minor, op. 72 no. 1", rel("artist", "arranger", artist={"id": mbid(901), "name": "Auer"}),
                  rel("work", "arrangement", work={"id": mbid(5), "title": "Nocturne no. 19 in E minor, op. 72 no. 1"}))
        found = self.ask("work.getInfo", 1)["work"]
        self.assertEqual([(w["variant"], w["variantof"], w["arrangers"][0]["name"]) for w in found],
                         [("arrangement", mbid(5), "Auer")])

    def test_works_in_a_circle(self):
        self.work(1, "A", part_of(2, "B", 1))
        self.work(2, "B", part_of(1, "A", 1))
        self.assertTrue(self.ask("work.getInfo", 1)["work"])

    def test_unknown_and_failed(self):
        self.t.add_json(f"{MB}/work/{mbid(7)}", {"error": "Not Found"}, status=404)
        self.t.add_json(f"{MB}/work/{mbid(8)}", {"error": "no"}, status=500)
        self.assertEqual(self.ask("work.getInfo", 7), {"work": [], "@attr": {"mbid": mbid(7), "status": "unknown"}})
        failed = self.ask("work.getInfo", 8)["@attr"]
        self.assertEqual(failed["status"], "failed")
        self.assertGreater(int(failed["retryafter"]), 0)

    def test_in_many_collections(self):
        links = [part_of(n, f"Collection {n}", 1, "part of collection") for n in range(10, 20)]
        self.work(3, "Sonata, op. 35: III. Lento", *links, part_of(1, "Sonata, op. 35", 3))
        self.work(1, "Sonata, op. 35", has_part(3, "Sonata, op. 35: III. Lento", 3))
        for n in range(10, 20):
            self.work(n, f"Collection {n}")
        found = self.ask("work.getInfo", 3)["work"]
        self.assertEqual((found[-1]["kind"], found[-1]["parent"]), ("movement", mbid(1)))

    def test_composer_is_not_taken_from_a_collection(self):
        self.work(1, "Songs", has_part(3, "Spring", 1))
        self.work(3, "Spring", part_of(1, "Songs", 1, "part of collection"), by=None)
        found = self.ask("work.getInfo", 3)
        self.assertEqual((found["composer"]["mbid"], [w.get("variant") for w in found["work"]]), ("", [None, None]))

    def test_composer_of_the_piece(self):
        self.work(1, "Sonata, op. 35", has_part(3, "Sonata, op. 35: III. Lento", 3))
        self.work(3, "Sonata, op. 35: III. Lento", part_of(1, "Sonata, op. 35", 3), by=None)
        self.assertEqual(self.ask("work.getInfo", 3)["composer"]["name"], "Fryderyk Chopin")

    def test_collection_by_somebody_else(self):
        self.sonata()
        liszt = {"id": mbid(902), "name": "Franz Liszt"}
        self.work(3, "Piano Sonata no. 2 in B-flat minor, op. 35: III. Lento", part_of(1, "Piano Sonata no. 2 in B-flat minor, op. 35", 3),
                  part_of(4, "Marches, op. 99", 1, "part of collection"))
        self.work(4, "Marches, op. 99", has_part(3, "Lento", 1), by=liszt)
        found = self.ask("work.getInfo", 3)["work"]
        self.assertEqual([(w["mbid"], w["kind"], w.get("variant")) for w in found], [(mbid(1), "piece", None), (mbid(3), "movement", None)])

    def test_merged_work(self):
        self.t.add_json(f"{MB}/work/{mbid(1)}", {"id": mbid(2), "title": "Étude", "relations": [rel("artist", "composer", artist=CHOPIN)]})
        found = self.ask("work.getInfo", 1)
        self.assertEqual((found["@attr"]["mbid"], found["work"][0]["mbid"]), (mbid(2), mbid(2)))


class DescriptionTests(Case):
    def page(self, text, **more):
        return {"type": "standard", "title": "Sonata", "extract": text, "wikibase_item": "Q5",
                "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Sonata"}}, **more}

    def test_movement_is_described_with_its_piece(self):
        self.sonata()

        def wikidata(method, url, headers, body):
            params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            if params["action"] == "query":
                hit = params["srsearch"] == f"haswbstatement:P435={mbid(1)}"
                return 200, {"query": {"search": [{"title": "Q5"}] if hit else []}}
            return 200, {"entities": {"Q5": {"id": "Q5", "sitelinks": {"enwiki": {"title": "Sonata", "badges": []}}}}}

        self.t.add(WD, wikidata)
        self.t.add_json(WP, self.page("The sonata is a sonata. It was written (the others being No. 3 in B minor,"))
        found = self.ask("work.getDescription", 3)
        self.assertEqual((found["text"], found["work"]["mbid"], found["url"], found["@attr"]),
                         ("The sonata is a sonata.", mbid(1), "https://en.wikipedia.org/wiki/Sonata", {"mbid": mbid(3), "status": "ok"}))

    def test_no_article(self):
        self.work(1, "Étude")
        self.t.add_json(WD, {"query": {"search": []}})
        self.assertEqual(self.ask("work.getDescription", 1), {"@attr": {"mbid": mbid(1), "status": "ok"}})

    def test_no_article_on_a_merged_work(self):
        self.t.add_json(f"{MB}/work/{mbid(1)}", {"id": mbid(2), "title": "Étude", "relations": []})
        self.t.add_json(WD, {"query": {"search": []}})
        self.assertEqual(self.ask("work.getDescription", 1), {"@attr": {"mbid": mbid(2), "status": "ok"}})

    def test_an_error_with_status_200_is_not_kept(self):
        self.work(1, "Étude")
        answers = [{"error": {"code": "ratelimited"}}, {"query": {"search": []}}]
        self.t.add(WD, lambda *_: (200, answers.pop(0)))
        self.assertEqual([self.ask("work.getDescription", 1)["@attr"]["status"] for _ in "ab"], ["failed", "ok"])

    def test_a_busy_wikidata_does_not_hold_up_others(self):
        self.work(1, "Étude")
        asked = []
        self.t.add(WD, lambda *_: (asked.append(1), (429, {}, {"Retry-After": "30"}))[1])
        self.assertEqual(self.ask("work.getDescription", 1)["@attr"]["status"], "failed")
        start = self.app.clock()
        self.assertIsNone(self.app.wiki.summary({"id": mbid(2)}, "artist"))
        self.assertEqual((len(asked), self.app.clock() - start < 1), (2, True))

    def test_a_failure_is_not_taken_for_no_article(self):
        self.work(1, "Étude")
        self.t.add_json(WD, {}, status=503)
        self.assertEqual(self.ask("work.getDescription", 1)["@attr"]["status"], "failed")


def artist(n, name, kind="Person"):
    return {"id": mbid(n), "name": name, "sort-name": name, "type": kind}


class PerformerTests(Case):
    def release(self, *relations, credit=(), release_relations=(), track_credit=(), others=()):
        recording = {"id": mbid(1), "title": "Requiem", "relations": list(relations),
                     "artist-credit": [{"name": a["name"], "artist": a, "joinphrase": ""} for a in credit]}
        self.t.add_json(f"{MB}/release/{mbid(50)}", {"id": mbid(50), "relations": list(release_relations),
                                                     "media": [{"tracks": [
                                                         {"recording": recording, "artist-credit": [{"name": a["name"], "artist": a} for a in track_credit]},
                                                         *({"recording": r} for r in others)]}]})
        return self.ask("album.getPerformers", 50)["recording"][0]

    def test_roles(self):
        dates = {"begin": "1975-09-27", "end": "1975-09-28"}
        work = {"id": mbid(9), "title": "Requiem", "relations": [rel("artist", "composer", artist=CHOPIN)]}
        found = self.release(
            rel("artist", "conductor", artist=artist(1, "Karajan"), **dates),
            rel("artist", "performing orchestra", artist=artist(2, "Berliner", "Orchestra")),
            rel("artist", "vocal", attributes=["choir vocals"], artist=artist(3, "Singverein", "Choir")),
            rel("artist", "vocal", attributes=["bass vocals"], artist=artist(4, "van Dam"), **{"target-credit": "J. van Dam"}),
            rel("artist", "instrument", attributes=["solo", "violin"], artist=artist(5, "Schranz"),
                **{"attribute-credits": {"violin": "violin II"}}),
            rel("artist", "instrument", attributes=["string quartet"], artist=artist(6, "Takács", "Group")),
            rel("artist", "producer", artist=artist(7, "Glotz")),
            rel("place", "recorded at", "forward", place={"id": mbid(8), "name": "Philharmonie"}),
            rel("work", "performance", "forward", work=work))
        self.assertEqual([(p["name"], p["role"], p.get("plays"), p.get("solo"), p.get("credited")) for p in found["performer"]], [
            ("van Dam", "voice", ["bass"], None, "J. van Dam"), ("Schranz", "instrument", ["violin II"], "1", None),
            ("Singverein", "choir", None, None, None), ("Takács", "ensemble", ["string quartet"], None, None),
            ("Berliner", "orchestra", None, None, None), ("Karajan", "conductor", None, None, None)])
        self.assertEqual([c["name"] for c in found["composer"]], ["Fryderyk Chopin"])
        self.assertEqual((found["begin"], found["end"], found["place"], found["source"]),
                         ("1975-09-27", "1975-09-28", "Philharmonie", "relations"))

    def test_only_a_credit(self):
        work = {"id": mbid(9), "title": "Trio", "relations": [rel("artist", "composer", artist=CHOPIN)]}
        found = self.release(rel("work", "performance", "forward", work=work), credit=[CHOPIN, artist(1, "Trio Ernest", "Group")])
        self.assertEqual([(p["name"], p["role"]) for p in found["performer"]], [("Trio Ernest", "ensemble")])
        self.assertEqual(found["source"], "credit")

    def test_only_the_track_names_the_performer(self):
        work = {"id": mbid(9), "title": "Trio", "relations": [rel("artist", "composer", artist=CHOPIN)]}
        found = self.release(rel("work", "performance", "forward", work=work), credit=[CHOPIN], track_credit=[CHOPIN, artist(1, "Argerich")])
        self.assertEqual([p["name"] for p in found["performer"]], ["Argerich"])

    def test_composer_known_from_another_track(self):
        work = {"id": mbid(9), "title": "Trio", "relations": [rel("artist", "composer", artist=CHOPIN)]}
        other = {"id": mbid(2), "title": "Trio", "relations": [rel("work", "performance", "forward", work=work)]}
        found = self.release(credit=[CHOPIN, artist(1, "Argerich")], others=[other])
        self.assertEqual([p["name"] for p in found["performer"]], ["Argerich"])

    def test_merged_release(self):
        self.t.add_json(f"{MB}/release/{mbid(50)}", {"id": mbid(51), "media": []})
        self.assertEqual(self.ask("album.getPerformers", 50)["@attr"]["mbid"], mbid(51))

    def test_performers_of_the_whole_release(self):
        found = self.release(release_relations=[rel("artist", "conductor", artist=artist(1, "Goebel"))], credit=[artist(2, "MAK")])
        self.assertEqual([(p["name"], p["role"]) for p in found["performer"]], [("Goebel", "conductor")])
        self.assertEqual(found["source"], "release")

    def test_unknown_release(self):
        self.t.add_json(f"{MB}/release/{mbid(50)}", {"error": "Not Found"}, status=404)
        self.assertEqual(self.ask("album.getPerformers", 50), {"recording": [], "@attr": {"mbid": mbid(50), "status": "unknown"}})


if __name__ == "__main__":
    unittest.main()
