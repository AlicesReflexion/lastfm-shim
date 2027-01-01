"""What Wikidata knows about composers and their works, found by MusicBrainz ID.

Through the plain API rather than the SPARQL service, which is rate-limited to
a request a minute at bad times.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..errors import UpstreamError

_QID = re.compile(r"^Q\d+$")
_WORK_ITEMS = {"P826": "key", "P7937": "form", "P870": "scoring"}
_WORK_YEARS = {"P571": "begin", "P577": "published", "P1191": "premiered"}
_ARTIST_ITEMS = {"P135": "movement", "P136": "genre", "P106": "occupation"}
_ARTIST_YEARS = {"P2031": "from", "P2032": "to"}
_YEAR_PRECISION = 9  # 8 is a decade, 7 a century


def decode(body: bytes) -> dict[str, Any]:
    """The API reports its errors with HTTP 200; they must not be cached as "nothing found"."""
    data = json.loads(body)
    error = data.get("error")
    if error and error.get("code") != "no-such-entity":
        raise ValueError(error.get("code"))
    return data


def _entities(body: bytes) -> dict[str, Any]:
    return decode(body).get("entities") or {}


def _values(claims: dict[str, Any], prop: str) -> list[Any]:
    """The best values of a property: the preferred ones, else all that are not deprecated."""
    found = [(s.get("rank"), ((s.get("mainsnak") or {}).get("datavalue") or {}).get("value")) for s in claims.get(prop) or []]
    found = [(rank, value) for rank, value in found if rank != "deprecated" and value is not None]
    preferred = [value for rank, value in found if rank == "preferred"]
    return preferred or [value for _, value in found]


def _items(claims: dict[str, Any], prop: str) -> list[str]:
    return list(dict.fromkeys(v["id"] for v in _values(claims, prop) if isinstance(v, dict) and v.get("id")))


def _years(claims: dict[str, Any], prop: str) -> list[int]:
    return sorted({int(v["time"][1:5]) for v in _values(claims, prop)
                   if isinstance(v, dict) and v.get("precision", 0) >= _YEAR_PRECISION and v["time"].startswith("+")})


def _work_facts(body: bytes) -> dict[str, dict[str, Any]]:
    """{item: facts} of works. Entities are megabytes, so only this much is cached."""
    out = {}
    for qid, entity in _entities(body).items():
        claims = entity.get("claims") or {}
        mbids = [v for v in _values(claims, "P435") if isinstance(v, str)]
        if len(mbids) != 1:
            continue  # an item for several works says nothing certain about either
        facts: dict[str, Any] = {"mbid": mbids[0]}
        facts.update({name: items for prop, name in _WORK_ITEMS.items() if (items := _items(claims, prop))})
        facts.update({name: years for prop, name in _WORK_YEARS.items() if (years := _years(claims, prop))})
        out[qid] = facts
    return out


def _artist_facts(body: bytes) -> dict[str, Any] | None:
    for qid, entity in _entities(body).items():
        claims = entity.get("claims")
        if claims:
            facts: dict[str, Any] = {"id": entity.get("id") or qid}
            facts.update({name: _items(claims, prop) for prop, name in _ARTIST_ITEMS.items()})
            facts.update({name: years[0] for prop, name in _ARTIST_YEARS.items() if (years := _years(claims, prop))})
            return facts
    return None


def _labels(body: bytes) -> dict[str, str]:
    return {qid: ((entity.get("labels") or {}).get("en") or {}).get("value") or ""
            for qid, entity in _entities(body).items()}


class Wikidata:
    _BATCH = 50  # items per request, the API's limit
    _MAX_WORKS = 2000
    _TTL = 7 * 86400  # for a job that is done again, not for the next catalogue

    def __init__(self, http, base_url: str, tries: int = 6, max_wait: float | None = None):
        self.http = http
        # Without `upstream.contact` Wikidata takes only about 10 requests a minute.
        self.tries = tries
        self.max_wait = max_wait  # seconds to wait for our turn, also after a 429 someone else got
        self.api = base_url.rstrip("/") + "/w/api.php"
        self.closed = False

    def _get(self, params: dict[str, Any], **kw) -> Any:
        for left in reversed(range(self.tries)):
            if self.closed:
                break
            try:
                # A limiter of its own: being held up here must not hold up the lookups of summaries.
                return self.http.get_json("wikidata-bulk", self.api, {"format": "json", **params}, retries=0, ttl=self._TTL,
                                          max_wait=self.max_wait, **kw)
            except UpstreamError as exc:
                if exc.status not in (429, 503) or not left:
                    raise
        raise UpstreamError("wikidata", "shutting down")

    def _search(self, *statements: str, limit: int = 3) -> list[str]:
        """Items with all of these statements ("P86=Q1268")."""
        out: list[str] = []
        while True:
            data = self._get({"action": "query", "list": "search", "srprop": "", "srlimit": min(limit, 500),
                              "srsearch": " ".join("haswbstatement:" + s for s in statements),
                              "sroffset": len(out) or None}, parse=decode) or {}
            hits = [h["title"] for h in (data.get("query") or {}).get("search") or [] if _QID.match(str(h.get("title")))]
            out += hits
            if not hits or not data.get("continue") or len(out) >= limit:
                return out[:limit]

    def _labels(self, qids: set[str]) -> dict[str, str]:
        wanted, out = sorted(qids), {}
        for i in range(0, len(wanted), self._BATCH):
            out.update(self._get({"action": "wbgetentities", "ids": "|".join(wanted[i:i + self._BATCH]), "props": "labels",
                                  "languages": "en"}, parse=_labels) or {})
        return out

    def item_of(self, artist: dict[str, Any]) -> str:
        """The item of a MusicBrainz artist (with url-rels), or ""."""
        for rel in artist.get("relations") or []:
            if rel.get("type") == "wikidata":
                qid = ((rel.get("url") or {}).get("resource") or "").rstrip("/").rsplit("/", 1)[-1]
                if _QID.match(qid):
                    return qid
        found = self._search(f"P434={artist['id']}")
        return found[0] if len(found) == 1 else ""

    def artist(self, qid: str) -> dict[str, Any]:
        """{id, movement, genre, occupation, from, to} of a person, as far as known."""
        facts = self._get({"action": "wbgetentities", "ids": qid, "props": "claims"}, parse=_artist_facts)
        if not facts:
            return {}
        labels = self._labels({item for name in _ARTIST_ITEMS.values() for item in facts[name]})
        return {**facts, **{name: [labels[i] for i in facts[name] if labels.get(i)] for name in _ARTIST_ITEMS.values()}}

    def works(self, composer: str) -> dict[str, dict[str, Any]]:
        """Facts of a composer's works, by work MBID: {id, key, form, scoring, begin, end, published, premiered}."""
        items = self._search(f"P86={composer}", "P435", limit=self._MAX_WORKS)
        found: dict[str, dict[str, Any]] = {}
        for i in range(0, len(items), self._BATCH):
            found.update(self._get({"action": "wbgetentities", "ids": "|".join(items[i:i + self._BATCH]),
                                    "props": "claims"}, parse=_work_facts) or {})
        labels = self._labels({item for facts in found.values() for name in _WORK_ITEMS.values() for item in facts.get(name, ())})
        out: dict[str, dict[str, Any]] = {}
        for qid, facts in found.items():
            work = _named(qid, facts, labels)
            # Two items for one work: the one that says more.
            if len(work) > len(out.get(facts["mbid"]) or ()):
                out[facts["mbid"]] = work
        return out


_KEY = re.compile(r"^[A-G](?:-flat|-sharp)? (?:major|minor)$")


def _named(qid: str, facts: dict[str, Any], labels: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {"id": qid}
    named = {name: [labels[i] for i in facts.get(name, ()) if labels.get(i)] for name in _WORK_ITEMS.values()}
    # Several keys or forms are of several movements, or a disagreement.
    if len(facts.get("key", ())) == 1 and named["key"] and _KEY.match(named["key"][0]):
        out["key"] = named["key"][0]
    if len(facts.get("form", ())) == 1 and named["form"]:
        out["form"] = named["form"][0]
    if named["scoring"]:
        out["scoring"] = named["scoring"]
    if facts.get("begin"):
        out["begin"], out["end"] = facts["begin"][0], facts["begin"][-1]
    out.update({name: facts[name][0] for name in ("published", "premiered") if facts.get(name)})
    return out
