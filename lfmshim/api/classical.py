"""Extensions that describe classical music. Last.fm has nothing like them."""

from __future__ import annotations

from typing import Any, Callable

from ..catalogues import FAILED, OK, RETRY_AFTER, UNKNOWN
from ..errors import INVALID_PARAMS, LastFmError, UpstreamError
from ..upstream.musicbrainz import is_mbid
from .registry import Request, method


def _mbid(req: Request) -> str:
    mbid = req.require("mbid").strip().lower()
    if not is_mbid(mbid):
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - mbid must be a MusicBrainz ID")
    return mbid


def _look_up(req: Request, lookup: Callable[[str], Any]) -> tuple[Any, dict[str, Any]]:
    """(what was found, the "@attr" that says how it went), without holding up requests someone waits for."""
    mbid = _mbid(req)
    try:
        with req.app.http.background():
            found = lookup(mbid)
    except UpstreamError as exc:
        return None, {"mbid": mbid, "status": FAILED, "retryafter": max(1, int(exc.retry_after or RETRY_AFTER))}
    return found, {"mbid": mbid, "status": UNKNOWN if found is None else OK}


@method("composer.getInfo", support="extension",
        notes="not a Last.fm method: whether an artist is a classical composer, and what speaks for it, from MusicBrainz and Wikidata")
def composer_get_info(req: Request):
    found, attr = _look_up(req, req.app.composers.info)
    if not found:
        return {"composer": {"@attr": attr}}
    about = found["wikidata"]
    return {"composer": {
        "mbid": found["id"], "name": found["name"], "sortname": found["sort"],
        **{k: found[k] for k in ("type", "born", "died") if found[k]}, "classical": found["classical"], "sign": found["signs"],
        "works": found["works"], "tag": [{"name": name, "count": n} for name, n in found["tags"]],
        "wikidata": {k: v for k, v in about.items() if v},
        "@attr": {**attr, "mbid": found["id"], **({"incomplete": found["incomplete"]} if found["incomplete"] else {})},
    }}


@method("composer.getWorks", support="extension",
        notes="not a Last.fm method: a composer's works as collections, pieces and movements, from MusicBrainz and Wikidata")
def composer_get_works(req: Request):
    mbid, catalogues = _mbid(req), req.app.catalogues
    page = req.int("page", 1, minimum=1)
    found = catalogues.works(mbid, page)
    if found["status"] != OK or not found["found"]:
        return {"works": {"work": [], "@attr": {
            "mbid": mbid, "status": UNKNOWN if found["status"] == OK else found["status"],
            **{k: found[k] for k in ("retryafter", "done", "total") if k in found and found["status"] != OK}}}}
    return {"works": {
        "composer": found["composer"],
        "work": found["works"],
        "@attr": {"mbid": mbid, "status": OK, "page": page, "perPage": catalogues.PER_PAGE,
                  "totalPages": found["pages"], "total": found["total"], "updated": found["updated"],
                  **({"incomplete": found["incomplete"]} if "incomplete" in found else {})},
    }}


@method("album.getPerformers", support="extension",
        notes="not a Last.fm method: who plays on each recording of a release, from MusicBrainz")
def album_get_performers(req: Request):
    found, attr = _look_up(req, req.app.mb.release_performers)
    found = found or {"id": attr["mbid"], "recordings": {}}
    return {"performers": {
        "recording": [{
            "mbid": mbid, "name": r.get("name") or "",
            "performer": [_person(p, role=p["role"], plays=p.get("plays"), solo=p.get("solo"))
                          for p in r.get("performers") or []],
            "composer": [_person(c) for c in r.get("composers") or []],
            "work": [{"mbid": w["id"], "name": w["name"]} for w in r.get("works") or []],
            **{k: r[k] for k in ("begin", "end", "place", "source") if r.get(k)},
        } for mbid, r in found["recordings"].items()],
        "@attr": {**attr, "mbid": found["id"]},
    }}


def _person(artist: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"mbid": artist["id"], "name": artist["name"], "sortname": artist["sort"],
            **{k: v for k, v in {"credited": artist.get("credited"), **more}.items() if v}}


@method("work.getInfo", support="extension",
        notes="not a Last.fm method: a composition and what it is part of, from MusicBrainz")
def work_get_info(req: Request):
    found, attr = _look_up(req, req.app.compositions.info)
    if not found:
        return {"works": {"work": [], "@attr": attr}}
    return {"works": {
        "composer": {"mbid": found["composer"]["id"], "name": found["composer"]["name"]},
        "work": [{k: v for k, v in work.items() if v} for work in found["works"]],
        "@attr": {**attr, "mbid": found["id"]},
    }}


@method("work.getDescription", support="extension",
        notes="not a Last.fm method: the first paragraph on a composition in Wikipedia")
def work_get_description(req: Request):
    found, attr = _look_up(req, req.app.compositions.description)
    if not found:
        return {"description": {"@attr": attr}}
    attr["mbid"] = found["id"]
    if "extract" not in found:
        return {"description": {"@attr": attr}}
    return {"description": {
        "text": found["extract"], "title": found["title"], "url": found["url"], "source": "wikipedia",
        "license": "CC BY-SA 4.0", "work": {"mbid": found["of"], "name": found["name"]},
        "@attr": attr,
    }}


_MOST_WORKS = 100


@method("work.getIncipits", support="extension",
        notes="not a Last.fm method: the opening bars of works as notation, from a file collected by hand")
def work_get_incipits(req: Request):
    mbids = list(dict.fromkeys(m for m in req.require("mbid").lower().replace(" ", "").split(",") if m))
    if not mbids or len(mbids) > _MOST_WORKS or not all(map(is_mbid, mbids)):
        raise LastFmError(INVALID_PARAMS, f"Invalid parameters - mbid must be 1 to {_MOST_WORKS} MusicBrainz IDs, separated by commas")
    found = req.app.incipits.of_works(mbids)
    return {"incipits": {"incipit": found["incipits"], "@attr": {"updated": found["updated"]}}}


@method("composer.getIncipits", support="extension",
        notes="not a Last.fm method: the opening bars of all works of a composer that have them, from a file collected by hand")
def composer_get_incipits(req: Request):
    mbid, page = _mbid(req), req.int("page", 1, minimum=1)
    found = req.app.incipits.of_composer(mbid, page)
    if "incipits" not in found:
        return {"incipits": {"incipit": [], "@attr": {"mbid": mbid, "status": UNKNOWN, "updated": found["updated"]}}}
    return {"incipits": {"incipit": found["incipits"], "@attr": {
        "mbid": mbid, "status": OK, "page": page, "perPage": req.app.incipits.PER_PAGE,
        "totalPages": found["pages"], "total": found["total"], "updated": found["updated"]}}}
