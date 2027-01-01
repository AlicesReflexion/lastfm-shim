"""One composition: what it is part of, and what Wikipedia says about it."""

from __future__ import annotations

import re
from typing import Any

from .classical import Works

_SENTENCES = re.compile(r".*(?:\w{4}|[)\]”\"’])[.!?…](?=\s+[^\W\d_a-z])", re.DOTALL)  # not after "No." or "Op."


def _whole_sentences(text: str) -> str:
    """Wikipedia's summaries sometimes stop in the middle of a sentence."""
    text = text.strip()
    if text.endswith((".", "!", "?", "…", "”", '"', ")")):
        return text
    m = _SENTENCES.match(text)
    return m.group(0) if m else text


class Compositions:
    # Most works have one or two others above them. A few are in many collections.
    _MAX_WORKS = 8

    def __init__(self, app: Any):
        self.app = app

    def _with_parents(self, mbid: str):
        """The work, then what it is part of: the nearest first, and the collections after the rest."""
        seen, direct, collections = {mbid}, [mbid], []
        for _ in range(self._MAX_WORKS):
            if not direct and not collections:
                return
            work = self.app.mb.composition((direct or collections).pop(0))
            if work is None:
                continue
            yield work
            for link in work.get("parents") or []:
                if link["id"] not in seen:
                    seen.add(link["id"])
                    (collections if link["as"] == "part of collection" else direct).append(link["id"])

    @staticmethod
    def _composer(found: list[dict[str, Any]]) -> dict[str, Any]:
        """The work's own, or that of what it is a part of. A collection can have works by others."""
        by_id, work = {w["id"]: w for w in found}, found[0]
        for _ in found:
            if work.get("composers"):
                return work["composers"][0]
            above = [by_id[p["id"]] for p in work.get("parents") or [] if p["as"] != "part of collection" and p["id"] in by_id]
            if not above:
                break
            work = above[0]
        return {"id": "", "name": ""}

    def info(self, mbid: str) -> dict[str, Any] | None:
        """{"id", "composer", "works"}: the work as the last one, after everything it is part of."""
        found = list(self._with_parents(mbid))
        if not found:
            return None
        composer = self._composer(found)
        by = [{"id": composer["id"], "name": composer["name"]}]
        # The tree only takes the composer's works, but a work also belongs to what others wrote most of.
        works = {w["id"]: w if any(c["id"] == composer["id"] for c in w.get("composers") or [])
                 else {**w, "composers": by + (w.get("composers") or [])} for w in found}
        for work in found:
            for origin in work.get("origins") or []:  # enough to say what a version is one of
                works.setdefault(origin["id"], {"id": origin["id"], "title": origin["title"], "composers": by})
        tree = Works(composer["id"], works.values())
        asked = found[0]["id"]
        return {"id": asked, "composer": by[0],
                "works": [tree.entry(w) for w in reversed([asked] + tree.ancestors(asked)) if w in tree.works]}

    def description(self, mbid: str) -> dict[str, Any] | None:
        """{"id", "of", "name", "title", "extract", "url", "timestamp"}, for the work or the nearest it is part of.

        Only the ID when Wikipedia has no page, None for an unknown work.
        """
        asked = ""
        for work in self._with_parents(mbid):
            asked = asked or work["id"]
            page = self.app.wiki.summary(work, "work", optional=False)
            if page:
                return {"id": asked, "of": work["id"], "name": work["title"], **page,
                        "extract": _whole_sentences(page["extract"])}
        return {"id": asked} if asked else None
