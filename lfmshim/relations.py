"""How one song relates to others: samples, interpolations, covers, remixes, ...

Every relation is written from the point of view of the song asked about:
``samples`` means it samples the listed song, ``sampled_by`` that the listed
song samples it.
"""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from typing import Any

from .errors import UpstreamError
from .metadata import _JOIN, _VERSION_WORDS, norm

log = logging.getLogger("lfmshim.relations")

# What happened at a source. Only FAILED is worth asking again soon.
OK = "ok"              # it knows the song; no relations means it lists none
UNKNOWN = "unknown"    # it does not know the song
FAILED = "failed"      # it could not be asked
OFF = "off"            # not configured

SOURCES = ("musicbrainz", "genius")
RETRY_AFTER = 60  # seconds to wait after a failure that did not say

# MusicBrainz link type -> our type when the link reads forward / backward.
# The direction is MusicBrainz's own: "remix" runs from the remix to the
# original, but "instrumental" from the original to the instrumental.
_RECORDING_LINKS = {
    "samples material": ("samples", "sampled_by"),
    "mashes up": ("mashes_up", "mashed_up_by"),
    "remix": ("remix_of", "remixed_by"),
    "edit": ("edit_of", "has_edit"),
    "instrumental": ("has_instrumental", "instrumental_of"),
    "a cappella": ("has_acapella", "acapella_of"),
    "karaoke": ("has_karaoke", "karaoke_of"),
}
# Links between compositions, only in the direction that leads to this song's
# own origins. The other way round it is a list of works with no recording
# named, and each one links back when it is looked up itself.
_WORK_LINKS = {
    ("musical quotation", "forward"): "interpolates",
    ("lyrical quotation", "forward"): "interpolates",
    ("based on", "backward"): "based_on",
}
_GENIUS_TYPES = {
    "samples": "samples", "sampled_in": "sampled_by",
    "interpolates": "interpolates", "interpolated_by": "interpolated_by",
    "cover_of": "cover_of", "covered_by": "covered_by",
    "remix_of": "remix_of", "remixed_by": "remixed_by",
    "live_version_of": "live_version_of", "performed_live_as": "has_live_version",
}


# Additions to a title that leave it the same recording.
_SAME_RECORDING = re.compile(
    r"\s*[(\[](?:feat|ft|featuring)\b[^)\]]*[)\]]"
    r"|\s+(?:feat\.|ft\.|featuring)\s[^()\[\]]*?(?=\s*[(\[]|\s+[-–—]\s|$)"
    r"|\s*[(\[](?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?[)\]]"
    r"|\s+[-–—]\s+(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?$", re.IGNORECASE)
_PART = re.compile(r"\bpart\b")


def plain_title(title: str) -> str:
    return _SAME_RECORDING.sub("", title).strip() or title


def without_accents(text: str) -> str:
    # Only these marks: Japanese has its own, and they change the letter.
    bare = "".join(c for c in unicodedata.normalize("NFKD", text) if not "\u0300" <= c <= "\u036f")
    return unicodedata.normalize("NFC", bare)


def name_key(text: str) -> str:
    """Spelling-independent form of a title or artist, for comparing two sources."""
    return _PART.sub("pt", norm(without_accents(text))) or text.casefold().strip()


_TRANSLATED = re.compile(r"^(.+?)\s*\(([^()]*)\)$")


def original_script(name: str) -> str:
    """Genius writes "ヨルシカ (Yorushika)" for names that are not in Latin script."""
    m = _TRANSLATED.match(name)
    if m and not _VERSION_WORDS.search(m.group(2)) and any(ord(c) > 0x24F and c.isalpha() for c in m.group(1)):
        return m.group(1)
    return name


def artist_key(artist: str) -> str:
    return name_key(artist).removeprefix("the ")


def _credit_match(wanted: str, song: dict[str, Any]) -> int:
    """How well the credit of a Genius song fits: 3 the same credit, 2 one of
    its main artists, 1 the wanted credit begins with one of them, 0 not.

    A guest alone does not count: "Intro" by the guest is another song.
    """
    names = {artist_key(original_script(n)) for n in song["artists"]}
    if artist_key(wanted) == artist_key(original_script(song["artist"])):
        return 3
    if artist_key(wanted) in names:
        return 2
    # Separators also occur in names ("Tyler, the Creator", "Lil Nas X feat. ..."),
    # so try the part before every one, overlapping ones included.
    return int(any(artist_key(wanted[:i]) in names for i in range(1, len(wanted)) if _JOIN.match(wanted, i)))


def title_key(title: str) -> str:
    return name_key(plain_title(title))


def _song_key(r: dict[str, Any]) -> tuple[str, str]:
    return title_key(r["name"]), artist_key(r["artist"])


def relation(kind: str, name: str, artist: str, mbid: str, source: str, work: str = "") -> dict[str, Any]:
    return {"type": kind, "name": name, "artist": artist, "mbid": mbid, "work": work, "source": [source]}


def merged(relations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per type and song, naming every source that lists it.

    One source listing two recordings of the same name means two recordings.
    Between sources only the names can be compared.
    """
    out: list[dict[str, Any]] = []
    for r in relations:
        same_type = [s for s in out if s["type"] == r["type"]]
        own = [s for s in same_type if r["source"][0] in s["source"]]
        others = [s for s in same_type if r["source"][0] not in s["source"]]
        seen = (next((s for s in own if (r["mbid"] or r["work"])
                      and (s["mbid"], s["work"]) == (r["mbid"], r["work"])), None)
                or next((s for s in others if r["mbid"] and s["mbid"] == r["mbid"]), None)
                or next((s for s in others if _song_key(s) == _song_key(r)), None))
        if seen:
            seen["mbid"] = seen["mbid"] or r["mbid"]
            seen["source"] += [s for s in r["source"] if s not in seen["source"]]
        else:
            out.append(r)
    return out


class Relations:
    def __init__(self, app: Any):
        self.app = app
        self._failed_album = ("", 0.0)  # MBID, and when to ask again

    def lookup(self, mbid: str = "", artist: str = "", track: str = "", album_mbid: str = "",
               sources: tuple[str, ...] = SOURCES) -> dict[str, Any]:
        """Relations of one song, with the status of each source.

        Runs at background priority: a client may ask for a whole library, and
        that must not delay the lookups someone is waiting for.
        """
        song: dict[str, Any] | None = None
        relations: list[dict[str, Any]] = []
        status: dict[str, dict[str, Any]] = {}

        def ask(source: str, lookup) -> None:
            try:
                found = lookup()
            except UpstreamError as exc:
                log.info("%s relations failed: %s", source, exc)
                status[source] = {"status": FAILED, "retryafter": math.ceil(exc.retry_after or RETRY_AFTER)}
                return
            status[source] = {"status": UNKNOWN if found is None else OK}
            relations.extend(found or [])

        def ask_musicbrainz() -> list[dict[str, Any]] | None:
            nonlocal song
            song = self._musicbrainz_song(mbid, artist, track, album_mbid)
            return self._musicbrainz(song) if song else None

        with self.app.http.background():
            if "musicbrainz" in sources:
                ask("musicbrainz", ask_musicbrainz)
            artist = artist or (song["artist"] if song else "")
            track = track or (song["title"] if song else "")
            if "genius" in sources:
                if self.app.genius.enabled:
                    ask("genius", lambda: self._genius(artist, track))
                else:
                    status["genius"] = {"status": OFF}
        return {"mbid": song["id"] if song else mbid, "artist": artist, "name": track,
                "relations": merged(relations), "works": song["works"] if song else [], "status": status}

    def _musicbrainz_song(self, mbid: str, artist: str, track: str, album_mbid: str) -> dict[str, Any] | None:
        mb = self.app.mb
        if mbid and album_mbid:
            song = self._album(album_mbid).get(mbid)
            if song:
                return song
        if mbid:
            song = mb.recording_song_links(mbid)
            if song:
                return song
        if artist and track:
            mbid = self.app.resolver.track_mbid(artist, track)
            song = mb.recording_song_links(mbid) if mbid else None
            # The resolver settles for a remix or live version; its relations are not this song's.
            if song and title_key(song["title"]) == title_key(track):
                return song
        return None

    def _album(self, album_mbid: str) -> dict[str, Any]:
        """Songs of a release. After a failure, the rest of its songs fail at once."""
        failed, until = self._failed_album
        left = until - self.app.clock()
        if album_mbid == failed and left > 0:
            raise UpstreamError("musicbrainz", "this release just failed", retry_after=left)
        try:
            return self.app.mb.release_song_links(album_mbid)
        except UpstreamError:
            self._failed_album = (album_mbid, self.app.clock() + RETRY_AFTER)
            raise

    def _musicbrainz(self, song: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for link in song["links"]:
            if link["type"] in _RECORDING_LINKS:
                kind = _RECORDING_LINKS[link["type"]][link["direction"] == "backward"]
                out.append(relation(kind, link["title"], link["artist"], link["id"], "musicbrainz"))
        for work in song["works"]:
            if work["cover"]:
                out.append(self._via_work("cover_of", work))
            for link in work["links"]:
                kind = _WORK_LINKS.get((link["type"], link["direction"]))
                if kind:
                    out.append(self._via_work(kind, link))
        return out

    def _via_work(self, kind: str, work: dict[str, Any]) -> dict[str, Any]:
        """A relation to a composition, with its original recording when that is certain."""
        original = self.app.mb.original_recording(work["id"])
        return relation(kind, original.get("title") or work["title"], original.get("artist", ""),
                        original.get("id", ""), "musicbrainz", work["id"])

    def _genius(self, artist: str, track: str) -> list[dict[str, Any]] | None:
        if not (artist and track):
            return None
        genius = self.app.genius
        wanted = title_key(track)
        # The search nearly always returns something, often a translation, a
        # live version or an unrelated text: only the same names count.
        hits = [h for h in genius.search(f"{artist} {plain_title(track)}")
                if title_key(original_script(h["title"])) == wanted and _credit_match(artist, h)]
        if not hits:
            return None
        song = max(hits, key=lambda h: _credit_match(artist, h))
        found = [s for s in genius.relations(song["id"]) if s["type"] in _GENIUS_TYPES]
        mbids = self._mbids(found)
        return [relation(_GENIUS_TYPES[s["type"]], original_script(s["title"]), original_script(s["artist"]), mbid,
                         "genius") for s, mbid in zip(found, mbids)]

    def _mbids(self, songs: list[dict[str, Any]]) -> list[str]:
        """Recording MBIDs of Genius songs, "" where the exact names are not on MusicBrainz."""
        spellings = []
        for s in songs:
            artist, title = original_script(s["artist"]), original_script(s["title"])
            names = [(artist, title), (without_accents(artist), title)]
            if s["featured"]:
                names.insert(0, (f"{artist} feat. {' & '.join(s['featured'])}", title))
            spellings.append(names)
        found = self.app.lb.recording_mbids(list(dict.fromkeys(n for names in spellings for n in names)),
                                            self.app.config.upstream.cache_ttl)
        return [next((found[n] for n in names if n in found), "") for names in spellings]
