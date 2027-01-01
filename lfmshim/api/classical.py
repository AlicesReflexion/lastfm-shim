"""Extensions that describe classical music. Last.fm has nothing like them."""

from __future__ import annotations

from ..catalogues import OK, UNKNOWN
from ..errors import INVALID_PARAMS, LastFmError
from ..upstream.musicbrainz import is_mbid
from .registry import Request, method


def _mbid(req: Request) -> str:
    mbid = req.require("mbid").strip().lower()
    if not is_mbid(mbid):
        raise LastFmError(INVALID_PARAMS, "Invalid parameters - mbid must be a MusicBrainz ID")
    return mbid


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
