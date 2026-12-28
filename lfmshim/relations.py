"""How one song relates to others: samples, interpolations, covers, remixes, ...

Every relation is written from the point of view of the song asked about:
``samples`` means it samples the listed song, ``sampled_by`` that the listed
song samples it.
"""

from __future__ import annotations

import logging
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


def relation(kind: str, name: str, artist: str, mbid: str, source: str, work: str = "") -> dict[str, Any]:
    return {"type": kind, "name": name, "artist": artist, "mbid": mbid, "work": work, "source": [source]}


def _name_key(r: dict[str, Any]) -> tuple[str, str]:
    return norm(r["name"]) or r["name"], norm(r["artist"]) or r["artist"]


def merged(relations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per type and song, naming every source that lists it."""
    out: list[dict[str, Any]] = []
    for r in relations:
        for seen in out:
            if seen["type"] == r["type"] and (
                    (r["mbid"] and seen["mbid"] == r["mbid"])
                    or _name_key(seen) == _name_key(r)):
                seen["mbid"] = seen["mbid"] or r["mbid"]
                seen["work"] = seen["work"] or r["work"]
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
            return mb.recording_song_links(mbid) if mbid else None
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
