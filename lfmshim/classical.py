"""A composer's works as pieces, movements and collections.

MusicBrainz has one kind of "work" and one kind of "part" for all of these:

    collection  Nocturnes, op. 9                  several pieces published or listed together
    piece       Nocturne no. 2 in E-flat major    what one goes to hear, or plays
    movement    Symphony no. 5: II. Andante ...   part of a piece, at any depth (acts, scenes, variations)

so this module tells them apart, and the composer's own pieces from other
versions of them. It only works on what `musicbrainz.composition` kept, and
makes no requests.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import re
from typing import Any, Iterable

from .worktitles import Title, movement, named_form, opus_text, parse, tidy

COLLECTION, PIECE, MOVEMENT = "collection", "piece", "movement"
ARRANGEMENT, VERSION, ADAPTATION, DUPLICATE = "arrangement", "version", "adaptation", "duplicate"

# A work of these types is one piece, whatever its parts look like.
_WHOLE_TYPES = frozenset({"Symphony", "Concerto", "Sonata", "Opera", "Operetta", "Mass", "Cantata", "Oratorio", "Ballet",
                          "Quartet", "Suite", "Partita", "Symphonic poem", "Incidental music", "Musical", "Zarzuela",
                          "Overture", "Madrigal", "Motet", "Singspiel", "Play"})
_MOVEMENT_LINKS = frozenset({"movement", "act", "number"})

_ORIGIN_KINDS = {"arrangement": ARRANGEMENT, "orchestration": ARRANGEMENT, "other version": VERSION,
                 "revision of": VERSION, "based on": ADAPTATION}
_ARRANGED = re.compile(r"\b(?:arr|arranged|arrangements?|orch|orchestrat(?:ed|ion)|transcr|transcri(?:bed|ptions?)|"
                       r"re-?work(?:ed)?|remix|reimagined|recomposed)\b", re.IGNORECASE)
_EDITED = re.compile(r"\b(?:compl|completed|completion|recon|reconstr|reconstruct(?:ed|ion)|ed|edition|edited|revis(?:ed|ion)|"
                     r"version|translations?|fassung|catch-all)\b", re.IGNORECASE)
_STATUS = (("fragment", re.compile(r"\bfragment(?:s|ary|arisch)?\b|\bincomplete\b|\bunfinished\b", re.IGNORECASE)),
           ("sketch", re.compile(r"\bsketch(?:es)?\b|\bskizzen?\b", re.IGNORECASE)),
           ("lost", re.compile(r"\blost\b|\bverschollen\b", re.IGNORECASE)),
           ("doubtful", re.compile(r"\bdoubtful\b|\bdubious\b|\bzweifelhaft\b|\bauthenticity\b|\battribut(?:ed|ion)\b",
                                   re.IGNORECASE)),
           ("spurious", re.compile(r"\bspurious\b|\bmisattributed\b|\bunecht\b|\bnot by\b", re.IGNORECASE)))
# In the title itself the word counts only as a description: "Fragment aus dem Aeschylus" is a whole song.
_FRAGMENT = re.compile(r"\bfragments?\b(?! (?:aus|from|di|de|du|des)\b)", re.IGNORECASE)
_BRACKETS = re.compile(r"[(\[]([^()\[\]]*)[)\]]")
_ACT = re.compile(r"(?:act|akt|atto|acte|scene|szene|scena|scène|tableau|part|teil|parte|partie)\b", re.IGNORECASE)
_TEMPO = re.compile(r"\b(?:allegr\w*|andant\w*|adagi\w*|largh?\w*|lento|presto|vivace|moderato|grave|tempo|movement|satz|"
                    r"untitled|unknown|theme|thema|piece|stück|pièce|etc)\b", re.IGNORECASE)
_KEYED = re.compile(r"^((?!op)[^\W\d_]+)(\d.*)$")
_PLAIN = re.compile(r"(?:^|[/ ])(\d+)$")
_PREFIXED = re.compile(r"^([^\W\d_]+\.?)\s*(?=\S)")
_OPUS_NUMBER = re.compile(r"^op(?:us|p)?\b", re.IGNORECASE)
_QUOTED = re.compile("[\"“”„«»‟]\\s?([^\"“”„«»‟]+?)\\s?[\"“”«»‟]")


def year(date: str | None) -> int:
    """The year of "1839-04", 0 if there is none."""
    m = re.match(r"-?(\d{4})\b", date or "")
    return int(m.group(1)) if m else 0


def _number_key(text: str) -> str:
    """One spelling for "K. 626", "KV 626" and "k626"."""
    key = re.sub(r"(?<=\d)[.,]\s?(?=\d)", "/", text.casefold())  # "BWV 1080,1", "BWV 1080.1"
    key = re.sub(r"[\s.,]+", "", key)
    return re.sub(r"^kv(?=\d|anh)", "k", key)


def _unlettered(catalogue: str, number: str) -> str:
    """"243" for "BWV 243a", an earlier version. Köchel's and Deutsch's letters are for works found later."""
    return number if catalogue in ("k", "d") else number.rstrip("abcdefgh")


def _natural(text: str) -> list[Any]:
    return [(0, int(t), "") if t.isdecimal() else (1, 0, t) for t in re.findall(r"\d+|[^\W\d_]+", text.casefold())]


def _title_key(text: str) -> str:
    return " ".join(re.findall(r"\w+", tidy(text).casefold()))


class Works:
    """The works of one composer, or a few works around one (see `chain`)."""

    def __init__(self, composer: str, works: Iterable[dict[str, Any]], facts: dict[str, dict[str, Any]] | None = None,
                 born: int = 0, died: int = 0):
        """``facts``: what Wikidata knows, by work MBID. ``born``, ``died``: no work was composed before or after."""
        self.composer, self.facts, self.born, self.died = composer, facts or {}, born, died
        self.works: dict[str, dict[str, Any]] = {}
        listed = {w["id"]: w for w in works}
        for work in listed.values():
            if self._is_by(work, "composers") or self._is_by(work, "formerly"):
                self.works[work["id"]] = work
        # Parts without any artist of their own are only known from their parent.
        for work in list(self.works.values()):
            for part in work.get("parts") or []:
                if part["id"] not in listed:
                    known = self.works.setdefault(part["id"], {k: v for k, v in part.items() if k not in ("order", "as")})
                    if known is not work:
                        known.setdefault("parents", [])
                        if all(p["id"] != work["id"] for p in known["parents"]):
                            known["parents"].append({"id": work["id"], "title": work["title"], "order": part["order"],
                                                     "as": part["as"]})
        self.titles: dict[str, Title] = {i: parse(w["title"]) for i, w in self.works.items()}
        self._arrange_parts()
        self._read_catalogues()
        self._taken: dict[str, set[int]] | None = None
        self._years: dict[str, tuple[int, int]] = {}
        self._names: dict[str, tuple[str, list[str]]] = {}
        self.kind: dict[str, str] = {}
        self._originals = self._by_number()
        for work_id in self.works:
            if not self.parent.get(work_id):
                self._classify(work_id)
        self.origin: dict[str, tuple[str, str]] = {}  # other versions: what kind, and of which work
        self._versions: list[tuple[str, str]] = []
        for work_id in self.works:
            found = self._derived(work_id)
            if found:
                self.origin[work_id] = found
        self._group_versions()
        self._move_to_main()
        own = [w for w in self.works if not self.parent.get(w) and w not in self.origin]
        self.catalogued = 3 * sum(w in self.numbers for w in own) > len(own)  # whether most works have a number
        self.loose: set[str] = set()  # movements of something that is not clear
        self._place_strays()
        self._move_to_main()
        self._finish_origins()

    def _is_by(self, work: dict[str, Any], role: str) -> bool:
        return any(a["id"] == self.composer for a in work.get(role) or [])

    # ---- the tree ------------------------------------------------------------
    def _arrange_parts(self) -> None:
        """One parent per work, and every parent's parts in order."""
        self.parent: dict[str, str] = {}
        self.link: dict[str, dict[str, Any]] = {}
        for work_id, work in self.works.items():
            links: dict[str, dict[str, Any]] = {}
            for link in work.get("parents") or []:
                if link["id"] in self.works and link["id"] != work_id:
                    best = links.get(link["id"])
                    if best is None or best["order"] is None and link["order"] is not None:
                        links[link["id"]] = link
            # Of several parents the one that is the composer's own, and that
            # has the part as its own rather than as part of a selection.
            for link in sorted(links.values(), key=lambda link: self._parent_rank(link)):
                if not self._is_above(work_id, link["id"]):
                    self.parent[work_id], self.link[work_id] = link["id"], link
                    break
        self.parts: dict[str, list[str]] = defaultdict(list)
        for work_id, parent_id in self.parent.items():
            self.parts[parent_id].append(work_id)
        for parent_id, parts in self.parts.items():
            parts.sort(key=self._part_order)

    def _parent_rank(self, link: dict[str, Any]) -> tuple[bool, bool, bool, int]:
        parent = self.works[link["id"]]
        foreign = any(a["id"] != self.composer for a in parent.get("arrangers") or [])
        return foreign or bool(parent.get("origins")), not parent.get("catalogues"), link["as"] == "part of collection", \
            -len(parent.get("parts") or [])

    def _is_above(self, work_id: str, other: str) -> bool:
        seen = set()
        while other and other not in seen:
            if other == work_id:
                return True
            seen.add(other)
            other = self.parent.get(other, "")
        return False

    def _part_order(self, work_id: str) -> tuple[Any, ...]:
        order = self.link[work_id]["order"] if work_id in self.link else None
        number = self.titles[work_id].number or movement(self.works[work_id]["title"],
                                                         [self.works[self.parent[work_id]]["title"]])[1]
        return order is None, order or 0, not number, number, _natural(self.works[work_id]["title"])

    def ancestors(self, work_id: str) -> list[str]:
        """From the work's parent up."""
        out: list[str] = []
        while (work_id := self.parent.get(work_id, "")) and work_id not in out:
            out.append(work_id)
        return out

    def _classify(self, root: str) -> None:
        todo = [(root, "")]
        while todo:
            work_id, parent_kind = todo.pop()
            kind = MOVEMENT if parent_kind in (PIECE, MOVEMENT) else COLLECTION if self._holds_pieces(work_id) else PIECE
            self.kind[work_id] = kind
            todo.extend((part, kind) for part in self.parts.get(work_id, ()))

    def _holds_pieces(self, work_id: str) -> bool:
        """Whether the parts of a work are pieces of their own, rather than movements."""
        parts = self.parts.get(work_id)
        if not parts:
            return False
        work, title = self.works[work_id], self.titles[work_id]

        def most(test) -> bool:
            return 2 * sum(map(bool, map(test, parts))) > len(parts)

        if most(lambda p: self.link[p]["as"] in _MOVEMENT_LINKS):
            return False
        if any(self.link[p]["as"] == "part of collection" for p in parts):
            return True
        # Numbers of their own: Brandenburg Concertos (BWV 1046 to 1051), but not The Art of Fugue (BWV 1080,1 ...).
        if most(lambda p: self._own_number(p, work_id)):
            return True
        if work.get("type") in _WHOLE_TYPES or title.genre == "Variations":
            return False
        if title.several:  # "6 Klavierstücke", "Lieder"
            return True
        # Named on their own ("Étude in C major, op. 10 no. 1" in "Études, op. 10"), or made of movements themselves.
        if not title.opus_number and most(lambda p: self.titles[p].opus_number and self.titles[p].opus == title.opus):
            return True
        # Books of pieces: The Well-Tempered Clavier.
        return most(lambda p: self.works[p].get("type") in _WHOLE_TYPES and self.parts.get(p) or self._holds_pieces(p))

    # ---- catalogue numbers -----------------------------------------------------
    def _read_catalogues(self) -> None:
        """Which catalogues are of this composer's works, and each work's numbers in them."""
        count: Counter[str] = Counter()
        prefixes: dict[str, Counter[str]] = defaultdict(Counter)
        for work in self.works.values():
            if work.get("origins") or work.get("arrangers"):
                continue  # arrangements are listed in the arranger's catalogue
            for name in {c["name"] for c in work.get("catalogues") or []}:
                count[name] += 1
            for entry in work.get("catalogues") or []:
                m = _PREFIXED.match(entry["number"])
                if m:
                    prefixes[entry["name"]][m.group(1)] += 1
        most = max(count.values(), default=0)
        self.catalogues = {name for name, n in count.items() if n * 20 >= most}
        self.coverage = most
        self.numbers: dict[str, list[dict[str, str]]] = {}
        for work_id, work in self.works.items():
            found: dict[str, dict[str, str]] = {}
            for entry in work.get("catalogues") or []:
                name, number = entry["name"], tidy(entry["number"])
                if not number or name not in self.catalogues:
                    continue
                if number[0].isdigit() and prefixes[name]:  # "626" beside "K. 626"
                    number = f"{prefixes[name].most_common(1)[0][0]} {number}"
                found.setdefault(_number_key(number), {"name": name, "number": number})
            if found:
                self.numbers[work_id] = list(found.values())

    def _own_number(self, work_id: str, parent_id: str) -> bool:
        """Whether a part is catalogued under another number than its parent ("BWV 1080,1" and "BWV 1080" are one)."""
        above = {n.split("/")[0] for n in [_number_key(n["number"]) for n in self.numbers.get(parent_id, ())]
                 + [_number_key(str(c)) for c in self.titles[parent_id].codes]}
        own = [_number_key(n["number"]) for n in self.numbers.get(work_id, ())] \
            or [_number_key(str(c)) for c in self.titles[work_id].codes]
        return any(n.split("/")[0] not in above for n in own)

    # ---- other versions ----------------------------------------------------------
    def _derived(self, work_id: str) -> tuple[str, str] | None:
        """(kind, origin MBID or "") when a work is another version of one of the composer's works."""
        work = self.works[work_id]
        others = [a for a in work.get("arrangers") or [] if a["id"] != self.composer]
        numbered = bool(self.numbers.get(work_id))
        # Made by the composer, and catalogued as a work of its own: Bach's keyboard concertos after violin concertos.
        # The first of Beethoven's quartets op. 18 is in the catalogue through its opus.
        catalogued = not others and (numbered or bool(self.numbers.get(self.parent.get(work_id, ""))))
        for origin in sorted(work.get("origins") or [], key=lambda o: list(_ORIGIN_KINDS).index(o["type"])):
            kind, source = _ORIGIN_KINDS[origin["type"]], origin["id"]
            if source not in self.works or source == work_id or self._is_above(work_id, source):
                continue
            if catalogued:
                if kind == VERSION and self._same_number(work_id, source):
                    self._versions.append((work_id, source))
                continue
            return kind, source
        if numbered:
            # With a number of its own it is a piece that someone completed, unless the original is there too.
            original = self._original_of(work_id) if others else ""
            return (ARRANGEMENT, original) if original else None
        if others or _ARRANGED.search(self._remarks(work_id)):
            return ARRANGEMENT, ""
        if len({c["id"] for c in work.get("composers") or []}) > 1:
            return ADAPTATION, ""
        return None

    def _original_of(self, work_id: str) -> str:
        """The work that all parts are arranged from, or the one without an arranger that has the same number."""
        parts = [{self.parent.get(o["id"], "") for o in self.works[p].get("origins") or [] if o["type"] == "arrangement"}
                 for p in self.parts.get(work_id, ())]
        if parts and len(common := set.intersection(*parts) - {"", work_id}) == 1:
            return common.pop()
        numbers = {name: {_unlettered(name, n) for n in found} for name, found in self._bases(work_id).items()}
        for name, found in numbers.items():
            for other in (o for n in found for o in self._originals.get((name, n), ())):
                if other != work_id and not self._is_above(work_id, other) and all(numbers[k] & n for k, n in self._bases(other).items() if k in numbers):
                    return other
        return ""

    def _by_number(self) -> dict[tuple[str, str], list[str]]:
        """Catalogued works that nobody else had a hand in, by each of their numbers."""
        out: dict[tuple[str, str], list[str]] = defaultdict(list)
        for work_id in self.numbers:
            if not self.works[work_id].get("arrangers") and not self.works[work_id].get("origins"):
                for name, numbers in self._bases(work_id).items():
                    for number in numbers:
                        out[name, number].append(work_id)
        return out

    def _remarks(self, work_id: str) -> str:
        """What is said about a work besides its name: the disambiguation, and brackets in the title."""
        work = self.works[work_id]
        note, title = work.get("note"), work["title"]
        if not note and "(" not in title and "[" not in title:
            return ""
        return " ".join([tidy(note)] + _BRACKETS.findall(tidy(title)))

    def _bases(self, work_id: str) -> dict[str, set[str]]:
        """A work's numbers by catalogue abbreviation; "1080" for both "BWV 1080" and "BWV 1080.1"."""
        out: dict[str, set[str]] = defaultdict(set)
        for key in self._number_keys(work_id):
            if m := _KEYED.match(key):
                for number in m.group(2).split("/") if m.group(1) == "k" else [m.group(2).split("/")[0]]:
                    out[m.group(1)].add(number.lstrip("k"))
        return out

    def _differ(self, a: str, b: str) -> bool:
        """Whether a catalogue has the two as different compositions."""
        first, second = self._bases(a), self._bases(b)
        return any(not numbers & second[name] for name, numbers in first.items() if name in second)

    def _same_number(self, a: str, b: str) -> bool:
        first, second = ({(name, _unlettered(name, number)) for name, numbers in self._bases(w).items() for number in numbers}
                         for w in (a, b))
        return bool(first & second)

    def _group_versions(self) -> None:
        """Of all versions of a composition that are linked with each other, one is the main one.

        The links can lead either way: to BWV 1046a, which BWV 1046 was made from, as well as to BWV 1080 from BWV 1080.1.
        """
        groups: dict[str, set[str]] = {}
        for a, b in self._versions:
            joined = groups.get(a, {a}) | groups.get(b, {b})
            groups.update(dict.fromkeys(joined, joined))
        later = {a for a, _ in self._versions}
        for group in {id(g): g for g in groups.values()}.values():
            # A movement of a mass is not a version of the single Kyrie, nor the other way round.
            for movements in (False, True):
                same = [w for w in self.works if w in group and self._is_movement(w) == movements and w not in self.origin]
                main = max(same, key=lambda w: (w in self.parent and movements, *self._main_rank(w, group), w not in later),
                           default="")
                self.origin.update((w, (VERSION, main)) for w in same if w != main)

    def _move_to_main(self) -> None:
        """A part of several versions belongs to the main one, as far as MusicBrainz links it there."""
        for work_id, old in list(self.parent.items()):
            main = self.origin.get(old, ("", ""))[1]
            links = [link for link in self.works[work_id].get("parents") or [] if link["id"] == main]
            if main and links and self.kind[main] == self.kind[old] and not self._is_above(work_id, main):
                self.parts[old].remove(work_id)
                self.parent[work_id], self.link[work_id] = main, min(links, key=lambda link: link["order"] is None)
                self.parts[main].append(work_id)
                self.parts[main].sort(key=self._part_order)

    def _is_movement(self, work_id: str) -> bool:
        """Also for one that is not linked to its piece: "Die Kunst der Fuge, BWV 1080: Contrapunctus a 4"."""
        return self.kind[work_id] == MOVEMENT or bool(
            self.titles[work_id].rest and work_id not in self.parent and not self.parts.get(work_id)
            and self.works[work_id].get("type") not in _WHOLE_TYPES)

    def _main_rank(self, work_id: str, versions: set[str]) -> tuple[bool, bool, bool, int]:
        """The main version is a whole one, in a collection, with the plain number, or with its parts listed."""
        written = [n["number"] for n in self.numbers.get(work_id, ())] + [str(c) for c in self.titles[work_id].codes]
        shared = {_unlettered(name, number) for other in versions if other != work_id
                  for name, numbers in self._bases(other).items() for number in numbers}
        return not self.status(work_id), self.kind.get(self.parent.get(work_id, "")) == COLLECTION, \
            any((m := _PLAIN.search(n)) and m.group(1) in shared for n in written), len(self.parts.get(work_id, ()))

    def _finish_origins(self) -> None:
        """Parts share their parent's fate, and every origin is the first one, not a version in between."""
        for work_id in list(self.origin):
            kind, source = self.origin[work_id]
            if not source:
                # Its parts may say more: 24 arranged préludes, each linked to its original.
                of_parts = {self.parent.get(self.origin[p][1], "") for p in self.parts.get(work_id, ())
                            if p in self.origin and self.origin[p][1]}
                if len(of_parts) == 1 and (source := of_parts.pop()) and source != work_id:
                    self.origin[work_id] = kind, source
        for work_id in list(self.origin):
            kind, source = self.origin[work_id]
            seen = {work_id}
            while source in self.origin and self.origin[source][1] and source not in seen:
                seen.add(source)
                source = self.origin[source][1]
            self.origin[work_id] = kind, "" if source in seen else source

    # ---- works without a place ---------------------------------------------------
    def opus(self, work_id: str) -> tuple[str, str]:
        """(opus, number in it). In a collection with an opus, the place in it is the number."""
        title = self.titles[work_id]
        parent = self.parent.get(work_id, "")
        if title.opus_number or not parent or self.kind.get(parent) != COLLECTION:
            return title.opus, title.opus_number
        above = self.titles[parent].opus
        if not above or self.titles[parent].opus_number or title.opus not in ("", above):
            return title.opus, ""
        number = movement(self.works[work_id]["title"], [self.works[parent]["title"]])[1]
        return above, str(number or self.link[work_id]["order"] or "")

    def _number_keys(self, work_id: str) -> list[str]:
        """Everything a work can be found by: its numbers in catalogues and title, and its opus."""
        opus, number = self.opus(work_id)
        keys = [_number_key(n["number"]) for n in self.numbers.get(work_id, ())]
        for code in self.titles[work_id].codes:
            full = _number_key(str(code))
            keys.append(full)
            if code.prefix == "K":  # "K. 189e/280": the same work in two editions of the catalogue
                keys.extend("k" + re.sub(r"^k", "", part) for part in full.split("/"))
        if opus:
            keys.append(f"op{opus}" + (f"no{number}" if number else ""))
        return [k for k in dict.fromkeys(keys) if "deest" not in k and k != "opposth."]

    def _bare_name(self, work_id: str) -> str:
        """A title without numbers and key, if it is a name rather than "Sonata" or "Allegro"."""
        title, parent = self.titles[work_id], self.parent.get(work_id)
        name = title.head
        if parent:
            name = movement(self.works[work_id]["title"], [self.works[parent]["title"]])[2]
        name = re.split("[,:(\\[\"“„«]|\\bop\\.", name)[0]
        words = re.findall(r"[^\W\d_]+", name.casefold())
        if title.form or title.genre or title.key or title.several or _TEMPO.search(name) or len("".join(words)) < 5:
            return ""
        return " ".join(words)

    def _place_strays(self) -> None:
        """Find where works belong that MusicBrainz lists on their own.

        Besides "Die Zauberflöte" with its acts there are unconnected works
        like "Die Zauberflöte, K. 620: Act I, Scene XV.", and second entries
        ("Études, Op. 25: No. 2 in F Minor") without any link.
        """
        self._merge_entries()
        homes: dict[str, set[str]] = defaultdict(set)
        strays = []
        for work_id in self.works:
            if self.kind[work_id] == MOVEMENT:
                continue
            if work_id in self.origin or not self._is_settled(work_id):
                strays.append(work_id)
            else:
                self._register(work_id, homes)
        # The more MusicBrainz says about a stray, the more likely it is the main entry for its name.
        for work_id in sorted(strays, key=self._weight, reverse=True):
            kind, source = self.origin.get(work_id, ("", ""))
            if source or self.kind[work_id] == MOVEMENT:
                continue
            title = self.titles[work_id]
            home = self._home(work_id, homes)
            if not home:
                if title.rest and not self.parts.get(work_id) and not self.parent.get(work_id) and any(homes.get(k) for k in self._number_keys(work_id)):
                    self.loose.add(work_id)
                elif not kind:
                    self._register(work_id, homes)
                continue
            part = self._part_named(home, work_id)
            if kind:
                self.origin[work_id] = kind, part or home
            elif part or not title.rest or title.rest == self.titles[home].rest or self.parts.get(work_id):
                note = self.works[work_id].get("note") or _EDITED.search(self._remarks(work_id))
                self.origin[work_id] = VERSION if note else DUPLICATE, part or home
            elif self.kind[home] == PIECE and not self.parent.get(work_id):
                self.parent[work_id] = home
                self.link[work_id] = {"id": home, "title": self.works[home]["title"], "order": None, "as": "title"}
                self.parts[home].append(work_id)
                self.kind[work_id] = MOVEMENT

    def _merge_entries(self) -> None:
        """Mark second entries of catalogued pieces: the same opus and number, or the same number and key."""
        groups: dict[str, list[str]] = defaultdict(list)
        for work_id in self.works:
            if self.kind[work_id] != MOVEMENT and work_id not in self.origin and self._is_settled(work_id):
                for key in set(self._number_keys(work_id)):
                    groups[key].append(work_id)
        for key, group in groups.items():
            group.sort(key=lambda w: (w in self.parent, len(self.numbers.get(w, ())), self._weight(w)), reverse=True)
            for i, second in enumerate(group):
                for first in group[:i]:
                    if first not in self.origin and second not in self.origin and self._same_piece(first, second, key):
                        self.origin[second] = VERSION if self.works[second].get("note") else DUPLICATE, first

    def _same_piece(self, a: str, b: str, shared: str) -> bool:
        if self.kind[a] != self.kind[b] or self._is_above(a, b) or self._is_above(b, a):
            return False
        if self.parent.get(a) and self.parent.get(a) == self.parent.get(b) or not self._may_be(b, a):
            return False
        numbers = [{n["name"]: _number_key(n["number"]) for n in self.numbers.get(w, ())} for w in (a, b)]
        if any(numbers[1].get(name, number) != number for name, number in numbers[0].items()):
            return False  # one catalogue has them as two
        if shared.startswith("op"):
            return "no" in shared or self.titles[a].form == self.titles[b].form
        opus = self.opus(a), self.opus(b)
        return bool(self.key(a)) and self.key(a) == self.key(b) and self.titles[a].form == self.titles[b].form \
            and (opus[0] == opus[1] or not all(o[0] for o in opus))

    def _is_settled(self, work_id: str) -> bool:
        """Catalogued, or in a collection that is."""
        return any(self.numbers.get(w) for w in [work_id] + self.ancestors(work_id))

    def _weight(self, work_id: str) -> tuple[int, ...]:
        work = self.works[work_id]
        return (work_id not in self.origin, len(self.parts.get(work_id, ())), self._dates(work_id)[0] > 0,
                len(work.get("keys") or []) + bool(work.get("type")), not work.get("note"))

    def _register(self, work_id: str, homes: dict[str, set[str]]) -> None:
        title = self.titles[work_id]
        for key in self._number_keys(work_id):
            homes[key].add(work_id)
            homes[key.split("/")[0]].add(work_id)
        if title.genre and title.number:
            homes[f"{title.genre} #{title.number}"].add(work_id)
        name = self._bare_name(work_id)
        if name:
            homes["name " + name].add(work_id)

    def _home(self, work_id: str, homes: dict[str, set[str]]) -> str:
        """The one other work that a stray's numbers or name point to, or ""."""
        title = self.titles[work_id]
        for key in self._number_keys(work_id):
            found = homes.get(key)
            if found:
                return next(iter(found)) if len(found) == 1 and self._may_be(work_id, next(iter(found))) else ""
        if title.opus_number:  # one of several that the catalogue has as one
            found = homes.get(f"op{title.opus}")
        elif title.genre and title.number:
            found = homes.get(f"{title.genre} #{title.number}")
        else:
            name = self._bare_name(work_id)
            found = homes.get("name " + name) if name else None
        return next(iter(found)) if found and len(found) == 1 and self._may_be(work_id, next(iter(found))) else ""

    def _may_be(self, work_id: str, home: str) -> bool:
        if home == work_id or self._is_above(work_id, home) or self._is_above(home, work_id):
            return False
        if self.kind[home] != COLLECTION and self._differ(work_id, home):
            return False
        dates = self._dates(work_id)[0], self._dates(home)[0]
        if all(dates) and abs(dates[0] - dates[1]) > 3:
            return False  # a second setting of the same text, say
        keys = self.key(work_id), self.key(home)
        # A movement may well name a key of its own.
        return not all(keys) or keys[0] == keys[1] or bool(self.titles[work_id].rest) or self.kind[home] == COLLECTION

    def _numbered_part(self, home: str, number: int) -> str:
        """The part with a number, or the one in that place if none of the parts say theirs."""
        above = [self.works[a]["title"] for a in [home] + self.ancestors(home)]
        places = {p: movement(self.works[p]["title"], above)[1] for p in self.parts.get(home, ())}
        if not any(places.values()):
            places = {p: self.link[p]["order"] or 0 for p in places}
        found = [p for p, place in places.items() if place == number]
        return found[0] if number and len(found) == 1 else ""

    def _part_named(self, home: str, work_id: str) -> str:
        """The part of ``home`` that a stray is another entry for, or ""."""
        title = self.titles[work_id]
        if title.opus_number.isdigit() and title.opus_number != self.titles[home].opus_number:
            return self._numbered_part(home, int(title.opus_number))
        if not title.rest:
            return ""
        _, value, name = movement(self.works[work_id]["title"], [self.works[home]["title"]])
        if name == tidy(self.works[work_id]["title"]):  # the home is named in another language
            _, value, name = movement(title.rest, [])
        part = self._numbered_part(home, value)
        if part and _ACT.match(title.rest) and not _ACT.match(self.titles[part].rest):
            part = ""  # "Act II. Finale" is not the second movement
        if part and not self.parts.get(part):  # "Akt I: Arie ..." is not the act
            return part
        wanted, quoted = _title_key(name), [_title_key(q) for q in _QUOTED.findall(name)]
        todo, found = list(self.parts.get(home, ())), []
        while todo:
            part = todo.pop(0)
            todo.extend(self.parts.get(part, ()))
            part_name, part_quoted = self._name_keys(part)
            if quoted and quoted[0] in part_quoted or wanted == part_name:
                found.append(part)
        return found[0] if len(found) == 1 else ""  # not one of two that are called "Allegro"

    def _name_keys(self, part: str) -> tuple[str, list[str]]:
        """A part's own name and what is quoted in it, for comparing."""
        if part not in self._names:
            name = movement(self.works[part]["title"], [self.works[a]["title"] for a in self.ancestors(part)])[2]
            self._names[part] = _title_key(name), [_title_key(q) for q in _QUOTED.findall(name)]
        return self._names[part]

    # ---- what is known about a work ------------------------------------------------
    def key(self, work_id: str) -> str:
        keys, written = self.works[work_id].get("keys") or [], self.titles[work_id].key
        # What a movement's title says may be the key of the whole.
        if written and (not keys or written in keys or not self.titles[work_id].rest and self.kind.get(work_id) != MOVEMENT):
            return written
        return keys[0] if len(keys) == 1 else ""

    def _dates(self, work_id: str) -> tuple[int, int]:
        """(first, last) year of composing as MusicBrainz has it, 0 where unknown."""
        if work_id not in self._years:
            self._years[work_id] = self._read_dates(work_id)
        return self._years[work_id]

    def _read_dates(self, work_id: str) -> tuple[int, int]:
        years = [(year(c.get("begin")), year(c.get("end"))) for c in self.works[work_id].get("composers") or []
                 if c["id"] == self.composer]
        begin = min((b or e for b, e in years if b or e), default=0)
        end = max((e for _, e in years), default=0)
        if not self._alive(begin) or not self._alive(end):
            return 0, 0  # the date of an edition or arrangement
        return begin, end

    def _alive(self, when: int) -> bool:
        return not when or when > self.born and (not self.died or when <= self.died)

    def dates(self, work_id: str) -> tuple[int, int, str]:
        """(first, last, where that comes from) of composing."""
        begin, end = self._dates(work_id)
        if begin:
            return begin, end, "musicbrainz"
        of_parts = [d for p in self.parts.get(work_id, ()) if p not in self.origin and (d := self._dates(p))[0]]
        if of_parts and 2 * len(of_parts) > len(self.parts[work_id]):
            return min(b for b, _ in of_parts), max(max(b, e) for b, e in of_parts), "parts"
        fact = self.facts.get(work_id) or {}
        if fact.get("begin") and self._alive(fact["begin"]):
            end = fact.get("end") or 0
            return fact["begin"], end if end > fact["begin"] and self._alive(end) else fact["begin"], "wikidata"
        parent = self.parent.get(work_id, "")
        if parent and self.kind[parent] == COLLECTION:
            begin, end = self._dates(parent)
            if begin:
                return begin, end, "collection"
        return 0, 0, ""

    def status(self, work_id: str) -> list[str]:
        work = self.works[work_id]
        remarks = self._remarks(work_id)
        found = [name for name, pattern in _STATUS if pattern.search(remarks)] if remarks else []
        if "fragment" not in found and _FRAGMENT.search(_QUOTED.sub(" ", self.titles[work_id].head)):
            found.append("fragment")
        if "spurious" not in found and not self._is_by(work, "composers") and self._is_by(work, "formerly"):
            found.append("spurious")
        return found

    def catalogue(self, work_id: str) -> str:
        """The number a work is usually called by, other than its opus: as in the title, else from a catalogue."""
        codes = self.titles[work_id].codes
        if codes:
            return str(codes[0])
        # The catalogue that has most of this composer's works comes first.
        numbers = [n["number"] for n in self.numbers.get(work_id, ()) if not _OPUS_NUMBER.match(n["number"])]
        return numbers[0] if numbers else ""

    def entry(self, work_id: str) -> dict[str, Any]:
        """Everything known about one work."""
        work, title, fact = self.works[work_id], self.titles[work_id], self.facts.get(work_id) or {}
        parent = self.parent.get(work_id, "")
        kind, source = self.kind[work_id], {}
        placed = "title" if parent and self.link[work_id]["as"] == "title" else ""
        numeral, number, part = "", title.number, ""
        if parent:
            numeral, value, part = movement(work["title"], [self.works[a]["title"] for a in self.ancestors(work_id)])
            number = value if kind == MOVEMENT else number
        if kind == COLLECTION:  # "Piano Trios nos. 1-3"
            number = 0
        genre, form, scoring = title.genre, title.form, list(title.instruments)
        key = self.key(work_id)
        nickname = title.nickname
        if kind == MOVEMENT or kind == PIECE and parent and part != tidy(work["title"]):
            # The title repeats the parent's: what it says about itself comes after that.
            own = parse(part)
            key = key if work.get("keys") else own.key
            nickname, form, scoring = own.nickname, own.form, scoring if kind == PIECE else []
            genre = "" if kind == MOVEMENT else own.genre
            if kind == PIECE and not genre:
                genre, form = named_form(part)[0], named_form(part)[1] or form
            if kind == PIECE and not scoring:
                scoring = list(self.titles[parent].instruments)
        if key:
            source["key"] = "musicbrainz"
        if not key and fact.get("key") and kind != COLLECTION:
            key, source["key"] = fact["key"], "wikidata"
        if scoring:
            source["scoring"] = "musicbrainz"
        elif fact.get("scoring"):
            scoring, source["scoring"] = list(fact["scoring"]), "wikidata"
        if work.get("type") and kind != MOVEMENT and not form:
            form = work["type"].lower()
        if form:
            source["form"] = "musicbrainz"
        elif fact.get("form"):
            form, source["form"] = fact["form"], "wikidata"
        begin, end, source["year"] = self.dates(work_id)
        opus, opus_number = self.opus(work_id)
        if opus_number and not title.opus_number:  # from the place in the collection
            above_title = self.works[parent]["title"]
            source["opus"] = "title" if movement(work["title"], [above_title])[1] else "position"
        variant, origin = self._variant(work_id)
        if kind == PIECE:
            above = self.titles[parent] if parent else None
            if above and above.several and above.genre and not genre:
                # "Mazurkas, op. 59: No. 1 in A minor", "Préludes, Livre I: Voiles": one of what the parent lists.
                genre, form = above.genre, form or above.form
            aliases = [parse(a) for a in work.get("aliases") or []]
            if not key:
                named = {a.key for a in aliases if a.key and not a.rest}
                if len(named) == 1 and len([a for a in aliases if a.key]) > 1:
                    key, source["key"] = named.pop(), "alias"
            if not nickname and work.get("type") not in ("Song", "Aria"):
                called = Counter(a.nickname for a in aliases if a.nickname)
                if called and called.most_common(1)[0][1] > 1:
                    nickname, source["nickname"] = called.most_common(1)[0][0], "alias"
            if genre and not number and (number := self._number_from(aliases, genre, opus_number)):
                source["number"] = "alias"
        status = self.status(work_id)
        # Famous composers have many stray entries ("Gute Nacht", "Toccata"), but their works are
        # catalogued. Of others MusicBrainz often knows no more than the name.
        linked = sum(self.link[p]["as"] != "title" for p in self.parts.get(work_id, ()))
        evidence = bool(self.numbers.get(work_id) or opus or title.codes or begin or fact or parent
                        or linked > 1 or not self.catalogued)
        return {
            "mbid": work_id, "name": work["title"], "note": work.get("note") or "", "english": work.get("english") or "",
            "kind": kind, "parent": parent, "position": self.parts[parent].index(work_id) + 1 if parent and not placed else 0, "placed": placed,
            "numeral": numeral, "part": part if kind == MOVEMENT or parent else "",
            "set": genre, "number": number, "key": key, "nickname": nickname,
            "opus": opus_text(opus, opus_number), "catalogue": self.catalogue(work_id),
            "numbers": [{"catalogue": n["name"], "number": n["number"]} for n in self.numbers.get(work_id, ())],
            "form": form, "type": work.get("type") or "", "scoring": scoring,
            "tempo": title.rest if kind == PIECE and not parent or part == tidy(work["title"]) else "",
            "begin": begin, "end": end or begin,
            "published": fact.get("published") or 0, "premiered": fact.get("premiered") or 0,
            "status": status, "variant": variant, "variantof": origin,
            "origins": [{"type": o["type"], "mbid": o["id"], "name": o["title"]} for o in work.get("origins") or []],
            "arrangers": self._people(work, "arrangers"), "cocomposers": self._people(work, "composers"),
            "wikidata": fact.get("id") or "", "sources": {k: v for k, v in source.items() if v},
            "listed": kind != MOVEMENT and not variant and evidence and work_id not in self.loose and (
                # Mozart's Mass in C minor is a fragment too, but one with six movements.
                not status or status == ["fragment"] and linked > 1),
        }

    def _people(self, work: dict[str, Any], role: str) -> list[dict[str, str]]:
        return [{"mbid": a["id"], "name": a["name"]} for a in work.get(role) or [] if a["id"] != self.composer]

    def _number_from(self, aliases: list[Title], genre: str, opus_number: str) -> int:
        """The number aliases give a piece, if it fills a gap between the numbers in the other titles."""
        if self._taken is None:
            self._taken = defaultdict(set)
            for work_id, title in self.titles.items():
                if title.number and self.kind[work_id] == PIECE and work_id not in self.origin:
                    self._taken[title.genre].add(title.number)
        named = {a.number for a in aliases if a.number and a.genre == genre and str(a.number) != opus_number}
        taken = self._taken[genre]
        missing = [n for n in named if n not in taken and n < max(taken, default=0)]
        return missing[0] if len(missing) == 1 else 0

    def _variant(self, work_id: str) -> tuple[str, str]:
        """(kind of version, origin): its own, else that of the work it is a part of."""
        for above in [work_id] + self.ancestors(work_id):
            if above in self.origin:
                return self.origin[above] if above == work_id else (self.origin[above][0], "")
            if self.kind[above] == PIECE and self.numbers.get(above):
                break  # a piece of its own in an earlier version of a set
        return "", ""

    def ordered(self) -> list[str]:
        """Every work, each followed by its parts; the first composed first."""
        def first(work_id: str) -> tuple[Any, ...]:
            begin = self.dates(work_id)[0]
            return not begin, begin, _natural(self.catalogue(work_id)), _natural(self.works[work_id]["title"])

        out: list[str] = []
        todo = sorted((w for w in self.works if not self.parent.get(w)), key=first, reverse=True)
        while todo:
            work_id = todo.pop()
            out.append(work_id)
            todo.extend(reversed(self.parts.get(work_id, ())))
        return out

    def composed(self) -> tuple[int, int]:
        """The first and last year of composing among the composer's own works."""
        years = [d for w in self.works if w not in self.origin and not self.status(w) and (d := self.dates(w))[0]]
        return min((b for b, _, _ in years), default=0), max((e or b for b, e, _ in years), default=0)

    def entries(self) -> list[dict[str, Any]]:
        return [self.entry(work_id) for work_id in self.ordered()]
