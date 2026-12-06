"""Choosing the public (non-personal) tags shown for albums and artists.

One source supplies each tag list, the first that has data:

* albums: the Discogs master linked from the MusicBrainz release group, else the
  Discogs release linked from the chosen MB release (styles first, then
  genres), else TheAudioDB's album genre, else MusicBrainz tags and genres;
* artists: Discogs styles then genres counted once per distinct album over the
  artist's most-listened studio albums (MB release groups with a Discogs
  link), else TheAudioDB's artist genre, else MusicBrainz tags and genres.

Discogs is slow without a token (24 requests/minute here), so one API call
makes at most ``upstream.discogs_request_budget`` uncached Discogs lookups.
Lookups beyond that are queued for the background worker and used, from the
cache, by later calls. Results are never mixed across sources, so each list
has one clear attribution (``TagResult.links``).

Personal tags (``*.getTags``, ``*.addTags``) are local and untouched here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from .errors import UpstreamError
from .metadata import merged_tags
from .upstream.discogs import COOLDOWN_SKIP, LOOKUP_ERROR, discogs_links, genres_styles, page_url, web_url

log = logging.getLogger("lfmshim.tags")

PROVIDERS = {"discogs": "Discogs", "theaudiodb": "TheAudioDB", "musicbrainz": "MusicBrainz"}
MB_WEB = "https://musicbrainz.org"
WARM_MARK_TTL = 3600


@dataclass
class TagResult:
    tags: list[tuple[str, int]]
    provider: str  # a PROVIDERS key
    links: list[str] = field(default_factory=list)  # pages the tags came from, for attribution
    complete: bool = True  # False while Discogs lookups are still queued


class Budget:
    """Uncached Discogs lookups one API call may still make (None = unlimited)."""

    def __init__(self, n: int | None):
        self.left = n

    def take(self) -> bool:
        if self.left is None:
            return True
        if self.left <= 0:
            return False
        self.left -= 1
        return True


class TagSources:
    def __init__(self, app: Any):
        self.app = app
        self.cfg = app.config.upstream

    # ---- helpers -----------------------------------------------------------
    def budget(self) -> Budget:
        return Budget(self.cfg.discogs_request_budget)

    def _consume_prefetched(self, value: Any) -> tuple[dict[str, Any] | None, bool]:
        if value is COOLDOWN_SKIP or value is LOOKUP_ERROR:
            return None, (not self.cfg.offline and not self.app.discogs.in_auth_cooldown())
        return value, False

    def _discogs(self, kind: str, discogs_id: int, budget: Budget) -> tuple[dict[str, Any] | None, bool]:
        """(data, pending): pending means an uncached lookup was deferred."""
        d = self.app.discogs
        if not d.enabled:
            return None, False
        if not d.is_cached(kind, discogs_id):
            if self.cfg.offline or d.in_auth_cooldown():
                return None, False
            if d.in_cooldown():
                # Outage cooldown is transient: defer to background warmer instead of stalling.
                return None, True
            if not budget.take():
                return None, True
        # Background warm passes (unlimited budget) preserve transient failures and fresh FAILED
        # cache entries as incomplete so the outbox job retries after recovery instead of being dropped.
        err_sentinel = LOOKUP_ERROR if budget.left is None else None
        res = d.lookup(kind, discogs_id, cache_only=self.cfg.offline,
                       cooldown_default=COOLDOWN_SKIP, error_default=err_sentinel)
        return self._consume_prefetched(res)

    def _warm(self, kind: str, mbid: str, release_mbid: str = "") -> None:
        """Queue one background pass that fetches the deferred Discogs lookups."""
        if not mbid or self.cfg.offline:
            return
        mark = f"tagwarm:{kind}:{mbid}:{release_mbid}" if release_mbid else f"tagwarm:{kind}:{mbid}"
        store = self.app.store
        if store.cache_get(mark) is not None:
            return
        store.cache_put(mark, 1, WARM_MARK_TTL)
        payload: dict[str, Any] = {"task": "tags", "kind": kind, "mbid": mbid}
        if release_mbid:
            payload["release_mbid"] = release_mbid
        store.enqueue("enrich", payload, expires=self.app.now() + WARM_MARK_TTL)
        self.app.sync.wake()

    def warm(self, kind: str, mbid: str, release_mbid: str = "") -> None:
        """Background task: resolve the entity again and fetch all its lookups."""
        if self.app.discogs.in_cooldown() and not self.app.discogs.in_auth_cooldown():
            raise UpstreamError("discogs", "in outage cooldown")
        r = self.app.resolver
        res: TagResult | None = None
        if kind == "artist":
            a = r.artist(mbid=mbid)
            if a:
                res = self.artist(a, Budget(None))
        elif kind == "album":
            if release_mbid:
                data = r.album(mbid=release_mbid)
                if data:
                    res = self.album(data, Budget(None))
            else:
                rg = r.mb.release_group(mbid)
                if rg:
                    res = self.album({"release_group": rg, "release": {}}, Budget(None),
                                     load_release=lambda cache_only=False: r.release_for_rg(rg, cache_only=cache_only))
                else:
                    data = r.album(mbid=mbid)
                    if data:
                        res = self.album(data, Budget(None))
        if res is not None and not res.complete:
            raise UpstreamError("discogs", "deferred during outage cooldown")

    @staticmethod
    def _discogs_result(styles: list[str], genres: list[str], links: list[str]) -> TagResult:
        return TagResult([(t, 1) for t in styles + genres], "discogs", links)

    # ---- albums ------------------------------------------------------------
    def album(self, data: dict[str, Any], budget: Budget | None = None,
              load_release: Callable[..., dict[str, Any] | None] | None = None,
              prefetched: dict[tuple[str, int], Any] | None = None) -> TagResult:
        budget = budget or self.budget()
        rg, rel = data.get("release_group") or {}, data.get("release") or {}
        explicit_release_id = rel.get("id") or ""
        pending = False
        if self.app.discogs.enabled:
            master_links = [link for link in discogs_links(rg) if link[0] == "master"]
            tried = 0
            for kind, discogs_id in master_links[:2]:
                tried += 1
                if prefetched is not None and (kind, discogs_id) in prefetched:
                    d, deferred = self._consume_prefetched(prefetched[(kind, discogs_id)])
                else:
                    d, deferred = self._discogs(kind, discogs_id, budget)
                pending = pending or deferred
                styles, genres = genres_styles(d)
                if styles or genres:
                    return self._discogs_result(styles, genres, [page_url(d, kind, discogs_id)])
            if tried < 2:
                if not rel and load_release is not None:
                    # If Discogs budget is exhausted or Discogs is paused, only inspect
                    # an already-cached release; defer uncached MB release fetches to the warmer.
                    dg_auth_paused = self.app.discogs.in_auth_cooldown()
                    dg_outage_paused = self.app.discogs.in_cooldown() and not dg_auth_paused
                    budget_exhausted = budget.left is not None and budget.left <= 0
                    try:
                        rel = load_release(
                            cache_only=self.cfg.offline or dg_auth_paused or dg_outage_paused or budget_exhausted
                        ) or {}
                    except UpstreamError as exc:
                        if budget.left is None:
                            raise
                        log.info("album release lookup failed: %s", exc)
                        rel = {}
                    if not rel and not self.cfg.offline and not dg_auth_paused and (
                        budget_exhausted or dg_outage_paused
                    ):
                        pending = True
                release_links = [link for link in discogs_links(rel) if link[0] == "release"]
                for kind, discogs_id in release_links[:2 - tried]:
                    if prefetched is not None and (kind, discogs_id) in prefetched:
                        d, deferred = self._consume_prefetched(prefetched[(kind, discogs_id)])
                    else:
                        d, deferred = self._discogs(kind, discogs_id, budget)
                    pending = pending or deferred
                    styles, genres = genres_styles(d)
                    if styles or genres:
                        return self._discogs_result(styles, genres, [page_url(d, kind, discogs_id)])
        if pending:
            self._warm("album", rg.get("id") or explicit_release_id, release_mbid=explicit_release_id)
        fallback = self._album_fallback(rg, rel)
        fallback.complete = not pending
        return fallback

    def _album_fallback(self, rg: dict[str, Any], rel: dict[str, Any]) -> TagResult:
        if rg.get("id"):
            hit = self.app.tadb.genre("album", self.app.tadb.album(rg["id"], cache_only=self.cfg.offline))
            if hit:
                return TagResult([(hit[0], 1)], "theaudiodb", [hit[1]])
        entity = rg or rel
        kind = "release-group" if rg else "release"
        link = [f"{MB_WEB}/{kind}/{entity['id']}"] if entity.get("id") else []
        return TagResult(merged_tags(entity), "musicbrainz", link)

    # ---- artists -----------------------------------------------------------
    def artist(self, a: dict[str, Any], budget: Budget | None = None) -> TagResult:
        budget = budget or self.budget()
        result = self._artist_discogs(a, budget)
        if result and result.tags:
            return result
        pending = bool(result and not result.complete)
        fallback = self._artist_fallback(a)
        fallback.complete = not pending
        return fallback

    def _artist_fallback(self, a: dict[str, Any]) -> TagResult:
        mbid = a.get("id") or ""
        if mbid:
            hit = self.app.tadb.genre("artist", self.app.tadb.artist(mbid, cache_only=self.cfg.offline))
            if hit:
                return TagResult([(hit[0], 1)], "theaudiodb", [hit[1]])
        return TagResult(merged_tags(a), "musicbrainz", [f"{MB_WEB}/artist/{mbid}"] if mbid else [])

    def _artist_albums(self, mbid: str, *, cache_only: bool = False) -> list[dict[str, Any]]:
        """Distinct studio albums with a Discogs link, most listened first."""
        effective_cache_only = cache_only or self.cfg.offline
        try:
            rgs = self.app.mb.artist_albums(mbid, cache_only=effective_cache_only)
        except UpstreamError as exc:
            log.info("artist albums unavailable: %s", exc)
            return []
        rgs = [r for r in rgs if r.get("id")]
        rgs = [r for r in rgs if not r.get("secondary-types")] or rgs
        pop: dict[str, dict[str, int]] = {}
        lb = self.app.lb
        if lb is not None and len(rgs) > 1:
            try:
                pop = lb.release_group_popularity(
                    [r["id"] for r in rgs], self.cfg.popularity_cache_ttl, cache_only=effective_cache_only
                )
            except UpstreamError:
                pop = {}
        order = {r["id"]: i for i, r in enumerate(rgs)}
        rgs.sort(key=lambda r: (-(pop.get(r["id"]) or {}).get("listeners", 0),
                                r.get("first-release-date") or "9999", order[r["id"]]))
        return rgs

    def _artist_discogs(self, a: dict[str, Any], budget: Budget) -> TagResult | None:
        mbid = a.get("id") or ""
        limit = self.cfg.discogs_artist_albums
        if not mbid or not limit or not self.app.discogs.enabled:
            return None
        dg_auth_paused = self.app.discogs.in_auth_cooldown()
        dg_outage_paused = self.app.discogs.in_cooldown() and not dg_auth_paused
        dg_paused = dg_auth_paused or dg_outage_paused
        picked: list[tuple[str, int]] = []
        rgs = self._artist_albums(mbid, cache_only=dg_paused)
        for rg in rgs:
            links = discogs_links(rg)
            link = next((x for x in links if x[0] == "master"), None) or next(
                (x for x in links if x[0] == "release"), None)
            if link and link not in picked:
                picked.append(link)
            if len(picked) >= limit:
                break
        # Prefetch up to the foreground budget of uncached Discogs items in
        # parallel on the dedicated Discogs pool (never occupying app.pool),
        # retaining results by key for deterministic aggregation below.
        prefetched: dict[tuple[str, int], Any] = {}
        dg_pool = getattr(self.app, "discogs_pool", None)
        if not self.cfg.offline and not dg_paused and budget.left is not None and budget.left > 1 and dg_pool is not None:
            to_prefetch: list[tuple[str, int]] = []
            for kind, discogs_id in picked:
                if not self.app.discogs.is_cached(kind, discogs_id):
                    to_prefetch.append((kind, discogs_id))
                    if len(to_prefetch) >= budget.left:
                        break
            if len(to_prefetch) > 1:
                prio = self.app.http._current_priority()

                def _run_lookup(k: str, i: int) -> Any:
                    with self.app.http.with_priority(prio):
                        return self.app.discogs.lookup(k, i, cooldown_default=COOLDOWN_SKIP)

                submitted: list[tuple[tuple[str, int], Any]] = []
                try:
                    for item in to_prefetch:
                        submitted.append((item, dg_pool.submit(_run_lookup, item[0], item[1])))
                except RuntimeError:
                    for _, fut in submitted:
                        fut.cancel()
                for item, fut in submitted:
                    try:
                        prefetched[item] = fut.result()
                        budget.take()
                    except Exception as exc:
                        log.info("discogs prefetch %s/%d skipped: %s", item[0], item[1], type(exc).__name__)

        styles: dict[str, list[Any]] = {}
        genres: dict[str, list[Any]] = {}
        counted: set[tuple[str, int]] = set()
        used: list[str] = []
        pending = bool(dg_outage_paused and not self.cfg.offline and not rgs)
        for kind, discogs_id in picked:
            if (kind, discogs_id) in prefetched:
                d, deferred = self._consume_prefetched(prefetched[(kind, discogs_id)])
            else:
                d, deferred = self._discogs(kind, discogs_id, budget)
            pending = pending or deferred
            if not d:
                continue
            # Two release groups may point into the same Discogs master.
            key = ("master", int(d["master_id"])) if kind == "release" and d.get("master_id") else (kind, discogs_id)
            album_styles, album_genres = genres_styles(d)
            if key in counted or not (album_styles or album_genres):
                continue
            counted.add(key)
            used.append(page_url(d, kind, discogs_id))
            for names, bucket in ((album_styles, styles), (album_genres, genres)):
                for name in names:  # once per album: genres_styles de-duplicates
                    entry = bucket.setdefault(name.casefold(), [name, 0, len(bucket)])
                    entry[1] += 1
        if pending:
            self._warm("artist", mbid)
        if not counted:
            return TagResult([], "discogs", [], complete=not pending)

        def ranked(bucket: dict[str, list[Any]], skip: set[str]) -> list[tuple[str, int]]:
            rows = sorted((e for k, e in bucket.items() if k not in skip), key=lambda e: (-e[1], e[2]))
            return [(e[0], e[1]) for e in rows]

        tags = ranked(styles, set()) + ranked(genres, set(styles))
        artist_pages = [web_url("artist", i) for k, i in discogs_links(a) if k == "artist"][:1]
        return TagResult(tags, "discogs", artist_pages + used, complete=not pending)


def sources_view(result: TagResult) -> list[dict[str, str]]:
    """The opt-in ``source`` elements (``tagsources=1``) for a tag list."""
    name = PROVIDERS[result.provider]
    return [{"name": name, "provider": result.provider, "url": url} for url in result.links]
