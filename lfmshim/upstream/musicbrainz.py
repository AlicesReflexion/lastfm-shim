"""MusicBrainz WS/2 JSON client (search, lookup, browse)."""

from __future__ import annotations

import json
import re
from typing import Any

from .. import worktitles
from ..errors import UpstreamError
from ..performers import performances

MBID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

_LUCENE_SPECIAL = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


def is_mbid(value: str | None) -> bool:
    return bool(value) and bool(MBID_RE.match(value.strip().lower()))


def lucene(value: str) -> str:
    """Escape a phrase for a quoted Lucene term."""
    return _LUCENE_SPECIAL.sub(r"\\\1", value)


def _artist_clause(artist: str | None, participant: str | None) -> str:
    if not artist:
        return ""
    name = lucene(artist)
    extra = f' OR artistname:"{lucene(participant)}"' if participant else ""
    return f' AND (artist:"{name}" OR artistname:"{name}"{extra})'


def _credit(entity: dict[str, Any]) -> str:
    return "".join((c.get("name") or "") + (c.get("joinphrase") or "") for c in entity.get("artist-credit") or [])


def _song_links(rec: dict[str, Any]) -> dict[str, Any]:
    """The parts of a recording that say how it relates to other songs.

    Whole answers run to hundreds of kilobytes per album, and a library asks
    for thousands of them, so only this much is cached.
    """
    links, works = [], []
    for rel in rec.get("relations") or []:
        if rel.get("target-type") == "recording":
            other = rel["recording"]
            links.append({"type": rel["type"], "direction": rel["direction"], "id": other["id"],
                          "title": other.get("title") or "", "artist": _credit(other)})
        elif rel.get("target-type") == "work" and rel.get("type") == "performance":
            work = rel["work"]
            works.append({"id": work["id"], "title": work.get("title") or "",
                          "cover": "cover" in (rel.get("attributes") or []),
                          "links": [{"type": r["type"], "direction": r["direction"], "id": r["work"]["id"],
                                     "title": r["work"].get("title") or ""}
                                    for r in work.get("relations") or [] if r.get("target-type") == "work"]})
    return {"id": rec["id"], "title": rec.get("title") or "", "artist": _credit(rec), "links": links, "works": works}


def _release_song_links(body: bytes) -> dict[str, Any]:
    return {t["recording"]["id"]: _song_links(t["recording"])
            for m in json.loads(body).get("media") or [] for t in m.get("tracks") or [] if t.get("recording")}


# Artists who made another version of a composition.
_ARRANGERS = frozenset({"arranger", "instrument arranger", "vocal arranger", "orchestrator", "reconstructed by",
                        "revised by"})
# Links that lead from a work back to what it was made from.
_ORIGINS = frozenset({"arrangement", "orchestration", "based on", "other version", "revision of"})
_MAX_ALIASES = 12


def composition(work: dict[str, Any]) -> dict[str, Any]:
    """The parts of a work that say what it is, by whom, and how it hangs together with others.

    A composer's list is hundreds of kilobytes per 100 works, mostly the same
    artists, series and aliases spelled out again, so only this much is cached.
    """
    out: dict[str, Any] = {"id": work["id"], **_about(work)}
    aliases = [a for a in work.get("aliases") or [] if a.get("name") and a.get("type") != "Search hint"]
    names = list(dict.fromkeys(a["name"] for a in aliases if a["name"] != work.get("title")))
    if names:
        out["aliases"] = names[:_MAX_ALIASES]
    english = [a["name"] for a in aliases if a.get("locale") == "en" and a.get("primary")]
    if english:
        out["english"] = english[0]
    for rel in work.get("relations") or []:
        kind, target = rel.get("type"), rel.get("target-type")
        backward = rel.get("direction") == "backward"
        if target == "artist":
            artist = {"id": rel["artist"]["id"], "name": rel["artist"].get("name") or ""}
            if kind == "composer":
                begin, end = rel.get("begin") or "", rel.get("end") or ""
                out.setdefault("composers", []).append(
                    {**artist, **({"begin": begin, "end": end} if begin or end else {})})
            elif kind in _ARRANGERS:
                out.setdefault("arrangers", []).append(artist)
            elif kind == "previous attribution":
                out.setdefault("formerly", []).append(artist)
        elif target == "series" and kind == "part of" and rel["series"].get("type") == "Catalogue":
            number = (rel.get("attribute-values") or {}).get("number") or ""
            out.setdefault("catalogues", []).append({"name": rel["series"].get("name") or "", "number": number})
        elif target == "work" and kind == "parts":
            part = {"id": rel["work"]["id"], "title": rel["work"].get("title") or "",
                    "order": rel.get("ordering-key"), "as": (rel.get("attributes") or [""])[0]}
            out.setdefault("parents" if backward else "parts", []).append(
                part if backward else {**part, **_about(rel["work"])})
        elif target == "work" and backward and kind in _ORIGINS:
            out.setdefault("origins", []).append({"type": kind, "id": rel["work"]["id"],
                                                  "title": rel["work"].get("title") or ""})
    return out


def _single_composition(body: bytes) -> dict[str, Any]:
    work = json.loads(body)
    pages = [{"type": r["type"], "url": {"resource": r["url"]["resource"]}} for r in work.get("relations") or []
             if r.get("target-type") == "url" and r.get("type") in ("wikidata", "wikipedia") and not r.get("ended")]
    return {**composition(work), **({"relations": pages} if pages else {})}


def _about(work: dict[str, Any]) -> dict[str, Any]:
    keys = [a["value"] for a in work.get("attributes") or [] if a.get("type") == "Key" and a.get("value")]
    about = {"title": work.get("title") or "", "type": work.get("type") or "", "note": work.get("disambiguation") or "",
             "keys": keys}
    return {k: v for k, v in about.items() if v or k == "title"}


def _composition_page(body: bytes) -> dict[str, Any]:
    data = json.loads(body)
    return {"total": data.get("work-count") or 0, "works": [composition(w) for w in data.get("works") or []]}


_CLASSICAL_TYPES = frozenset({"Ballet", "Cantata", "Concerto", "Étude", "Incidental music", "Madrigal", "Mass", "Motet",
                              "Opera", "Operetta", "Oratorio", "Overture", "Partita", "Quartet", "Sonata", "Song-cycle",
                              "Suite", "Symphonic poem", "Symphony", "Zarzuela"})


def _work_traits(data: dict[str, Any], artist_mbid: str) -> dict[str, int]:
    """How many works are by the artist, have a classical type, key, opus or catalogue number, or are songs."""
    own = [w for w in map(composition, data.get("works") or [])
           if any(c["id"] == artist_mbid for c in w.get("composers") or [])]
    classical = 0
    for work in own:
        title = worktitles.parse(worktitles.tidy(work["title"]))
        classical += bool(work.get("type") in _CLASSICAL_TYPES or work.get("catalogues") or work.get("keys")
                          or title.key or title.opus or title.codes)
    return {"total": data.get("work-count") or 0, "checked": len(own), "classical": classical,
            "songs": sum(w.get("type") == "Song" for w in own)}


def _original_recording(body: bytes) -> dict[str, str]:
    """A recording by the work's original artist, or {} when that is uncertain.

    MusicBrainz marks covers, so the original artist is the one behind every
    recording without that mark. If the unmarked ones share no artist, some
    are unmarked covers and nothing tells which.
    """
    originals = [r for r in json.loads(body).get("relations") or []
                 if r.get("target-type") == "recording" and r.get("type") == "performance"
                 and "cover" not in (r.get("attributes") or []) and not r["recording"].get("video")]
    artists = [{c["artist"]["id"] for c in r["recording"].get("artist-credit") or []} for r in originals]
    if not artists or not set.intersection(*artists):
        return {}
    # Prefer the plain recording over live, instrumental or partial ones.
    best = min(originals, key=lambda r: (len(r.get("attributes") or []),
                                         bool(r["recording"].get("disambiguation"))))["recording"]
    return {"id": best["id"], "title": best.get("title") or "", "artist": _credit(best)}


class MusicBrainz:
    def __init__(self, http, base_url: str):
        self.http = http
        self.base = base_url.rstrip("/")

    def _get(self, path: str, params: dict[str, Any] | None = None, **kw) -> Any | None:
        p = {"fmt": "json"}
        p.update(params or {})
        return self.http.get_json("musicbrainz", f"{self.base}/{path}", p, **kw)

    # ---- search ------------------------------------------------------------
    def search(self, entity: str, query: str, limit: int = 10, offset: int = 0, **kw) -> dict[str, Any]:
        return self._get(entity, {"query": query, "limit": limit, "offset": offset}, **kw) or {}

    def search_artists(self, name: str, limit: int = 10, offset: int = 0, **kw) -> dict[str, Any]:
        q = f'artist:"{lucene(name)}" OR alias:"{lucene(name)}" OR sortname:"{lucene(name)}"'
        return self.search("artist", q, limit, offset, **kw)

    def search_release_groups(self, album: str, artist: str | None, limit: int = 10, offset: int = 0,
                              participant: str | None = None, **kw) -> dict[str, Any]:
        q = f'releasegroup:"{lucene(album)}"' + _artist_clause(artist, participant)
        return self.search("release-group", q, limit, offset, **kw)

    def search_recordings(self, track: str, artist: str | None, limit: int = 25, offset: int = 0,
                          participant: str | None = None, **kw) -> dict[str, Any]:
        q = f'recording:"{lucene(track)}"' + _artist_clause(artist, participant)
        return self.search("recording", q, limit, offset, **kw)

    def search_recordings_by_artist_id(self, track: str, arid: str, official_album: bool, limit: int = 50,
                                       **kw) -> dict[str, Any]:
        q = f'recording:"{lucene(track)}" AND arid:{arid}'
        if official_album:
            q += " AND status:official AND primarytype:album"
        return self.search("recording", q, limit, 0, **kw)

    def _peek(self, path: str, params: dict[str, Any] | None = None) -> tuple[bool, Any | None, bool]:
        p = {"fmt": "json"}
        p.update(params or {})
        return self.http.cache_peek(f"{self.base}/{path}", p)

    # ---- lookup ------------------------------------------------------------
    def artist(self, mbid: str, **kw) -> dict[str, Any] | None:
        return self._get(f"artist/{mbid}", {"inc": "url-rels+tags+genres+aliases"}, **kw)

    def artist_cached(self, mbid: str) -> tuple[bool, dict[str, Any] | None, bool]:
        return self._peek(f"artist/{mbid}", {"inc": "url-rels+tags+genres+aliases"})

    def release_group(self, mbid: str, **kw) -> dict[str, Any] | None:
        return self._get(f"release-group/{mbid}", {"inc": "artist-credits+tags+genres+url-rels+releases"}, **kw)

    def release_group_cached(self, mbid: str) -> tuple[bool, dict[str, Any] | None, bool]:
        return self._peek(f"release-group/{mbid}", {"inc": "artist-credits+tags+genres+url-rels+releases"})

    def release(self, mbid: str, **kw) -> dict[str, Any] | None:
        return self._get(f"release/{mbid}",
                         {"inc": "recordings+artist-credits+release-groups+tags+genres+media+url-rels"}, **kw)

    def recording(self, mbid: str, **kw) -> dict[str, Any] | None:
        return self._get(f"recording/{mbid}",
                         {"inc": "artist-credits+releases+release-groups+tags+genres+url-rels"}, **kw)

    def recording_cached(self, mbid: str) -> tuple[bool, dict[str, Any] | None, bool]:
        return self._peek(f"recording/{mbid}",
                          {"inc": "artist-credits+releases+release-groups+tags+genres+url-rels"})

    def artist_albums(self, artist_mbid: str, **kw) -> list[dict[str, Any]]:
        """Up to 100 album release groups of an artist, each with url-rels, tags and genres."""
        data = self._get("release-group", {"artist": artist_mbid, "type": "album", "inc": "url-rels+tags+genres",
                                           "limit": 100}, **kw) or {}
        return data.get("release-groups") or []

    def releases_of_group(self, rg_mbid: str, **kw) -> list[dict[str, Any]]:
        data = self._get("release", {"release-group": rg_mbid, "status": "official", "inc": "media",
                                     "limit": 100}, **kw) or {}
        return data.get("releases") or []

    # ---- relations between songs -------------------------------------------
    # One retry only: the caller comes back later, and each retry also holds up
    # the requests someone is waiting for.
    _SONG_RELS = "artist-credits+recording-rels+work-rels+work-level-rels"

    def release_song_links(self, mbid: str) -> dict[str, Any]:
        """Song links of every recording on a release, by recording MBID (one request)."""
        return self._get(f"release/{mbid}", {"inc": "recordings+recording-level-rels+" + self._SONG_RELS},
                         parse=_release_song_links, retries=1) or {}

    def recording_song_links(self, mbid: str) -> dict[str, Any] | None:
        return self._get(f"recording/{mbid}", {"inc": self._SONG_RELS},
                         parse=lambda body: _song_links(json.loads(body)), retries=1)

    def original_recording(self, work_mbid: str) -> dict[str, str]:
        return self._get(f"work/{work_mbid}", {"inc": "recording-rels+artist-credits"},
                         parse=_original_recording, retries=1) or {}

    # ---- classical works ---------------------------------------------------
    _WORK_RELS = "artist-rels+work-rels+series-rels+aliases"
    WORKS_PER_PAGE = 100
    # MusicBrainz answers 503 while everyone together asks too much, often
    # several times in a row, and clears within a second or two ("Retry-After: 1").
    _BUSY_RETRIES = 8

    def works_page(self, artist_mbid: str, offset: int, **kw) -> dict[str, Any]:
        """{"total", "works"}: up to 100 of the works an artist has any part in."""
        page = self._get("work", {"artist": artist_mbid, "limit": self.WORKS_PER_PAGE, "offset": offset,
                                  "inc": self._WORK_RELS},
                         parse=_composition_page, retries=self._BUSY_RETRIES, **kw)
        if page is None:  # no works is a list without works, not an empty answer
            raise UpstreamError("musicbrainz", "empty answer")
        return page

    def work_traits(self, artist_mbid: str) -> dict[str, int]:
        """{"total", "checked", "classical", "songs"}: how the first works by an artist look (one request)."""
        traits = self._get("work", {"artist": artist_mbid, "limit": self.WORKS_PER_PAGE, "inc": "artist-rels+series-rels"},
                           parse=lambda body: _work_traits(json.loads(body), artist_mbid), retries=1)
        if traits is None:
            raise UpstreamError("musicbrainz", "empty answer")
        return traits

    def release_performers(self, mbid: str) -> dict[str, Any] | None:
        """{"id", "recordings"}: who plays on every recording of a release, by recording MBID (one request)."""
        return self._get(f"release/{mbid}", {"inc": "recordings+artist-credits+recording-level-rels+work-level-rels+"
                                                    "artist-rels+work-rels+place-rels"}, parse=performances, retries=1)

    def composition(self, mbid: str) -> dict[str, Any] | None:
        """One work like those of ``works_page``, with its Wikipedia and Wikidata links as ``relations``."""
        return self._get(f"work/{mbid}", {"inc": self._WORK_RELS + "+url-rels"}, parse=_single_composition, retries=1)
