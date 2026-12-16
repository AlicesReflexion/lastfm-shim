"""MusicBrainz WS/2 JSON client (search, lookup, browse)."""

from __future__ import annotations

import re
from typing import Any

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
