"""composer.getWorks: a whole catalogue, fetched in the background."""

import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit

from .helpers import FakeTransport, call, make_app
from .test_wikidata import LABELS, FakeWikidata, claim, item

MB = "https://musicbrainz.org/ws/2"
WD = "https://www.wikidata.org/w/api.php"
COMPOSER = "00000000-0000-4000-8000-00000000000c"


def work(n, **extra):
    return {"id": f"w{n:04}", "title": f"Sonata no. {n} in C major, op. {n}", "type": "Sonata",
            "relations": [{"target-type": "artist", "type": "composer", "direction": "backward", "begin": str(1800 + n % 40),
                           "end": None, "artist": {"id": COMPOSER, "name": "C. Composer"}}], **extra}


class CatalogueTests(unittest.TestCase):
    def setUp(self):
        self.t = FakeTransport()
        self.app = make_app(self.t)
        self.addCleanup(self.app.close)
        self.total = 250
        self.fail_from = None  # offset from which pages fail
        self.t.add_json(f"{MB}/artist/{COMPOSER}", {
            "id": COMPOSER, "name": "C. Composer", "life-span": {"begin": "1770-12-17", "end": "1850"}})
        self.t.add(f"{MB}/work", self.page)
        self.t.add_json(WD, {"query": {"search": []}})

    def page(self, method, url, headers, body):
        offset = int(parse_qs(urlsplit(url).query)["offset"][0])
        if self.fail_from is not None and offset >= self.fail_from:
            return 500, {"error": "no"}
        return 200, {"work-count": self.total, "works": [work(n) for n in range(offset, min(offset + 100, self.total))]}

    def ask(self, **params):
        status, body = call(self.app, "composer.getWorks", mbid=params.pop("mbid", COMPOSER), **params)
        self.assertEqual(status, 200)
        return body["works"]

    def finish(self):
        """Wait until no job is running any more."""
        self.app.catalogues._queue.join()

    def test_first_answer_is_working_then_the_works(self):
        gate = threading.Event()
        self.t.add(f"{MB}/work", lambda *a: gate.wait(5) and self.page(*a))
        first = self.ask()
        self.assertEqual((first["@attr"]["status"], first["work"]), ("working", []))
        self.assertGreater(int(first["@attr"]["retryafter"]), 0)
        gate.set()
        self.finish()
        found = self.ask()
        self.assertEqual({k: found["@attr"][k] for k in ("status", "total", "totalPages", "page")},
                         {"status": "ok", "total": "250", "totalPages": "1", "page": "1"})
        self.assertEqual(found["composer"], {"mbid": COMPOSER, "name": "C. Composer", "born": "1770-12-17", "died": "1850",
                                             "begin": "1800", "end": "1839"})
        self.assertEqual(len(found["work"]), 250)
        seventh = next(w for w in found["work"] if w["mbid"] == "w0007")
        self.assertEqual({k: seventh[k] for k in ("kind", "set", "number", "key", "opus", "begin", "listed")},
                         {"kind": "piece", "set": "Sonata", "number": "7", "key": "C major", "opus": "op. 7",
                          "begin": "1807", "listed": "1"})
        self.assertNotIn("nickname", seventh)

    def test_goes_on_where_it_failed(self):
        self.fail_from = 200
        self.ask()
        self.finish()
        failed = self.ask()["@attr"]
        self.assertEqual((failed["status"], failed["done"], failed["total"]), ("failed", "200", "250"))
        self.assertEqual(self.ask()["@attr"]["status"], "failed")  # not asked again at once
        self.fail_from = None
        self.app.clock.sleep(int(failed["retryafter"]))
        before = len(self.t.urls("/work"))
        self.assertEqual(self.ask()["@attr"]["status"], "working")
        self.finish()
        self.assertEqual(self.ask()["@attr"]["total"], "250")
        self.assertEqual(len(self.t.urls("/work")) - before, 1)

    def test_resumes_after_a_restart(self):
        self.fail_from = 100
        self.ask()
        self.finish()
        self.fail_from = None
        self.app.catalogues._jobs.clear()  # what a restart forgets
        before = len(self.t.urls("/work"))
        self.ask()
        self.finish()
        self.assertEqual((self.ask()["@attr"]["status"], len(self.t.urls("/work")) - before), ("ok", 2))

    def test_list_that_changed_during_a_pause(self):
        self.fail_from = 200
        self.ask()
        self.finish()
        self.fail_from, self.total = None, 249
        for expected in ("failed", "ok"):  # the old pages don't fit the new one, so it starts again
            self.app.clock.sleep(61)
            self.ask()
            self.finish()
            self.assertEqual(self.ask()["@attr"]["status"], expected)
        self.assertEqual(self.ask()["@attr"]["total"], "249")

    def test_empty_answer_is_not_the_end(self):
        self.t.add(f"{MB}/work", lambda *a: (200, b"") if "offset=100" in a[1] else self.page(*a))
        self.ask()
        self.finish()
        self.assertEqual(self.ask()["@attr"]["status"], "failed")

    def test_years_that_are_not_known_are_left_out(self):
        self.t.add_json(f"{MB}/work", {"work-count": 1, "works": [{**work(1), "relations": []}]})
        self.ask()
        self.finish()
        self.assertEqual(self.ask()["composer"], {"mbid": COMPOSER, "name": "C. Composer", "born": "1770-12-17", "died": "1850"})

    def test_pages(self):
        self.app.catalogues.PER_PAGE = 100
        self.ask()
        self.finish()
        pages = [self.ask(page=n) for n in (1, 2, 3, 4)]
        self.assertEqual([len(p["work"]) for p in pages], [100, 100, 50, 0])
        self.assertEqual(len({w["mbid"] for p in pages for w in p["work"]}), 250)

    def test_old_answer_is_used_while_a_new_one_is_made(self):
        self.ask()
        self.finish()
        self.total = 251
        self.t.add_json(f"{MB}/artist/{COMPOSER}", {"id": COMPOSER, "name": "Carl Composer"})
        self.app.clock.sleep(31 * 86400)
        self.assertEqual(self.ask()["@attr"]["total"], "250")
        self.finish()
        self.assertEqual((self.ask()["@attr"]["total"], self.ask()["composer"]["name"]), ("251", "Carl Composer"))

    def test_temporary_pages_are_removed(self):
        self.ask()
        self.finish()
        keys = [r["key"] for r in self.app.store._all("SELECT key FROM http_cache WHERE key LIKE 'works:%'")]
        self.assertEqual(sorted(k.rsplit(":", 1)[1] for k in keys), ["1", "about"])

    def test_facts_from_wikidata(self):
        self.t.add(WD, FakeWikidata({f"haswbstatement:P434={COMPOSER}": ["Q100"], "haswbstatement:P86=Q100 haswbstatement:P435": ["Q200"]},
                                    {"Q100": {"P135": [item("Q4")]}, "Q200": {"P435": [claim("w0007")], "P870": [item("Q3")]}}, LABELS))
        self.ask()
        self.finish()
        found = self.ask()
        self.assertEqual((found["composer"]["period"], found["composer"]["wikidata"]), (["Romantic music"], "Q100"))
        seventh = next(w for w in found["work"] if w["mbid"] == "w0007")
        self.assertEqual((seventh["scoring"], seventh["sources"]["scoring"], seventh["wikidata"]), (["piano"], "wikidata", "Q200"))

    def test_without_wikidata_the_rest_is_there(self):
        self.t.add(WD, (500, {}))
        self.ask()
        self.finish()
        found = self.ask()["@attr"]
        self.assertEqual((found["status"], found["total"], found["incomplete"]), ("ok", "250", "wikidata"))
        before = len(self.t.urls("/work"))
        self.t.add_json(WD, {"query": {"search": []}})
        self.app.clock.sleep(6 * 3600 + 1)
        self.ask()
        self.finish()
        self.assertNotIn("incomplete", self.ask()["@attr"])
        self.assertEqual(len(self.t.urls("/work")), before)

    def test_unknown_artist(self):
        other = COMPOSER[:-1] + "d"
        self.t.add_json(f"{MB}/artist/{other}", {"error": "Not Found"}, status=404)
        self.ask(mbid=other)
        self.finish()
        self.assertEqual(self.ask(mbid=other), {"work": [], "@attr": {"mbid": other, "status": "unknown"}})

    def test_closing_stops_a_running_job(self):
        reached, gate = threading.Event(), threading.Event()

        def slow(*args):
            reached.set()
            gate.wait(5)
            return self.page(*args)

        self.t.add(f"{MB}/work", slow)
        self.ask()
        self.assertTrue(reached.wait(5))
        closing = threading.Thread(target=self.app.catalogues.close)
        closing.start()
        gate.set()
        closing.join(5)
        self.assertFalse(closing.is_alive())
        self.assertLess(len(self.t.urls("/work")), 3)

    def test_closing_does_not_wait_for_a_busy_service(self):
        reached, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        self.t.add(f"{MB}/work", lambda *a: reached.set() or gate.wait(30) and self.page(*a))
        self.ask()
        self.assertTrue(reached.wait(5))
        started = time.monotonic()
        self.app.catalogues.close()
        self.assertLess(time.monotonic() - started, 5)

    def test_new_composers_come_before_old_ones(self):
        old, new, other = (COMPOSER[:-1] + c for c in "0ab")
        for mbid in (old, new, other):
            self.t.add_json(f"{MB}/artist/{mbid}", {"id": mbid, "name": mbid})
        self.ask(mbid=old)
        self.finish()
        self.app.clock.sleep(31 * 86400)
        reached, gate = threading.Event(), threading.Event()
        self.t.add(f"{MB}/work", lambda *a: reached.set() or gate.wait(5) and self.page(*a))
        self.ask(mbid=other)  # keeps the worker busy
        self.assertTrue(reached.wait(5))
        before = len(self.t.urls("/artist"))
        self.ask(mbid=old)
        self.ask(mbid=new)
        gate.set()
        self.finish()
        self.assertEqual([u.split("/artist/")[1][:36] for u in self.t.urls("/artist")[before:]], [new, old])

    def test_runs_in_the_background(self):
        seen = []
        self.t.add(f"{MB}/work", lambda *a: seen.append(self.app.http._current_priority()) or self.page(*a))
        self.ask()
        self.finish()
        self.assertEqual(set(seen), {1})

    def test_needs_an_mbid(self):
        for params in ({}, {"mbid": "Chopin"}):
            status, body = call(self.app, "composer.getWorks", **params)
            self.assertEqual(body["error"], 6)


if __name__ == "__main__":
    unittest.main()
