"""Canonical entity resolution on top of MusicBrainz.

Given free-text Last.fm parameters (artist / album / track names) or MBIDs,
pick one canonical MusicBrainz entity:

* exact (normalised) name or alias matches beat fuzzy matches;
* ambiguous exact matches (e.g. several artists called "Nirvana") are
  disambiguated by ListenBrainz popularity, falling back to MusicBrainz's
  search ranking;
* fuzzy matches are accepted only above a similarity threshold, which is how
  ``autocorrect`` style misspellings ("the beatels") still resolve.

Resolutions are cached (name -> MBID) in addition to the HTTP cache.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import unicodedata
from typing import Any

from .errors import UpstreamError
from .upstream.musicbrainz import is_mbid

log = logging.getLogger("lfmshim.metadata")

_NON_WORD = re.compile(r"[^\w]+", re.UNICODE)
_TRAILING_QUALIFIER = re.compile(
    r"\s*(?:[\(\[][^\)\]]*[\)\]]|\s-\s.*(?:remaster|version|mix|edit|live|mono|stereo|demo|deluxe|bonus).*)\s*$",
    re.IGNORECASE,
)
SECONDARY_PENALTY = {"compilation": 3, "live": 2, "soundtrack": 1, "remix": 2, "dj-mix": 3, "mixtape/street": 1,
                     "demo": 2, "interview": 4, "spokenword": 2, "audiobook": 4}
PRIMARY_RANK = {"album": 0, "ep": 1, "single": 2, "broadcast": 3, "other": 4}


def norm(text: str | None) -> str:
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = text.replace("’", "'").replace("‘", "'").replace("&", " and ")
    return _NON_WORD.sub(" ", text).strip()


def loose(text: str | None) -> str:
    n = norm(text)
    if n.startswith("the "):
        n = n[4:]
    return n.replace(" ", "")


def base_title(text: str) -> str:
    prev = None
    while prev != text:
        prev = text
        text = _TRAILING_QUALIFIER.sub("", text).strip() or prev
    return text


def similar(a: str, b: str) -> float:
    x, y = loose(a), loose(b)
    return difflib.SequenceMatcher(None, x, y).ratio() if x and y else 0.0


def credit_name(credits: list[dict[str, Any]] | None) -> str:
    return "".join((c.get("name") or (c.get("artist") or {}).get("name", "")) + (c.get("joinphrase") or "")
                   for c in credits or [])


def credited_artist(credits: list[dict[str, Any]] | None) -> dict[str, str]:
    """A joined display credit has no single artist MBID."""
    artist = (credits[0].get("artist") or {}) if credits and len(credits) == 1 else {}
    return {"name": credit_name(credits), "mbid": artist.get("id") or ""}


def identity(text: str | None) -> str:
    """Keep significant punctuation, including names like !!!, + and $NOT."""
    text = unicodedata.normalize("NFKC", text or "").casefold()
    return " ".join(text.replace("’", "'").replace("‘", "'").split())


def choice_key(kind: str, *parts: str | None) -> str:
    # Bypass choices made with lossy keys and the old ranking, retaining HTTP data.
    return kind + ":v2:" + json.dumps([identity(p) for p in parts], ensure_ascii=False)


_JOIN = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with|and|x|vs\.?|[+&/×])\s+|[,;、]", re.I)
_FEATURE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+", re.I)
_SYMBOL = re.compile(r"[$+#]")
_CONJUNCTION = re.compile(r"\s+(?:and|[+&])\s+", re.I)


def _participant_hint(artist: str | None) -> str | None:
    # MusicBrainz indexes the joined *display* name and the individual canonical
    # names, but a joined canonical name can miss both. Widen only the query.
    if not artist:
        return None
    join = _JOIN.search(artist)
    if not join:
        return None
    return artist[:join.start()].strip() or None


def _match(wanted: str, name: str | None) -> int:
    if not name:
        return 0
    if identity(wanted) == identity(name):
        return 3
    key = loose(wanted)
    if key and key == loose(name) and _SYMBOL.findall(wanted) == _SYMBOL.findall(name):
        return 2
    return 0


def participant_mbid(wanted: str, credits: list[dict[str, Any]]) -> str:
    """Identify a single participant, including their credited-as name."""
    ids = set()
    best = 0
    for c in credits:
        artist = c.get("artist") or {}
        rank = max(_match(wanted, c.get("name")), _match(wanted, artist.get("name")))
        if rank > best:
            ids.clear()
            best = rank
        if rank and rank == best:
            ids.add(artist.get("id") or "")
    return ids.pop() if len(ids) == 1 else ""


def credit_rank(wanted: str | None, credits: list[dict[str, Any]] | None, pin: str = "") -> int:
    """Prefer a whole credit over a participating artist. Never guess by substring."""
    if not wanted:
        return 3
    if not credits:
        return 0
    if pin:
        if not any((c.get("artist") or {}).get("id") == pin for c in credits):
            return 0
        return 3 if len(credits) == 1 else 1
    display = credit_name(credits)
    full = _match(wanted, display)
    if full == 3:
        return 3
    canonical = "".join(((c.get("artist") or {}).get("name") or c.get("name") or "")
                        + (c.get("joinphrase") or "") for c in credits)
    if canonical != display:
        full = max(full, _match(wanted, canonical))
    if full or len(credits) == 1:
        return full
    # Album and recording credits can use different conjunctions for the same
    # people. Only treat them as equivalent for structured multi-artist credits.
    joined = _CONJUNCTION.sub(" & ", wanted)
    if any(_match(joined, _CONJUNCTION.sub(" & ", text)) for text in (display, canonical)):
        return 2
    return int(any(_match(wanted, name) for c in credits
                   for name in (c.get("name"), (c.get("artist") or {}).get("name"))))


def merged_tags(entity: dict[str, Any] | None) -> list[tuple[str, int]]:
    """Genres first (curated vocabulary), then free-form tags, each by votes."""
    genres = _tag_counts((entity or {}).get("genres"))
    tags = [t for t in _tag_counts((entity or {}).get("tags")) if t[0].casefold() not in
            {g[0].casefold() for g in genres}]
    return genres + tags


def _tag_counts(items: list[dict[str, Any]] | None) -> list[tuple[str, int]]:
    counts: dict[str, tuple[str, int]] = {}
    for t in items or []:
        name = (t.get("name") or "").strip()
        if not name:
            continue
        k = name.casefold()
        c = int(t.get("count") or 0)
        if k not in counts or counts[k][1] < c:
            counts[k] = (name, c)
    return sorted(counts.values(), key=lambda x: (-x[1], x[0]))


def _date_key(date: str | None) -> str:
    return date if date else "9999"


_VERSION_WORDS = re.compile(r"\b(live|demo|remix|mix|edit|version|acoustic|instrumental|karaoke|cover|"
                            r"rehearsal|session|mono|remaster(ed)?)\b", re.IGNORECASE)


def release_rank(r: dict[str, Any]) -> tuple:
    rg = r.get("release-group") or {}
    status = 0 if (r.get("status") or "").lower() == "official" else 1
    primary = PRIMARY_RANK.get((rg.get("primary-type") or "other").lower(), 5)
    secondary = sum(SECONDARY_PENALTY.get(s.lower(), 1) for s in rg.get("secondary-types") or [])
    return (status, secondary, primary, _date_key(r.get("date")))


def recording_rank(rec: dict[str, Any]) -> tuple:
    """Lower is more canonical: plain recordings on official studio albums."""
    variant = 1 if _VERSION_WORDS.search(rec.get("disambiguation") or "") else 0
    releases = rec.get("releases") or []
    ranks = [release_rank(r) for r in releases]
    best = min(ranks, default=(2, 99, 9, "9999"))
    # Canonical recordings are reissued on many official releases; partial
    # dates ("1991") would otherwise beat full ones ("1991-09-24").
    same_class = sum(1 for r in ranks if r[:3] == best[:3])
    return (variant,) + best[:3] + (-same_class, best[3])


class Resolver:
    def __init__(self, app: Any):
        self.app = app
        self.mb = app.mb
        self.lb = app.lb
        self.cfg = app.config.upstream

    # ---- helpers -----------------------------------------------------------
    def _cached_choice(self, key: str) -> str | None:
        return self.app.store.cache_get("resolve:" + key)

    def _remember(self, key: str, mbid: str) -> None:
        ttl = self.cfg.cache_ttl if mbid else self.cfg.negative_cache_ttl
        self.app.store.cache_put("resolve:" + key, mbid, ttl)

    def _popularity(self, kind: str, mbids: list[str]) -> dict[str, dict[str, int]]:
        if self.lb is None or self.cfg.offline:
            return {}
        fn = {"artist": self.lb.artist_popularity, "recording": self.lb.recording_popularity,
              "release-group": self.lb.release_group_popularity}[kind]
        try:
            return fn(mbids, self.cfg.popularity_cache_ttl)
        except UpstreamError:
            return {}

    def _pick_by_popularity(self, kind: str, candidates: list[dict[str, Any]]) -> dict[str, Any]:
        if len(candidates) == 1:
            return candidates[0]
        pop = self._popularity(kind, [c["id"] for c in candidates])
        if not pop:
            return candidates[0]
        # Stable: ties keep MusicBrainz order.
        return max(candidates, key=lambda c: pop.get(c["id"], {}).get("playcount", 0))

    # ---- artists -----------------------------------------------------------
    def artist(self, name: str | None = None, mbid: str | None = None, cache_only: bool = False
               ) -> dict[str, Any] | None:
        """Full MB artist (url-rels, tags, genres, aliases) or None."""
        if mbid and is_mbid(mbid):
            data = self.mb.artist(mbid.lower(), cache_only=cache_only)
            if data:
                return data
        if not name:
            return None
        chosen = self.artist_mbid(name, cache_only)
        return self.mb.artist(chosen, cache_only=cache_only) if chosen else None

    def _search_artist_entry(self, name: str) -> dict[str, Any] | None:
        results = (self.mb.search_artists(name, limit=15).get("artists")) or []
        if not results:
            return None

        def rank(a: dict[str, Any]) -> tuple[int, int]:
            primary = _match(name, a.get("name"))
            score = max(primary, _match(name, a.get("sort-name")))
            for alias in a.get("aliases") or []:
                if score == 3:
                    break
                score = max(score, _match(name, alias.get("name")))
            return score, primary

        ranked = [(rank(a), a) for a in results]
        best_rank = max(score for score, _ in ranked)
        if best_rank[0]:
            return self._pick_by_popularity("artist", [a for score, a in ranked if score == best_rank])
        best = results[0]
        candidate = best.get("name") or ""
        if (not _JOIN.search(name) and not _JOIN.search(candidate)
                and _SYMBOL.findall(name) == _SYMBOL.findall(candidate)
                and int(best.get("score") or 0) >= 85 and similar(name, candidate) >= 0.8):
            return best
        return None

    def _search_artist(self, name: str) -> str:
        entry = self._search_artist_entry(name)
        if not entry:
            return ""
        mbid = entry["id"]
        if entry.get("name"):
            self._remember("artist-name:" + mbid, entry["name"])
        return mbid

    def artist_summary(self, name: str | None = None, mbid: str | None = None, cache_only: bool = False
                       ) -> dict[str, str] | None:
        """Minimal {"id", "name"} for an artist without an extra MB lookup when search suffices."""
        if mbid and is_mbid(mbid):
            data = self.mb.artist(mbid.lower(), cache_only=cache_only)
            if data:
                return {"id": data["id"], "name": data["name"]}
        if not name:
            return None
        chosen = self.artist_mbid(name, cache_only)
        if not chosen:
            return None
        hit, cached, is_stale = self.mb.artist_cached(chosen)
        if hit:
            if cached and is_stale and not cache_only and not self.cfg.offline:
                # Route through normal lookup so stale positive data schedules SWR.
                self.mb.artist(chosen)
            return {"id": cached["id"], "name": cached["name"]} if cached else None
        cached_name = self._cached_choice("artist-name:" + chosen)
        if cached_name:
            return {"id": chosen, "name": cached_name}
        data = self.mb.artist(chosen, cache_only=cache_only)
        return {"id": data["id"], "name": data["name"]} if data else None

    def artist_mbid(self, name: str, cache_only: bool = False) -> str:
        """Resolved artist MBID for a name (one search, cached), or ''."""
        if name in self.cfg.artist_mbids:
            return self.cfg.artist_mbids[name]
        key = choice_key("artist", name)
        chosen = self._cached_choice(key)
        if chosen is None:
            if cache_only:
                return ""
            chosen = self._search_artist(name)
            self._remember(key, chosen)
        return chosen

    def correction(self, name: str) -> dict[str, Any] | None:
        return self.artist(name=name)

    def _title_key(self, kind: str, artist: str | None, title: str) -> str:
        key = choice_key(kind, artist, title)
        pin = self.cfg.artist_mbids.get(artist or "")
        return f"{key}:{pin}" if pin else key

    # ---- albums ------------------------------------------------------------
    def album_mbid(self, artist: str | None, album: str, cache_only: bool = False) -> str:
        """Resolved release-group MBID for an artist+album (one search, cached), or ''."""
        key = self._title_key("album", artist, album)
        chosen = self._cached_choice(key)
        if chosen is None:
            if cache_only:
                return ""
            chosen = self._search_album(artist, album)
            self._remember(key, chosen)
        return chosen

    def album_from_rg(self, rg_mbid: str, cache_only: bool = False) -> dict[str, Any] | None:
        rg = self.mb.release_group(rg_mbid, cache_only=cache_only)
        return self._with_release(rg, cache_only) if rg else None

    def album_rg(self, artist: str | None = None, album: str | None = None, mbid: str | None = None,
                 cache_only: bool = False) -> dict[str, Any] | None:
        """Resolve an album without fetching its full release unless needed (for tag-only calls)."""
        if mbid and is_mbid(mbid):
            low = mbid.lower()
            hit, cached_rg, is_stale = self.mb.release_group_cached(low)
            if hit and cached_rg:
                if is_stale and not cache_only and not self.cfg.offline:
                    self.mb.release_group(low)
                return {"release_group": cached_rg, "release": {}}
            release = self.mb.release(low, cache_only=cache_only)
            if release:
                rgid = (release.get("release-group") or {}).get("id")
                rg = self.mb.release_group(rgid, cache_only=cache_only) if rgid else None
                return {"release_group": rg or release.get("release-group") or {}, "release": release}
            rg = self.mb.release_group(low, cache_only=cache_only)
            if rg:
                return {"release_group": rg, "release": {}}
        if not album:
            return None
        chosen = self.album_mbid(artist, album, cache_only=cache_only)
        if not chosen:
            return None
        rg = self.mb.release_group(chosen, cache_only=cache_only)
        return {"release_group": rg, "release": {}} if rg else None

    @staticmethod
    def pick_release_id(rg: dict[str, Any]) -> str:
        """Pick the canonical official release MBID for an already-loaded release group."""
        releases = [r for r in rg.get("releases") or [] if (r.get("status") or "").lower() in ("official", "")]
        releases = releases or rg.get("releases") or []
        releases.sort(key=lambda r: (_date_key(r.get("date")), 0 if r.get("country") in ("XW", "US", "GB") else 1))
        return releases[0]["id"] if releases else ""

    def release_for_rg(self, rg: dict[str, Any], cache_only: bool = False) -> dict[str, Any] | None:
        """Fetch the canonical official release for an already-loaded release group."""
        rid = self.pick_release_id(rg)
        return self.mb.release(rid, cache_only=cache_only) if rid else None

    def album(self, artist: str | None = None, album: str | None = None, mbid: str | None = None,
              cache_only: bool = False) -> dict[str, Any] | None:
        """Returns {"release_group": rg, "release": release-with-tracks} or None."""
        if mbid and is_mbid(mbid):
            mbid = mbid.lower()
            hit, cached_rg, is_stale = self.mb.release_group_cached(mbid)
            if hit and cached_rg:
                if is_stale and not cache_only and not self.cfg.offline:
                    self.mb.release_group(mbid)
                return self._with_release(cached_rg, cache_only)
            release = self.mb.release(mbid, cache_only=cache_only)
            if release:
                rgid = (release.get("release-group") or {}).get("id")
                rg = self.mb.release_group(rgid, cache_only=cache_only) if rgid else None
                return {"release_group": rg or release.get("release-group") or {}, "release": release}
            rg = self.mb.release_group(mbid, cache_only=cache_only)
            if rg:
                return self._with_release(rg, cache_only)
        if not album:
            return None
        chosen = self.album_mbid(artist, album, cache_only=cache_only)
        if not chosen:
            return None
        return self.album_from_rg(chosen, cache_only=cache_only)

    def _search_album(self, artist: str | None, album: str) -> str:
        data = self.mb.search_release_groups(album, artist, limit=25, participant=_participant_hint(artist))
        results = data.get("release-groups") or []
        pin = self.cfg.artist_mbids.get(artist or "", "")
        scores = {r["id"]: credit_rank(artist, r.get("artist-credit"), pin) for r in results}
        results = [r for r in results if scores[r["id"]] >= 2]
        if not results:
            return ""
        exact, n, nb = identity(album), norm(album), norm(base_title(album))

        def rank(r: dict[str, Any]) -> tuple:
            title = norm(r.get("title"))
            exactness = -1 if identity(r.get("title")) == exact else 2
            if exactness == 2 and n:
                if title == n:
                    exactness = 0
                elif nb and norm(base_title(r.get("title", ""))) == nb:
                    exactness = 1
            primary = PRIMARY_RANK.get((r.get("primary-type") or "other").lower(), 5)
            secondary = sum(SECONDARY_PENALTY.get(s.lower(), 1) for s in r.get("secondary-types") or [])
            return (exactness, -scores[r["id"]], secondary, primary, -int(r.get("score") or 0),
                    _date_key(r.get("first-release-date")))

        best = min(results, key=rank)
        if rank(best)[0] < 2 or similar(album, best.get("title", "")) >= 0.85:
            return best["id"]
        return ""

    def _with_release(self, rg: dict[str, Any], cache_only: bool) -> dict[str, Any]:
        return {"release_group": rg, "release": self.release_for_rg(rg, cache_only=cache_only) or {}}

    # ---- tracks ------------------------------------------------------------
    def track_mbid(self, artist: str | None, track: str, cache_only: bool = False) -> str:
        """Resolved recording MBID for an artist+track (cached), or ''."""
        key = self._title_key("track", artist, track)
        chosen = self._cached_choice(key)
        if chosen is None:
            if cache_only:
                return ""
            chosen = self._search_track(artist, track)
            self._remember(key, chosen)
        return chosen

    def track(self, artist: str | None = None, track: str | None = None, mbid: str | None = None,
              cache_only: bool = False) -> dict[str, Any] | None:
        """Full MB recording (artist-credits, releases w/ release-groups, tags) or None."""
        if mbid and is_mbid(mbid):
            rec = self.mb.recording(mbid.lower(), cache_only=cache_only)
            if rec:
                return rec
        if not track:
            return None
        chosen = self.track_mbid(artist, track, cache_only=cache_only)
        return self.mb.recording(chosen, cache_only=cache_only) if chosen else None

    def _remember_track_summary(self, entry: dict[str, Any]) -> dict[str, Any]:
        summary = {"id": entry["id"], "title": entry.get("title") or "",
                   "artist-credit": entry.get("artist-credit") or []}
        self.app.store.cache_put("resolve:track-summary:" + entry["id"], summary, self.cfg.cache_ttl)
        return summary

    def track_summary(self, artist: str | None = None, track: str | None = None, mbid: str | None = None,
                      cache_only: bool = False) -> dict[str, Any] | None:
        """Minimal recording {"id", "title", "artist-credit"} without an extra MB lookup when search suffices."""
        if mbid and is_mbid(mbid):
            rec = self.mb.recording(mbid.lower(), cache_only=cache_only)
            if rec:
                return rec
        if not track:
            return None
        key = self._title_key("track", artist, track)
        chosen = self._cached_choice(key)
        summary: dict[str, Any] | None = None
        if chosen is None:
            if cache_only:
                return None
            entry = self._search_track_entry(artist, track)
            chosen = entry["id"] if entry else ""
            self._remember(key, chosen)
            if entry:
                summary = self._remember_track_summary(entry)
        if not chosen:
            return None
        hit, cached, is_stale = self.mb.recording_cached(chosen)
        if hit:
            if cached and is_stale and not cache_only and not self.cfg.offline:
                self.mb.recording(chosen)
            return cached
        if summary is not None:
            return summary
        cached_summary = self.app.store.cache_get("resolve:track-summary:" + chosen)
        if isinstance(cached_summary, dict) and cached_summary.get("id"):
            return cached_summary
        return self.mb.recording(chosen, cache_only=cache_only)

    def _search_track_entry(self, artist: str | None, track: str) -> dict[str, Any] | None:
        # Popular songs have hundreds of equally-scored (often bootleg) recordings,
        # so first narrow by the resolved artist MBID and official album releases,
        # then widen.
        # Explicit featured credits rarely have an artist entity of their own.
        # Reuse a pin or cached result, otherwise go straight to recording search.
        arid = self.artist_mbid(artist, cache_only=bool(_FEATURE.search(artist))) if artist else ""
        attempts = []
        if arid:
            attempts.append(lambda: self.mb.search_recordings_by_artist_id(track, arid, True))
            attempts.append(lambda: self.mb.search_recordings_by_artist_id(track, arid, False))
        attempts.append(lambda: self.mb.search_recordings(track, artist, limit=50,
                                                         participant=_participant_hint(artist)))
        for attempt in attempts:
            chosen = self._pick_track_entry(artist, track, attempt().get("recordings") or [])
            if chosen:
                return chosen
        return None

    def _search_track(self, artist: str | None, track: str) -> str:
        entry = self._search_track_entry(artist, track)
        if not entry:
            return ""
        self._remember_track_summary(entry)
        return entry["id"]

    def _pick_track_entry(self, artist: str | None, track: str, results: list[dict[str, Any]]) -> dict[str, Any] | None:
        pin = self.cfg.artist_mbids.get(artist or "", "")
        ranked = [(credit_rank(artist, r.get("artist-credit"), pin), r) for r in results if not r.get("video")]
        results = [r for rank, r in ranked if rank]
        if not results:
            return None
        n, nb = norm(track), norm(base_title(track))
        title = identity(track)
        exact = [r for r in results if identity(r.get("title")) == title]
        loose_hits = (exact or [r for r in results if n and norm(r.get("title")) == n]
                      or [r for r in results if nb and norm(base_title(r.get("title", ""))) == nb])
        if loose_hits:
            scores = {r["id"]: rank for rank, r in ranked}
            best_credit = max(scores[r["id"]] for r in loose_hits)
            loose_hits = [r for r in loose_hits if scores[r["id"]] == best_credit]
            # Order by release evidence first (official studio album, earliest),
            # so the choice is sensible even when ListenBrainz popularity is
            # unavailable; popularity then decides among the candidates, since
            # ListenBrainz maps listens onto the canonical recording.
            with_releases = [r for r in loose_hits if r.get("releases")] or loose_hits
            with_releases.sort(key=recording_rank)
            return self._pick_by_popularity("recording", with_releases)
        for rank, candidate in sorted(ranked, key=lambda pair: -pair[0]):
            if (rank and int(candidate.get("score") or 0) >= 85
                    and similar(track, candidate.get("title", "")) >= 0.85):
                return candidate
        return None

    @staticmethod
    def best_release(recording: dict[str, Any], album_hint: str | None = None) -> dict[str, Any] | None:
        """Pick the canonical album release for a recording."""
        releases = recording.get("releases") or []
        if not releases:
            return None
        if album_hint:
            hinted = [r for r in releases if norm(r.get("title")) == norm(album_hint)]
            if hinted:
                releases = hinted

        return sorted(releases, key=release_rank)[0]
