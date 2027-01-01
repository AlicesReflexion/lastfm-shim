"""Facts about composers and their works from Wikidata."""

import unittest
from urllib.parse import parse_qs, urlsplit

from lfmshim.errors import UpstreamError

from .helpers import FakeTransport, make_app

API = "https://www.wikidata.org/w/api.php"


def claim(value, rank="normal"):
    return {"rank": rank, "mainsnak": {"datavalue": {"value": value}}}


def item(qid, rank="normal"):
    return claim({"id": qid}, rank)


def date(year, precision=9, rank="normal"):
    return claim({"time": f"+{year}-00-00T00:00:00Z", "precision": precision}, rank)


class FakeWikidata:
    """Answers searches and entity requests from a dict of claims and one of labels."""

    def __init__(self, hits, claims, labels):
        self.hits, self.claims, self.labels = hits, claims, labels
        self.fail = 0  # how many requests to answer with 429

    def __call__(self, method, url, headers, body):
        params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        if self.fail:
            self.fail -= 1
            return 429, {}, {"Retry-After": "7"}
        if params["action"] == "query":
            found = self.hits.get(params["srsearch"], [])
            start, limit = int(params.get("sroffset", 0)), int(params["srlimit"])
            more = {"continue": {"sroffset": start + limit}} if len(found) > start + limit else {}
            return 200, {"query": {"search": [{"title": q} for q in found[start:start + limit]]}, **more}
        ids = params["ids"].split("|")
        assert len(ids) <= 50
        if params["props"] == "labels":
            return 200, {"entities": {q: {"id": q, "labels": {"en": {"value": self.labels[q]}} if q in self.labels else {}}
                                      for q in ids}}
        return 200, {"entities": {q: {"id": q, "claims": self.claims.get(q, {})} for q in ids}}


LABELS = {"Q1": "B-flat minor", "Q2": "sonata", "Q3": "piano", "Q4": "Romantic music", "Q5": "composer", "Q6": "D major",
          "Q7": "pitch class"}


class WikidataTests(unittest.TestCase):
    def setUp(self):
        self.t = FakeTransport()
        self.app = make_app(self.t)
        self.addCleanup(self.app.close)

    def works(self, **claims):
        hits = {"haswbstatement:P86=Q100 haswbstatement:P435": [f"Q{200 + i}" for i in range(len(claims))]}
        self.fake = FakeWikidata(hits, {f"Q{200 + i}": {"P435": [claim(mbid)], **c}
                                        for i, (mbid, c) in enumerate(claims.items())}, LABELS)
        self.t.add(API, self.fake)
        return self.app.wikidata.works("Q100")

    def test_work(self):
        found = self.works(w={"P826": [item("Q1")], "P7937": [item("Q2")], "P870": [item("Q3")],
                              "P571": [date(1837), date(1839)], "P577": [date(1840)]})
        self.assertEqual(found, {"w": {"id": "Q200", "key": "B-flat minor", "form": "sonata", "scoring": ["piano"],
                                       "begin": 1837, "end": 1839, "published": 1840}})

    def test_only_what_is_certain(self):
        found = self.works(decade={"P571": [date(1830, precision=8)]},
                           keys={"P826": [item("Q1"), item("Q6")]},
                           odd={"P826": [item("Q7")]},
                           preferred={"P826": [item("Q1"), item("Q6", "preferred")], "P571": [date(1801, rank="deprecated")]})
        self.assertEqual({m: {k: v for k, v in f.items() if k != "id"} for m, f in found.items()},
                         {"decade": {}, "keys": {}, "odd": {}, "preferred": {"key": "D major"}})

    def test_item_of_several_works(self):
        self.assertEqual(self.works(w={"P435": [claim("a"), claim("b")]}), {})

    def test_disagreement_with_something_that_has_no_name(self):
        self.assertEqual(self.works(w={"P826": [item("Q1"), item("Q99")], "P7937": [item("Q2"), item("Q98")]}), {"w": {"id": "Q200"}})

    def test_an_error_is_not_an_empty_answer(self):
        self.t.add_json(API, {"error": {"code": "ratelimited"}})
        for ask in (lambda: self.app.wikidata.works("Q100"), lambda: self.app.wikidata.artist("Q100")):
            self.assertRaises(UpstreamError, ask)

    def test_many_works(self):
        found = self.works(**{f"w{i}": {"P571": [date(1800 + i % 50)]} for i in range(620)})
        self.assertEqual(len(found), 620)

    def test_artist(self):
        self.t.add(API, FakeWikidata({}, {"Q100": {"P135": [item("Q4")], "P106": [item("Q5"), item("Q99")],
                                                   "P2031": [date(1817)]}}, LABELS))
        self.assertEqual(self.app.wikidata.artist("Q100"), {"id": "Q100", "movement": ["Romantic music"], "genre": [],
                                                            "occupation": ["composer"], "from": 1817})

    def test_item_of_an_artist(self):
        linked = {"id": "a", "relations": [{"type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q100"}}]}
        self.assertEqual(self.app.wikidata.item_of(linked), "Q100")
        self.t.add(API, FakeWikidata({"haswbstatement:P434=b": ["Q101"], "haswbstatement:P434=c": ["Q1", "Q2"]}, {}, {}))
        self.assertEqual([self.app.wikidata.item_of({"id": i}) for i in "bcd"], ["Q101", "", ""])

    def test_waits_when_asked_to(self):
        self.works()
        self.fake.fail = 2
        self.fake.claims["Q100"] = {"P135": [item("Q4")]}
        self.assertEqual(self.app.wikidata.artist("Q100")["movement"], ["Romantic music"])
        self.assertGreaterEqual(sum(self.app.clock.slept), 14)

    def test_gives_up_when_closing(self):
        self.works()
        self.fake.fail = 100
        self.app.wikidata.closed = True
        with self.assertRaises(UpstreamError):
            self.app.wikidata.artist("Q100")


if __name__ == "__main__":
    unittest.main()
