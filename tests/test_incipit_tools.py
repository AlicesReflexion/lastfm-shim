"""tools/incipits: which opening belongs to which work, and cutting it from a score."""

import contextlib
from fractions import Fraction
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).parent.parent / "tools" / "incipits"))

import collect  # noqa: E402
from common import Opening, alike, catalogue, choose, opus, verovio, work_numbers  # noqa: E402
import lilypond  # noqa: E402
import rism  # noqa: E402
import scores  # noqa: E402

from lfmshim import worktitles  # noqa: E402
from lfmshim.incipits import Incipits  # noqa: E402

BACH = "people/1"
SIGNATURES = {"g": "bBE", "d": "bB"}


def opening(notes, source="a", rank=0, **more):
    return Opening(source, "", "", "pae", "", notes=list(notes), bars=4, rank=rank, **more)


def source(number, *incipits, id_="s1", **more):
    """incipits: (piece, movement, tempo, key, notes)"""
    return {"id": f"sources/{id_}", "by": BACH, "690": [{"a": "BWV", "n": number}], **more,
            "031": [{"a": a, "b": b, "d": tempo, "r": key, "g": "G-2", "n": SIGNATURES.get(key, ""), "o": "c", "p": notes} for a, b, tempo, key, notes in incipits]}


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

    def test_reads_catalogues_with_groups_as_both_sides_write_them(self):
        for written, code, listed, number in (
                ("Hob. III:79", "Hob", "III:79", ("Hob", "III:79", "")), ("TWV 55:G10", "TWV", "55:G10", ("TWV", "55:G10", "")),
                ("Wq. 62 no. 1", "Wq", "62/1", ("Wq", "62", "1")), ("Wq 118,2", "Wq", "118.2", ("Wq", "118", "2")),
                ("H. 542.5", "H", "542.5", ("H", "542.5", "")), ("ZT 681", "Z", "T681", ("Z", "T681", "")), ("HWV 430", "HWV", "430", ("HWV", "430", ""))):
            self.assertEqual((work_numbers({"catalogue": written}), catalogue(code, listed)), ({number}, number), written)
        self.assertEqual(work_numbers({"catalogue": "DD 75"}), set())  # not no. 75 of a catalogue D

    def test_reads_the_numbers_of_further_catalogues_as_musicbrainz_and_rism_write_them(self):
        for written, listed, number in (
                ("MH 109", ("MH", "109"), ("MH", "109", "")), ("ZWV 55 no. 24", ("ZWV", "Z 55/24"), ("ZWV", "55", "24")),
                ("SWV 42", ("SWVklein", "42"), ("SWV", "42", "")), ("F 12.16", ("FTCO", "F12.16"), ("F", "12.16", "")),
                ("R. 1.78/06", ("RobP", "1.78/06"), ("R", "1.78", "6")), ("W. C36a", ("WarB", "C36a"), ("W", "C36a", "")),
                ("WKO 19", ("KnaA", "19"), ("WKO", "19", "")), ("Ch. 174", ("C", "174"), ("Ch", "174", "")),
                ("Wq 30", ("WotG", "1A.30/77"), ("Wq", "30", "")), ("H-U 157", ("HelH", "157"), ("H-U", "157", "")),
                ("BV 294a", ("KinBu", "294a"), ("BV", "294a", "")),
                ("MWV F 20", ("MWV", "F 20"), ("MWV", "F 20", "")), ("W. H12", ("WarB", "H 12"), ("W", "H12", "")), ("SC 74", ("SchPu", "no. 74"), ("SC", "74", "")), ("op. 9 no. 3", ("SteRe", "9/3"), ("op", "9", "3"))):
            self.assertEqual(work_numbers({"catalogue": written}), {number}, written)
            self.assertEqual(rism.Source({"id": "1", "690": [dict(zip("an", listed))]}).numbers, {number}, listed)

    def test_reads_the_whole_number_from_the_title_where_the_shim_has_only_a_part(self):
        for title, number in (("Sonata in A major, Wq. 55 no. 4, H. 186", ("Wq", "55", "4")), ("Ouverture, TWV 55:g10", ("TWV", "55:g10", "")),
                              ("Ouverture, TWV 55:Es2", ("TWV", "55:Es2", "")), ("Hornpipe, ZT 681", ("Z", "T681", "")), ("Trio, CFF 124", ("CFF", "124", "")),
                              ("Suite, RCT 2", ("RCT", "2", "")), ("Symphony in D major, Wq 165.2", ("Wq", "165", "2")),
                              ("Sonata, Wq. 56, no. 2", ("Wq", "56", "2")), ("Sonata, Wq. 56 No. 2", ("Wq", "56", "2")), ("March, Wq. 185 no.1", ("Wq", "185", "1")),
                              ("Sonata, Wq. 56/2a", ("Wq", "56", "2a")), ("Ouverture, TWV 55 C6", ("TWV", "55:C6", "")), ("Quixotte, TWV 55G10", ("TWV", "55:G10", "")),
                              ("Ouverture, TWV 55:fis1", ("TWV", "55:fis1", "")), ("Sonata, Wq. 117/12a", ("Wq", "117", "12a")), ("Sonata, Wq. 117, No. 12a", ("Wq", "117", "12a"))):
            codes = [{"number": f"{c.prefix} {c.number}"} for c in worktitles.parse(title).codes]
            work = {"name": title, "numbers": codes}
            self.assertEqual({n for n in work_numbers(work) if n[0] == number[0]}, {number}, title)
        self.assertEqual(work_numbers({"name": "Concerti grossi, HWV 312–317"}), set())
        for more in ({}, {"catalogue": "HWV 331/316"}):  # as the shim reads it
            self.assertEqual(work_numbers({"name": "Concerto in F major, HWV 331/316", **more}), {("HWV", "331", ""), ("HWV", "316", "")})


class ChooseTest(unittest.TestCase):
    def test_takes_what_most_sources_have(self):
        wrong, right, same = opening("gabcde", "a"), opening("cdefga", "b", 2), opening("cdefga", "c", 1)
        self.assertEqual(choose([wrong, right, same]), (same, 2))

    def test_takes_none_if_two_disagree_in_key(self):
        self.assertIsNone(choose([opening("gabcde", "a", signature="xF c"), opening("cdefga", "b", signature="bB 3/4")]))
        self.assertIsNone(choose([opening("gab")]))

    def test_takes_none_if_two_have_other_music_in_the_same_voice(self):
        one, other = opening("gggggggfaa", "a", voice="vl 1"), opening("cdefgacdef", "b", voice="Vl. 1")
        self.assertIsNone(choose([one, other]))
        other.voice = "pf"
        self.assertEqual(choose([one, other]), (one, 1))  # a singer and the piano
        spelled = opening("ggggggfaab", "b", voice="vl 1")
        self.assertEqual(choose([one, opening("gfggggfaab", "b", voice="vl 1")]), (one, 1))
        self.assertEqual(choose([one, spelled]), (one, 2))

    def test_finds_a_tune_among_chords(self):
        self.assertTrue(alike(opening("cegdfbecg"), opening("cdefgh"[:3] + "cg")))
        self.assertFalse(alike(opening("gfedcb"), opening("cdefga")))


class RismTest(unittest.TestCase):
    PIECE = {"mbid": "p", "name": "Partita, BWV 7", "key": "G minor"}

    def found(self, movements, *records, piece=None, numbers={("BWV", "7", "")}):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "records.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in records), "utf8")
            database = rism.Rism(path)
        return [(mbid, o.notation.split("@data:")[1]) for mbid, o in
                database.openings([BACH], piece or self.PIECE, numbers, movements)]

    def test_a_source_with_the_same_opus_but_another_number_is_of_another_piece(self):
        entry = ("1", "1", "", "g", "'A")
        for number, found in (("8", []), ("7/2", [("p", "'A")]), ("deest", [("p", "'A")])):
            record = source(number, entry, **{"383": [{"b": "op. 21/1"}]})
            self.assertEqual(self.found([], record, numbers={("BWV", "7", ""), ("op", "21", "1")}), found, number)
        first = {"mbid": "1", "name": "I. Allegro", "part": "Allegro", "number": 1, "key": "G minor"}
        entries = ("1", "1", "Allegro", "g", "'A"), ("1", "2", "", "d", "'B")
        for number, found in (("8", []), ("7", ["'A"])):  # nor if one of them has all of op. 21
            whole, part = (source(number, *entries, **{"383": [{"b": opus}]}) for opus in ("op. 21", "op. 21/1"))
            self.assertEqual([x for _, x in self.found([], whole, numbers={("BWV", "7", "2"), ("op", "21", "1")})], found, number)
            self.assertEqual({x for _, x in self.found([first], part, numbers={("BWV", "7", "2"), ("op", "21", "")})}, set(found), number)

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

    def test_goes_by_the_numbers_that_a_source_gives_its_movements(self):
        movements = [{"mbid": str(i), "name": name, "part": name, "number": i, "key": key} for i, (name, key) in enumerate(
            [("Allegro", "G minor"), ("Largo", "D minor"), ("Allegro", "G minor")], 1)]
        last = source("7", ("1", "3", "Allegro", "g", "'C"))
        self.assertEqual(self.found(movements, last), [("3", "'C")])
        self.assertEqual(self.found([], last), [])
        self.assertEqual(self.found(movements, source("7", ("1", "1", "", "d", "'B"))), [])  # not the beginning in this key

    def test_an_excerpt_does_not_say_which_allegro_it_has(self):
        movements = [{"mbid": str(i), "name": name, "part": name, "number": i} for i, name in enumerate(["Allegro", "Largo", "Allegro"], 1)]
        excerpt = {"240": [{"a": "Partitas", "k": "Excerpts"}]}
        allegro, largo = ("1", "1", "Allegro", "g", "'C"), ("1", "2", "Largo", "d", "'B")
        self.assertEqual(self.found(movements, source("7", allegro, largo, **excerpt)), [("2", "'B")])
        self.assertEqual(len(self.found(movements, source("7", allegro, largo, ("1", "3", "Allegro", "g", "'D"), **excerpt))), 3)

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

    def test_takes_a_voice_that_has_the_signature_of_its_key(self):
        record = source("7", ("1", "1", "", "D", "'A"), ("1", "1", "", "D", "'B"))
        record["031"][1]["n"] = "xFC"  # the trumpet in D has none
        self.assertEqual(self.found([], record, piece={"mbid": "p", "name": "Chorus"}), [("p", "'B")])

    def test_a_source_of_the_whole_or_of_one_movement_is_as_strict(self):
        excerpt = {"240": [{"a": "Partitas", "k": "Excerpts"}]}
        entries = ("1", "1", "", "g", "'A"), ("1", "2", "", "g", "'B")
        first = {"mbid": "p", "name": "No. 1", "key": "G minor"}
        for more, found in ({}, [("p", "'A")]), (excerpt, []):  # of BWV 7 as a whole, for BWV 7/1
            self.assertEqual(self.found([], source("7", *entries, **more), piece=first, numbers={("BWV", "7", "1")}), found)
        movements = [{"mbid": "1", "name": "I. Allegro", "part": "Allegro", "number": 1}]
        one = source("7/1", ("1", "2", "Largo", "d", "'B"), ("1", "1", "Allegro", "d", "'A"))
        self.assertEqual(self.found(movements, one), [("1", "'A")])  # the piece is in G minor
        alone = source("7/1", ("1", "1", "Allegro", "g", "'A"), **excerpt)  # all of 7/1, and an excerpt of 7
        self.assertEqual(self.found(movements, alone), [("1", "'A"), ("p", "'A")])

    def test_does_not_take_a_voice_in_another_key_than_the_one_it_went_by(self):
        record = source("7", ("1", "1", "", "g", "'A"), ("1", "1", "", "d", "'B"))
        record["031"][0]["n"] = ""
        self.assertEqual(self.found([], record), [])

    def test_an_instrument_that_waits_does_not_have_the_opening_but_a_singer_may(self):
        record = source("7", ("1", "1", "", "g", "=40/'A"), ("1", "1", "", "g", "'B"))
        self.assertEqual(self.found([], record), [("p", "'B")])
        record["031"].pop()
        self.assertEqual(self.found([], record), [])
        record["031"][0]["t"] = "Auf dem Kirchhofe"
        self.assertEqual(self.found([], record), [("p", "=40/'A")])
        self.assertEqual(self.found([], source("7", ("1", "1", "", "g", "=1/'A"))), [("p", "=1/'A")])

    def test_the_fast_part_is_not_the_opening_of_a_movement_with_a_slow_introduction(self):
        movements = [{"mbid": "1", "name": "I. Adagio - Allegro", "part": "Adagio - Allegro", "number": 1}, {"mbid": "2", "name": "II. Largo", "part": "Largo", "number": 2}]
        slow, fast = (source("7", ("1", "1", tempo, "g", notes), ("1", "2", "Largo", "d", "'B")) for tempo, notes in (("Adagio", "'A"), ("Allegro", "'C")))
        self.assertEqual(set(self.found(movements, slow)), {("1", "'A"), ("p", "'A"), ("2", "'B")})
        self.assertEqual(self.found(movements, fast), [("2", "'B")])
        later = [*movements, {"mbid": "3", "name": "III. Allegro", "part": "Allegro", "number": 3}]
        for incipits in ([("1", "1", "Allegro", "g", "'C")], [("1", "1", "Allegro", "g", "'C"), ("1", "2", "Largo", "d", "'B")]):
            found = self.found(later, source("7", *incipits, **{"240": [{"a": "Partitas", "k": "Excerpts"}]}))
            self.assertNotIn("'C", [notes for _, notes in found])  # nor is it the opening of the other Allegro
        parted = source("7", ("1", "1", "Adagio", "g", "'A"), ("1", "2", "Allegro", "g", "'C"))  # two openings of one movement
        self.assertEqual(set(self.found([movements[0], later[1], later[2]], parted)), {("1", "'A"), ("p", "'A")})
        two = [{"mbid": str(i), "name": name, "part": name, "number": i} for i, name in enumerate(["Adagio cantabile - Allegro ma non troppo", "Allegro vivace"], 1)]
        for tempo, notes in (("Allegro ma non troppo", {"'A"}), ("Allegro vivace", {"'A", "'C"})):  # as many as we have, but not the same ones
            both = source("7", ("1", "1", "Adagio cantabile", "g", "'A"), ("1", "2", tempo, "g", "'C"))
            self.assertEqual({found for _, found in self.found(two, both)}, notes)
        two[1] |= {"name": "Arioso", "part": "Arioso"}
        self.assertEqual({found for _, found in self.found(two, both)}, {"'A"})
        alone = {"mbid": "p", "name": "Partita, BWV 7/2: Adagio - Allegro", "key": "G minor"}
        group = source("7", ("1", "1", "", "g", "'A"), ("1", "2", "Allegro", "g", "'C"))
        self.assertEqual(self.found([], group, piece=alone, numbers={("BWV", "7", "2")}), [])
        self.assertEqual(self.found([], source("7", ("1", "1", "Allegro", "g", "'C")), piece=alone), [])
        self.assertEqual(self.found([], group, numbers={("BWV", "7", "2a")}), [])  # which one that is nobody knows
        finale = [{"mbid": "1", "name": "I. Finale: Lento - Presto", "part": "Finale: Lento - Presto", "number": 1}]
        self.assertEqual(self.found(finale, source("7", ("1", "1", "Finale. Presto", "g", "'C"))), [])

    def test_a_line_by_hand_may_have_any_signature(self):  # Bach has canons with the flats at each note
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "records.jsonl"
            path.write_text(json.dumps(source("7", ("1", "1", "", "g", "'A"), ("1", "3", "", "D", "'B"))), "utf8")
            database = rism.Rism(path)
        self.assertTrue(database.at("s1", 3).notation.endswith("'B"))
        self.assertIsNone(database.at("s1", 2))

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

    def test_a_clef_within_the_bar_is_not_there_from_its_start(self):
        whole = ET.fromstring(score(self.BARS))
        whole.find("part").findall("measure")[3].insert(3, ET.fromstring("<attributes><clef><sign>F</sign></clef></attributes>"))
        bar = ET.fromstring(scores.cut(ET.tostring(whole, encoding="unicode"), 4)).find(".//measure")
        self.assertEqual([c.text for c in bar.findall("attributes/clef/sign")], ["G", "F"])

    def test_writes_the_treble_clef_that_a_file_leaves_out(self):
        text = score(self.BARS).replace("<clef><sign>G</sign></clef>", "")
        self.assertEqual(ET.fromstring(scores.cut(text, 4)).findtext(".//measure/attributes/clef/sign"), "G")

    def test_reads_the_license_of_a_lilypond_file(self):
        for said, license_ in (('license = "CC-BY-SA-4.0"', "CC BY-SA 4.0"), ('copyright = "Public Domain"', "public domain"),
                               ('mutopialicense = "Public Domain"\n copyright = \\markup { "Typeset" }', "public domain"),
                               ('license = "Creative Commons Attribution-ShareAlike 3.0"\n copyright = "(c) me"', "CC BY-SA 3.0"),
                               ('% license = "Public Domain"\n %{ license = "CC0" %}\n license="CC0-1.0"', "CC0 1.0")):
            self.assertEqual(scores._license(f"\\header {{\n {said}\n}}"), license_)
        for said in ("", 'license = "CC BY 4.0 / CC BY-SA 3.0"', 'license = "CC0-2.0"',
                     'license = \\markup { "All rights reserved" }\n copyright = "Public Domain"', 'license = "CC-BY-NC-4.0"', 'license = "CC0-1.0"\n license = "CC-BY-SA-4.0"', '% license = "CC0-1.0"'):
            with self.assertRaises(ValueError, msg=said):
                scores._license(said)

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


    def test_openings_made_by_hand_have_a_source_and_are_all_in_the_table(self):
        named = {r.file for r in scores.rows() if r.source == "hand"}
        self.assertEqual(named, {f.stem for f in (scores.HERE / "hand").iterdir()})
        library = scores.Scores(scores.Tools(Path(), Path(), Path(), Path()))
        for name in named:
            text, url, license_ = library.load("hand", name)
            self.assertRegex(url, r"^https://archive\.org/details/[\w.-]+$", name)
            self.assertEqual((license_, ET.fromstring(text).find(".//pitch") is not None), ("CC0 1.0", True), name)


class LilyPondTest(unittest.TestCase):
    def bars(self, notes, fifths=0, beats=4, unit=4, pickup=0):
        """notes: (name, log of the length, sharps, tied, moment in units)"""
        def line(kind, at, *more, grace=0):
            at = Fraction(at, unit)
            return [kind, "1", "2", "3", "1", str((at - Fraction(pickup, unit)) % Fraction(beats, unit) if at >= Fraction(pickup, unit)
                                                   else at - Fraction(pickup, unit)), str(at), str(grace), *map(str, more)]
        events = [line("staff", 0, "Score", 0), line("signs", 0, "clefs.G", -2, 0, fifths, beats, unit)]
        for name, log, sharps, tied, at in notes:
            events.append(line("note", at, log, 0, 1, "cdefgab".index(name), Fraction(sharps, 2), 0))
            if tied:
                events.append(line("tie", at))
        return ET.fromstring(lilypond.musicxml(events, 8)).findall(".//measure")

    def test_writes_the_sign_in_front_of_a_note_where_it_is_needed(self):
        names = [("f", 1), ("f", 0), ("f", 0), ("c", 0), ("c", 1), ("c", 1), ("f", 1), ("b", -1)]
        bars = self.bars([(name, 2, sharps, False, i) for i, (name, sharps) in enumerate(names)], fifths=1)
        self.assertEqual([[n.findtext("accidental") for n in bar.iter("note")] for bar in bars],
                         [[None, "natural", None, None], ["sharp", None, None, "flat"]])

    def test_a_note_held_over_the_bar_line_has_no_second_sign(self):
        bars = self.bars([("f", 0, 1, True, 0), ("f", 1, 1, False, 4), ("f", 1, 1, False, 6)])
        self.assertEqual([n.findtext("accidental") for bar in bars for n in bar.iter("note")], ["sharp", None, "sharp"])

    def test_beams_by_the_beat_of_the_meter(self):
        for beats, unit, pickup, groups in ((6, 8, 0, [3, 3]), (3, 4, 0, [2, 2, 2]), (6, 4, 0, [2] * 6), (3, 8, 0, [3]), (6, 8, 2, [2, 3, 3])):
            count = (beats * 8 // unit) + pickup
            bars = self.bars([("c", 3, 0, False, Fraction(i * unit, 8)) for i in range(count)], beats=beats, unit=unit, pickup=pickup)
            kinds = [n.findtext("beam") for bar in bars for n in bar.iter("note")]
            self.assertEqual("".join({"begin": "(", "continue": "-", "end": ")"}[k] for k in kinds),
                             "".join("(" + "-" * (n - 2) + ")" for n in groups), (beats, unit))


class ProgramTest(unittest.TestCase):
    def test_a_file_that_lilypond_stops_at_is_not_used(self):
        run = subprocess.run

        def fake(command, **how):
            (Path(how["cwd"]) / "events.txt").write_text("note\tc", "utf8")
            self.assertTrue(Path(command[0]).is_absolute())  # as it runs in another folder
            return run([sys.executable, "-c", f"raise SystemExit({int(any(Path(c).stem == fails for c in command))})"], **how)
        with tempfile.TemporaryDirectory() as folder, mock.patch("lilypond.subprocess.run", fake):
            file = Path(folder) / "a.ly"
            file.write_text("\\version \"2.18.0\" { c'", "utf8")
            fails = "neither"
            self.assertEqual(lilypond.read(Path("lilypond"), file), [["note", "c"]])
            for fails in ("lilypond", "convert-ly"):
                with self.assertRaises(subprocess.CalledProcessError, msg=fails):
                    lilypond.read(Path("lilypond"), file)

    def test_finds_verovio_in_a_relative_folder(self):
        with mock.patch("common.subprocess.Popen", side_effect=OSError) as popen, self.assertRaises(OSError):
            verovio(Path("work"), "pae", ["x"])
        self.assertTrue(Path(popen.call_args[0][0][1]).is_absolute() and popen.call_args[1]["cwd"].is_absolute())


class CollectTest(unittest.TestCase):
    def test_gives_up_on_a_catalogue_that_keeps_failing(self):
        answers = [{"works": {"@attr": {"status": status}}} for status in ("working", "failed", "failed")] * 20
        with tempfile.TemporaryDirectory() as folder, mock.patch("collect._json", side_effect=answers) as asked, \
                mock.patch("collect.time.sleep"), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            collect.catalogue("http://shim", "c", Path(folder))
        self.assertEqual(asked.call_count, 15)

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
            entry("third", variantof="second"), entry("second", variantof="mass"), entry("Cadenza for it", variantof="mass"), entry("not it", variantof="mass"),
            entry("sequence", kind="movement", parent="third", numeral="III", part="Sequenz", variantof="lost"),
            entry("third dies", kind="movement", parent="sequence", part="a. Dies irae"),
            entry("third jesu", kind="movement", parent="sequence", part="b. Recordare Jesu pie irae")]})
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            path = Path(folder) / "incipits.db"
            collect.write(path, [works], {"mass": opening("c"), "kyrie": opening("d"), "dies": opening("e")}, {"not it"})
            file = Incipits(path)
            found = {i["mbid"]: (i["status"], i.get("of")) for i in file.of_works([w["mbid"] for w in works.all] + ["new"])["incipits"]}
            self.assertEqual([i["mbid"] for i in file.of_composer("c", 1)["incipits"]], ["mass", "kyrie", "dies", "other", "other kyrie", "third", "second", "third dies"])
        self.assertEqual(found, {"mass": ("ok", None), "kyrie": ("ok", None), "dies": ("ok", None), "other": ("ok", "mass"),
                                 "other kyrie": ("ok", "kyrie"), "other end": ("none", None), "alone": ("none", None), "new": ("unknown", None),
                                 "third": ("ok", "mass"), "second": ("ok", "mass"), "Cadenza for it": ("none", None), "not it": ("none", None), "sequence": ("none", None),
                                 "third dies": ("ok", "dies"), "third jesu": ("none", None)})

    def test_a_work_of_two_composers_has_its_opening_in_any_order(self):
        def composer(name, **more):
            return collect.Works({"composer": {"mbid": name, "name": name}, "work": [*([{"mbid": "songs", "kind": "piece", "name": "songs"}] if more else []),
                                                                                      {"mbid": "both", "kind": "piece", "name": "both", **more}]})
        two = [composer("Schubert"), composer("Schumann", variantof="songs")]
        for order in (two, two[::-1]):
            with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
                collect.write(path := Path(folder) / "incipits.db", order, {"songs": opening("c")})
                found = Incipits(path).of_composer("Schumann", 1)["incipits"]
            self.assertEqual([(i["mbid"], i.get("of")) for i in found], [("songs", None), ("both", "songs")])


if __name__ == "__main__":
    unittest.main()
