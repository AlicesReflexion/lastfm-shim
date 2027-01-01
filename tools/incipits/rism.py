"""Opening bars from RISM's catalogue of musical sources (https://rism.info, CC BY 3.0)."""

from __future__ import annotations

from collections import Counter, defaultdict
import gzip
import html
import json
from pathlib import Path
import re
from typing import Any, Iterator
import unicodedata

from common import Number, Opening, catalogue, opus, tempos, without_introduction, words

LICENSE = "CC BY 3.0"
# RISM's short names of catalogues, and what MusicBrainz writes before the number. "" has opus numbers.
CATALOGUES = {"KV": "K", "KV 2024": "K", "BWV": "BWV", "BWV-3": "BWV", "D-2": "D", "MWV": "MWV", "RV": "RV", "RV-2": "RV",
              "BurD": "B", "SeaL": "S", "SearleL 1966": "S", "WN": "WN", "ChomTurC": "C", "Hob": "Hob", "Wq": "Wq", "HelB": "H",
              "HWV": "HWV", "TWV": "TWV", "TVWV": "TWV", "KirS": "K", "ZimP": "Z", "LWV": "LWV", "RCT": "RCT", "J": "J",
              "FWV": "FWV", "CFF": "CFF", "WAB": "WAB", "TrV": "TrV", "ČW": "ČW", "HolBe-1": "H", "HolBe-2": "H", "HanS": "H", "DouT": "D",
              **{same: same for same in ("MH", "ZWV", "SWV", "BuxWV", "SV", "QV", "FbWV", "WWV", "VWV", "BR-WFB", "BR-JCFB")},
              "SWVklein": "SWV", "KnaA": "WKO", "PerP": "P", "PayP": "P", "GerB": "G", "RobP": "R", "FTCO": "F", "Fk": "F", "WarB": "W",
              "C": "Ch", "ChaB": "C", "HitC": "H", "HopF": "H", "SchPu": "SC", "HelH": "H-U", "KinBu": "BV", "WotG": "Wq",
              **dict.fromkeys(("LvBWV", "KinB", "McCS", "McCB", "MarC", "CarBo", "FeiB", "FogGr", "KochS", "KobC", "BreM", "TysC", "ZimH",
                               "GötS", "DunL", "GiaA", "TalAl", "WeiS", "SteRe"), "")}
# Autographs first, then what was printed, then copies.
RANKS = {"Autograph manuscript": 0, "Partial autograph": 1, "Possible autograph manuscript": 1, "Print": 1, "Manuscript copy": 2}
# Instruments and voices that have the tune when there are several.
LEADING = re.compile(r"^(?:vl(?: (?:1|princ|solo|picc).*)?|fl(?: 1)?|ob(?: 1)?|cl(?: 1)?|v(?: 1)?|s(?: \(?solo\)?)?|pf(?: 1| rh)?|cemb(?: 1)?"
                     r"|clavichord|clav|org|keyb|vlc(?: solo| 1)?|lute|guit|glass.*|vla solo|vla princ|1|)$", re.IGNORECASE)

_RECORD = re.compile(r'<datafield tag="(\d+)"[^>]*>(.*?)</datafield>', re.DOTALL)
_SUBFIELD = re.compile(r'<subfield code="(.)">(.*?)</subfield>', re.DOTALL)
_COMPOSER = re.compile(r'<datafield tag="100".*?</datafield>', re.DOTALL)
_PERSON = re.compile(r"people/\d+")
_FIELDS = {"031", "240", "383", "593", "690"}


def extract(export: Path, people: set[str], out: Path) -> int:
    """Keep what is needed of the sources with incipits by these people. The export is 10 GB unpacked."""
    kept = 0
    with gzip.open(export, "rt", encoding="utf8", newline="\n") as file, open(out, "w", encoding="utf8") as sink:
        rest = ""
        while chunk := file.read(1 << 24):
            records = (rest + chunk).split("</record>")
            rest = records.pop()
            for record in records:
                if 'tag="031"' not in record or not (who := _COMPOSER.search(record)):
                    continue
                person = _PERSON.search(who[0])
                if not person or person[0] not in people:
                    continue
                fields: dict[str, list[dict[str, str]]] = {}
                for tag, body in _RECORD.findall(record):
                    if tag in _FIELDS:
                        fields.setdefault(tag, []).append({k: html.unescape(v) for k, v in reversed(_SUBFIELD.findall(body))})
                number = re.search(r'tag="001">([^<]+)', record)
                sink.write(json.dumps({"id": number[1], "by": person[0], **fields}, ensure_ascii=False) + "\n")
                kept += 1
    return kept


def key(text: str | None) -> str:
    """"E|b" is E-flat major, "c|x" C-sharp minor."""
    m = re.fullmatch(r"([A-Ga-g])(?:\|?([bx]))?", (text or "").strip())
    if not m:
        return ""
    return m[1].upper() + {"b": "-flat", "x": "-sharp"}.get(m[2], "") + (" major" if m[1].isupper() else " minor")


_FIFTHS = ["F", "C", "G", "D", "A", "E", "B"]


def clashes(signature: str, in_key: str) -> bool:
    """Whether a key signature can't be that of "C minor": left out by the cataloguer, or of a transposed copy.

    Until about 1750 one flat or sharp fewer than today is common.
    """
    m = re.fullmatch(r"([A-G])(-flat|-sharp)? (major|minor)", in_key)
    if not m:
        return False
    fifths = _FIFTHS.index(m[1]) - 1 + 7 * {"-flat": -1, "-sharp": 1}.get(m[2], 0) - 3 * (m[3] == "minor")
    there = len(re.findall("[A-G]", signature)) * (-1 if "b" in signature else 1)
    return there != fifths and (abs(there) != abs(fifths) - 1 or there * fifths < 0)


class Source:
    """A manuscript or print with the openings of one piece, or of several."""

    def __init__(self, record: dict[str, Any]):
        self.id = record["id"]
        titles = record.get("240") or []
        self.arranged = any("o" in t for t in titles)
        self.excerpt = any("k" in t for t in titles)
        self.key = key(titles[0].get("r")) if titles else ""
        self.rank = min((RANKS.get(f.get("a", ""), 3) for f in record.get("593") or []), default=3)
        self.numbers: set[Number] = set()
        for field in record.get("690") or []:
            code = CATALOGUES.get(field.get("a", ""))
            # The catalogue's letter once more, "Z 55" for ZWV 55, but "MWV F 20" is in group F.
            text = re.sub(rf"^(?:{code[0]}|no\.) ?(?=\d)" if code in ("ZWV", "Z", "F", "H") else r"^no\. ?(?=\d)", "", field.get("n", ""))
            if field.get("a") == "WotG":  # "1A.30/77" is Orfeo ed Euridice, Wq. 30
                text = re.sub(r"^1A\.(\d+)(?:/\d+)?$", r"\1", text)
            number = None if code is None else catalogue(code, text) if code else opus(text)
            if number:
                self.numbers.add(number)
        for field in record.get("383") or []:
            if number := opus(field.get("b", "")):
                self.numbers.add(number)
        # By piece and movement in the order of the source; within that by voice.
        self.openings: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
        for field in record.get("031") or []:
            self.openings[field.get("a", "1"), field.get("b", "1")].append(field)

    def places(self) -> Iterator[tuple[int, list[dict[str, str]]]]:
        """(1, 2, …; the voices there). A copy of only the third movement may say that it is the third."""
        pieces, numbers = {a for a, _ in self.openings}, [b for _, b in self.openings]
        if len(pieces) == 1 and all(re.fullmatch(r"[1-9]\d*", b) for b in numbers):
            yield from sorted((int(b), voices) for (_, b), voices in self.openings.items())
        else:
            yield from enumerate(self.openings.values(), 1)


def about(voices: list[dict[str, str]]) -> dict[str, str]:
    """Tempo, text and key of an opening: the violins have the tempo, the singers the text."""
    return {k: next((v[k] for v in voices if v.get(k)), "") for k in ("d", "t", "r")}


def code(field: dict[str, str]) -> str:
    """The notation as Verovio reads it, or "" if something essential is missing."""
    if not field.get("p") or not field.get("g") or not field.get("o") or field.get("2", "pe") != "pe":
        return ""
    return f"@clef:{field['g']}\n@keysig:{field.get('n', '')}\n@timesig:{field['o']}\n@data:{field['p']}"


_WAITS = re.compile(r"\s*=(?:[2-9]|\d{2})")  # rests of several bars
_QUOTED = re.compile(r"[\"“„«‟]\s*([^\"“”„«»‟]{4,}?)\s*[\"“”»‟]")
_SINGERS = re.compile(r"\([^()]*\)")


def _plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c)).lower()


def _sung(text: str) -> list[str]:
    """The first words of a text, without the differences between spellings that are centuries apart."""
    return [w.replace("j", "i").replace("y", "i").replace("th", "t")[:4] for w in re.findall(r"[^\W\d_]+", _plain(text))][:6]


def _same_text(one: str, other: str) -> bool:
    a, b = _sung(one), _sung(other)
    n = min(len(a), len(b))
    return n > 0 and len(set(a[:n]) & set(b[:n])) >= max(min(n, 2), 0.6 * n)


def _likeness(field: dict[str, str], work: dict[str, Any], same_place: bool, same_count: bool) -> tuple[int, int, bool] | None:
    """How much speaks for an opening being this movement's: words in common, numbers in common, same place. None if it is not."""
    theirs, ours = key(field.get("r")), work.get("key") or ""
    if theirs and ours and theirs != ours:
        return None
    title, tempo, text = _SINGERS.sub("", work.get("part") or work["name"]), field.get("d", ""), field.get("t", "")
    written = f"{tempo} {text}"
    shared = len((tempos(written) | words(written)) & (tempos(title) | words(title)))
    numbers = len(set(re.findall(r"\d+", written)) & set(re.findall(r"\d+", title)))
    settled = same_place and same_count
    if quoted := _QUOTED.search(title):  # an aria: there are many of them, so the text has to say which
        if text or not settled:
            if not _same_text(quoted[1], text or tempo):
                return None
            shared += 10
    elif not shared and (tempos(tempo) and tempos(title) or not settled) or shared < 2 and same_count and not same_place:
        return None
    return shared, numbers, same_place


def _pairs(likeness: dict[tuple[int, str], tuple[int, int, bool]]) -> dict[int, str]:
    """{place in the source: movement}, each only once. None for two that are equally likely."""
    out: dict[int, str] = {}
    left = dict(likeness)
    while left:
        best = max(left.values())
        top = [pair for pair, value in left.items() if value == best]
        places, movements = Counter(p for p, _ in top), Counter(m for _, m in top)
        sure = {p: m for p, m in top if places[p] == movements[m] == 1}
        out |= sure
        gone = set(sure) | set(sure.values()) or set(places) | set(movements)
        left = {(p, m): value for (p, m), value in left.items() if p not in gone and m not in gone}
    return out


def _another(source: Source, numbers: set[Number]) -> bool:
    """Whether a catalogue has the source under another number than the piece, as two publishers may have an op. 21 each.

    Not for Chopin's C, where RISM has the numbers of collections and arrangements.
    """
    ours, theirs = ({(code, number) for code, number, _ in some if code not in ("op", "WoO", "C")} for some in (numbers, source.numbers))
    return not ours & theirs and bool({code for code, _ in ours} & {code for code, _ in theirs})


class Rism:
    def __init__(self, records: Path):
        self.by_number: dict[tuple[str, Number], list[Source]] = defaultdict(list)
        self.by_id: dict[str, Source] = {}
        with open(records, encoding="utf8") as file:
            for line in file:
                record = json.loads(line)
                source = Source(record)
                self.by_id[source.id.removeprefix("sources/")] = source
                if not source.arranged:
                    for number in source.numbers:
                        self.by_number[record["by"], number].append(source)

    def _sources(self, people: list[str], wanted: set[Number], numbers: set[Number]) -> list[Source]:
        """Those with one of the wanted numbers, for a piece that has these numbers."""
        found = {s.id: s for person in people for n in sorted(wanted) for s in self.by_number.get((person, n), ())}
        return [s for s in found.values() if not _another(s, numbers)]

    def openings(self, people: list[str], piece: dict[str, Any], numbers: set[Number],
                 movements: list[dict[str, Any]]) -> Iterator[tuple[str, Opening]]:
        """(work MBID, opening) for a piece and its movements."""
        for work, source, voices, fit in self._found(people, piece, numbers, movements):
            first = movements[0] if work is piece and movements else work
            if not without_introduction(about(voices)["d"], first.get("part") or first["name"]):
                yield from self._voices(work["mbid"], source, voices, fit)

    def _found(self, people: list[str], piece: dict[str, Any], numbers: set[Number],
               movements: list[dict[str, Any]]) -> Iterator[tuple[dict[str, Any], Source, list[dict[str, str]], int]]:
        """(piece or movement, source, voices of an opening there, how well it fits)."""
        for source in self._sources(people, numbers, numbers):
            if source.key and piece.get("key") and source.key != piece["key"]:
                continue
            places = dict(source.places())
            same_count = len(places) == len(movements)
            counted = not source.excerpt or same_count and len(places) > 1  # the movements of an excerpt are 1, 2, … whatever they are
            likeness = {(place, m["mbid"]): like for place, voices in places.items() for i, m in enumerate(movements, 1)
                        if (like := _likeness(about(voices), m, counted and place == (m.get("number") or i), counted and same_count))}
            pairs = _pairs(likeness)
            by_id = {m["mbid"]: m for m in movements}
            for place, mbid in pairs.items():
                shared, _, same_place = likeness[place, mbid]
                movement, before = by_id[mbid], by_id.get(pairs.get(place - 1, ""))
                # As many as we have are the same ones, but not if "Allegro vivace" comes after our "Andante - Allegro vivace" and before "Allegretto".
                settled = shared and same_place and same_count and likeness.get((place, pairs.get(place - 1, "")), (0,))[0] <= shared
                if before and not settled and without_introduction(about(places[place])["d"], before.get("part") or before["name"]):
                    continue  # this source has Adagio and Allegro of one movement as two
                movement_key = movement.get("key")
                fit = 1 + 3 * bool(shared) + 2 * bool(movement_key and key(about(places[place])["r"])) + (same_place and same_count)
                yield movement, source, places[place], fit
            if not source.excerpt and 1 in places:
                title = about(places[1])
                if movements:  # the piece opens with its first movement, whatever a copy of the slow one or of an aria says
                    clash = title["t"] or tempos(title["d"]) and tempos(movements[0].get("part") or "")
                    if pairs.get(1, "" if clash else movements[0]["mbid"]) != movements[0]["mbid"]:
                        continue
                theirs, ours = key(title["r"]), movements and movements[0].get("key") or piece.get("key")
                if theirs and ours and theirs != ours:
                    continue
                yield piece, source, places[1], 1 + 2 * bool(source.key and piece.get("key"))
        # "BWV 1001/2", or "op. 89,13" in a catalogue that has op. 89 as one piece; and op. 28 as a whole for its no. 4.
        for kind, number, part in sorted(numbers):
            if part.isdigit():
                for source in self._sources(people, {(kind, number, "")}, numbers):
                    for place, voices in [] if source.excerpt else source.places():
                        theirs = key(about(voices)["r"])
                        if place == int(part) and len(source.openings) > 1 and theirs and theirs == piece.get("key"):
                            yield piece, source, voices, 2
            elif not part:
                count = Counter(m.get("number") for m in movements)
                for movement in movements:
                    n = movement.get("number")
                    if n and count[n] == 1:  # an opera's scenes, arias and recitatives are all counted from 1
                        for source in self._sources(people, {(kind, number, str(n))}, numbers):
                            voices = dict(source.places()).get(1)
                            if voices and (like := _likeness(about(voices), movement, True, not _QUOTED.search(movement["name"]))):
                                theirs, ours = key(about(voices)["r"]), movement.get("key") or piece.get("key")
                                fit = 2 + 3 * bool(like[0]) + 2 * bool(movement.get("key") and theirs)
                                yield movement, source, voices, fit
                                if movement is movements[0] and not (theirs and ours and theirs != ours):
                                    yield piece, source, voices, fit

    def at(self, source_id: str, place: int) -> Opening | None:
        """What a source has at a place, 1 for its first movement."""
        source = self.by_id.get(source_id)
        voices = dict(source.places()).get(place, []) if source else []
        return next((opening for _, opening in self._voices("", source, voices, 0, by_hand=True)), None) if source else None

    @staticmethod
    def _voices(mbid: str, source: Source, voices: list[dict[str, str]], fit: int, by_hand: bool = False) -> Iterator[tuple[str, Opening]]:
        in_key = about(voices)["r"]  # that of the whole opening, by which it was found
        if not by_hand:  # a singer may come in after an introduction, but an instrument that waits doesn't have the opening
            waiting = [v for v in voices if _WAITS.match(v.get("p", ""))]
            voices = [v for v in voices if v not in waiting] + [v for v in waiting if v.get("t")]
        for voice in voices:
            if not by_hand and voice.get("r") and voice["r"] != in_key:
                continue
            if (notation := code(voice)) and (by_hand or not clashes(voice.get("n", ""), key(voice.get("r")))):
                name = voice.get("m", "")
                yield mbid, Opening(source.id, f"https://rism.online/{source.id}", LICENSE, "pae", notation, voice=name,
                                    rank=source.rank, fits=2 * fit + bool(LEADING.match(name)),
                                    signature=f"{voice.get('n', '')} {voice['o'].replace('c/', '2/2').replace('c', '4/4')}")
                return  # the first voice is the leading one in nearly all of them
