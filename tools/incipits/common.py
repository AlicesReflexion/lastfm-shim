"""What the sources of opening bars have in common: reading numbers, keys and tempos, and comparing notes."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Iterable
from urllib.error import HTTPError
from urllib.request import Request, urlopen

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent.parent))

# A number within a catalogue, without its spelling: ("op", "27", "2"), ("K", "331", "").
Number = tuple[str, str, str]

_OPUS = re.compile(r"(?:op(?:us)?\.?|oeuvre)?\s*(\d+[a-z]?)(?:\s*(?:[/,.:]|n[ro°]?\.?)\s*(?:n[ro°]\.?\s*)?(\d+))?", re.IGNORECASE)
_WOO = re.compile(r"WoO\.?\s*(\d+)(?:\s*(?:[/,.]|no\.)\s*(\d+))?", re.IGNORECASE)
_OTHER = re.compile(r"(K|BWV|D|MWV|RV|B|S|WN|TH|BB|M|L)\.?\s*((?:Anh\.?\s*)?[A-Z]{0,2}\s*\d+(?:\s?[a-z])?)(?:/(\d+))?")
# Catalogues with groups ("Hob. III:79", "TWV 55:G10"), letters or other signs before the last number ("Wq. 62 no. 1", "Wq 118,2").
_MORE = ("Hob", "HWV", "TWV", "Wq", "H", "Z", "ZT", "ZD", "ZN", "LWV", "RCT", "J", "FWV", "CFF", "WAB", "TrV", "ČW", "C",
         "MH", "ZWV", "SWV", "BuxWV", "SV", "QV", "FbWV", "WWV", "VWV", "WKO", "BR-WFB", "BR-JCFB", "P", "G", "R", "F", "W", "Ch", "SC", "H-U", "BV")
_IN_MORE = re.compile(r"((?:Anh\.?)?(?:[IVXL]+[a-z]?:|\d+:)?[A-Za-z]{0,3}\d+(?:bis|[A-Za-z])?)(?:/(\d+))?")
_CODE = re.compile(rf"({'|'.join(sorted(_MORE, key=len, reverse=True))}|BWV|MWV|RV|WN|TH|BB|[KDBSML])(?![A-Za-z])\.?\s*(.+)")

# In a title, where the shim may have read only "Wq. 65" of "Wq. 65 no. 7": code, number, and what may be a part of it.
# Not codes of one letter, which can be a key, and not "HWV 312–317".
_NAMED = re.compile(rf"(?<![\w-])({'|'.join(sorted((c for c in _MORE if len(c) > 1), key=len, reverse=True))})\.? ?"
                    r"((?:Anh\. ?)?(?:[IVXL]+[a-z]?:|\d+:|\d+ ?(?=[A-Za-z]{1,3} ?\d))?(?:[A-Za-z]{1,3} ?)?\d+(?:bis|[A-Za-z])?)"
                    r"(?:(?:[/.]|,? ?[Nn][or]\. ?)(\d\w*))?(?!\w|\s?[-–]\s?\d)")


def opus(text: str) -> Number | None:
    """"op. 27 no. 2", "27/2", "[op.27,2]", "WoO 59"."""
    text = re.sub(r"[\[\]]", "", text or "").strip()
    if m := _WOO.fullmatch(text):
        return "WoO", m[1], m[2] or ""
    if m := _OPUS.fullmatch(text):
        return "op", m[1].lower(), m[2] or ""
    return None


def catalogue(code: str, text: str) -> Number | None:
    """The number in one of the catalogues, where MusicBrainz has the same code before it."""
    if code in _MORE:
        text = re.sub(r"\s+", "", re.sub(r"(?i)(?<=\w)(?:\s*,|,?\s*\bn[or]\.)\s*(?=\d)", "/", text or ""))
        if code == "TWV":  # "55 G10"
            text = re.sub(r"^(\d+)(?=[A-Za-z]+\d)", r"\1:", text)
        if code in ("ZT", "ZD", "ZN"):  # the appendices of Purcell's
            code, text = "Z", code[1] + text
        # C. P. E. Bach's "H. 542.5" is between 542 and 543, Paisiello's operas are "R 1.1" and so on, "1.78/06" a part of one
        if code in ("H", "R", "F") and (m := re.fullmatch(r"(\d+\.\d+[a-z]?)(?:/0*(\d+))?", text)):
            return code, m[1], m[2] or ""
        m = _IN_MORE.fullmatch(re.sub(r"(?<=\d)\.(?=\d)", "/", text))
        return (code, m[1], m[2] or "") if m else None
    m = _OTHER.fullmatch(f"{code} {(text or '').strip()}")
    return (code, re.sub(r"(?<=\d)\s+", "", re.sub(r"\s+", " ", m[2])), m[3] or "") if m else None


def work_numbers(work: dict[str, Any]) -> set[Number]:
    """All numbers of an entry of composer.getWorks."""
    out: set[Number] = set()
    for text in [work.get("opus"), work.get("catalogue")] + [n["number"] for n in work.get("numbers") or []]:
        code = (text or "").split(" ")[0]
        if code == "K.":  # "K. 300i/331" has two numbers, "K. 439b/2/KV Anh 229/2" is no. 2 of something
            text = re.sub(r"(?<=\d)([a-z]?)/\d{1,2}(?![\da-z])", r"\1", text)
        for one in (text or "").split("/") if code == "K." else [text or ""]:
            one = one if one.startswith(code) else f"{code} {one}"
            m = _CODE.fullmatch(one.strip())
            if number := catalogue(m[1], m[2]) if m else opus(one):
                out.add(number)
    for code, text, part in _NAMED.findall(work.get("name") or ""):
        if whole := catalogue(code, text):
            if part and not (part.isdigit() and len(part) > 2):  # also one that can't be read, "56/2a", is not all of Wq 56
                out.discard(whole)
                out.add(catalogue(code, f"{text}/{part}") or whole[:2] + (part,))
            else:  # "HWV 331/316" has two numbers, and not a part 316
                out.discard(catalogue(code, f"{text}/{part}"))
                out |= {whole, catalogue(code, part) or whole}
    # "Wq 65" and "TWV 55" are whole groups if there is a "Wq 65 no. 7" or "TWV 55:G10" too
    return {(c, n, p) for c, n, p in out if p or not any(c == d and (n == m and q or m.startswith(f"{n}:")) for d, m, q in out)}


_MAJOR_MINOR = {True: " major", False: " minor"}
_TEMPO = re.compile(
    r"(?i)\b(adagi|alleg|andant|lent|larg|prest|vivac|moder|maest|grave|menue|minue|scher|rondo|finale|tempo|langs|schne|lebha"
    r"|mäßig|massig|bewegt|ruhig|zart|rasch|frisch|innig|kräft|krafti|gavot|bourr|sarab|gigue|giga|allem|coura|corre|prael|prelu"
    r"|präl|fug|aria|recit|choral|theme|tema|marci|march|alla|poloc|polon|sicil|canta)")


def tempos(text: str) -> set[str]:
    """The words of a movement's title that say which one it is, whatever the spelling."""
    return {m.lower() for m in _TEMPO.findall(text or "")}


_SLOW = ("adagi", "lent", "larg", "grave", "andant", "maest", "langs")
_FAST = ("alleg", "prest", "vivac", "schne", "lebha")


def without_introduction(written: str, title: str) -> bool:
    """Whether a source has only the fast part of "Adagio - Allegro"."""
    ours, theirs = ([t for m in _TEMPO.findall(text) if (t := m.lower()) in _SLOW + _FAST] for text in (title, written))
    return bool(ours and theirs) and ours[0] in _SLOW and theirs[0] in _FAST and any(t in _FAST for t in ours)


def words(text: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[^\W\d_]{4,}", (text or "").lower())}


@dataclass
class Opening:
    """The opening bars in one source."""

    source: str             # of what it is from, to tell whether two agree independently
    url: str
    license: str
    format: str             # "pae" or "mei"
    notation: str
    notes: list[str] = field(default_factory=list)  # pitch and octave, as "c4"
    bars: int = 0
    voice: str = ""
    rank: int = 0           # 0 is closest to the composer
    fits: int = 0           # how well tempo and key say that it is this movement
    signature: str = ""     # key and time signature


def start(opening: Opening) -> tuple[str, ...]:
    """What two sources of the same music have in common: the first notes, without octaves."""
    return tuple(n[0] for n in opening.notes[:6])


def alike(one: Opening, other: Opening) -> bool:
    """Whether the first notes of one are in the other in this order, maybe with chords and grace notes between."""
    def inside(few: Opening, many: Opening) -> bool:
        rest = iter(n[0] for n in many.notes[:30])
        return all(n in rest for n in start(few))
    return inside(one, other) or inside(other, one)


def _disagree(one: Opening, other: Opening) -> bool:
    """Whether two sources have other music in the same voice, and not only a few other notes."""
    def voice(opening: Opening) -> str:
        return re.split(r",| \(", opening.voice.lower().replace(".", ""))[0]
    first, second = ([n[0] for n in o.notes[:10]] for o in (one, other))
    return voice(one) == voice(other) and SequenceMatcher(None, first, second, False).ratio() < 0.6


def choose(openings: Iterable[Opening], least: int = 1) -> tuple[Opening, int] | None:
    """(the best one of the largest group that begins alike, how many sources are in it).

    Cataloguers and users make mistakes, so what most sources have is right more often
    than what the best-looking one has. Nothing if two equally large groups clearly disagree.
    """
    found = [o for o in openings if len(o.notes) >= 6]
    if not found:
        return None
    best_fit = max(o.fits for o in found)
    groups: dict[tuple[str, ...], list[Opening]] = defaultdict(list)
    for o in found:
        if o.fits == best_fit:
            groups[start(o)].append(o)
    size = {k: len({o.source for o in g}) for k, g in groups.items()}
    order = sorted(groups, key=lambda k: -size[k])
    if size[order[0]] < least:
        return None
    tied = [k for k in order if size[k] == size[order[0]]]
    if len(tied) > 1:
        # Often the singer and the piano. The same bars at least have the same key and meter.
        if len({o.signature for k in tied for o in groups[k]}) > 1:
            return None
        tied.sort(key=lambda k: min((o.rank, o.source) for o in groups[k]))
        if any(_disagree(one, other) for k in tied[1:] for one in groups[tied[0]] for other in groups[k]):
            return None
    group = groups[tied[0]]
    # Close to the composer, and about a line long.
    return min(group, key=lambda o: (not 2 <= o.bars <= 8, o.rank, abs(o.bars - 4), o.source)), size[tied[0]]


def download(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "incipit-tool/1.0"})
    for tries_left in reversed(range(6)):
        try:
            with urlopen(request, timeout=120) as answer:
                return answer.read()
        except HTTPError as exc:
            if exc.code not in (429, 503) or not tries_left:
                raise
            wait = exc.headers.get("Retry-After") or ""
            seconds = min(120, int(wait) if wait.isdigit() else 0) or 30
            print(f"{url[:80]}: {exc.code}, waiting {seconds} s", flush=True)
            time.sleep(seconds)
    raise AssertionError


def verovio(script_dir: Path, command: str, inputs: list[Any], jobs: int = 4) -> list[Any]:
    """Run verovio.mjs over a list, in a few processes at once. ``script_dir`` has node_modules/verovio."""
    script_dir = script_dir.resolve()
    parts = [inputs[i::jobs] for i in range(jobs)]
    running = []
    for part in parts:
        p = subprocess.Popen(["node", str(script_dir / "verovio.mjs"), command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             encoding="utf8", cwd=script_dir)
        running.append(p)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(jobs) as pool:
        done = list(pool.map(lambda pair: pair[0].communicate("".join(json.dumps(x) + "\n" for x in pair[1]))[0], zip(running, parts)))
    out: list[Any] = [None] * len(inputs)
    for i, text in enumerate(done):
        lines = text.splitlines()
        if len(lines) != len(parts[i]):
            raise RuntimeError(f"verovio.mjs stopped after {len(lines)} of {len(parts[i])}")
        for k, line in enumerate(lines):
            out[i + k * jobs] = json.loads(line)
    return out
