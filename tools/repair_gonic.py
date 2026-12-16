"""Preview or apply reviewed metadata repairs to a Gonic SQLite library."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile


TYPES = {
    "album", "ep", "single", "broadcast", "other", "compilation", "soundtrack",
    "spokenword", "interview", "audiobook", "audio drama", "live", "remix",
    "dj-mix", "mixtape/street", "demo", "field recording",
}


def release_type(raw):
    """Undo a list of characters joined by Gonic, preserving real multi-values."""
    chars = raw.split(", ")
    if len(chars) < 2 or any(len(c) != 1 for c in chars):
        return raw
    parts = [part.strip() for part in "".join(chars).split(";")]
    if not all(part.casefold() in TYPES for part in parts):
        return raw
    return ", ".join(parts)


def check_merge(db, aid, target, merge_id):
    matches = db.execute("SELECT id, music_brainz_id FROM artists WHERE name=?", (target,)).fetchall()
    if not matches and merge_id is None:
        return
    if matches != [(merge_id, "")]:
        raise ValueError(f"Review conflicting artist {target!r} and IDs {matches} before applying")
    for table in ("artist_stars", "artist_ratings"):
        if db.execute(f"SELECT 1 FROM {table} WHERE artist_id=?", (merge_id,)).fetchone():
            raise ValueError(f"Cannot merge {merge_id} with existing {table}")
    for kind in ("album", "track"):
        if db.execute(f"""SELECT 1 FROM {kind}_credits a JOIN {kind}_credits b USING({kind}_id, role)
                          WHERE a.artist_id=? AND b.artist_id=? LIMIT 1""", (aid, merge_id)).fetchone():
            raise ValueError(f"Cannot merge overlapping {kind} credits for {merge_id} and {aid}")
    print(f"  Reassign name-only row {merge_id} to {aid}")


def check_references(db):
    expected = {("artist_infos", "id"), ("artist_stars", "artist_id"), ("artist_ratings", "artist_id"),
                ("track_credits", "artist_id"), ("album_credits", "artist_id")}
    references = db.execute("""
        SELECT m.name, f."from" FROM sqlite_master m JOIN pragma_foreign_key_list(m.name) f
        WHERE m.type='table' AND lower(f."table")='artists'
        UNION
        SELECT m.name, c.name FROM sqlite_master m JOIN pragma_table_info(m.name) c
        WHERE m.type='table' AND lower(c.name)='artist_id'""")
    unknown = set(references) - expected
    if unknown:
        raise ValueError(f"Cannot merge artists with unknown references: {unknown}")


def plan(db, artists):
    types = {}
    for raw, count in db.execute("SELECT tag_release_type, count(*) FROM albums "
                                 "WHERE tag_release_type LIKE '_, _%' GROUP BY tag_release_type"):
        fixed = release_type(raw)
        if fixed != raw:
            print(f"{count} releases  {raw!r} -> {fixed!r}")
            types[raw] = fixed
    changes = []
    if not artists:
        return types, changes
    # Check the scanner schema in preview as well as on apply.
    db.execute("SELECT id FROM artist_infos LIMIT 0")
    for kind, field in (("album", "tag_album_artist"), ("track", "tag_track_artist")):
        db.execute(f"SELECT artist_id, role, credited_as, {field} FROM {kind}_credits "
                   f"JOIN {kind}s ON {kind}_id={kind}s.id LIMIT 0")
    rows = {mid: (aid, name) for aid, mid, name, _ in db.execute(
        "SELECT id, music_brainz_id, name, name_u_dec FROM artists WHERE music_brainz_id != ''")}
    targets = set()
    for mbid, entry in artists.items():
        if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) and entry[k].strip()
                                                  for k in ("from", "to")):
            raise ValueError(f"Expected nonempty from and to names for {mbid}")
        if "merge_id" in entry and (type(entry["merge_id"]) is not int or entry["merge_id"] <= 0):
            raise ValueError(f"Invalid merge_id for {mbid}")
        if not isinstance(entry.get("name_u_dec", ""), str):
            raise ValueError(f"Invalid name_u_dec for {mbid}")
        aid, name = rows.get(mbid.lower(), (None, None))
        target = entry["to"]
        if name == target:
            continue
        if name != entry["from"]:
            print(f"Skipping {mbid}, expected {entry['from']!r}, found {name!r}")
            continue
        if target in targets:
            raise ValueError(f"Multiple changes target {target!r}")
        targets.add(target)
        print(f"Artist {aid}  {name!r} -> {target!r}")
        if not target.isascii() and "name_u_dec" not in entry:
            print("  No transliterated search spelling supplied")
        merge_id = entry.get("merge_id")
        check_merge(db, aid, target, merge_id)
        changes.append((aid, name, target, entry.get("name_u_dec", ""), merge_id))
    if any(change[-1] is not None for change in changes):
        check_references(db)
    return types, changes


def guard_releases(db, types):
    """On a rescan, fix only exact strings reviewed in this run."""
    if not types:
        return
    db.execute("CREATE TABLE IF NOT EXISTS lfmshim_release_types(raw TEXT PRIMARY KEY, fixed TEXT NOT NULL)")
    db.executemany("INSERT OR REPLACE INTO lfmshim_release_types VALUES(?,?)", types.items())
    for event in ("INSERT", "UPDATE OF tag_release_type"):
        name = f"lfmshim_release_{event.split()[0]}"
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON albums
            WHEN NEW.tag_release_type LIKE '_, _%' AND NEW.tag_release_type IN (SELECT raw FROM lfmshim_release_types)
            BEGIN UPDATE albums SET tag_release_type =
                  (SELECT fixed FROM lfmshim_release_types WHERE raw = NEW.tag_release_type)
                  WHERE id = NEW.id; END""")


def apply(db, types, changes, guard):
    db.executemany("UPDATE albums SET tag_release_type=? WHERE tag_release_type=?",
                   [(fixed, raw) for raw, fixed in types.items()])
    if guard:
        guard_releases(db, types)
    for aid, old, name, decoded, merge_id in changes:
        # Preserve the original credit only on the particular releases/tracks
        # that actually used it. Never copy it onto the artist's solo work.
        for kind, field, role in (("album", "tag_album_artist", "albumartist"),
                                  ("track", "tag_track_artist", "artist")):
            db.execute(f"""UPDATE {kind}_credits SET credited_as=?
                WHERE artist_id=? AND role=? AND coalesce(credited_as,'')=''
                AND EXISTS (SELECT 1 FROM {kind}s WHERE id={kind}_credits.{kind}_id AND {field}=?)""",
                       (old, aid, role, old))
            if merge_id is not None:
                db.execute(f"UPDATE {kind}_credits SET artist_id=? WHERE artist_id=?", (aid, merge_id))
        if merge_id is not None:
            db.execute("DELETE FROM artist_infos WHERE id=?", (merge_id,))
            db.execute("DELETE FROM artists WHERE id=? AND music_brainz_id=''", (merge_id,))
        db.execute("UPDATE artists SET name=?, name_u_dec=? WHERE id=?", (name, decoded, aid))
        db.execute("DELETE FROM artist_infos WHERE id=?", (aid,))


def repair(path, artists, write=False, guard=False):
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=15)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        version = db.execute("PRAGMA data_version").fetchone()
        with db:
            db.execute("BEGIN")
            types, changes = plan(db, artists)
            if guard and not types:
                print("No broken release types found. No new guards will be installed.")
            if not write or not (types or changes):
                return
        backup = Path(tempfile.mkdtemp(prefix="metadata-backup-", dir=path.parent)) / path.name
        with closing(sqlite3.connect(backup)) as dst:
            db.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("Backup integrity check failed")
        print(f"Backup saved to {backup}")
        with db:
            # Do not block Gonic writes during the backup. Refuse a stale plan.
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA data_version").fetchone() != version:
                raise RuntimeError("Gonic changed during preview or backup. Retry during a quiet period.")
            apply(db, types, changes, guard)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--artists", type=Path, help="JSON map of MBID to reviewed from, to and optional name_u_dec")
    parser.add_argument("--apply", action="store_true", help="back up and commit the previewed changes")
    parser.add_argument("--guard-releases", action="store_true", help="also correct these exact values on rescan")
    args = parser.parse_args()
    mapping = json.loads(args.artists.read_text(encoding="utf-8")) if args.artists else {}
    repair(args.database, mapping, args.apply, args.guard_releases)
