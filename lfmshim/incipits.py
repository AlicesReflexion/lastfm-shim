"""Opening bars of compositions, read from a file made by hand with ``tools/incipits``."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Any

FILE = "incipits.db"
OK, NONE, UNKNOWN = "ok", "none", "unknown"

_COLUMNS = "w.mbid, i.format, i.notation, i.voice, i.source, i.url, i.license, w.of"


class Incipits:
    """The file is opened for each request, so a new one can be put in its place at any time."""

    PER_PAGE = 100

    def __init__(self, path: Path):
        self.path = path

    def _open(self) -> sqlite3.Connection | None:
        if not self.path.is_file():
            return None
        db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db

    def of_works(self, mbids: list[str]) -> dict[str, Any]:
        """For each work its opening, or whether it has none or was never looked at."""
        db = self._open()
        if not db:
            return {"updated": 0, "incipits": [{"mbid": m, "status": UNKNOWN} for m in mbids]}
        with closing(db):
            marks = ",".join("?" * len(mbids))
            found = {r["mbid"]: r for r in db.execute(
                f"SELECT {_COLUMNS} FROM work w LEFT JOIN incipit i ON i.id=w.incipit WHERE w.mbid IN ({marks})", mbids)}
            return {"updated": _updated(db), "incipits": [
                _incipit(found[m]) if m in found else {"mbid": m, "status": UNKNOWN} for m in mbids]}

    def of_composer(self, mbid: str, page: int) -> dict[str, Any]:
        """A page of the works that have an opening. Only ``updated``: this composer was never looked at."""
        db = self._open()
        if not db:
            return {"updated": 0}
        with closing(db):
            if not db.execute("SELECT 1 FROM composer WHERE mbid=?", (mbid,)).fetchone():
                return {"updated": _updated(db)}
            total = db.execute("SELECT count(*) FROM work WHERE composer=? AND incipit IS NOT NULL", (mbid,)).fetchone()[0]
            rows = db.execute(f"SELECT {_COLUMNS} FROM work w JOIN incipit i ON i.id=w.incipit "
                              "WHERE w.composer=? AND w.incipit IS NOT NULL ORDER BY w.place LIMIT ? OFFSET ?",
                              (mbid, self.PER_PAGE, (page - 1) * self.PER_PAGE)).fetchall()
            return {"updated": _updated(db), "total": total, "pages": -(-total // self.PER_PAGE),
                    "incipits": [_incipit(r) for r in rows]}


def _updated(db: sqlite3.Connection) -> int:
    return db.execute("PRAGMA user_version").fetchone()[0]


def _incipit(row: sqlite3.Row) -> dict[str, Any]:
    if row["notation"] is None:
        return {"mbid": row["mbid"], "status": NONE}
    return {"mbid": row["mbid"], "status": OK, **{k: row[k] for k in row.keys() if k != "mbid" and row[k]}}
