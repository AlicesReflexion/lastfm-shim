"""The opening bars of a LilyPond file as MusicXML: from Mutopia, and the scores in Wikipedia articles.

LilyPond itself reads the file, as its language is a programming language.
"""

from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from math import lcm
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any
import xml.etree.ElementTree as ET

from common import HERE

_TYPES = {-1: "breve", 0: "whole", 1: "half", 2: "quarter", 3: "eighth", 4: "16th", 5: "32nd", 6: "64th", 7: "128th"}
_CLEFS = {"clefs.G": "G", "clefs.F": "F", "clefs.C": "C"}
# A file is a program that can do anything. Nothing of this is in an honest score.
_UNSAFE = re.compile(r"(?<![\w-])(?:system\*?|open-[\w-]+|call-with-[\w-]+|with-output-to[\w-]*|delete-file|rename-file|primitive-[\w-]+"
                     r"|eval(?:-string)?|getenv|popen|use-modules|load|resolve-module|ly:gulp-file|dynamic-link|socket)(?![\w-])")
_SIGNS = {-2: "flat-flat", -1: "flat", 0: "natural", 1: "sharp", 2: "double-sharp"}
_LONG = 10  # quarter notes: enough of a piece without bar lines


def _convert(program: Path, folder: Path) -> None:
    """Most files are older than LilyPond 2.24 and have errors in it, until its convert-ly has been at them."""
    script = program.with_name("convert-ly.py")  # with its own Python in the download for Windows
    command = [program.with_name("python.exe"), script] if script.exists() else [program.with_name("convert-ly")]
    # Wikipedia's are for the version it has, and don't say which.
    files = [file.name for file in folder.iterdir() if "\\version" in file.read_text("utf8")]
    if not files:
        return
    subprocess.run([*map(str, command), "-e", *files], cwd=folder, capture_output=True, timeout=300, check=True)


def read(program: Path, source: Path) -> list[list[str]]:
    """What is in the file, as lines of events.ily."""
    program = Path(shutil.which(program) or program).absolute()  # it runs in another folder, and convert-ly is next to it
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        for file in [*source.parent.glob("*.ly"), *source.parent.glob("*.ily")]:
            text = file.read_text("utf8", "replace")
            if _UNSAFE.search(re.sub(r"%.*", "", text)):
                raise ValueError(f"{file} runs commands")
            (work / file.name).write_text(text, "utf8")
        _convert(program, work)
        shutil.copy(HERE / "events.ily", work)
        (work / "all.ly").write_text(f'\\include "events.ily"\n\\include "{source.name}"\n', "utf8")
        subprocess.run([str(program), "-dno-print-pages", "--loglevel=ERROR", "all.ly"], cwd=work, capture_output=True, timeout=300, check=True)
        return [line.split("\t") for line in (work / "events.txt").read_text("utf8").splitlines()]


class _Measure:
    def __init__(self, start: Fraction, end: Fraction, pickup: bool):
        self.start, self.end, self.pickup = start, end, pickup


def _measures(moments: set[tuple[Fraction, Fraction]], time: list[tuple[Fraction, Fraction]], bars: int) -> list[_Measure]:
    """From all (moment, position in the bar). A position below zero is a pickup, before the bar line at zero."""
    starts: dict[tuple[Fraction, bool], Fraction] = {}
    for now, position in sorted(moments):
        starts.setdefault((now - position, position < 0), now if position < 0 else now - position)
    ordered = sorted((start, line, pickup) for (line, pickup), start in starts.items())
    out: list[_Measure] = []
    for i, (start, line, pickup) in enumerate(ordered):
        length = next((t for at, t in reversed(time) if at <= start), Fraction(1))
        end = line if pickup else ordered[i + 1][0] if i + 1 < len(ordered) else max(start + length, max(moments)[0])
        out.append(_Measure(start, end, pickup))
        if sum(not m.pickup for m in out) == bars:
            break
    return out


def _quarters(log: str, dots: str, scale: str) -> Fraction:
    return Fraction(4) / 2 ** int(log) * (2 - Fraction(1, 2 ** int(dots))) * Fraction(scale) if int(log) >= 0 \
        else Fraction(8) * (2 - Fraction(1, 2 ** int(dots))) * Fraction(scale)


def musicxml(events: list[list[str]], bars: int) -> str:
    """The first score in the file, without the staves that only have rests."""
    first = next((e[1] for e in events if e[0] == "note"), None)
    events = [e for e in events if e[1] == first]
    if not events:
        return ""
    signs: dict[str, list[tuple[Fraction, list[str]]]] = defaultdict(list)
    for e in events:
        if e[0] == "signs":
            signs[e[2]].append((Fraction(e[6]), e[8:]))
    sounding = [e for e in events if e[0] in ("note", "rest")]
    some = next(iter(signs.values()))
    measures = _measures({(Fraction(e[6]), Fraction(e[5])) for e in sounding}, [(at, Fraction(int(s[4]), int(s[5]))) for at, s in some], bars)
    last = measures[-1].end
    for m in measures:  # without bar lines
        if (m.end - m.start) * 4 > _LONG * 2:
            onsets = sorted({Fraction(e[6]) for e in sounding if (Fraction(e[6]) - m.start) * 4 >= _LONG})
            last = m.end = onsets[0] if onsets else m.end
            break
    measures = [m for m in measures if m.end <= last]
    sounding = [e for e in sounding if Fraction(e[6]) < last]
    staves = [e for e in events if e[0] == "staff" and any(n[2] == e[2] and n[0] == "note" for n in sounding)]
    divisions = lcm(*(_quarters(*e[8:11]).denominator for e in sounding), *((m.end - m.start).denominator for m in measures))
    ties = {(e[3], e[6]) for e in events if e[0] == "tie"}
    parts, body = [], []
    for i, staff in enumerate(staves, 1):
        parts.append(f'<score-part id="P{i}"><part-name/></score-part>')
        own = [e for e in sounding if e[2] == staff[2]]
        body.append(f'<part id="P{i}">{_part(own, measures, signs[staff[2]], ties, divisions)}</part>')
    groups = {s[9] for s in staves if s[8] in ("PianoStaff", "GrandStaff")}
    for group in groups:
        inside = [i for i, s in enumerate(staves) if s[9] == group]
        parts[inside[0]] = '<part-group number="1" type="start"><group-symbol>brace</group-symbol><group-barline>yes</group-barline></part-group>' + parts[inside[0]]
        parts[inside[-1]] += '<part-group number="1" type="stop"/>'
    return ('<?xml version="1.0" encoding="UTF-8"?><score-partwise version="4.0"><part-list>' + "".join(parts) + "</part-list>"
            + "".join(body) + "</score-partwise>")


def _attributes(new: list[str], old: list[str] | None, divisions: int | None) -> str:
    glyph, position, transposition, fifths, beats, unit = new
    out = f"<divisions>{divisions}</divisions>" if divisions else ""
    if old is None or old[3] != fifths:
        out += f"<key><fifths>{int(Fraction(fifths))}</fifths></key>"
    if old is None or old[4:] != new[4:]:
        out += f"<time><beats>{beats}</beats><beat-type>{unit}</beat-type></time>"
    if old is None or old[:3] != new[:3]:
        octave = int(Fraction(transposition) / 7)
        out += (f"<clef><sign>{_CLEFS.get(glyph, 'G')}</sign><line>{3 + int(position) // 2}</line>"
                + (f"<clef-octave-change>{octave}</clef-octave-change>" if octave else "") + "</clef>")
    return f"<attributes>{out}</attributes>" if out else ""


def _part(events: list[list[str]], measures: list[_Measure], signs: list[tuple[Fraction, list[str]]], ties: set[tuple[str, str]],
          divisions: int) -> str:
    voices: dict[str, int] = {}
    for e in events:
        voices.setdefault(e[3], len(voices) + 1)
    out, now_signs, tied = [], None, set()
    for number, m in enumerate(measures, 0 if measures[0].pickup else 1):
        due = [s for at, s in signs if at <= m.start]
        here = _attributes(due[-1], now_signs, divisions if now_signs is None else None) if due else ""
        now_signs = due[-1] if due else now_signs
        changes = [(at, s) for at, s in signs if m.start < at < m.end]
        inside = [e for e in events if m.start <= Fraction(e[6]) < m.end]
        length = int((m.end - m.start) * 4 * divisions)
        content, written = [], False
        for voice in dict.fromkeys(e[3] for e in inside):
            if written:
                content.append(f"<backup><duration>{length}</duration></backup>")
            notes, now_signs, tied = _voice([e for e in inside if e[3] == voice], voices[voice], m, [] if written else changes, now_signs, ties,
                                            tied, divisions)
            content.append(notes)
            written = True
        if not written:
            content.append(f'<note><rest measure="yes"/><duration>{length}</duration><voice>1</voice></note>')
        out.append(f'<measure number="{number}"{" implicit=" + chr(34) + "yes" + chr(34) if m.pickup else ""}>{here}{"".join(content)}</measure>')
    return _accidentals("".join(out))


def _accidentals(part: str) -> str:
    """With the signs in front of the notes, which MusicXML wants besides the pitch."""
    root = ET.fromstring(f"<part>{part}</part>")
    fifths = 0
    for measure in root:
        at = last = 0
        notes, keys = [], [(0, fifths)]  # in the order of time: a voice comes after the others in the file
        for place, child in enumerate(measure):
            length = int(child.findtext("duration") or 0)
            if child.tag == "attributes" and child.find("key") is not None:
                fifths = int(child.findtext("key/fifths"))
                keys.append((at, fifths))
            elif child.tag in ("backup", "forward"):
                at += -length if child.tag == "backup" else length
            elif child.tag == "note":
                if child.find("chord") is None:
                    last, at = at, at + length
                if child.find("pitch") is not None:
                    notes.append((last, child.find("grace") is None, place, child))
        now, heard = None, {}
        for when, _, _, note in sorted(notes, key=lambda n: n[:3]):
            key = [k for start, k in keys if start <= when][-1]
            if key != now:
                now, heard = key, {}
            step, octave = note.findtext("pitch/step"), note.findtext("pitch/octave")
            alter = Fraction(note.findtext("pitch/alter") or 0)
            usual = ("FCGDAEB".index(step) < key) - ("BEADGCF".index(step) < -key)
            if (step, octave) not in heard and note.find("notations/tied[@type='stop']") is not None:
                continue  # held over the bar line
            if alter != heard.get((step, octave), usual) and alter in _SIGNS:
                sign = ET.Element("accidental")
                sign.text = _SIGNS[int(alter)]
                note.insert(next((i for i, c in enumerate(note) if c.tag in ("time-modification", "beam", "notations")), len(note)), sign)
            heard[step, octave] = alter
    return "".join(ET.tostring(measure, encoding="unicode") for measure in root)


def _voice(events: list[list[str]], number: int, m: _Measure, changes: list[tuple[Fraction, list[str]]], signs: list[str] | None,
           ties: set[tuple[str, str]], tied: set[tuple[str, ...]], divisions: int) -> tuple[str, list[str] | None, set[tuple[str, ...]]]:
    chords: list[list[list[str]]] = []
    for e in events:
        if chords and chords[-1][0][6:11] == e[6:11] and e[0] == "note" == chords[-1][0][0] and e[7] == "0":
            chords[-1].append(e)
        else:
            chords.append([e])
    beams, tuplets = _beams(chords, m, signs), _tuplets(chords)
    out, at = [], m.start
    for i, chord in enumerate(chords):
        now, grace = Fraction(chord[0][6]), chord[0][7] == "1"
        while changes and changes[0][0] <= now:
            _, new = changes.pop(0)
            out.append(_attributes(new, signs, None))
            signs = new
        if now > at:
            out.append(f"<forward><duration>{int((now - at) * 4 * divisions)}</duration><voice>{number}</voice></forward>")
        quarters = _quarters(*chord[0][8:11])
        for k, e in enumerate(chord):
            pitch = tuple([e[3], *e[11:14]])
            starts, stops = (e[3], e[6]) in ties and not grace, pitch in tied and not grace and e[0] == "note"
            tied.discard(pitch)
            if starts and e[0] == "note":
                tied.add(pitch)
            what = "<rest/>"
            if e[0] == "note":
                alter = Fraction(e[12]) * 2
                what = (f"<pitch><step>{'CDEFGAB'[int(e[11])]}</step>" + (f"<alter>{float(alter):g}</alter>" if alter else "")
                        + f"<octave>{int(e[13]) + 4}</octave></pitch>")
            scale = Fraction(e[10])
            notations = ("".join(f'<tied type="{kind}"/>' for kind, yes in (("stop", stops), ("start", starts and e[0] == "note")) if yes)
                         + (tuplets.get(i, "") if not k else ""))
            out.append("<note>" + ("<grace/>" if grace else "") + ("<chord/>" if k else "") + what
                       + ("" if grace else f"<duration>{int(quarters * divisions)}</duration>") + f"<voice>{number}</voice>"
                       + f"<type>{_TYPES.get(int(e[8]), '128th')}</type>" + "<dot/>" * int(e[9])
                       + (f"<time-modification><actual-notes>{scale.denominator}</actual-notes><normal-notes>{scale.numerator}</normal-notes>"
                          "</time-modification>" if scale != 1 else "")
                       + (beams.get(i, "") if not k else "") + (f"<notations>{notations}</notations>" if notations else "") + "</note>")
        at = now if grace else now + quarters / 4
    if at < m.end:
        out.append(f"<forward><duration>{int((m.end - at) * 4 * divisions)}</duration><voice>{number}</voice></forward>")
    return "".join(out), signs, tied


def _tuplets(chords: list[list[list[str]]]) -> dict[int, str]:
    """Brackets around notes with the same factor that together fill a plain length."""
    out: dict[int, str] = {}
    start, total = None, Fraction(0)
    for i, chord in enumerate(chords):
        scale = Fraction(chord[0][10])
        if scale == 1 or chord[0][7] == "1":
            continue
        if start is None:
            start, total = i, Fraction(0)
        total += _quarters(*chord[0][8:11])
        if total.denominator & (total.denominator - 1) == 0 and i > start:
            out[start] = '<tuplet type="start"/>'
            out[i] = '<tuplet type="stop"/>'
            start = None
    return out


def _beams(chords: list[list[list[str]]], m: _Measure, signs: list[str] | None) -> dict[int, str]:
    """Eighths and shorter within a beat: three eighths in 6/8, a quarter in 3/4."""
    beats, unit = (int(signs[4]), int(signs[5])) if signs else (4, 4)
    beat = Fraction(12, unit) if unit >= 8 and beats % 3 == 0 else Fraction(1)
    groups: list[list[int]] = [[]]
    before = None
    for i, chord in enumerate(chords):
        if chord[0][7] == "1":
            continue
        which = (Fraction(chord[0][6]) - (m.end if m.pickup else m.start)) * 4 // beat
        if chord[0][0] != "note" or int(chord[0][8]) < 3:
            groups.append([])
            before = None
            continue
        if which != before:
            groups.append([])
        groups[-1].append(i)
        before = which
    out: dict[int, str] = {}
    for group in groups:
        if len(group) < 2:
            continue
        levels = [int(chords[i][0][8]) - 2 for i in group]
        for k, i in enumerate(group):
            text = ""
            for level in range(1, levels[k] + 1):
                left, right = k > 0 and levels[k - 1] >= level, k + 1 < len(group) and levels[k + 1] >= level
                kind = "continue" if left and right else "begin" if right else "end" if left else "backward hook" if k else "forward hook"
                text += f'<beam number="{level}">{kind}</beam>'
            out[i] = text
    return out
