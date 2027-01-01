"""Signs that tell a classical composer from a songwriter.

None of them is enough alone: Satie's works have hardly any numbers or keys in
MusicBrainz, and Wikidata calls Tori Amos's genre classical music, too.
"""

from __future__ import annotations

import re
from typing import Any

from .errors import UpstreamError
from .upstream.wikidata import Wikidata

YES, NO, UNSURE = "yes", "no", "unsure"

_CLASSICAL = re.compile(
    r"classical|^baroque(?: music)?$|^(?:renaissance|medieval|romantic|early|art|church|sacred|orchestral|chamber|choral"
    r"|minimalist) music$|^(?:medieval|orchestral|choral|lied|operas?|minimalism|serialism)$|symphon|concerto|impressionis"
    r"|musique concr", re.IGNORECASE)
# "Baroque pop", "symphonic metal", "Hindustani classical"
_OTHER = re.compile(
    r"pop|rock|metal|folk|jazz|crossover|wave|new age|indian|hindustani|carnatic|turkish|ottoman|persian|iranian|arab"
    r"|andalus|chinese|japanese|korean|thai", re.IGNORECASE)

_MIN_WORKS = 5          # fewer say nothing about a composer
_MIN_TAG_SHARE = 0.15   # the others are mostly "composer", "french" and the like
_MAX_GENRES = 12
_PAUSE = 60             # seconds without Wikidata after it failed


def _is_classical(genre: str) -> bool:
    return bool(_CLASSICAL.search(genre) and not _OTHER.search(genre))


def _tags(artist: dict[str, Any]) -> dict[str, int]:
    """Votes by tag, the most first. MusicBrainz lists genres among the tags, too."""
    votes = {t["name"]: t.get("count") or 0 for t in (artist.get("tags") or []) + (artist.get("genres") or []) if t.get("name")}
    return dict(sorted(((name, n) for name, n in votes.items() if n > 0), key=lambda item: (-item[1], item[0])))


def judge(works: dict[str, int], tags: dict[str, int], about: dict[str, Any]) -> tuple[str, list[str]]:
    """(yes, no or unsure; the sources that speak for it)."""
    own, traits, songs = works["checked"], works["classical"], works["songs"]
    said = [value for name in ("movement", "genre", "occupation") for value in about.get(name) or ()]
    signs = []
    if traits >= _MIN_WORKS and traits >= own * 0.2:
        signs.append("works")
    if sum(n for name, n in tags.items() if _is_classical(name)) >= max(1, sum(tags.values()) * _MIN_TAG_SHARE):
        signs.append("tags")
    if any(map(_is_classical, said)):
        signs.append("wikidata")
    if len(signs) > 1 or signs == ["works"] and traits >= own * 0.5:
        return YES, signs
    if signs:
        return (NO if "works" not in signs and own >= _MIN_WORKS and songs >= own * 0.5 else UNSURE), signs
    if traits and traits >= own * 0.5:  # a few sonatas
        return UNSURE, signs
    return (NO if own >= _MIN_WORKS or tags or said else UNSURE), signs


class Composers:
    def __init__(self, app: Any):
        self.app = app
        # Someone is waiting for the answer, other than for a catalogue: don't try for minutes.
        self.wikidata = Wikidata(app.http, app.config.upstream.wikidata_url, tries=1)
        self._wikidata_from = 0.0  # when to ask it again after a failure

    def info(self, mbid: str) -> dict[str, Any] | None:
        """What speaks for and against a classical composer. Two requests to MusicBrainz and two to Wikidata."""
        artist = self.app.mb.artist(mbid, retries=1)
        if artist is None:
            return None
        works, tags = self.app.mb.work_traits(artist["id"]), _tags(artist)
        about: dict[str, Any] = {}
        incomplete = "wikidata" if self.app.clock() < self._wikidata_from else ""
        if not incomplete:
            try:
                item = self.wikidata.item_of(artist)
                about = self.wikidata.artist(item) if item else {}
            except UpstreamError:
                incomplete = "wikidata"
                self._wikidata_from = self.app.clock() + _PAUSE  # or every artist would wait for it in vain
        classical, signs = judge(works, tags, about)
        if incomplete and classical == NO:
            classical = UNSURE
        life = artist.get("life-span") or {}
        shown = [(name, n) for i, (name, n) in enumerate(tags.items()) if i < _MAX_GENRES or _is_classical(name)]
        return {"id": artist["id"], "name": artist.get("name") or "", "sort": artist.get("sort-name") or "",
                "type": artist.get("type") or "", "born": life.get("begin") or "", "died": life.get("end") or "",
                "classical": classical, "signs": signs, "works": works,
                "tags": shown, "wikidata": about, "incomplete": incomplete}
