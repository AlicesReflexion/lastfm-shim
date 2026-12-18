"""Album and artist descriptions: Wikipedia (including pages MusicBrainz does not link), then
TheAudioDB, then Bandcamp."""

import json
import unittest
from urllib.parse import unquote

from lfmshim.upstream.sources import bandcamp_urls, parse_bandcamp_page, split_description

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


OK_COMPUTER_TEXT = ("OK Computer is the third studio album by Radiohead.\r\nIt was self-produced.\r\n\r\n"
                    "On delivery to Capitol, label representatives lowered their sales estimates.\r\n\r\n\r\n")


class TheAudioDBDescriptionTests(unittest.TestCase):
    def setUp(self):
        self.t = F.install_believe(F.install_cher(FakeTransport()))
        self.app = make_app(self.t)

    def tearDown(self):
        self.app.close()

    def album_wiki(self):
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        return body["album"].get("wiki")

    def test_used_when_wikipedia_has_nothing(self):
        self.t.add_json(f"{F.TADB}/album-mb.php?i={F.BELIEVE_RG}", {"album": [
            {"idAlbum": "2112023", "strAlbum": "Believe", "strDescription": OK_COMPUTER_TEXT,
             "strDescriptionEN": None, "strDescriptionFR": "Texte français."}]})
        w = self.album_wiki()
        link = ' <a href="https://www.theaudiodb.com/album/2112023">Read more on TheAudioDB</a>'
        # Short paragraphs: the summary runs on to the second.
        self.assertEqual(w["summary"], w["content"])
        self.assertEqual(w["content"], "OK Computer is the third studio album by Radiohead. It was self-produced."
                         "\n\nOn delivery to Capitol, label representatives lowered their sales estimates." + link)
        self.assertNotIn("Creative Commons", w["content"])

    def test_summary_is_leading_paragraphs_of_about_200_characters(self):
        long_first = "A" * 210
        self.assertEqual(split_description(f"{long_first}\n\nMore."), (long_first, f"{long_first}\n\nMore."))
        self.assertEqual(split_description("Out now!\r\n\r\n" + "B" * 195 + "\n\nC.\n\n"),
                         ("Out now!\n\n" + "B" * 195, "Out now!\n\n" + "B" * 195 + "\n\nC."))
        self.assertEqual(split_description(" \r\n "), ("", ""))

    def test_suffixed_english_field_and_configured_language(self):
        album = {"idAlbum": "1", "strDescriptionEN": "English text.", "strDescription": "Other text.",
                 "strDescriptionJP": "日本語のテキスト。"}
        self.t.add_json(f"{F.TADB}/album-mb.php?i={F.BELIEVE_RG}", {"album": [album]})
        self.assertIn("English text.", self.album_wiki()["summary"])
        self.assertEqual(self.app.tadb.album_description(F.BELIEVE_RG, "ja")["extract"], "日本語のテキスト。")
        self.assertIsNone(self.app.tadb.album_description(F.BELIEVE_RG, "de"))

    def test_wikipedia_wins(self):
        self.t.add_json(f"{F.WIKIDATA_SEARCH}&srsearch=haswbstatement:P436={F.BELIEVE_RG}", search_hits("Q792341"))
        self.t.add_json(f"{WIKIDATA}?action=wbgetentities&ids=Q792341", sitelinks(Q792341="Believe (Cher album)"))
        self.t.add_json(SUMMARY + "Believe_%28Cher_album%29",
                        {"title": "Believe (Cher album)", "extract": "Believe is Cher's album."})
        self.t.add_json(f"{F.TADB}/album-mb.php?i={F.BELIEVE_RG}",
                        {"album": [{"idAlbum": "1", "strDescription": "TheAudioDB text."}]})
        w = self.album_wiki()
        self.assertIn("Believe is Cher's album.", w["summary"])
        self.assertIn("Read more on Wikipedia", w["summary"])
        self.assertIn("Creative Commons", w["content"])

    def test_no_description_and_disabled_service(self):
        self.t.add_json(f"{F.TADB}/album-mb.php?i={F.BELIEVE_RG}", {"album": [{"idAlbum": "1", "strDescription": " "}]})
        self.assertIsNone(self.album_wiki())
        app = make_app(self.t, upstream={"theaudiodb_enabled": False})
        try:
            self.t.calls.clear()
            _, body = call(app, "album.getInfo", artist="Cher", album="Believe")
            self.assertNotIn("wiki", body["album"])
            self.assertEqual(self.t.urls("theaudiodb"), [])
        finally:
            app.close()


BANDCAMP_PAGE = "https://artist.bandcamp.com/album/believe"


def bandcamp_html(ld) -> bytes:
    blob = json.dumps(ld).replace("</", "<\\/")
    return ("<!DOCTYPE html><html><head><title>Believe | Artist</title>"
            '<script type="text/javascript">var x = 1;</script>'
            f'<script type="application/ld+json">\n{blob}\n</script></head><body>...</body></html>').encode()


def album_ld(**extra):
    ld = {"@type": "MusicAlbum", "@id": BANDCAMP_PAGE, "name": "Believe",
          "dateModified": "01 Aug 2025 17:41:22 GMT", "datePublished": "04 Mar 2011 00:00:00 GMT",
          "description": "Believe is out now!\r\n\r\nRecorded in a <basement> & mixed at home.\r\n"}
    ld.update(extra)
    return ld


def rel(url, rel_type="purchase for download", **extra):
    return dict({"type": rel_type, "url": {"resource": url}}, **extra)


class BandcampParsingTests(unittest.TestCase):
    def test_urls_from_release_relations(self):
        release = {"relations": [
            rel("https://artist.bandcamp.com/album/believe", "free streaming"),
            rel("https://artist.bandcamp.com/album/believe/"),  # duplicate once normalised
            rel("http://other.bandcamp.com/track/single"),
            rel("https://music.example.com/album/believe"),  # custom domain
            rel("https://bandcamp.com/album/x"),
            rel("https://artist.bandcamp.com/"),  # artist page
            rel("https://old.bandcamp.com/album/gone", ended=True),
            rel("https://artist.bandcamp.com/album/caf\u00e9"),  # non-ASCII: unsendable
            rel("https://www.bandcamp.com/album/x"),
            rel("https://www.discogs.com/release/1", "discogs"),
        ]}
        self.assertEqual(bandcamp_urls(release, None), [BANDCAMP_PAGE, "https://other.bandcamp.com/track/single"])

    def test_page_parsing(self):
        page = parse_bandcamp_page(bandcamp_html(album_ld()))
        self.assertEqual(page, {"name": "Believe", "modified": "2025-08-01T17:41:22Z",
                                "description": "Believe is out now!\r\n\r\nRecorded in a <basement> & mixed at home.\r\n"})
        self.assertEqual(parse_bandcamp_page(bandcamp_html(album_ld(description=None, dateModified="soon"))),
                         {"name": "Believe", "modified": "", "description": ""})
        self.assertIsNone(parse_bandcamp_page(b"<html><body>Please verify you are human</body></html>"))
        self.assertIsNone(parse_bandcamp_page(b'<script type="application/ld+json">{not json</script>'))


class BandcampDescriptionTests(unittest.TestCase):
    def setUp(self):
        self.t = F.install_believe(F.install_cher(FakeTransport()))
        release = json.loads(self.t.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
        release["relations"] = [rel("https://shop.example.com/believe", "purchase for mail-order"),
                                rel(BANDCAMP_PAGE + "/", "free streaming")]
        self.t.add_json(f"{F.MB}/release/{F.BELIEVE_REL}", release)
        self.t.calls.clear()
        self.t.follow_redirects.clear()
        self.app = make_app(self.t)

    def tearDown(self):
        self.app.close()

    def album(self):
        _, body = call(self.app, "album.getInfo", artist="Cher", album="Believe")
        return body["album"]

    def test_used_when_wikipedia_and_theaudiodb_have_nothing(self):
        self.t.add(BANDCAMP_PAGE, (200, bandcamp_html(album_ld())))
        w = self.album()["wiki"]
        link = f' <a href="{BANDCAMP_PAGE}">Read more on Bandcamp</a>'
        text = "Believe is out now!\n\nRecorded in a &lt;basement&gt; &amp; mixed at home."
        self.assertEqual((w["summary"], w["content"]), (text + link, text + link))
        self.assertEqual(w["published"], "01 Aug 2025, 17:41")
        i = self.t.urls().index(BANDCAMP_PAGE)
        self.assertEqual(self.t.calls[i][2]["Accept"], "text/html")
        self.assertFalse(self.t.follow_redirects[i])
        # The parsed text is cached, not the page.
        self.album()
        self.assertEqual(self.t.urls(BANDCAMP_PAGE), [BANDCAMP_PAGE])

    def test_redirect_to_custom_domain_counts_as_no_page(self):
        self.t.add(BANDCAMP_PAGE, (301, b"Moved", {"Location": "https://music.example.com/album/believe"}))
        self.assertNotIn("wiki", self.album())
        self.assertNotIn("wiki", self.album())
        self.assertEqual(self.t.urls("bandcamp"), [BANDCAMP_PAGE])
        self.assertEqual(self.t.urls("example.com"), [])

    def test_page_without_description_or_failing_page(self):
        self.t.add(BANDCAMP_PAGE, (200, bandcamp_html(album_ld(description=""))))
        self.assertNotIn("wiki", self.album())
        app = make_app(self.t)
        try:
            self.t.add(BANDCAMP_PAGE, (500, b"oops"))
            _, body = call(app, "album.getInfo", artist="Cher", album="Believe")
            self.assertNotIn("wiki", body["album"])
        finally:
            app.close()

    def test_after_one_failure_only_the_cache_is_asked(self):
        second = "https://artist.bandcamp.com/album/believe-deluxe"
        release = json.loads(self.t.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
        release["relations"].append(rel(second))
        self.t.add_json(f"{F.MB}/release/{F.BELIEVE_REL}", release)
        self.t.add(BANDCAMP_PAGE, (503, b"down"))
        self.t.add(second, (200, bandcamp_html(album_ld(description="Deluxe text."))))
        self.assertNotIn("wiki", self.album())
        self.assertEqual(self.t.urls("bandcamp"), [BANDCAMP_PAGE])
        # Once the second page is cached, it is used even while the first fails.
        self.app.bandcamp.http.get_json("bandcamp", second, optional=True, parse=parse_bandcamp_page,
                                        follow_redirects=False)
        self.assertEqual(self.app.bandcamp.description(release)["extract"], "Deluxe text.")

    def test_unsendable_url_or_parser_crash_is_a_failed_lookup(self):
        def boom(m, u, h, b):
            "caf\u00e9".encode("ascii")  # what http.client raises for a non-ASCII URL
        self.t.add("https://x.bandcamp.com/album/a", boom)
        self.assertIsNone(self.app.http.get_json("bandcamp", "https://x.bandcamp.com/album/a", optional=True))

        def bad_parser(body):
            raise OverflowError("date out of range")
        self.t.add("https://x.bandcamp.com/album/b", (200, b"<html></html>"))
        self.assertIsNone(self.app.http.get_json("bandcamp", "https://x.bandcamp.com/album/b", optional=True,
                                                 parse=bad_parser))

    def test_not_fetched_when_theaudiodb_has_text_or_disabled(self):
        self.t.add_json(f"{F.TADB}/album-mb.php?i={F.BELIEVE_RG}",
                        {"album": [{"idAlbum": "1", "strDescription": "TheAudioDB text."}]})
        self.assertIn("TheAudioDB text.", self.album()["wiki"]["summary"])
        self.assertEqual(self.t.urls("bandcamp"), [])
        self.t.add_json(f"{F.TADB}/album-mb.php?i={F.BELIEVE_RG}", {"album": None})
        app = make_app(self.t, upstream={"bandcamp_enabled": False})
        try:
            _, body = call(app, "album.getInfo", artist="Cher", album="Believe")
            self.assertNotIn("wiki", body["album"])
            self.assertEqual(self.t.urls("bandcamp"), [])
        finally:
            app.close()



class RateLimitedFallbackTests(unittest.TestCase):
    def test_limiter_gives_up_instead_of_waiting_past_max_wait(self):
        from lfmshim.upstream.http import RateLimiter
        from .helpers import FakeClock
        clock = FakeClock()
        limiter = RateLimiter(0.5, clock, clock.sleep, burst=1, window_limit=29, window_seconds=60.0)
        limiter.penalize(40.0)
        self.assertIsNone(limiter.wait(max_wait=3.0))
        self.assertEqual(clock.slept, [])
        self.assertEqual(limiter._waiters, [])
        clock.t += 38.0
        self.assertIsNotNone(limiter.wait(max_wait=3.0))  # due within the bound: waits it out
        self.assertAlmostEqual(sum(clock.slept), 2.0)

    def test_queued_waiter_gives_up_at_once_behind_a_long_block(self):
        import threading
        import time
        from lfmshim.upstream.http import RateLimiter
        limiter = RateLimiter(1.0, time.monotonic, time.sleep, burst=1)
        limiter.penalize(1.0)
        head = threading.Thread(target=limiter.wait)  # no max_wait: waits out the penalty
        head.start()
        try:
            for _ in range(200):
                if limiter._waiters:
                    break
                time.sleep(0.005)
            started = time.monotonic()
            self.assertIsNone(limiter.wait(max_wait=0.5))
            self.assertLess(time.monotonic() - started, 0.25)
        finally:
            head.join(5)

    def test_ready_token_is_granted_even_past_the_deadline(self):
        from lfmshim.upstream.http import RateLimiter
        ticks = iter(range(10_000))
        limiter = RateLimiter(1.0, lambda: next(ticks) * 0.01, lambda s: None, burst=1)  # clock moves per read
        self.assertIsNotNone(limiter.wait(max_wait=0.0))

    def test_full_theaudiodb_window_does_not_stall_album_get_info(self):
        t = F.install_believe(F.install_cher(FakeTransport()))
        release = json.loads(t.request("GET", f"{F.MB}/release/{F.BELIEVE_REL}", {}, None, 1)[2])
        release["relations"] = [rel(BANDCAMP_PAGE)]
        t.add_json(f"{F.MB}/release/{F.BELIEVE_REL}", release)
        t.add_json(f"{F.TADB}/album-mb.php?i={F.BELIEVE_RG}",
                   {"album": [{"idAlbum": "1", "strDescription": "TheAudioDB text."}]})
        t.add(BANDCAMP_PAGE, (200, bandcamp_html(album_ld())))
        # Tags from Discogs, so only the description path would ask TheAudioDB.
        rg = json.loads(t.request("GET", f"{F.MB}/release-group/{F.BELIEVE_RG}", {}, None, 1)[2])
        rg["relations"] = [rel("https://www.discogs.com/master/69294", "discogs")]
        t.add_json(f"{F.MB}/release-group/{F.BELIEVE_RG}", rg)
        t.add_json("https://api.discogs.com/masters/69294", {"id": 69294, "styles": ["Euro House"]})
        t.calls.clear()
        app = make_app(t)
        try:
            app.http.limiters["theaudiodb"].penalize(60.0)
            _, body = call(app, "album.getInfo", artist="Cher", album="Believe")
            self.assertIn("Believe is out now!", body["album"]["wiki"]["summary"])
            self.assertEqual(t.urls("theaudiodb"), [])
            self.assertLess(sum(app.clock.slept), 3.0)
            # Nothing was cached for the skipped lookup: once the window clears, TheAudioDB answers.
            app.clock.t += 61.0
            app2_body = call(app, "album.getInfo", artist="Cher", album="Believe")[1]
            self.assertIn("TheAudioDB text.", app2_body["album"]["wiki"]["summary"])
        finally:
            app.close()

    def test_full_theaudiodb_window_does_not_stall_artist_images_or_tags(self):
        t = F.install_cher(FakeTransport())
        app = make_app(t)
        try:
            app.http.limiters["theaudiodb"].penalize(60.0)
            _, body = call(app, "artist.getInfo", artist="Cher")
            self.assertEqual(body["artist"]["image"][0]["#text"], "")
            self.assertEqual(body["artist"]["tags"]["tag"][0]["name"], "pop")  # MusicBrainz tags
            self.assertEqual(t.urls("theaudiodb"), [])
            self.assertLess(sum(app.clock.slept), 3.0)
            # Background work still waits its turn and fills the cache...
            with app.http.background():
                self.assertTrue(app.tadb.artist(F.CHER))
            self.assertEqual(len(t.urls("theaudiodb")), 1)
            # ...which the next API call uses.
            _, body = call(app, "artist.getInfo", artist="Cher")
            self.assertEqual(body["artist"]["image"][0]["#text"], "https://r2.theaudiodb.com/cher.jpg")
        finally:
            app.close()


if __name__ == "__main__":
    unittest.main()
