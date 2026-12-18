"""Album and artist descriptions: Wikipedia, including pages MusicBrainz does not link."""

import unittest
from urllib.parse import unquote

from . import fixtures as F
from .helpers import FakeTransport, call, make_app

WIKIDATA = "https://www.wikidata.org/w/api.php"
SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary/"


def search_hits(*qids):
    return {"batchcomplete": "", "query": {"search": [{"ns": 0, "title": q, "pageid": i}
                                                      for i, q in enumerate(qids, 1)]}}


def sitelinks(**titles):
    return {"entities": {q: {"type": "item", "id": q, "sitelinks": {"enwiki": {"site": "enwiki", "title": t}}}
                         for q, t in titles.items()}}


class UnlinkedWikipediaTests(unittest.TestCase):
    def setUp(self):
        self.t = F.install_believe(F.install_cher(FakeTransport()))
        self.t.add_json(SUMMARY + "Believe_%28Cher_album%29",
                        {"title": "Believe (Cher album)", "extract": "Believe is Cher's album.",
                         "timestamp": "2026-01-02T03:04:05Z"})
        self.app = make_app(self.t)

    def tearDown(self):
        self.app.close()

    def searches(self):
        return [unquote(u).replace("+", " ") for u in self.t.urls("list=search")]

    def test_album_page_found_through_wikidata_mbid(self):
        self.t.add_json(f"{F.WIKIDATA_SEARCH}&srsearch=haswbstatement:P436={F.BELIEVE_RG}", search_hits("Q792341"))
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q792341",
                        sitelinks(Q792341="Believe (Cher album)"))
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        self.assertIn("Believe is Cher's album.", body["album"]["wiki"]["summary"])
        self.assertIn("https://en.wikipedia.org/wiki/Believe_(Cher_album)", unquote(body["album"]["wiki"]["summary"]))
        self.assertEqual(len(self.searches()), 1)
        # Cached: a second call makes no new Wikidata requests.
        before = len(self.t.urls(WIKIDATA))
        call(self.app, "album.getInfo", artist="Cher", album="Believe")
        self.assertEqual(len(self.t.urls(WIKIDATA)), before)

    def test_several_items_prefer_the_one_named_like_the_album(self):
        self.t.add_json(f"{F.WIKIDATA_SEARCH}&srsearch=haswbstatement:P436={F.BELIEVE_RG}",
                        search_hits("Q1", "Q792341"))
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q1|Q792341",
                        sitelinks(Q1="Believe 25th Anniversary Deluxe", Q792341="Believe (Cher album)"))
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        self.assertIn("Believe is Cher's album.", body["album"]["wiki"]["summary"])

    def test_several_items_without_a_name_match_give_no_wiki(self):
        self.t.add_json(f"{F.WIKIDATA_SEARCH}&srsearch=haswbstatement:P436={F.BELIEVE_RG}",
                        search_hits("Q1", "Q2"))
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q1|Q2",
                        sitelinks(Q1="Believe Tour", Q2="Believe Again (album)"))
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        self.assertNotIn("wiki", body["album"])

    def test_no_reverse_search_when_musicbrainz_links_a_wikidata_item(self):
        rg = {"id": F.BELIEVE_RG, "title": "Believe",
              "relations": [{"type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q792341"}}]}
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q792341", {"entities": {"Q792341": {"sitelinks": {}}}})
        self.assertIsNone(self.app.wiki.summary(rg, "release-group"))
        self.assertEqual(self.searches(), [])

    def test_redirected_qid_still_resolves(self):
        rg = {"id": F.BELIEVE_RG, "title": "Believe",
              "relations": [{"type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q5"}}]}
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q5", {"entities": {"Q792341": {
            "id": "Q792341", "redirects": {"from": "Q5", "to": "Q792341"},
            "sitelinks": {"enwiki": {"title": "Believe (Cher album)"}}}}})
        self.assertEqual(self.app.wiki.summary(rg, "release-group")["title"], "Believe (Cher album)")

    def test_sitelink_badged_as_redirect_is_skipped(self):
        self.t.add_json(f"{F.WIKIDATA_SEARCH}&srsearch=haswbstatement:P436={F.BELIEVE_RG}", search_hits("Q792341"))
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q792341", {"entities": {"Q792341": {
            "id": "Q792341", "sitelinks": {"enwiki": {"title": "Believe (Cher album)", "badges": ["Q70893996"]}}}}})
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        self.assertNotIn("wiki", body["album"])
        self.assertEqual(self.t.urls(SUMMARY), [])

    def test_page_redirecting_to_another_item_is_not_used(self):
        # An unbadged sitelink whose page redirects to the artist's article.
        self.t.add_json(f"{F.WIKIDATA_SEARCH}&srsearch=haswbstatement:P436={F.BELIEVE_RG}", search_hits("Q792341"))
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q792341", sitelinks(Q792341="Believe (Cher album)"))
        self.t.add_json(SUMMARY + "Believe_%28Cher_album%29", {
            "type": "standard", "title": "Cher", "titles": {"normalized": "Cher"}, "wikibase_item": "Q12003",
            "extract": "Cher is an American singer & actress."})
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        self.assertNotIn("wiki", body["album"])
        # The page of the item itself is fine.
        self.t.add_json(SUMMARY + "Believe_%28Cher_album%29", {
            "type": "standard", "title": "Believe (Cher album)", "wikibase_item": "Q792341",
            "extract": "Believe is Cher's album."})
        app = make_app(self.t)
        try:
            _, body = call(app, "album.getInfo", artist="Cher", album="Believe")
            self.assertIn("Believe is Cher's album.", body["album"]["wiki"]["summary"])
        finally:
            app.close()

    def test_musicbrainz_wikipedia_link_redirecting_elsewhere(self):
        def rg(page):
            return {"id": F.BELIEVE_RG, "title": "Believe",
                    "relations": [{"type": "wikipedia", "url": {"resource": f"https://en.wikipedia.org/wiki/{page}"}}]}
        # Redirect to the artist's article: not used.
        self.t.add_json(SUMMARY + "Believe_%28album%29", {
            "title": "Cher", "titles": {"normalized": "Cher"}, "extract": "Cher is an American singer & actress."})
        self.assertIsNone(self.app.wiki.summary(rg("Believe_(album)"), "release-group"))
        # Redirect after a rename: the target is still named like the album.
        self.t.add_json(SUMMARY + "Believe_%281998_album%29", {
            "title": "Believe (Cher album)", "extract": "Believe is Cher's album."})
        self.assertEqual(self.app.wiki.summary(rg("Believe_(1998_album)"), "release-group")["extract"],
                         "Believe is Cher's album.")
        # No redirect: the linked title is taken as is, whatever its name.
        self.t.add_json(SUMMARY + "cher%27s_Believe", {"title": "Cher's Believe", "extract": "About Believe."})
        self.assertEqual(self.app.wiki.summary(rg("cher's_Believe"))["extract"], "About Believe.")

    def test_self_titled_album_redirecting_to_the_band_is_not_used(self):
        rg = {"id": F.BELIEVE_RG, "title": "Cher",
              "artist-credit": [{"name": "Cher", "artist": {"id": F.CHER, "name": "Cher"}}],
              "relations": [{"type": "wikipedia", "url": {"resource": "https://en.wikipedia.org/wiki/Cher_(album)"}}]}
        self.t.add_json(SUMMARY + "Cher_%28album%29", {
            "title": "Cher (singer)", "titles": {"normalized": "Cher (singer)"}, "extract": "Cher is a singer."})
        self.assertIsNone(self.app.wiki.summary(rg, "release-group"))
        # Without the redirect, the linked self-titled page is used.
        self.t.add_json(SUMMARY + "Cher_%28album%29", {"title": "Cher (album)", "extract": "Cher is an album."})
        app = make_app(self.t)
        try:
            self.assertEqual(app.wiki.summary(rg, "release-group")["extract"], "Cher is an album.")
        finally:
            app.close()

    def test_names_ending_in_parentheses(self):
        self.t.add_json(f"{F.WIKIDATA_SEARCH}&srsearch=haswbstatement:P436={F.BELIEVE_RG}",
                        search_hits("Q1", "Q2"))
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q1|Q2",
                        sitelinks(Q1="1989 World Tour", Q2="1989 (Taylor's Version)"))
        self.t.add_json(SUMMARY + "1989_%28Taylor%27s_Version%29",
                        {"title": "1989 (Taylor's Version)", "wikibase_item": "Q2", "extract": "A re-recording."})
        rg = {"id": F.BELIEVE_RG, "title": "1989 (Taylor\u2019s Version)", "relations": []}
        self.assertEqual(self.app.wiki.summary(rg, "release-group")["extract"], "A re-recording.")

    def test_several_items_one_page_named_otherwise_gives_no_wiki(self):
        self.t.add_json(f"{F.WIKIDATA_SEARCH}&srsearch=haswbstatement:P436={F.BELIEVE_RG}",
                        search_hits("Q1", "Q2"))
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q1|Q2", sitelinks(Q2="Strong Enough (Cher song)"))
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        self.assertNotIn("wiki", body["album"])
        self.assertEqual(self.t.urls(SUMMARY), [])

    def test_artist_bio_found_through_wikidata_mbid(self):
        self.t.add_json(f"{F.WIKIDATA_SEARCH}&srsearch=haswbstatement:P434={F.NIRVANA_US}", search_hits("Q11649"))
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q11649", sitelinks(Q11649="Nirvana (band)"))
        self.t.add_json(SUMMARY + "Nirvana_%28band%29",
                        {"title": "Nirvana (band)", "extract": "Nirvana was an American rock band."})
        self.t.add_json(f"{F.LB}/1/popularity/artist", [], method="POST")
        _, body = call(self.app, "artist.getInfo", mbid=F.NIRVANA_US)
        self.assertIn("Nirvana was an American rock band.", body["artist"]["bio"]["summary"])
        self.assertEqual(self.searches(), [f"{WIKIDATA}?action=query&list=search&srsearch="
                                           f"haswbstatement:P434={F.NIRVANA_US}&srlimit=3&srprop=&format=json"])

    def test_recordings_are_not_searched(self):
        self.assertIsNone(self.app.wiki.summary({"id": F.BELIEVE_REC, "title": "Believe", "relations": []}))
        self.assertEqual(self.searches(), [])


if __name__ == "__main__":
    unittest.main()
