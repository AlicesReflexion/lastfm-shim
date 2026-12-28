"""How one song relates to others: samples, interpolations, covers, remixes, ...

Every relation is written from the point of view of the song asked about:
``samples`` means it samples the listed song, ``sampled_by`` that the listed
song samples it.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from .errors import UpstreamError
from .metadata import norm

log = logging.getLogger("lfmshim.relations")

# What happened at a source. Only FAILED is worth asking again soon.
OK = "ok"              # it knows the song; no relations means it lists none
UNKNOWN = "unknown"    # it does not know the song
FAILED = "failed"      # it could not be asked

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


# Additions to a title that leave it the same recording.
_SAME_RECORDING = re.compile(
    r"\s*[(\[](?:feat|ft|featuring)\b[^)\]]*[)\]]"
    r"|\s+(?:feat\.|ft\.|featuring)\s.*$"
    r"|\s*[(\[](?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?[)\]]"
    r"|\s+-\s+(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?$", re.IGNORECASE)
_PART = re.compile(r"\bpart\b")


def plain_title(title: str) -> str:
    return _SAME_RECORDING.sub("", title).strip() or title


def name_key(text: str) -> str:
    """Spelling-independent form of a title or artist, for comparing two sources."""
    folded = "".join(c for c in unicodedata.normalize("NFKD", text) if not "\u0300" <= c <= "\u036f")
    return _PART.sub("pt", norm(folded)) or text.casefold().strip()


def title_key(title: str) -> str:
    return name_key(plain_title(title))


def _song_key(r: dict[str, Any]) -> tuple[str, str]:
    return title_key(r["name"]), name_key(r["artist"])


def relation(kind: str, name: str, artist: str, mbid: str, source: str, work: str = "") -> dict[str, Any]:
    return {"type": kind, "name": name, "artist": artist, "mbid": mbid, "work": work, "source": [source]}


def merged(relations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per type and song, naming every source that lists it.

    One source listing two recordings of the same name means two recordings.
    Between sources only the names can be compared.
    """
    out: list[dict[str, Any]] = []
    for r in relations:
        for seen in out:
            if seen["type"] != r["type"]:
                continue
            if r["source"][0] in seen["source"]:
                same = (r["mbid"], r["work"]) == (seen["mbid"], seen["work"]) and (r["mbid"] or r["work"])
            else:
                same = r["mbid"] and r["mbid"] == seen["mbid"] or _song_key(r) == _song_key(seen)
            if same:
                seen["mbid"] = seen["mbid"] or r["mbid"]
                seen["source"] += [s for s in r["source"] if s not in seen["source"]]
                break
        else:
            out.append(r)
    return out


class Relations:
    def __init__(self, app: Any):
        self.app = app

    def lookup(self, mbid: str = "", artist: str = "", track: str = "", album_mbid: str = "") -> dict[str, Any]:
        """Relations of one song, with the status of each source.

        Runs at background priority: a client may ask for a whole library, and
        that must not delay the lookups someone is waiting for.
        """
        with self.app.http.background():
            song, status = None, FAILED
            relations: list[dict[str, Any]] = []
            try:
                song = self._musicbrainz_song(mbid, artist, track, album_mbid)
                relations = self._musicbrainz(song) if song else []
                status = OK if song else UNKNOWN
            except UpstreamError as exc:
                log.info("musicbrainz relations failed: %s", exc)
            return {
                "mbid": song["id"] if song else mbid,
                "artist": artist or (song["artist"] if song else ""),
                "name": track or (song["title"] if song else ""),
                "relations": merged(relations),
                "works": song["works"] if song else [],
                "status": {"musicbrainz": status},
            }

    def _musicbrainz_song(self, mbid: str, artist: str, track: str, album_mbid: str) -> dict[str, Any] | None:
        mb = self.app.mb
        if mbid and album_mbid:
            song = mb.release_song_links(album_mbid).get(mbid)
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
