"""Who plays on the recordings of a release, read from a MusicBrainz release."""

from __future__ import annotations

import json
from typing import Any, Iterable

CONDUCTOR, ORCHESTRA, ENSEMBLE, CHOIR, VOICE, INSTRUMENT = "conductor", "orchestra", "ensemble", "choir", "voice", "instrument"
PERFORMER = "performer"  # no more is known
_ROLES = {"conductor": CONDUCTOR, "chorus master": "chorusmaster", "concertmaster": "concertmaster",
          "performing orchestra": ORCHESTRA, "instrument": INSTRUMENT, "vocal": VOICE, "performer": PERFORMER}
_ORDER = (VOICE, INSTRUMENT, PERFORMER, CHOIR, "chorusmaster", ENSEMBLE, ORCHESTRA, "concertmaster", CONDUCTOR)
# What the artist is says more than "plays an instrument".
_TYPES = {"Orchestra": ORCHESTRA, "Choir": CHOIR, "Group": ENSEMBLE}
# How someone takes part, as opposed to what they play.
_MANNERS = frozenset({"solo", "additional", "guest", "minor", "partial", "live", "assistant", "principal"})


def performances(body: bytes) -> dict[str, Any]:
    """{"id", "recordings"}, by recording MBID: {name, performers, composers, works, begin, end, place, source}.

    Whole answers are up to a megabyte per album, so only this much is cached.
    """
    release = json.loads(body)
    for_all = _performers(release.get("relations") or [])
    tracks = [track for medium in release.get("media") or []
              for track in [medium.get("pregap"), *(medium.get("tracks") or []), *(medium.get("data-tracks") or [])]
              if track and track.get("recording")]
    written = {c["id"] for track in tracks for c in _composers(_works(track["recording"]))}
    out: dict[str, Any] = {}
    for track in tracks:
        if track["recording"]["id"] not in out:
            out[track["recording"]["id"]] = _performance(track, for_all, written)
    return {"id": release["id"], "recordings": out}


def _works(recording: dict[str, Any]) -> list[dict[str, Any]]:
    return [r["work"] for r in recording.get("relations") or [] if r.get("target-type") == "work" and r.get("type") == "performance"]


def _composers(works: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return _unique(_artist(r["artist"]) for w in works for r in w.get("relations") or []
                   if r.get("target-type") == "artist" and r.get("type") == "composer")


def _performance(track: dict[str, Any], for_all: list[dict[str, Any]], written: set[str]) -> dict[str, Any]:
    """``written``: the composers on this release."""
    recording = track["recording"]
    relations = recording.get("relations") or []
    works = _works(recording)
    composers = _composers(works)
    performers, source = _performers(relations), "relations"
    if not performers:
        performers, source = for_all, "release"
    # MusicBrainz may have no more than whose name is on it. Either credit can be that of the composer.
    for credit in (recording.get("artist-credit"), track.get("artist-credit")):
        if not performers:
            performers = [{**_artist(c["artist"], c.get("name")), "role": _TYPES.get(c["artist"].get("type") or "", PERFORMER)}
                          for c in credit or [] if c.get("artist") and c["artist"]["id"] not in written]
            source = "credit" if performers else ""
    sessions = [r for r in relations if r.get("type") in _ROLES or r.get("type") in ("recorded at", "performance")]
    found = {
        "name": recording.get("title") or "", "performers": performers, "composers": composers,
        "works": [{"id": w["id"], "name": w.get("title") or ""} for w in works],
        "begin": min((d for r in sessions if (d := r.get("begin") or r.get("end"))), default=""),
        "end": max((d for r in sessions if (d := r.get("end") or r.get("begin"))), default=""),
        "place": ", ".join(dict.fromkeys(r["place"]["name"] for r in relations
                                         if r.get("type") == "recorded at" and r.get("target-type") == "place")),
        "source": source,
    }
    return {k: v for k, v in found.items() if v}


def _performers(relations: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for rel in relations:
        role = _ROLES.get(rel.get("type") or "")
        if rel.get("target-type") != "artist":
            continue
        artist, attributes = rel["artist"], rel.get("attributes") or []
        kind = _TYPES.get(artist.get("type") or "")
        if rel.get("type") == "orchestrator" and kind == ORCHESTRA:
            role = ORCHESTRA  # a slip in the data: an orchestra plays
        if not role:
            continue
        if role in (INSTRUMENT, VOICE, PERFORMER) and kind:
            role = kind
        if role in (VOICE, ENSEMBLE) and "choir vocals" in attributes:
            role = CHOIR
        entry = out.setdefault((artist["id"], role), {**_artist(artist, rel.get("target-credit")), "role": role})
        credited = rel.get("attribute-credits") or {}
        for attribute in attributes:
            if attribute == "solo":
                entry["solo"] = True
            elif attribute not in _MANNERS and attribute != "choir vocals":
                plays = credited.get(attribute) or attribute.removesuffix(" vocals")
                if plays not in entry.setdefault("plays", []):
                    entry["plays"].append(plays)
    return sorted(out.values(), key=lambda p: _ORDER.index(p["role"]))


def _artist(artist: dict[str, Any], credited: str | None = "") -> dict[str, Any]:
    name = artist.get("name") or ""
    return {"id": artist["id"], "name": name, "sort": artist.get("sort-name") or "",
            **({"credited": credited} if credited and credited != name else {})}


def _unique(artists: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return list({a["id"]: a for a in artists}.values())
