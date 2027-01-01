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

    def test_second_setting_of_a_text(self):
        for i, year in ((163, ""), (165, "")):
            self.c.add(f"d{i}", f"Sängers Morgenlied, D. {i}", numbers=[("Deutsch", f"D. {i}")])
        self.c.add("other", "Sängers Morgenlied, D. 164")  # only the title has the number
        self.assertEqual([(e["variant"], e["listed"]) for e in self.c.read().values()], [("", True)] * 3)

    def test_linked_pieces_numbered_in_the_title_only(self):
        d = self.c.add("d", "3 Deutsche Tänze, D. 420")
        self.c.parts(d, "3 Deutsche Tänze, D. 420: 1. Deutscher Tanz D-dur", "3 Deutsche Tänze, D. 420: 2. Deutscher Tanz A-dur",
                     kind="part of collection")
        found = self.c.read()
        self.assertEqual([(found[i]["kind"], found[i]["listed"]) for i in ("d.1", "d.2")], [("piece", True)] * 2)

    def test_movement_under_a_title_in_another_language(self):
        rv = self.c.add("rv", "Concerto in D major for Four Violins, RV 549", numbers=[("RV", "RV 549")], type="Concerto")
        self.c.parts(rv, "Concerto in D major for Four Violins, RV 549: I. Allegro", "Concerto in D major for Four Violins, RV 549: II. Largo",
                     "Concerto in D major for Four Violins, RV 549: III. Allegro")
        self.c.add("three", "Konzert D-Dur, RV 549: III. Allegro")
        self.c.add("slow", "Konzert D-Dur, RV 549: Largo")
        self.c.add("which", "Konzert D-Dur, RV 549: Allegro")
        found = self.c.read()
        self.assertEqual((found["three"]["variantof"], found["slow"]["variantof"]), ("rv.3", "rv.2"))
        self.assertEqual((found["which"]["parent"], found["which"]["placed"], found["which"]["position"]), ("rv", "title", 0))

    def test_main_version(self):
        numbers = {"early": "BWV 1046a", "main": "BWV 1046", "first": "BWV 1080.1", "last": "BWV 1080"}
        versions = {"main": "early", "first": "last"}
        for i, number in numbers.items():
            origins = [{"type": "other version", "id": versions[i], "title": ""}] if i in versions else []
            self.c.add(i, f"Work, {number}", numbers=[("BWV", number)], origins=origins)
        found = self.c.read()
        self.assertEqual({i: (e["variant"], e["variantof"]) for i, e in found.items()},
                         {"early": ("version", "main"), "main": ("", ""), "first": ("version", "last"), "last": ("", "")})

    def test_three_versions(self):
        for i, origin in ((1, 0), (2, 1), (3, 2)):
            self.c.add(f"v{i}", f"Kantate, BWV 23.{i}", numbers=[("BWV", f"BWV 23.{i}"), *([("BWV", "BWV 23")] if i == 3 else [])],
                       origins=[{"type": "other version", "id": f"v{origin}", "title": ""}] if origin else [])
        self.assertEqual({i: (e["variantof"], e["listed"]) for i, e in self.c.read().items()},
                         {"v1": ("v3", False), "v2": ("v3", False), "v3": ("", True)})

    def test_movement_shared_by_versions(self):
        old = self.c.add("old", "Sonate, BWV 1019.1", numbers=[("BWV", "BWV 1019.1")])
        new = self.c.add("new", "Sonate, BWV 1019.3", numbers=[("BWV", "BWV 1019.3"), ("BWV", "BWV 1019")],
                         origins=[{"type": "other version", "id": "old", "title": ""}])
        first, = self.c.parts(old, "Sonate, BWV 1019: I. Allegro")
        self.c.add("new.2", "Sonate, BWV 1019: II. Largo", new)["parents"][0]["order"] = 2
        first["parents"].append(link(new, order=1))
        found = self.c.read()
        self.assertEqual([(i, found[i]["position"], found[i]["variant"]) for i in found if found[i]["parent"] == "new"],
                         [("old.1", 1, ""), ("new.2", 2, "")])

    def test_version_with_a_subtitle(self):
        self.c.add("a", "Cantata, BWV 23", numbers=[("BWV", "BWV 23")], type="Cantata")
        self.c.add("b", "Cantata, BWV 23.1: Du wahrer Gott", numbers=[("BWV", "BWV 23.1")], type="Cantata",
                   origins=[{"type": "other version", "id": "a", "title": ""}])
        self.assertEqual([i for i, e in self.c.read().items() if e["listed"]], ["a"])

    def test_single_piece_that_became_a_movement(self):
        mass = self.c.add("mass", "Messe F-Dur, BWV 233", numbers=[("BWV", "BWV 233")], type="Mass")
        kyrie, _ = self.c.parts(mass, "Messe F-Dur, BWV 233: I. Kyrie", "Messe F-Dur, BWV 233: II. Gloria")
        kyrie["origins"] = [{"type": "other version", "id": "single", "title": ""}]
        self.c.add("single", "Kyrie eleison F-Dur, BWV 233a", numbers=[("BWV", "BWV 233a")])
        found = self.c.read()
        self.assertEqual([(found[i]["variant"], found[i]["listed"]) for i in ("mass", "single")], [("", True)] * 2)
        self.assertEqual(found["mass.1"]["variant"], "")

    def test_fragment_is_not_the_main_version(self):
        self.c.add("late", "Choral, BWV 668.2", numbers=[("BWV", "BWV 668.2")], note="fragment")
        self.c.add("early", "Choral, BWV 668.1", numbers=[("BWV", "BWV 668.1")],
                   origins=[{"type": "other version", "id": "late", "title": ""}])
        self.assertEqual((self.c.read()["early"]["listed"], self.c.read()["late"]["variantof"]), (True, "early"))

    def test_act_numbers_are_not_movement_numbers(self):
        ballet = self.c.add("b", "The Creatures of Prometheus, op. 43", type="Ballet", numbers=[("Opus", "op. 43")])
        self.c.parts(ballet, "The Creatures of Prometheus, op. 43: I. Poco adagio", "The Creatures of Prometheus, op. 43: II. Adagio",
                     "The Creatures of Prometheus, op. 43: III. Finale")
        self.c.add("x", "Die Geschöpfe des Prometheus, op. 43: Act II. Pastorale")
        self.c.add("y", "Die Geschöpfe des Prometheus, op. 43: Act II. Finale")
        self.c.add("z", "The Creatures of Prometheus, op. 43: Act II. Finale")
        found = self.c.read()
        self.assertEqual((found["x"]["parent"], found["x"]["placed"], found["x"]["variant"]), ("b", "title", ""))
        self.assertEqual((found["y"]["variantof"], found["z"]["variantof"]), ("b.3", "b.3"))

    def test_excerpt_is_not_the_whole_act(self):
        opera = self.c.add("o", "Armida, RV 699", type="Opera", numbers=[("RV", "RV 699")])
        self.c.parts(opera, "Armida, RV 699: Atto I", "Armida, RV 699: Atto II")
        self.c.add("x", "Armida in Egypt, RV 699: Act II. Aria")
        found = self.c.read()["x"]
        self.assertEqual((found["parent"], found["placed"], found["variant"]), ("o", "title", ""))

    def test_numbered_work_with_an_arranger(self):
        taneyev = [{"id": OTHER, "name": OTHER}]
        self.c.add("own", "Romance, TH 1", numbers=[("TH", "TH 1")])
        self.c.add("completed", "Andante, TH 241", numbers=[("TH", "TH 241")], arrangers=taneyev)
        self.c.add("sonatina", "Sonatina, BB 102", numbers=[("BB", "BB 102")])
        self.c.add("violin", "Sonatina, BB 102a", numbers=[("BB", "BB 102a")], arrangers=taneyev)
        other = self.c.add("other", "Sonatina, BB 69", numbers=[("BB", "BB 69")])
        first, = self.c.parts(other, "Sonatina, BB 69: I. Bagpipers", kind="movement")
        arranged = self.c.add("arranged", "Sonatina, BB 110", numbers=[("BB", "BB 110")], arrangers=taneyev)
        part, = self.c.parts(arranged, "Sonatina, BB 110: I. Bagpipers", kind="movement", arrangers=taneyev)
        part["origins"] = [{"type": "arrangement", "id": first["id"], "title": ""}]
        found = self.c.read()
        self.assertEqual((found["arranged"]["variant"], found["arranged"]["variantof"]), ("arrangement", "other"))
        self.assertEqual(found["completed"]["variant"], "")
        self.assertEqual((found["violin"]["variant"], found["violin"]["variantof"]), ("arrangement", "sonatina"))

    def test_evidence(self):
        for i in range(3):
            self.c.add(f"n{i}", f"Song, D. {i + 1}", numbers=[("Deutsch", f"D. {i + 1}")])
        self.c.add("stray", "Gute Nacht")
        mass = self.c.add("mass", "Mass of the Children", type="Mass")
        self.c.parts(mass, "Mass of the Children: Kyrie", "Mass of the Children: Gloria")
        # Parts that only their titles place there say nothing about it.
        self.c.add("valse", "Swan Lake: Valse", type="Ballet")
        self.c.add("v1", "Swan Lake: Act I")
        self.c.add("v2", "Swan Lake: Act II")
        found = self.c.read()
        self.assertEqual((found["stray"]["listed"], found["mass"]["listed"], found["valse"]["listed"]), (False, True, False))
        # Most of this composer's works have no number, so that one without says nothing.
        modern = Catalogue()
        modern.add("a", "Donkey Carol")
        self.assertTrue(modern.read()["a"]["listed"])

    def test_fragment_in_the_title(self):
        self.c.add("f", "Concerto Fragment in E minor, RV 432")
        self.c.add("song", "Fragment aus dem Aeschylus, D. 450")
        self.assertEqual({i: e["status"] for i, e in self.c.read().items()}, {"f": ["fragment"], "song": []})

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

    def test_number_in_an_opus_from_the_place_in_it(self):
        six = self.c.add("six", "Six Grandes Marches, op. 40")
        self.c.parts(six, "Six Grandes Marches, op. 40, no. 1", "6 Grand Marches for piano duet, op. 40: March in G minor",
                     kind="part of collection")
        found = self.c.read()
        self.assertEqual([(found[i]["opus"], found[i]["sources"].get("opus")) for i in ("six.1", "six.2")],
                         [("op. 40 no. 1", None), ("op. 40 no. 2", "position")])

    def test_odd_values(self):
        self.c.add("a", "Study 2²")
        self.c.add("b", "Song")
        found = self.c.read({"b": {"begin": 1848, "end": 1901}}, died=1849)
        self.assertEqual((found["b"]["begin"], found["b"]["end"]), (1848, 1848))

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
