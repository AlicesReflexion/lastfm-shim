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
        """The work, then what it is part of: the nearest first, and a collection last."""
        seen, todo = {mbid}, [mbid]
        while todo and len(seen) <= self._MAX_WORKS:
            work = self.app.mb.composition(todo.pop(0))
            if work is None:
                continue
            yield work
            for link in sorted(work.get("parents") or [], key=lambda link: link["as"] == "part of collection"):
                if link["id"] not in seen:
                    seen.add(link["id"])
                    todo.append(link["id"])

    def info(self, mbid: str) -> dict[str, Any] | None:
        """{"id", "composer", "works"}: the work as the last one, after everything it is part of."""
        found = list(self._with_parents(mbid))
        if not found:
            return None
        composer = next((c for w in found for c in w.get("composers") or []), {"id": "", "name": ""})
        by = [{"id": composer["id"], "name": composer["name"]}]
        works = {w["id"]: w if w.get("composers") else {**w, "composers": by} for w in found}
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
