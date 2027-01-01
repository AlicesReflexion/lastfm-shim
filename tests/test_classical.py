import json
import unittest

from lfmshim.classical import Works
from lfmshim.upstream.musicbrainz import composition

ME, OTHER = "me", "other"


def link(work, kind="", order=None):
    """How a part names its parent."""
    return {"id": work["id"], "title": work["title"], "order": order, "as": kind}


class Catalogue:
    """Works in the form `composition` gives them, named by short ids."""

    def __init__(self):
        self.works = []

    def add(self, work_id, title, parent=None, kind="", *, numbers=(), by=ME, year="", **extra):
        work = {"id": work_id, "title": title, "composers": [{"id": by, "name": by, **({"begin": year} if year else {})}],
                **extra}
        if numbers:
            work["catalogues"] = [{"name": name, "number": number} for name, number in numbers]
        if parent:
            order = 1 + sum(p["id"] == parent["id"] for w in self.works for p in w.get("parents", ()))
            work["parents"] = [link(parent, kind, order)]
        self.works.append(work)
        return work

    def parts(self, parent, *titles, kind="", **extra):
        return [self.add(f"{parent['id']}.{i}", title, parent, kind, **extra) for i, title in enumerate(titles, 1)]

    def read(self, facts=None, died=0):
        works = Works(ME, self.works, facts, died=died)
        return {e["mbid"]: e for e in works.entries()}


class KindTests(unittest.TestCase):
    """Telling a piece from a movement and from a collection."""

    def setUp(self):
        self.c = Catalogue()

    def kinds(self):
        return {i: e["kind"] for i, e in self.c.read().items()}

    def test_symphony(self):
        s = self.c.add("s", "Symphony no. 5 in C minor, op. 67", type="Symphony")
        self.c.parts(s, "Symphony no. 5 in C minor, op. 67: I. Allegro con brio",
                     "Symphony no. 5 in C minor, op. 67: II. Andante con moto")
        found = self.c.read()
        self.assertEqual([found[i]["kind"] for i in ("s", "s.1", "s.2")], ["piece", "movement", "movement"])
        second = found["s.2"]
        self.assertEqual((second["numeral"], second["number"], second["part"], second["position"], second["parent"]),
                         ("II", 2, "Andante con moto", 2, "s"))
        self.assertEqual((found["s"]["set"], found["s"]["number"], found["s"]["key"]), ("Symphony", 5, "C minor"))

    def test_opus_of_pieces_without_any_attribute(self):
        n = self.c.add("n", "Nocturnes, op. 62")
        self.c.parts(n, "Nocturne no. 17 in B major, op. 62 no. 1", "Nocturne no. 18 in E major, op. 62 no. 2")
        found = self.c.read()
        self.assertEqual([found[i]["kind"] for i in ("n", "n.1", "n.2")], ["collection", "piece", "piece"])
        self.assertEqual((found["n.2"]["opus"], found["n.2"]["number"]), ("op. 62 no. 2", 18))

    def test_pieces_named_by_number_only(self):
        k = self.c.add("k", "6 Klavierstücke, op. 118")
        self.c.parts(k, "6 Klavierstücke, op. 118: Nr. 1. Intermezzo in a-Moll", "6 Klavierstücke, op. 118: Nr. 3. Ballade in g-Moll")
        found = self.c.read()
        self.assertEqual([found[i]["kind"] for i in ("k", "k.1", "k.2")], ["collection", "piece", "piece"])
        self.assertEqual((found["k.2"]["opus"], found["k.2"]["set"], found["k.2"]["key"]), ("op. 118 no. 3", "Ballade", "G minor"))

    def test_concertos_in_a_set_with_numbers_of_their_own(self):
        b = self.c.add("b", "Brandenburgische Konzerte, BWV 1046–1051")
        for i in (1, 2):
            concerto = self.c.add(f"b{i}", f"Brandenburgisches Konzert Nr. {i} F-Dur, BWV {1045 + i}", b, type="Concerto",
                                  numbers=[("Bach-Werke-Verzeichnis", f"BWV {1045 + i}")])
            self.c.parts(concerto, f"Brandenburgisches Konzert Nr. {i} F-Dur, BWV {1045 + i}: I. Allegro")
        kinds = self.kinds()
        self.assertEqual((kinds["b"], kinds["b1"], kinds["b1.1"]), ("collection", "piece", "movement"))

    def test_books_of_pieces(self):
        w = self.c.add("w", "The Well-Tempered Clavier")
        book, = self.c.parts(w, "The Well-Tempered Clavier, Book I")
        for i in (1, 2):
            self.c.add(f"p{i}", f"The Well-Tempered Clavier, Book I: Prelude and Fugue no. {i}, BWV {845 + i}", book,
                       numbers=[("BWV", f"BWV {845 + i}")])
        kinds = self.kinds()
        self.assertEqual((kinds["w"], kinds["w.1"], kinds["p2"]), ("collection", "collection", "piece"))

    def test_one_work_with_numbered_sections(self):
        a = self.c.add("a", "Die Kunst der Fuge, BWV 1080", numbers=[("BWV", "BWV 1080")])
        self.c.parts(a, "Die Kunst der Fuge, BWV 1080: Contrapunctus I", "Die Kunst der Fuge, BWV 1080: Contrapunctus II",
                     numbers=[("BWV", "BWV 1080,1")])
        self.assertEqual(self.kinds(), {"a": "piece", "a.1": "movement", "a.2": "movement"})

    def test_opera(self):
        o = self.c.add("o", "Die Zauberflöte, K. 620", type="Opera")
        act, = self.c.parts(o, "Die Zauberflöte, K. 620: Akt I", kind="act")
        self.c.parts(act, "Die Zauberflöte, K. 620: Akt I. No. 2 Arie", type="Aria")
        self.assertEqual(self.kinds(), {"o": "piece", "o.1": "movement", "o.1.1": "movement"})

    def test_attributes_decide_first(self):
        s = self.c.add("s", "Songs")
        self.c.parts(s, "Songs: One", "Songs: Two", kind="movement")
        p = self.c.add("p", "Album")
        self.c.parts(p, "First", "Second", kind="part of collection")
        kinds = self.kinds()
        self.assertEqual((kinds["s"], kinds["s.1"], kinds["p"], kinds["p.1"]), ("piece", "movement", "collection", "piece"))

    def test_one_variation_work_of_an_opus_is_not_a_collection(self):
        o = self.c.add("o", "Variationen D-Dur, op. 21 Nr. 2")
        self.c.parts(o, "Variationen D-Dur, op. 21 Nr. 2: Thema", "Variationen D-Dur, op. 21 Nr. 2: Variation I")
        self.assertEqual(self.kinds(), {"o": "piece", "o.1": "movement", "o.2": "movement"})

    def test_parts_only_known_from_their_parent(self):
        part = {"id": "x", "title": "Symphony in D: I. Largo", "order": 1, "as": ""}
        self.c.add("s", "Symphony in D", type="Symphony", parts=[part])
        found = self.c.read()
        self.assertEqual((found["x"]["kind"], found["x"]["parent"], found["x"]["part"]), ("movement", "s", "Largo"))

    def test_parents_in_a_circle(self):
        a = self.c.add("a", "One")
        b = self.c.add("b", "Two", a)
        a["parents"] = [link(b)]
        self.assertEqual(len(self.kinds()), 2)


class VersionTests(unittest.TestCase):
    def setUp(self):
        self.c = Catalogue()

    def test_arrangement_by_someone_else(self):
        self.c.add("o", "Nocturne no. 2 in E-flat major, op. 9 no. 2")
        self.c.add("a", "Nocturne in E-flat major", arrangers=[{"id": OTHER, "name": "P. de S."}],
                   origins=[{"type": "arrangement", "id": "o", "title": "Nocturne"}])
        found = self.c.read()
        self.assertEqual((found["a"]["variant"], found["a"]["variantof"], found["a"]["listed"]), ("arrangement", "o", False))
        self.assertEqual((found["o"]["variant"], found["o"]["listed"]), ("", True))

    def test_arrangement_of_an_arrangement_leads_to_the_original(self):
        self.c.add("o", "Waltz, op. 1")
        self.c.add("a", "Waltz", origins=[{"type": "arrangement", "id": "o", "title": ""}])
        self.c.add("b", "Waltz for band", origins=[{"type": "arrangement", "id": "a", "title": ""}])
        self.assertEqual(self.c.read()["b"]["variantof"], "o")

    def test_own_work_with_a_number_after_an_older_one(self):
        self.c.add("v", "Violin Concerto in E major, BWV 1042", numbers=[("BWV", "BWV 1042")])
        self.c.add("h", "Harpsichord Concerto in D major, BWV 1054", numbers=[("BWV", "BWV 1054")],
                   origins=[{"type": "arrangement", "id": "v", "title": ""}])
        self.assertEqual(self.c.read()["h"]["variant"], "")

    def test_first_of_an_opus_that_has_an_earlier_version(self):
        self.c.add("early", "Quartet in F major, Hess 32", numbers=[("Hess", "Hess 32")])
        six = self.c.add("six", "6 String Quartets, op. 18", numbers=[("Opus", "op. 18")])
        first, _ = self.c.parts(six, "String Quartet no. 1 in F major, op. 18 no. 1", "String Quartet no. 2 in G major, op. 18 no. 2")
        first["origins"] = [{"type": "based on", "id": "early", "title": ""}]
        self.assertEqual(self.c.read()["six.1"]["variant"], "")

    def test_second_entry_of_the_same_number(self):
        six = self.c.add("six", "Études, op. 25", numbers=[("Opus", "op. 25")])
        self.c.parts(six, "Étude in A-flat major, op. 25 no. 1", "Étude in F minor, op. 25 no. 2")
        self.c.add("x", "Études, Op. 25: No. 2 in F Minor")
        found = self.c.read()
        self.assertEqual((found["x"]["variant"], found["x"]["listed"]), ("duplicate", False))

    def test_entry_in_the_collection_wins(self):
        self.c.add("x", "Polonaise in F minor, op. 71 no. 3", numbers=[("B", "B. 30")], type="Polonaise", year="1828")
        three = self.c.add("three", "3 Polonaises, op. 71", numbers=[("Opus", "op. 71")])
        self.c.parts(three, "Polonaise in D minor, op. 71 no. 1", "Polonaise in B-flat major, op. 71 no. 2",
                     "Polonaise in F minor, op. 71 no. 3")
        found = self.c.read()
        self.assertEqual((found["x"]["variantof"], found["three.3"]["variant"]), ("three.3", ""))

    def test_loose_opera_scene_finds_its_opera(self):
        opera = self.c.add("o", "Die Zauberflöte, K. 620", type="Opera", numbers=[("K", "K. 620")])
        act, = self.c.parts(opera, "Die Zauberflöte, K. 620: Akt I", kind="act")
        self.c.parts(act, "Die Zauberflöte, K. 620: Akt I. Arie „Dies Bildnis“")
        self.c.add("new", "Die Zauberflöte, K. 620: Akt I: “Freue dich”")
        self.c.add("old", "Die Zauberflöte, K. 620: Act I, Scene IV. Aria “Dies Bildnis”")
        found = self.c.read()
        self.assertEqual((found["new"]["kind"], found["new"]["parent"], found["new"]["placed"]), ("movement", "o", "title"))
        self.assertEqual(found["old"]["variantof"], "o.1.1")

    def test_numbers_that_differ_are_two_pieces(self):
        self.c.add("a", "Minuet in D major, K. 94", numbers=[("K", "K. 94")])
        self.c.add("b", "Minuet in D major, K. 355", numbers=[("K", "K. 355")])
        self.assertEqual([e["variant"] for e in self.c.read().values()], ["", ""])

    def test_status(self):
        self.c.add("f", "Fugue in C minor, K. 1", note="fragment, for quartet")
        self.c.add("l", "Concerto, K. 2", note="lost")
        mass = self.c.add("m", "Mass in C minor, K. 3", note="fragment", type="Mass")
        self.c.parts(mass, "Mass in C minor, K. 3: Kyrie", "Mass in C minor, K. 3: Gloria")
        spurious = self.c.add("s", "Lullaby, K. 4", by=OTHER)
        spurious["formerly"] = [{"id": ME, "name": ME}]
        found = self.c.read()
        self.assertEqual({i: (found[i]["status"], found[i]["listed"]) for i in "flms"},
                         {"f": (["fragment"], False), "l": (["lost"], False), "m": (["fragment"], True),
                          "s": (["spurious"], False)})

    def test_works_the_artist_only_had_a_hand_in(self):
        self.c.add("x", "Someone's song", by=OTHER, arrangers=[{"id": ME, "name": ME}])
        self.assertEqual(self.c.read(), {})


class FieldTests(unittest.TestCase):
    def setUp(self):
        self.c = Catalogue()

    def test_dates(self):
        self.c.add("own", "Song, op. 1", year="1839-04")
        self.c.add("edition", "Song, op. 2", year="1901")
        whole = self.c.add("whole", "Symphony in D", type="Symphony")
        self.c.parts(whole, "Symphony in D: I. Allegro", "Symphony in D: II. Lento", year="1841")
        self.c.add("wd", "Song, op. 3")
        found = self.c.read({"wd": {"id": "Q1", "begin": 1843, "end": 1844}}, died=1849)
        self.assertEqual({i: (found[i]["begin"], found[i]["end"], found[i]["sources"].get("year", ""))
                          for i in ("own", "edition", "whole", "wd")},
                         {"own": (1839, 1839, "musicbrainz"), "edition": (0, 0, ""), "whole": (1841, 1841, "parts"),
                          "wd": (1843, 1844, "wikidata")})

    def test_musicbrainz_before_wikidata(self):
        self.c.add("a", "Prelude in C major", keys=["C major"])
        self.c.add("b", "Prelude", keys=[])
        found = self.c.read({"a": {"key": "D major"}, "b": {"key": "D major", "scoring": ["piano"]}})
        self.assertEqual((found["a"]["key"], found["a"]["sources"]["key"]), ("C major", "musicbrainz"))
        self.assertEqual((found["b"]["key"], found["b"]["sources"]["key"], found["b"]["scoring"]),
                         ("D major", "wikidata", ["piano"]))

    def test_number_from_an_alias_only_fills_a_gap(self):
        for i in (1, 3):
            self.c.add(f"m{i}", f"Mazurka no. {i}, op. {i}")
        self.c.add("gap", "Mazurka in A-flat major, op. 9", aliases=["Mazurka no. 2 in A-flat major, op. 9"])
        self.c.add("new", "Mazurka in D major, op. 10", aliases=["Mazurka no. 55 in D major"])
        found = self.c.read()
        self.assertEqual((found["gap"]["number"], found["new"]["number"]), (2, 0))

    def test_two_spellings_of_a_catalogue_number(self):
        self.c.add("a", "Requiem", numbers=[("Köchelverzeichnis", "626"), ("Köchelverzeichnis", "K. 626")])
        self.assertEqual(self.c.read()["a"]["numbers"], [{"catalogue": "Köchelverzeichnis", "number": "K. 626"}])

    def test_catalogue_of_someone_else(self):
        for i in range(30):
            self.c.add(f"w{i}", f"Song, D. {100 + i}", numbers=[("Deutsch", f"D. {100 + i}")])
        self.c.add("x", "Erlkönig", numbers=[("Searle", "S. 558")])
        self.assertEqual(self.c.read()["x"]["numbers"], [])

    def test_order(self):
        late = self.c.add("late", "Sonata, op. 9", year="1840", type="Sonata")
        self.c.parts(late, "Sonata, op. 9: I. Allegro", "Sonata, op. 9: II. Finale")
        self.c.add("undated", "Song, op. 1")
        self.c.add("early", "Rondo, op. 5", year="1825")
        self.assertEqual(list(self.c.read()), ["early", "late", "late.1", "late.2", "undated"])


class CompositionTests(unittest.TestCase):
    def test_keeps_what_says_something_about_the_work(self):
        def rel(target, kind, direction="backward", **more):
            return {"target-type": target, "type": kind, "direction": direction, "attributes": [], **more}

        work = {"id": "w", "title": "Nocturne", "type": "Song", "disambiguation": "first version", "language": "zxx",
                "attributes": [{"type": "Key", "value": "B major"}, {"type": "JASRAC ID", "value": "1"}],
                "aliases": [{"name": "Nokturn"}, {"name": "Nocturne"}, {"name": "x", "type": "Search hint"},
                            {"name": "Nocturne (en)", "locale": "en", "primary": True}],
                "relations": [
                    rel("artist", "composer", begin="1830", end=None, artist={"id": "me", "name": "Me", "sort-name": "Me"}),
                    rel("artist", "dedication", "forward", artist={"id": "d", "name": "D"}),
                    rel("artist", "arranger", artist={"id": "a", "name": "A"}),
                    rel("series", "part of", "forward", series={"name": "Opus", "type": "Catalogue"},
                        **{"attribute-values": {"number": "op. 9"}}),
                    rel("series", "part of", "forward", series={"name": "Classic 100", "type": "Work series"}),
                    rel("work", "parts", work={"id": "p", "title": "Nocturnes"}, **{"ordering-key": 2}),
                    rel("work", "parts", "forward", work={"id": "c", "title": "Coda", "attributes": []}, **{"ordering-key": 1}),
                    rel("work", "arrangement", work={"id": "o", "title": "Original"}),
                    rel("work", "arrangement", "forward", work={"id": "n", "title": "Later"})]}
        self.assertEqual(composition(json.loads(json.dumps(work))), {
            "id": "w", "title": "Nocturne", "type": "Song", "note": "first version", "keys": ["B major"],
            "aliases": ["Nokturn", "Nocturne (en)"], "english": "Nocturne (en)",
            "composers": [{"id": "me", "name": "Me", "begin": "1830", "end": ""}], "arrangers": [{"id": "a", "name": "A"}],
            "catalogues": [{"name": "Opus", "number": "op. 9"}],
            "parents": [{"id": "p", "title": "Nocturnes", "order": 2, "as": ""}],
            "parts": [{"id": "c", "title": "Coda", "order": 1, "as": ""}],
            "origins": [{"type": "arrangement", "id": "o", "title": "Original"}]})


if __name__ == "__main__":
    unittest.main()
