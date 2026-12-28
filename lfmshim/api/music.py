"""artist.*, album.* and track.* read methods (and their personal-tag writes)."""

from __future__ import annotations

from concurrent.futures import Future
import threading
from typing import Any

from ..errors import INVALID_PARAMS, LastFmError, UpstreamError, not_found
from ..metadata import Resolver, credit_name, merged_tags, norm, credited_artist
from ..relations import SOURCES
from ..render import JsonInt, json_int_or_null
from .common import (artist_images, cover_images, images, lfm_url, opensearch, paging_attr, tag_url, toptags,
                     user_url, wiki)
from .registry import Request, method
from ..tags import TagResult, sources_view
from ..upstream.discogs import COOLDOWN_SKIP as DISCOGS_COOLDOWN_SKIP, discogs_links
from ..upstream.musicbrainz import is_mbid

STREAMABLE = {"#text": "0", "fulltrack": "0"}


def match_score(score: float, top: float) -> str:
    """Last.fm-style match string: "1" for the top result, else up to 6 decimals."""
    text = f"{score / top:.6f}".rstrip("0").rstrip(".")
    return text or "0"


# ---------------------------------------------------------------------------
# shared views
# ---------------------------------------------------------------------------
def _resolver(req: Request) -> Resolver:
    return req.app.resolver


def _user_for(req: Request) -> str | None:
    """The user for personalised fields: ``username`` param, else the session."""
    name = req.get("username") or req.user
    if name and req.app.store.get_user(name):
        return req.app.store.get_user(name)["name"]
    return None


def artist_ref(name: str, mbid: str = "") -> dict[str, Any]:
    return {"name": name, "mbid": mbid or "", "url": lfm_url(name)}


def artist_image_list(req: Request, mbid: str, cache_only: bool = False) -> list[dict[str, str]]:
    return artist_images(req.app.tadb.artist_images(mbid, cache_only=cache_only)) if mbid else images()


def album_cover(req: Request, rg_mbid: str = "", release_mbid: str = "", cache_only: bool = False
                ) -> list[dict[str, str]]:
    caa = req.app.caa
    cover, failed = caa.front_status("release-group", rg_mbid, cache_only=cache_only) if rg_mbid else ({}, False)
    if not cover and release_mbid:
        cover = caa.front("release", release_mbid, cache_only=cache_only or failed)
    return cover_images(cover)


CAA_BASE = "https://coverartarchive.org"


def caa_direct(release_mbid: str | None, caa_id: Any) -> list[dict[str, str]]:
    """Image URLs from ListenBrainz's caa_release_mbid/caa_id without a lookup."""
    if not release_mbid or not caa_id:
        return images()
    base = f"{CAA_BASE}/release/{release_mbid}/{caa_id}"
    return images(f"{base}-250.jpg", f"{base}-500.jpg", f"{base}-1200.jpg")


def _popularity(req: Request, kind: str, mbid: str) -> dict[str, int]:
    lb = req.app.lb
    if not mbid or lb is None or req.app.config.upstream.offline:
        return {"listeners": 0, "playcount": 0}
    fn = {"artist": lb.artist_popularity, "recording": lb.recording_popularity,
          "release-group": lb.release_group_popularity}[kind]
    try:
        return fn([mbid], req.app.config.upstream.popularity_cache_ttl).get(mbid) or {"listeners": 0, "playcount": 0}
    except UpstreamError:
        return {"listeners": 0, "playcount": 0}


def _bulk_popularity(req: Request, kind: str, mbids: list[str]) -> dict[str, dict[str, int]]:
    lb = req.app.lb
    if lb is None or req.app.config.upstream.offline:
        return {}
    fn = {"artist": lb.artist_popularity, "recording": lb.recording_popularity,
          "release-group": lb.release_group_popularity}[kind]
    try:
        return fn(mbids, req.app.config.upstream.popularity_cache_ttl)
    except UpstreamError:
        return {}


def resolve_artist_summary(req: Request) -> dict[str, str]:
    mbid, name = req.get("mbid"), req.get("artist")
    if not mbid and not name:
        raise not_found("artist")
    data = _resolver(req).artist_summary(name=name, mbid=mbid)
    if not data:
        raise not_found("artist")
    return data


def resolve_track_summary(req: Request) -> dict[str, Any]:
    mbid, artist, track = req.get("mbid"), req.get("artist"), req.get("track")
    if not mbid and not (artist and track):
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - Your request is missing a required parameter")
    data = _resolver(req).track_summary(artist=artist, track=track, mbid=mbid)
    if not data:
        raise not_found("track")
    return data


def resolve_artist(req: Request) -> dict[str, Any]:
    mbid, name = req.get("mbid"), req.get("artist")
    if not mbid and not name:
        raise not_found("artist")
    data = _resolver(req).artist(name=name, mbid=mbid)
    if not data:
        raise not_found("artist")
    return data


def resolve_album(req: Request) -> dict[str, Any]:
    mbid, artist, album = req.get("mbid"), req.get("artist"), req.get("album")
    if not mbid and not (artist and album):
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - Your request is missing a required parameter")
    data = _resolver(req).album(artist=artist, album=album, mbid=mbid)
    if not data:
        raise not_found("album")
    return data


def resolve_track(req: Request) -> dict[str, Any]:
    mbid, artist, track = req.get("mbid"), req.get("artist"), req.get("track")
    if not mbid and not (artist and track):
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - Your request is missing a required parameter")
    data = _resolver(req).track(artist=artist, track=track, mbid=mbid)
    if not data:
        raise not_found("track")
    return data


def tag_block(req: Request, result: TagResult, limit: int, with_count: bool = False) -> dict[str, Any]:
    """A ``tags``/``toptags`` body. ``tagsources=1`` (a shim extension, off by
    default so strict clients see the standard shape) adds ``source`` elements
    naming where the tags came from; each tag's ``url`` stays a tag page."""
    block: dict[str, Any] = {"tag": toptags(result.tags, limit, with_count=with_count)}
    if req.bool("tagsources"):
        block["source"] = sources_view(result)
    return block


def _similar_artists(req: Request, mbid: str, limit: int, cache_only_images: bool = True) -> list[dict[str, Any]]:
    lb = req.app.lb
    if not mbid or lb is None or req.app.config.upstream.offline:
        return []
    try:
        rows = lb.similar_artists(mbid, req.app.config.upstream.popularity_cache_ttl)
    except UpstreamError:
        return []
    rows = [r for r in rows if r.get("name") or r.get("artist_name")][:limit]
    top = max((float(r.get("score") or 0) for r in rows), default=0) or 1
    out = []
    for r in rows:
        name = r.get("name") or r.get("artist_name")
        m = r.get("artist_mbid") or ""
        out.append({"name": name, "mbid": m, "match": match_score(float(r.get("score") or 0), top),
                    "url": lfm_url(name), "image": artist_image_list(req, m, cache_only=cache_only_images),
                    "streamable": "0"})
    return out


def _submit(pending: list[Future[Any]], pool: Any, fn: Any, *args: Any, **kwargs: Any) -> Future[Any]:
    fut = pool.submit(fn, *args, **kwargs)
    pending.append(fut)
    return fut


def _drain(futures: list[Future[Any]]) -> None:
    """Cancel unstarted futures and settle running ones without hanging on executor shutdown."""
    for f in futures:
        f.cancel()
    for f in futures:
        try:
            f.result()
        except BaseException:
            pass


# ---------------------------------------------------------------------------
# artist.*
# ---------------------------------------------------------------------------
@method("artist.getInfo", notes="MusicBrainz + Wikipedia bio + TheAudioDB image + ListenBrainz stats/similar")
def artist_get_info(req: Request):
    pool = req.app.pool
    mbid_param, name_param = req.get("mbid"), req.get("artist")
    if not mbid_param and not name_param:
        raise not_found("artist")
    pending: list[Future[Any]] = []
    try:
        if not mbid_param and name_param:
            chosen = _resolver(req).artist_mbid(name_param)
            if not chosen:
                raise not_found("artist")
            # Run fast enrichment in the pool while the handler thread handles
            # MusicBrainz/Discogs work, keeping rate-limited MB/Discogs calls
            # from saturating the shared pool.
            f_pop = _submit(pending, pool, _popularity, req, "artist", chosen)
            f_img = _submit(pending, pool, artist_image_list, req, chosen)
            f_sim = _submit(pending, pool, _similar_artists, req, chosen, 5)
            a = req.app.mb.artist(chosen)
            if not a:
                raise not_found("artist")
            if a["id"] != chosen:
                mbid = a["id"]
                f_pop = _submit(pending, pool, _popularity, req, "artist", mbid)
                f_img = _submit(pending, pool, artist_image_list, req, mbid)
                f_sim = _submit(pending, pool, _similar_artists, req, mbid, 5)
        else:
            a = resolve_artist(req)
            mbid = a["id"]
            f_pop = _submit(pending, pool, _popularity, req, "artist", mbid)
            f_img = _submit(pending, pool, artist_image_list, req, mbid)
            f_sim = _submit(pending, pool, _similar_artists, req, mbid, 5)

        name, mbid = a["name"], a["id"]
        f_bio = _submit(pending, pool, req.app.wiki.summary, a, "artist")
        tags_res = req.app.tag_sources.artist(a)

        user = _user_for(req)
        userplaycount = req.app.store.playcount(user, name) if user else None

        pop = f_pop.result()
        img = f_img.result()
        sim = f_sim.result()
        bio_summary = f_bio.result()
    finally:
        _drain(pending)

    stats: dict[str, Any] = {"listeners": pop["listeners"], "playcount": pop["playcount"]}
    if userplaycount is not None:
        stats["userplaycount"] = userplaycount
    out: dict[str, Any] = {
        "name": name, "mbid": mbid, "url": lfm_url(name), "image": img,
        "streamable": "0", "ontour": "0", "stats": stats,
        "similar": {"artist": [{k: v for k, v in s.items() if k in ("name", "url", "image")} for s in sim]},
        "tags": tag_block(req, tags_res, 5),
    }
    bio = wiki(bio_summary, lfm_url(name), req.app.now())
    out["bio"] = bio or {"links": {"link": {"#text": "", "rel": "original", "href": lfm_url(name) + "/+wiki"}},
                         "published": "", "summary": "", "content": ""}
    return {"artist": out}


@method("artist.getCorrection")
def artist_get_correction(req: Request):
    name = req.require("artist")
    a = _resolver(req).artist_summary(name=name)
    if not a:
        raise not_found("artist")
    if a["name"] == name:
        return {"corrections": {}}
    return {"corrections": {"correction": {"artist": artist_ref(a["name"], a["id"]), "@attr": {"index": "0"}}}}


@method("artist.getSimilar", support="approximate",
        notes="ListenBrainz Labs session-based similarity; match is score normalised to the top result")
def artist_get_similar(req: Request):
    a = resolve_artist_summary(req)
    limit = req.int("limit", 100, minimum=1, maximum=250)
    return {"similarartists": {"artist": _similar_artists(req, a["id"], limit), "@attr": {"artist": a["name"]}}}


@method("artist.getTopTracks", support="approximate", notes="ListenBrainz top recordings for the artist")
def artist_get_top_tracks(req: Request):
    a = resolve_artist_summary(req)
    page, limit = req.paging(50, 1000)
    rows = []
    if req.app.lb is not None and not req.app.config.upstream.offline:
        try:
            rows = req.app.lb.top_recordings_for_artist(a["id"], req.app.config.upstream.popularity_cache_ttl)
        except UpstreamError:
            rows = []
    total = len(rows)
    chunk = rows[(page - 1) * limit: page * limit]
    tracks = []
    for i, r in enumerate(chunk, start=(page - 1) * limit + 1):
        name = r.get("recording_name") or ""
        tracks.append({
            "name": name, "playcount": int(r.get("total_listen_count") or 0),
            "listeners": int(r.get("total_user_count") or 0), "mbid": r.get("recording_mbid") or "",
            "url": lfm_url(a["name"], "_", name), "streamable": dict(STREAMABLE),
            "artist": artist_ref(a["name"], a["id"]),
            "image": caa_direct(r.get("caa_release_mbid"), r.get("caa_id")),
            "@attr": {"rank": i},
        })
    return {"toptracks": {"track": tracks, "@attr": paging_attr(page, limit, total, artist=a["name"])}}


@method("artist.getTopAlbums", support="approximate", notes="ListenBrainz top release groups for the artist")
def artist_get_top_albums(req: Request):
    a = resolve_artist_summary(req)
    page, limit = req.paging(50, 1000)
    rows = []
    if req.app.lb is not None and not req.app.config.upstream.offline:
        try:
            rows = req.app.lb.top_release_groups_for_artist(a["id"], req.app.config.upstream.popularity_cache_ttl)
        except UpstreamError:
            rows = []
    total = len(rows)
    albums = []
    for i, r in enumerate(rows[(page - 1) * limit: page * limit], start=(page - 1) * limit + 1):
        rg = r.get("release_group") or {}
        name = rg.get("name") or (r.get("release") or {}).get("name") or ""
        albums.append({
            "name": name, "playcount": int(r.get("total_listen_count") or 0),
            "mbid": r.get("release_group_mbid") or "", "url": lfm_url(a["name"], name),
            "artist": artist_ref(a["name"], a["id"]),
            "image": caa_direct(rg.get("caa_release_mbid"), rg.get("caa_id")),
            "@attr": {"rank": i},
        })
    return {"topalbums": {"album": albums, "@attr": paging_attr(page, limit, total, artist=a["name"])}}


@method("artist.getTopTags", notes="Discogs styles/genres counted per album, else TheAudioDB genre, else "
                                   "MusicBrainz tags+genres")
def artist_get_top_tags(req: Request):
    a = resolve_artist(req)
    block = tag_block(req, req.app.tag_sources.artist(a), 100, with_count=True)
    return {"toptags": {**block, "@attr": {"artist": a["name"]}}}


@method("artist.search", support="approximate",
        notes="MusicBrainz relevance ranking (not popularity); listeners from ListenBrainz")
def artist_search(req: Request):
    q = req.require("artist")
    page, limit = req.paging(30, 100)
    data = req.app.mb.search_artists(q, limit=limit, offset=(page - 1) * limit)
    arts = data.get("artists") or []
    pop = _bulk_popularity(req, "artist", [a["id"] for a in arts])
    matches = [{"name": a["name"], "listeners": pop.get(a["id"], {}).get("listeners", 0), "mbid": a["id"],
                "url": lfm_url(a["name"]), "streamable": "0",
                "image": artist_image_list(req, a["id"], cache_only=True)} for a in arts]
    return {"results": opensearch({"searchTerms": q}, int(data.get("count") or len(arts)), page, limit,
                                  "artistmatches", {"artist": matches}, q)}


# ---------------------------------------------------------------------------
# album.*
# ---------------------------------------------------------------------------
def _album_names(data: dict[str, Any]) -> tuple[str, str, str, str]:
    rg, rel = data["release_group"] or {}, data["release"] or {}
    title = rel.get("title") or rg.get("title") or ""
    credits = rg.get("artist-credit") or rel.get("artist-credit")
    artist = credit_name(credits)
    return title, artist, rel.get("id") or "", rg.get("id") or ""


def _album_description(req: Request, rg: dict[str, Any]) -> dict[str, Any] | None:
    """Wiki summary for a release group: Wikipedia, else TheAudioDB's album description."""
    found = req.app.wiki.summary(rg, "release-group")
    if found is None and rg.get("id") and req.app.tadb.enabled:
        found = req.app.tadb.album_description(rg["id"], req.app.config.upstream.wikipedia_lang)
    return found


def _load_album_from_rg(
    req: Request,
    pending: list[Future[Any]],
    cb_lock: threading.Lock,
    abandoned: list[bool],
    rg: dict[str, Any],
    f_pop: Future[Any] | None = None,
    f_cover_rg: Future[Any] | None = None,
) -> tuple[dict[str, Any], Future[Any], list[dict[str, str]], Future[Any], TagResult]:
    """Load an album's canonical release while overlapping wiki, tags, and cover lookups."""
    pool = req.app.pool
    rg_mbid = rg.get("id") or ""
    if f_pop is None:
        f_pop = _submit(pending, pool, _popularity, req, "release-group", rg_mbid)
    if f_cover_rg is None:
        f_cover_rg = _submit(pending, pool, req.app.caa.front_status, "release-group", rg_mbid)

    f_wiki = _submit(pending, pool, _album_description, req, rg)
    budget = req.app.tag_sources.budget()
    f_dg_master: Future[Any] | None = None
    dg_master_key: tuple[str, int] | None = None
    f_tadb: Future[Any] | None = None
    if not req.app.config.upstream.offline:
        if req.app.discogs.enabled and not req.app.discogs.in_cooldown():
            master_links = [link for link in discogs_links(rg) if link[0] == "master"]
            if master_links and not req.app.discogs.is_cached(*master_links[0]) and budget.take():
                dg_master_key = master_links[0]
                f_dg_master = _submit(
                    pending, req.app.discogs_pool, req.app.discogs.lookup,
                    dg_master_key[0], dg_master_key[1], cooldown_default=DISCOGS_COOLDOWN_SKIP,
                )
        elif rg_mbid and req.app.tadb.enabled:
            f_tadb = _submit(pending, pool, req.app.tadb.album, rg_mbid)

    planned_release_id = _resolver(req).pick_release_id(rg)
    rel_cover_holder: list[Future[Any]] = []
    rel_cover_claimed = [False]
    if planned_release_id:
        def _maybe_start_rel_cover(done_fut: Future[Any]) -> None:
            if done_fut.cancelled() or done_fut.exception() is not None:
                return
            cover_rg, failed_rg = done_fut.result()
            if not cover_rg and not failed_rg and not req.app.http.service_in_cooldown("coverart"):
                with cb_lock:
                    if not abandoned[0] and not rel_cover_claimed[0] and not rel_cover_holder:
                        try:
                            fut = pool.submit(req.app.caa.front, "release", planned_release_id)
                        except RuntimeError:
                            return
                        pending.append(fut)
                        rel_cover_holder.append(fut)

        f_cover_rg.add_done_callback(_maybe_start_rel_cover)

    rel = _resolver(req).release_for_rg(rg) or {}
    data = {"release_group": rg, "release": rel}
    _, _, release_mbid, _ = _album_names(data)
    prefetched_dg: dict[tuple[str, int], Any] | None = None
    if f_dg_master is not None and dg_master_key is not None:
        prefetched_dg = {dg_master_key: f_dg_master.result()}
    if f_tadb is not None:
        f_tadb.result()
    tags_res = req.app.tag_sources.album(data, budget=budget, prefetched=prefetched_dg)

    cover_dict, cover_failed = f_cover_rg.result()
    if not cover_dict and release_mbid:
        with cb_lock:
            rel_cover_claimed[0] = True
            f_cover_rel = rel_cover_holder[0] if rel_cover_holder else None
        if f_cover_rel is not None and release_mbid == planned_release_id:
            cover_dict = f_cover_rel.result()
        else:
            cover_dict = req.app.caa.front("release", release_mbid, cache_only=cover_failed)
    return data, f_pop, cover_images(cover_dict), f_wiki, tags_res


@method("album.getInfo", notes="MusicBrainz release group + earliest official release; CAA cover; "
                                "Wikipedia wiki, else TheAudioDB or Bandcamp description")
def album_get_info(req: Request):
    pool = req.app.pool
    mbid_param, artist_param, album_param = req.get("mbid"), req.get("artist"), req.get("album")
    if not mbid_param and not (artist_param and album_param):
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - Your request is missing a required parameter")
    pending: list[Future[Any]] = []
    cb_lock = threading.Lock()
    abandoned = [False]
    try:
        data: dict[str, Any] | None = None
        f_pop: Future[Any]
        f_wiki: Future[Any]
        cover: list[dict[str, str]]
        tags_res: TagResult

        if mbid_param and is_mbid(mbid_param):
            low = mbid_param.lower()
            hit, cached_rg, is_stale = req.app.mb.release_group_cached(low)
            if hit and cached_rg:
                if is_stale and not req.app.config.upstream.offline:
                    req.app.mb.release_group(low)
                data, f_pop, cover, f_wiki, tags_res = _load_album_from_rg(
                    req, pending, cb_lock, abandoned, cached_rg
                )
            else:
                release = req.app.mb.release(low)
                if release:
                    rel_id = release.get("id") or low
                    rgid = (release.get("release-group") or {}).get("id") or ""
                    f_pop = _submit(pending, pool, _popularity, req, "release-group", rgid)
                    f_cover = _submit(pending, pool, album_cover, req, rgid, rel_id)
                    f_tadb_rel: Future[Any] | None = None
                    if (rgid and not req.app.config.upstream.offline and req.app.tadb.enabled
                            and (not req.app.discogs.enabled or req.app.discogs.in_cooldown())):
                        f_tadb_rel = _submit(pending, pool, req.app.tadb.album, rgid)
                    rg = req.app.mb.release_group(rgid) if rgid else None
                    eff_rg = rg or release.get("release-group") or {}
                    eff_rg_id = eff_rg.get("id") or rgid
                    if eff_rg_id and eff_rg_id != rgid:
                        f_pop.cancel()
                        f_cover.cancel()
                        if f_tadb_rel is not None:
                            f_tadb_rel.cancel()
                            f_tadb_rel = None
                        f_pop = _submit(pending, pool, _popularity, req, "release-group", eff_rg_id)
                        f_cover = _submit(pending, pool, album_cover, req, eff_rg_id, rel_id)
                    data = {"release_group": eff_rg, "release": release}
                    f_wiki = _submit(pending, pool, _album_description, req, eff_rg)
                    if f_tadb_rel is not None:
                        f_tadb_rel.result()
                    tags_res = req.app.tag_sources.album(data)
                    cover = f_cover.result()
                else:
                    rg = req.app.mb.release_group(low)
                    if rg:
                        data, f_pop, cover, f_wiki, tags_res = _load_album_from_rg(
                            req, pending, cb_lock, abandoned, rg
                        )

        if data is None:
            if not album_param:
                raise not_found("album")
            chosen = _resolver(req).album_mbid(artist_param, album_param)
            if not chosen:
                raise not_found("album")
            f_pop_s1 = _submit(pending, pool, _popularity, req, "release-group", chosen)
            f_cover_rg = _submit(pending, pool, req.app.caa.front_status, "release-group", chosen)
            rg = req.app.mb.release_group(chosen)
            if not rg:
                raise not_found("album")
            rg_mbid = rg.get("id") or chosen
            if rg_mbid != chosen:
                f_pop_s1.cancel()
                f_cover_rg.cancel()
                f_pop_s1 = _submit(pending, pool, _popularity, req, "release-group", rg_mbid)
                f_cover_rg = _submit(pending, pool, req.app.caa.front_status, "release-group", rg_mbid)
            data, f_pop, cover, f_wiki, tags_res = _load_album_from_rg(
                req, pending, cb_lock, abandoned, rg, f_pop=f_pop_s1, f_cover_rg=f_cover_rg
            )

        title, artist, release_mbid, rg_mbid = _album_names(data)
        user = _user_for(req)
        userplaycount = req.app.store.playcount(user, artist, album=title) if user else None

        wiki_summary = f_wiki.result()
        if wiki_summary is None:
            # Bandcamp links sit on releases, so this waits for the release.
            wiki_summary = req.app.bandcamp.description(data["release"], data["release_group"])
        pop = f_pop.result()
    finally:
        with cb_lock:
            abandoned[0] = True
            to_drain = list(pending)
        _drain(to_drain)

    rel = data["release"] or {}
    tracks = []
    rank = 0
    for medium in rel.get("media") or []:
        for t in medium.get("tracks") or []:
            rank += 1
            credits = t.get("artist-credit") or (t.get("recording") or {}).get("artist-credit")
            pa = credited_artist(credits) if credits else {"name": artist, "mbid": ""}
            tname = t.get("title") or (t.get("recording") or {}).get("title") or ""
            length = t.get("length") or (t.get("recording") or {}).get("length")
            # Observed live: duration and @attr.rank are JSON numbers here
            # (unlike most Last.fm values); an unknown duration is null.
            tracks.append({"streamable": dict(STREAMABLE),
                           "duration": json_int_or_null(int(length / 1000) if length else None),
                           "url": lfm_url(pa["name"] or artist, "_", tname), "name": tname,
                           "@attr": {"rank": JsonInt(rank)},
                           "artist": artist_ref(pa["name"] or artist, pa["mbid"])})
    out: dict[str, Any] = {
        "artist": artist, "mbid": release_mbid or rg_mbid, "tags": tag_block(req, tags_res, 5),
        "name": title, "image": cover,
        "tracks": {"track": tracks}, "listeners": pop["listeners"], "playcount": pop["playcount"],
        "url": lfm_url(artist, title),
    }
    if userplaycount is not None:
        out["userplaycount"] = userplaycount
    w = wiki(wiki_summary, lfm_url(artist, title), req.app.now())
    if w:
        out["wiki"] = {k: w[k] for k in ("published", "summary", "content")}
    return {"album": out}


@method("album.getTopTags", notes="Discogs master/release styles then genres, else TheAudioDB genre, else "
                                  "MusicBrainz release-group tags+genres")
def album_get_top_tags(req: Request):
    mbid, artist_p, album_p = req.get("mbid"), req.get("artist"), req.get("album")
    if not mbid and not (artist_p and album_p):
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - Your request is missing a required parameter")
    r = _resolver(req)
    data = r.album_rg(artist=artist_p, album=album_p, mbid=mbid)
    if not data:
        raise not_found("album")
    rg = data.get("release_group") or {}

    def load_release(cache_only: bool = False) -> dict[str, Any] | None:
        if data.get("release"):
            return data["release"]
        rel = r.release_for_rg(rg, cache_only=cache_only or req.app.config.upstream.offline)
        if rel:
            data["release"] = rel
        return rel

    block = tag_block(req, req.app.tag_sources.album(data, load_release=load_release if rg else None),
                      100, with_count=True)
    title, artist, _, _ = _album_names(data)
    if (not title or not artist) and rg and not data.get("release"):
        try:
            load_release(cache_only=req.app.config.upstream.offline)
        except UpstreamError:
            pass
        title, artist, _, _ = _album_names(data)
    return {"toptags": {**block, "@attr": {"artist": artist, "album": title}}}


@method("album.search", support="approximate", notes="MusicBrainz release-group relevance ranking")
def album_search(req: Request):
    q = req.require("album")
    page, limit = req.paging(30, 100)
    data = req.app.mb.search_release_groups(q, None, limit=limit, offset=(page - 1) * limit)
    rgs = data.get("release-groups") or []
    matches = []
    for r in rgs:
        artist = credit_name(r.get("artist-credit"))
        matches.append({"name": r.get("title", ""), "artist": artist, "url": lfm_url(artist, r.get("title", "")),
                        "image": album_cover(req, r["id"], cache_only=True), "streamable": "0", "mbid": r["id"]})
    return {"results": opensearch({"searchTerms": q}, int(data.get("count") or len(rgs)), page, limit,
                                  "albummatches", {"album": matches}, q)}


# ---------------------------------------------------------------------------
# track.*
# ---------------------------------------------------------------------------
def _track_core(rec: dict[str, Any]) -> tuple[str, dict[str, str]]:
    credits = rec.get("artist-credit")
    return rec.get("title") or "", credited_artist(credits)


@method("track.getInfo", notes="MusicBrainz recording; album = canonical official album release")
def track_get_info(req: Request):
    pool = req.app.pool
    mbid_param, artist_param, track_param = req.get("mbid"), req.get("artist"), req.get("track")
    if not mbid_param and not (artist_param and track_param):
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - Your request is missing a required parameter")
    pending: list[Future[Any]] = []
    try:
        if not mbid_param:
            chosen = _resolver(req).track_mbid(artist_param, track_param)
            if not chosen:
                raise not_found("track")
            f_pop = _submit(pending, pool, _popularity, req, "recording", chosen)
            rec = req.app.mb.recording(chosen)
            if not rec:
                raise not_found("track")
            if rec["id"] != chosen:
                f_pop = _submit(pending, pool, _popularity, req, "recording", rec["id"])
        else:
            rec = resolve_track(req)
            f_pop = _submit(pending, pool, _popularity, req, "recording", rec["id"])

        name, artist = _track_core(rec)
        release = Resolver.best_release(rec, req.get("album"))
        f_cover: Future[Any] | None = None
        if release:
            rg = release.get("release-group") or {}
            f_cover = _submit(pending, pool, album_cover, req, rg.get("id", ""), release.get("id", ""))
        wiki_summary = req.app.wiki.summary(rec)

        user = _user_for(req)
        userplaycount = req.app.store.playcount(user, artist["name"], track=name) if user else None
        userloved = req.app.store.is_loved(user, artist["name"], name) if user else None

        pop = f_pop.result()
        cover = f_cover.result() if f_cover is not None else None
    finally:
        _drain(pending)

    out: dict[str, Any] = {
        "name": name, "mbid": rec["id"], "url": lfm_url(artist["name"], "_", name),
        "duration": rec.get("length") or 0, "streamable": dict(STREAMABLE),
        "listeners": pop["listeners"], "playcount": pop["playcount"],
        "artist": artist_ref(artist["name"], artist["mbid"]),
    }
    if release:
        album_artist = credit_name(release.get("artist-credit")) or artist["name"]
        out["album"] = {"artist": album_artist, "title": release.get("title", ""), "mbid": release.get("id", ""),
                        "url": lfm_url(album_artist, release.get("title", "")),
                        "image": cover}
    if userplaycount is not None:
        out["userplaycount"] = userplaycount
        out["userloved"] = "1" if userloved else "0"
    out["toptags"] = {"tag": toptags(merged_tags(rec), 5)}
    w = wiki(wiki_summary, out["url"], req.app.now())
    if w:
        out["wiki"] = {k: w[k] for k in ("published", "summary", "content")}
    return {"track": out}


@method("track.getCorrection")
def track_get_correction(req: Request):
    artist, track = req.require("artist"), req.require("track")
    rec = _resolver(req).track_summary(artist=artist, track=track)
    if not rec:
        raise not_found("track")
    name, a = _track_core(rec)
    if name == track and a["name"] == artist:
        return {"corrections": {}}
    return {"corrections": {"correction": {
        "track": {"name": name, "mbid": rec["id"], "url": lfm_url(a["name"], "_", name),
                  "artist": artist_ref(a["name"], a["mbid"])},
        "@attr": {"index": "0", "artistcorrected": "1" if a["name"] != artist else "0",
                  "trackcorrected": "1" if name != track else "0"}}}}


@method("track.getRelations", support="extension",
        notes="not a Last.fm method: samples, covers, remixes etc. from MusicBrainz and Genius")
def track_get_relations(req: Request):
    mbid, album_mbid = (req.get(p, "").strip().lower() for p in ("mbid", "albummbid"))
    artist, track = req.get("artist", ""), req.get("track", "")
    source = req.get("source", "").lower()
    # Genius knows no MBIDs.
    if not (artist and track) and (source == "genius" or not is_mbid(mbid)):
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - Your request is missing a required parameter")
    if source and source not in SOURCES:
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - source must be one of " + ", ".join(SOURCES))
    found = req.app.relations.lookup(mbid if is_mbid(mbid) else "", artist, track,
                                     album_mbid if is_mbid(album_mbid) else "", (source,) if source else SOURCES)
    return {"relations": {
        "relation": found["relations"],
        "work": [{"mbid": w["id"], "name": w["title"], "cover": "1" if w["cover"] else "0"} for w in found["works"]],
        "source": [{"name": name, **status} for name, status in found["status"].items()],
        "@attr": {"artist": found["artist"], "track": found["name"], "mbid": found["mbid"]},
    }}


@method("track.getSimilar", support="approximate", notes="ListenBrainz Labs similar recordings")
def track_get_similar(req: Request):
    rec = resolve_track_summary(req)
    name, artist = _track_core(rec)
    limit = req.int("limit", 100, minimum=1, maximum=250)
    rows = []
    if req.app.lb is not None and not req.app.config.upstream.offline:
        try:
            rows = req.app.lb.similar_recordings(rec["id"], req.app.config.upstream.popularity_cache_ttl)
        except UpstreamError:
            rows = []
    rows = [r for r in rows if r.get("recording_name") or r.get("name")][:limit]
    top = max((float(r.get("score") or 0) for r in rows), default=0) or 1
    tracks = []
    for r in rows:
        tname = r.get("recording_name") or r.get("name")
        aname = r.get("artist_credit_name") or r.get("artist_name") or ""
        ambids = r.get("artist_credit_mbids") or r.get("artist_mbids") or []
        tracks.append({"name": tname, "playcount": 0, "mbid": r.get("recording_mbid") or "",
                       "match": match_score(float(r.get("score") or 0), top),
                       "url": lfm_url(aname, "_", tname), "streamable": dict(STREAMABLE),
                       "duration": int((r.get("length") or 0) / 1000) or None,
                       "artist": artist_ref(aname, ambids[0] if len(ambids) == 1 else ""),
                       "image": caa_direct(r.get("caa_release_mbid"), r.get("caa_id"))})
    return {"similartracks": {"track": tracks, "@attr": {"artist": artist["name"]}}}


@method("track.getTopTags", notes="MusicBrainz recording tags+genres")
def track_get_top_tags(req: Request):
    rec = resolve_track(req)
    name, artist = _track_core(rec)
    return {"toptags": {"tag": toptags(merged_tags(rec), 100, with_count=True),
                        "@attr": {"artist": artist["name"], "track": name}}}


@method("track.search", support="approximate",
        notes="MusicBrainz relevance ranking (not popularity); listeners from ListenBrainz")
def track_search(req: Request):
    q = req.require("track")
    artist = req.get("artist")
    page, limit = req.paging(30, 100)
    data = req.app.mb.search_recordings(q, artist, limit=limit, offset=(page - 1) * limit)
    recs = [r for r in data.get("recordings") or [] if not r.get("video")]
    pop = _bulk_popularity(req, "recording", [r["id"] for r in recs])
    matches = []
    for r in recs:
        name, a = _track_core(r)
        matches.append({"name": name, "artist": a["name"], "url": lfm_url(a["name"], "_", name),
                        "streamable": "0", "listeners": pop.get(r["id"], {}).get("listeners", 0),
                        "image": images(), "mbid": r["id"]})
    query = {"searchTerms": q}
    return {"results": opensearch(query, int(data.get("count") or len(recs)), page, limit, "trackmatches",
                                  {"track": matches}, q)}


# ---------------------------------------------------------------------------
# personal tags: {artist,album,track}.{getTags,addTags,removeTag}
# ---------------------------------------------------------------------------
def _tag_target(req: Request, kind: str) -> tuple[str, str]:
    artist = req.require("artist")
    if kind == "artist":
        return artist, ""
    return artist, req.require("album" if kind == "album" else "track")


def _split_tags(raw: str) -> list[str]:
    tags = [t.strip() for t in raw.split(",") if t.strip()]
    if len(tags) > 10:
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - A maximum of 10 tags may be added at once")
    return tags


def _make_tag_methods(kind: str) -> None:
    attr_name = {"artist": "artist", "album": "album", "track": "track"}[kind]

    def get_tags(req: Request):
        user = req.get("user") or req.user
        if not user:
            raise LastFmError(INVALID_PARAMS, "Invalid parameters - user or sk required")
        row = req.app.store.get_user(user)
        if row is None:
            raise not_found("user")
        artist, name = _tag_target(req, kind)
        tags = req.app.store.get_tags(row["name"], kind, artist, name)
        attr = {"artist": artist}
        if kind != "artist":
            attr[attr_name] = name
        return {"tags": {"tag": [{"name": t, "url": tag_url(t)} for t in tags], "@attr": attr}}

    def add_tags(req: Request):
        artist, name = _tag_target(req, kind)
        req.app.store.add_tags(req.user, kind, artist, name, _split_tags(req.require("tags")))
        return {}

    def remove_tag(req: Request):
        artist, name = _tag_target(req, kind)
        req.app.store.remove_tag(req.user, kind, artist, name, req.require("tag"))
        return {}

    method(f"{kind}.getTags", notes="local personal tags")(get_tags)
    method(f"{kind}.addTags", auth="session", write=True, notes="stored locally only")(add_tags)
    method(f"{kind}.removeTag", auth="session", write=True, notes="stored locally only")(remove_tag)


for _kind in ("artist", "album", "track"):
    _make_tag_methods(_kind)

__all__ = ["artist_ref", "artist_image_list", "album_cover", "caa_direct", "user_url", "norm"]
