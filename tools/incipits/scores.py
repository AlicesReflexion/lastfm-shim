"""Opening bars from whole scores, where RISM has none: both hands of a piano piece, or the leading voices.

Which score is which work is in scores.tsv, checked by hand. Titles are written in so many ways that a
program would sometimes be wrong, and a wrong opening is worse than none.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import io
from pathlib import Path
import re
import subprocess
from threading import Lock
from typing import Any, Iterator
from urllib.parse import quote
import xml.etree.ElementTree as ET
import zipfile

from common import HERE, download
import lilypond

# source in scores.tsv: (repository, branch, license)
_GITHUB = {
    "openscore-quartets": ("OpenScore/StringQuartets", "main", "CC0 1.0"),
    "openscore-lieder": ("OpenScore/Lieder", "main", "CC0 1.0"),
    # Orchestral. In the files used here somebody has put the leading voices of a movement together in one staff.
    "openscore-orchestra": ("MarkGotham/Hauptstimme", "main", "CC0 1.0 (score), CC BY-SA (choice of the melody)"),
    "asap": ("fosfrancesco/asap-dataset", "master", "CC BY-NC-SA 4.0"),
    "mutopia": ("MutopiaProject/MutopiaProject", "master", ""),  # in each file
}
_DCML = "CC BY-NC-SA 4.0"
# What LilyPond files write, without hyphens and capitals. Anything else is refused, to be looked at.
_LICENSES = {"cc0 1.0": "CC0 1.0", "public domain": "public domain"}
for _version in ("4.0", "3.0", "2.5", "2.0"):
    for _name, _short in (("cc by sa", "CC BY-SA"), ("creative commons attribution sharealike", "CC BY-SA"),
                          ("cc by", "CC BY"), ("creative commons attribution", "CC BY")):
        _LICENSES[f"{_name} {_version}"] = f"{_short} {_version}"
_LINE = 10        # quarter notes: about a line
_MOST_BARS = 8


@dataclass
class Row:
    source: str
    file: str
    bar: int        # where the work begins in the file, counted from 1
    parts: str      # "1,3": only these, "" for all
    voice: str      # which those are: "violin I", or "piano arrangement"; "" for the whole score
    mbid: str
    title: str      # for people


def rows(path: Path = HERE / "scores.tsv") -> list[Row]:
    with open(path, encoding="utf8", newline="") as file:
        lines = csv.reader((line for line in file if not line.startswith("#")), delimiter="\t", quoting=csv.QUOTE_NONE)
        return [Row(source, name, int(bar or 1), parts, voice, mbid, title) for source, name, bar, parts, voice, mbid, title in lines]


@dataclass
class Tools:
    cache: Path     # downloaded and converted files
    pdmx: Path      # the unpacked .mxl files
    musescore: Path
    lilypond: Path


class Scores:
    """Files of all sources as MusicXML: {(source, file): (text, link, license)}."""

    def __init__(self, tools: Tools):
        self.tools = tools
        self._one_at_a_time = Lock()  # files that two scores need, and no crowd of requests at GitHub's or Wikipedia's door

    def _get(self, url: str) -> bytes:
        name = re.sub(r"[^\w.-]+", "_", url.split("//", 1)[1])
        if len(name) > 120:  # Windows allows 260 characters for the whole path
            name = f"{name[:80]}_{hashlib.sha256(url.encode()).hexdigest()[:16]}"
        path = self.tools.cache / name
        if not path.exists():
            with self._one_at_a_time:
                if not path.exists():
                    _save(path, download(url))
        return path.read_bytes()

    def _github(self, source: str, file: str) -> tuple[bytes, str, str]:
        repository, branch, license_ = _GITHUB[source] if source in _GITHUB else (f"DCMLab/{source.removeprefix('dcml/')}", "main", _DCML)
        path = quote(file)
        return (self._get(f"https://raw.githubusercontent.com/{repository}/{branch}/{path}"),
                f"https://github.com/{repository}/blob/{branch}/{path}", license_)

    def load(self, source: str, file: str) -> tuple[str, str, str]:
        if source == "pdmx":  # "<name of the .mxl> <number on musescore.com>", and "pd" if that is how it is marked and not CC0
            name, number, *marked = file.split()
            return (_unpack((self.tools.pdmx / f"{name}.mxl").read_bytes()), f"https://musescore.com/score/{number}",
                    "public domain" if marked else "CC0 1.0")
        if source == "hand":  # says itself which scan it is from
            text = (HERE / "hand" / f"{file}.musicxml").read_text("utf8")
            about = ET.fromstring(text).find("identification")
            return text, about.findtext("source"), about.findtext("rights")
        if source == "wikipedia":
            return self._wikipedia(file)
        if source == "mutopia":
            return self._mutopia(file)
        body, link, license_ = self._github(source, file)
        if file.endswith(".mxl"):
            text = _unpack(body)
            if source == "openscore-orchestra":  # the names of the themes
                text = re.sub(r"<lyric\b.*?</lyric>", "", text, flags=re.DOTALL)
            return text, link, license_
        if file.endswith(".mscx"):
            return self._musescore(f"{source}/{file}", body), link, license_
        return body.decode("utf8"), link, license_

    def _musescore(self, name: str, body: bytes) -> str:
        path = self.tools.cache / "musescore" / (re.sub(r"[^\w.-]+", "_", name))
        out = path.with_suffix(".musicxml")
        if not out.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            half = out.with_suffix(".half.musicxml")
            subprocess.run([str(self.tools.musescore), "-f", "-o", str(half), str(path)], check=True, capture_output=True, timeout=180)
            half.replace(out)
        return out.read_text("utf8")

    def _mutopia(self, file: str) -> tuple[str, str, str]:
        text, link = "", self._github("mutopia", file)[1]
        folder = self.tools.cache / "mutopia" / Path(file).parent
        todo, seen = [file], set()
        while todo:  # with the files it includes
            one = todo.pop()
            if one in seen:
                continue
            seen.add(one)
            part = self._get(f"https://raw.githubusercontent.com/MutopiaProject/MutopiaProject/master/{quote(one)}")
            if not (folder / Path(one).name).exists():
                with self._one_at_a_time:
                    if not (folder / Path(one).name).exists():
                        _save(folder / Path(one).name, part)
            text += part.decode("utf8", "replace")
            todo += [str(Path(one).parent / name).replace("\\", "/") for name in
                     re.findall(r'^\s*\\include\s+"([^"]+\.i?ly)"', part.decode("utf8", "replace"), re.MULTILINE)
                     if name not in ("english.ly", "deutsch.ly", "articulate.ly", "italiano.ly", "nederlands.ly")]
        license_ = _license(text)
        events = lilypond.read(self.tools.lilypond, folder / Path(file).name)
        return lilypond.musicxml(events, _MOST_BARS), link, license_

    def _wikipedia(self, file: str) -> tuple[str, str, str]:
        """"en 1234567 3": the third score in this version of an article."""
        language, version, number = file.split()
        text = self._get(f"https://{language}.wikipedia.org/w/index.php?oldid={version}&action=raw").decode("utf8")
        code = re.findall(r"<score[^>]*>(.*?)</score>", text, re.DOTALL | re.IGNORECASE)[int(number) - 1]
        path = self.tools.cache / "wikipedia" / f"{language}_{version}_{number}" / "score.ly"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(code, "utf8")
        return (lilypond.musicxml(lilypond.read(self.tools.lilypond, path), _MOST_BARS),
                f"https://{language}.wikipedia.org/w/index.php?oldid={version}", "CC BY-SA 4.0")


def _save(path: Path, body: bytes) -> None:
    """In one step, as another thread may look for it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    half = path.with_name(f"{path.name}.half")
    half.write_bytes(body)
    half.replace(path)


def _license(lilypond_text: str) -> str:
    """What the header says. Fails if that is nothing known, or two things."""
    text = re.sub(r"%\{.*?%\}|%[^\n]*", "", lilypond_text, flags=re.DOTALL)
    said = re.findall(r'\b(?:mutopia)?license\s*=\s*("[^"]*"|\S*)', text) or re.findall(r'\bcopyright\s*=\s*("[^"]*"|\S*)', text)
    known = {_LICENSES.get(re.sub(r"[\s-]+", " ", one.strip('"')).strip().lower(), "") for one in said}
    if len(known) != 1 or "" in known:
        raise ValueError(f"license: {said}")
    return known.pop()


def _unpack(body: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(body)) as file:
        name = next(n for n in file.namelist() if n.endswith((".xml", ".musicxml")) and not n.startswith("META-INF"))
        return file.read(name).decode("utf8")


def outline(text: str) -> Iterator[dict[str, Any]]:
    """Every bar of a score that may begin a movement: to find the numbers for scores.tsv."""
    score = ET.fromstring(text)
    parts = score.findall("part")
    names = [(p.findtext("part-name") or "").strip() for p in score.iter("score-part")]
    before = None
    for i, bars in enumerate(zip(*(p.findall("measure") for p in parts)), 1):
        number = re.sub(r"\D", "", bars[0].get("number") or "")
        number = int(number) if number else None
        after = i > 1 and any(b.findtext("barline/bar-style") == "light-heavy" for b in last)
        if i == 1 or number is not None and before is not None and number < before or after:
            words = [w.text.strip() for b in bars for w in b.iter("words") if w.text and w.text.strip()]
            key, time = bars[0].find("attributes/key/fifths"), bars[0].find("attributes/time")
            yield {"bar": i, "number": number, "words": words[:3], "key": key.text if key is not None else "", "time": "/".join(t.text for t in time if t.text) if time is not None else "",
                   "playing": [f"{k}:{n}" for k, (n, b) in enumerate(zip(names, bars), 1) if b.find("note/pitch") is not None]}
        before, last = number if number is not None else before, bars


_KEEP = {"key", "time", "clef", "divisions", "transpose", "staves", "staff-details"}


def cut(text: str, first: int = 1, parts: str = "", bars: int = 0) -> str:
    """About a line from a bar on, as MusicXML with what is needed to draw it."""
    score = ET.fromstring(text)
    wanted = [int(p) for p in parts.split(",")] if parts else []
    all_parts = score.findall("part")
    chosen = [p for i, p in enumerate(all_parts, 1) if not wanted or i in wanted]
    until = first - 1 + bars if bars else _end(chosen, first)
    out = ET.Element("score-partwise", version="4.0")
    names = ET.SubElement(out, "part-list")
    for n, part in enumerate(chosen, 1):
        measures = part.findall("measure")
        here = measures[first - 1:until]
        if not any(m.find("note/pitch") is not None for m in here):
            continue
        ET.SubElement(ET.SubElement(names, "score-part", id=f"P{n}"), "part-name")
        new = ET.SubElement(out, "part", id=f"P{n}")
        for i, measure in enumerate(here):
            bar = _clean(measure, _state(measures[:first]) if not i else None)
            if not i and bar.get("implicit") == "yes" and (after := measures[first:first + 1]):
                time, before = after[0].find("attributes/time"), bar.find("attributes/time")
                if time is not None and before is not None:  # an upbeat belongs to the meter that follows
                    before[:] = list(time)
            bar.set("number", str(i + (here[0].get("implicit") != "yes")))
            new.append(bar)
    return ET.tostring(out, encoding="unicode")


def _state(measures: list[ET.Element]) -> list[ET.Element]:
    """The signs in force at the start of the last of these bars."""
    now: dict[tuple[str, str], ET.Element] = {}
    for measure in measures[:-1]:
        for attributes in measure.iter("attributes"):
            for sign in attributes:
                now[sign.tag, sign.get("number") or "1"] = sign
    for child in measures[-1]:
        if child.tag == "note":  # what follows is a change within the bar
            break
        for sign in child if child.tag == "attributes" else ():
            now[sign.tag, sign.get("number") or "1"] = sign
    if ("clef", "1") not in now:  # left out where it is the usual one
        now["clef", "1"] = ET.fromstring("<clef><sign>G</sign><line>2</line></clef>")
    order = ["divisions", "key", "time", "staves", "clef", "staff-details", "transpose"]
    return [now[k] for k in sorted(now, key=lambda k: (order.index(k[0]) if k[0] in order else 9, k[1])) if k[0] in _KEEP]


def _clean(measure: ET.Element, signs: list[ET.Element] | None) -> ET.Element:
    """Without what is for the whole page: words, signs for repeats, chord symbols, fingering."""
    new = ET.Element("measure", {k: v for k, v in measure.attrib.items() if k == "implicit"})
    if signs:
        ET.SubElement(new, "attributes").extend(signs)
    begun = False
    for child in measure:
        if child.tag == "attributes" and signs and not begun:
            continue
        begun = begun or child.tag == "note"
        words = child.tag == "direction" and any(child.find(f"direction-type/{tag}") is not None for tag in ("words", "metronome", "segno", "coda", "rehearsal"))
        if child.tag in ("note", "backup", "forward", "attributes", "direction") and not words:
            new.append(child)
            for notations in child.findall("notations"):
                for technical in notations.findall("technical"):
                    notations.remove(technical)
    return new


def _length(measure: ET.Element, divisions: Fraction) -> tuple[Fraction, Fraction]:
    """(quarter notes, divisions)."""
    at = most = Fraction(0)
    for child in measure:
        if child.tag == "attributes" and child.findtext("divisions"):
            divisions = Fraction(child.findtext("divisions"))
        elif child.tag in ("note", "backup", "forward") and child.find("chord") is None and child.find("grace") is None:
            length = Fraction(child.findtext("duration") or 0) / divisions
            at += -length if child.tag == "backup" else length
            most = max(most, at)
    return most, divisions


def _end(parts: list[ET.Element], first: int) -> int:
    """The bar after which a line is full, and something has been heard."""
    measures = parts[0].findall("measure")
    divisions, total = Fraction(1), Fraction(0)
    for i, measure in enumerate(measures, 1):
        length, divisions = _length(measure, divisions)
        if i < first:
            continue
        total += length
        heard = any(m.find("note/pitch") is not None for p in parts for m in p.findall("measure")[first - 1:i])
        if heard and i > first and (total >= _LINE or i - first + 1 >= _MOST_BARS):
            return i
    return len(measures)
