"""Genius API: which songs a song samples, interpolates, covers or remixes.

Needs a client access token. Genius allows 10,000 requests a day per token
(observed 2026-12-27 in ``X-RateLimit-*``); a song takes a search and a lookup.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from ..errors import UpstreamError

log = logging.getLogger("lfmshim.upstream")

QUOTA_PAUSE = 3600.0  # after a 429 that does not say when to come back


def _text(value: str | None) -> str:
    """Genius puts zero-width and no-break spaces in names."""
    return (value or "").replace("\u200b", "").replace("\xa0", " ").strip()


def _song(song: dict[str, Any]) -> dict[str, Any]:
    main = _text(song.get("primary_artist_names")) or _text((song.get("primary_artist") or {}).get("name"))
    return {"id": song["id"], "title": _text(song.get("title")), "artist": main,
            "artists": [_text(a.get("name")) for a in song.get("primary_artists") or []] or [main],
            "featured": [_text(a.get("name")) for a in song.get("featured_artists") or []]}


def _search_hits(body: bytes) -> list[dict[str, Any]]:
    hits = json.loads(body)["response"]["hits"]
    return [_song(h["result"]) for h in hits if h.get("type") == "song"]


def _song_relations(body: bytes) -> list[dict[str, Any]]:
    groups = json.loads(body)["response"]["song"].get("song_relationships") or []
    return [{"type": g.get("relationship_type") or g.get("type"), **_song(s)}
            for g in groups if (g.get("relationship_type") or g.get("type")) != "translations"
            for s in g.get("songs") or []]


class Genius:
    def __init__(self, http, base_url: str, token: str = ""):
        self.http = http
        self.base = base_url.rstrip("/")
        self.token = token
        self._paused_until = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def _get(self, path: str, params: dict[str, Any] | None, parse) -> Any:
        url, clock = f"{self.base}/{path}", self.http.app.clock
        left = self._paused_until - clock()
        if left > 0 and not self.http.is_cached(url, params):
            raise UpstreamError("genius", "daily request limit reached", 429, retry_after=left)
        try:
            return self.http.get_json("genius", url, params, parse=parse, retries=0,
                                      headers={"Authorization": f"Bearer {self.token}"})
        except UpstreamError as exc:
            if exc.status == 429:
                exc.retry_after = exc.retry_after or QUOTA_PAUSE
                self._paused_until = clock() + exc.retry_after
                log.info("pausing genius lookups for %ds", exc.retry_after)
            raise

    def search(self, query: str) -> list[dict[str, Any]]:
        return self._get("search", {"q": query}, _search_hits) or []

    def relations(self, song_id: int) -> list[dict[str, Any]]:
        return self._get(f"songs/{song_id}", {"text_format": "plain"}, _song_relations) or []
