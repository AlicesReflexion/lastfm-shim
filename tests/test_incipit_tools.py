"""tools/incipits: which opening belongs to which work, and cutting it from a score."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).parent.parent / "tools" / "incipits"))

import collect  # noqa: E402
from common import Opening, alike, choose, opus, work_numbers  # noqa: E402
import rism  # noqa: E402
import scores  # noqa: E402

from lfmshim.incipits import Incipits  # noqa: E402

BACH = "people/1"


def opening(notes, source="a", rank=0, **more):
    return Opening(source, "", "", "pae", "", notes=list(notes), bars=4, rank=rank, **more)


def source(number, *incipits, id_="s1", **more):
    """incipits: (piece, movement, tempo, key, notes)"""
    return {"id": f"sources/{id_}", "by": BACH, "690": [{"a": "BWV", "n": number}], **more,
            "031": [{"a": a, "b": b, "d": tempo, "r": key, "g": "G-2", "n": "", "o": "c", "p": notes} for a, b, tempo, key, notes in incipits]}


def score(bars, parts=1):
    """Bars of four quarter notes, each bar on another degree; (number, tempo or None)."""
    out = ET.Element("score-partwise")
    names = ET.SubElement(out, "part-list")
    for p in range(1, parts + 1):
        ET.SubElement(ET.SubElement(names, "score-part", id=f"P{p}"), "part-name").text = f"Part {p}"
        part = ET.SubElement(out, "part", id=f"P{p}")
        for i, (number, tempo) in enumerate(bars):
            bar = ET.SubElement(part, "measure", number=str(number))
            if not i:
                bar.append(ET.fromstring("<attributes><divisions>1</divisions><key><fifths>-3</fifths></key>"
                                         "<time><beats>4</beats><beat-type>4</beat-type></time><clef><sign>G</sign></clef></attributes>"))
            if tempo:
                bar.append(ET.fromstring(f"<direction><direction-type><words>{tempo}</words></direction-type></direction>"))
            for _ in range(4):
                bar.append(ET.fromstring(f"<note><pitch><step>{'CDEFGAB'[i % 7]}</step><octave>{3 + p}</octave></pitch>"
                                         "<duration>1</duration></note>"))
    return ET.tostring(out, encoding="unicode")


class NumberTest(unittest.TestCase):
    def test_reads_opus_numbers_in_all_spellings(self):
        for text in ("op. 27 no. 2", "27/2", "[op.27,2]", "Op. 27, Nr. 2"):
            self.assertEqual(opus(text), ("op", "27", "2"), text)
        self.assertEqual(opus("WoO 59"), ("WoO", "59", ""))

    def test_reads_all_numbers_of_an_entry(self):
        self.assertEqual(work_numbers({"opus": "op. 10 no. 3", "catalogue": "K. 300i/331", "numbers": [{"number": "BWV 988"}]}),
                         {("op", "10", "3"), ("K", "300i", ""), ("K", "331", ""), ("BWV", "988", "")})
        self.assertEqual(work_numbers({"catalogue": "K. 439b/2"}), {("K", "439b", "")})


class ChooseTest(unittest.TestCase):
    def test_takes_what_most_sources_have(self):
        wrong, right, same = opening("gabcde", "a"), opening("cdefga", "b", 2), opening("cdefga", "c", 1)
        self.assertEqual(choose([wrong, right, same]), (same, 2))

    def test_takes_none_if_two_disagree_in_key(self):
        self.assertIsNone(choose([opening("gabcde", "a", signature="xF c"), opening("cdefga", "b", signature="bB 3/4")]))
        self.assertIsNone(choose([opening("gab")]))

    def test_finds_a_tune_among_chords(self):
        self.assertTrue(alike(opening("cegdfbecg"), opening("cdefgh"[:3] + "cg")))
        self.assertFalse(alike(opening("gfedcb"), opening("cdefga")))


class RismTest(unittest.TestCase):
    PIECE = {"mbid": "p", "name": "Partita, BWV 7", "key": "G minor"}

    def found(self, movements, *records, piece=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "records.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in records), "utf8")
            database = rism.Rism(path)
        return [(mbid, o.notation.split("@data:")[1]) for mbid, o in
                database.openings([BACH], piece or self.PIECE, {("BWV", "7", "")}, movements)]

    def test_matches_movements_by_tempo_and_key(self):
        movements = [{"mbid": "1", "name": "I. Adagio", "part": "Adagio", "number": 1}, {"mbid": "2", "name": "II. Fuga", "part": "Fuga", "number": 2}]
        found = self.found(movements, source("7", ("1", "1", "Adagio", "g", "'A"), ("1", "2", "Fuga. Allegro", "g", "'B")))
        self.assertEqual(set(found), {("1", "'A"), ("p", "'A"), ("2", "'B")})

    def test_leaves_out_other_keys_arrangements_and_slow_movements_as_the_start(self):
        whole = {"240": [{"a": "Partitas", "r": "a"}]}
        arranged = {"240": [{"a": "Partitas", "o": "Arr"}]}
        entry = ("1", "1", "Adagio", "g", "'A")
        self.assertEqual(self.found([], source("7", entry, **whole), source("7", entry, id_="s2", **arranged)), [])
        movements = [{"mbid": "1", "name": "I. Allegro", "part": "Allegro", "number": 1}, {"mbid": "2", "name": "II. Largo", "part": "Largo", "number": 2}]
        self.assertEqual(self.found(movements, source("7", ("1", "1", "Largo", "g", "'A"))), [("2", "'A")])

    def test_matches_arias_by_their_text_and_not_by_singers_or_kind(self):
        movements = [{"mbid": str(i), "name": f"{kind} {text} (Figaro)", "number": i} for i, (kind, text) in enumerate(
            [("Recitativo", "“Cosa stai misurando”"), ("Aria", "“Non più andrai, farfallone amoroso”"), ("Recitativo", "“Tutto è come io lasciai”")], 1)]
        record = source("7", ("1", "1", "Recitativo", "", "'A"), ("1", "2", "Aria", "", "'B"))
        record["031"][0]["t"] = "Figaro ove sei"
        record["031"].append({"a": "1", "b": "2", "c": "2", "t": "Non piu andrai farfalone"})  # the violins come first, without the text
        self.assertEqual(self.found(movements, record), [("2", "'B")])

    def test_gives_each_opening_to_one_movement(self):
        movements = [{"mbid": str(i), "name": name, "part": name, "number": i} for i, name in enumerate(
            ["Canon perpetuus", "Canon a 2", "Canon a 4", "Fuga a 3 Soggetti", "Fuga a 2 Clav.", "Adagio", "Adagio"], 1)]
        found = self.found(movements, source("7", ("1", "1", "Fuga a 2 Clav.", "", "'A"), ("1", "2", "Fuga a 3 Soggetti", "", "'B"),
                                             ("1", "3", "Canon a 4", "", "'C"), ("1", "4", "Adagio", "", "'D")))
        self.assertEqual(sorted(found), [("3", "'C"), ("4", "'B"), ("5", "'A")])  # which Adagio nobody knows

    def test_knows_a_wrong_key_signature(self):
        self.assertEqual([rism.clashes(signature, "C minor") for signature in ("bBEA", "bBE", "", "xF")], [False, False, True, True])
        self.assertEqual([rism.clashes(signature, "A major") for signature in ("xFCG", "xFC", "bB")], [False, False, True])
        self.assertEqual([rism.clashes("bB", key) for key in ("F major", "D minor", "")], [False] * 3)


class ScoreTest(unittest.TestCase):
    BARS = [(1, "I. Allegro"), (2, None), (3, None), (1, "II. Largo"), (2, None), (3, None), (4, None)]

    def test_finds_where_movements_begin(self):
        self.assertEqual([(o["bar"], o["words"]) for o in scores.outline(score(self.BARS))], [(1, ["I. Allegro"]), (4, ["II. Largo"])])

    def test_cuts_a_line_with_the_signs_in_force_but_no_words(self):
        cut = ET.fromstring(scores.cut(score(self.BARS, parts=3), 4, "1,3"))
        self.assertEqual(len(cut.findall("part")), 2)
        bars = cut.find("part").findall("measure")
        self.assertEqual([b.get("number") for b in bars], ["1", "2", "3"])
        self.assertEqual((bars[0].findtext("attributes/key/fifths"), bars[0].findtext("attributes/time/beats")), ("-3", "4"))
        self.assertEqual(bars[0].findtext("note/pitch/step"), "F")
        self.assertIsNone(cut.find(".//words"))

    def test_an_upbeat_has_the_meter_that_follows(self):
        whole = ET.fromstring(score(self.BARS))
        bars = whole.find("part").findall("measure")
        bars[3].set("implicit", "yes")
        bars[4].insert(0, ET.fromstring("<attributes><time><beats>3</beats><beat-type>4</beat-type></time></attributes>"))
        cut = ET.fromstring(scores.cut(ET.tostring(whole, encoding="unicode"), 4))
        self.assertEqual([m.get("number") for m in cut.iter("measure")][:2], ["0", "1"])
        self.assertEqual(cut.findtext(".//measure/attributes/time/beats"), "3")

    def test_every_line_of_the_table_is_complete_and_no_work_is_there_twice(self):
        rows = scores.rows()
        self.assertEqual(len(rows), len({r.mbid for r in rows}))
        for row in rows:
            self.assertTrue(row.source and (row.file or row.source == "none") and row.bar > 0 and len(row.mbid) == 36 and row.title, row)


class CollectTest(unittest.TestCase):
    def test_an_opening_of_two_different_pieces_is_of_neither(self):
        one, two = opening("cdefga", "a"), Opening("b", "url", "", "pae", "x")
        works = {"p": {"name": "Sonata no. 1"}, "m": {"name": "Sonata no. 1: I. Largo", "parent": "p"}, "q": {"name": "Sonata no. 2"},
                 "r": {"name": "Gigue"}, "r2": {"name": "Gigue"}}
        self.assertEqual(set(collect.only_once({"p": one, "m": one, "q": two}, works)), {"p", "m", "q"})
        self.assertEqual(set(collect.only_once({"p": one, "m": one, "q": one, "r": two, "r2": two}, works)), {"r", "r2"})

    def test_arrangements_take_the_opening_of_the_original(self):
        def entry(mbid, **more):
            return {"mbid": mbid, "kind": "piece", "name": mbid, **more}
        works = collect.Works({"composer": {"mbid": "c", "name": "Mozart"}, "work": [
            entry("mass"), entry("kyrie", kind="movement", parent="mass", numeral="II", part="Kyrie eleison"),
            entry("dies", kind="movement", parent="mass", numeral="III", part="Dies irae"),
            entry("other", variantof="mass"), entry("other kyrie", kind="movement", parent="other", numeral="II", part="Kyrie"),
            entry("other end", kind="movement", parent="other", numeral="III", part="Lacrimosa"), entry("alone"),
            entry("third", variantof="second"), entry("second", variantof="mass"), entry("Cadenza for it", variantof="mass"),
            entry("sequence", kind="movement", parent="third", numeral="III", part="Sequenz", variantof="lost"),
            entry("third dies", kind="movement", parent="sequence", part="a. Dies irae"),
            entry("third jesu", kind="movement", parent="sequence", part="b. Recordare Jesu pie irae")]})
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            path = Path(folder) / "incipits.db"
            collect.write(path, [works], {"mass": opening("c"), "kyrie": opening("d"), "dies": opening("e")})
            file = Incipits(path)
            found = {i["mbid"]: (i["status"], i.get("of")) for i in file.of_works([w["mbid"] for w in works.all] + ["new"])["incipits"]}
            self.assertEqual([i["mbid"] for i in file.of_composer("c", 1)["incipits"]], ["mass", "kyrie", "dies", "other", "other kyrie", "third", "second", "third dies"])
        self.assertEqual(found, {"mass": ("ok", None), "kyrie": ("ok", None), "dies": ("ok", None), "other": ("ok", "mass"),
                                 "other kyrie": ("ok", "kyrie"), "other end": ("none", None), "alone": ("none", None), "new": ("unknown", None),
                                 "third": ("ok", "mass"), "second": ("ok", "mass"), "Cadenza for it": ("none", None), "sequence": ("none", None),
                                 "third dies": ("ok", "dies"), "third jesu": ("none", None)})


if __name__ == "__main__":
    unittest.main()
