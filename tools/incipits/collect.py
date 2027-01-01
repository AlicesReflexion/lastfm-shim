"""Collect the opening bars of composers' works into one file for the shim (see docs/INCIPITS.md)."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any, Iterator
from urllib.parse import urlencode

from common import Opening, alike, choose, download, tempos, verovio, words, work_numbers
import rism
import scores

Work = dict[str, Any]

SCHEMA = """
CREATE TABLE composer(mbid TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE incipit(id INTEGER PRIMARY KEY, format TEXT NOT NULL, notation TEXT NOT NULL, voice TEXT NOT NULL,
                     source TEXT NOT NULL, url TEXT NOT NULL, license TEXT NOT NULL);
-- Every work that was looked at. ``of``: the work whose opening it is, if it is an arrangement of that.
CREATE TABLE work(mbid TEXT PRIMARY KEY, composer TEXT NOT NULL, place INTEGER NOT NULL, incipit INTEGER, of TEXT NOT NULL) WITHOUT ROWID;
CREATE INDEX work_composer ON work(composer, place) WHERE incipit IS NOT NULL;
"""
NAMES = {"rism": "RISM", "pdmx": "PDMX", "mutopia": "Mutopia Project", "asap": "ASAP", "wikipedia": "Wikipedia", "hand": "Internet Archive"}


def _json(url: str, **params: Any) -> Any:
    return json.loads(download(f"{url}?{urlencode(params)}"))


def catalogue(shim: str, composer: str, folder: Path) -> dict[str, Any]:
    """All of composer.getWorks, kept in a file."""
    path = folder / f"{composer}.json"
    if path.exists():
        return json.loads(path.read_text("utf8"))
    page, pages, failed, out = 1, 1, 0, {"composer": {}, "work": []}
    while page <= pages:
        found = _json(f"{shim}/2.0/", method="composer.getWorks", mbid=composer, page=page, api_key="incipits", format="json")["works"]
        about = found["@attr"]
        failed += about["status"] == "failed"  # the shim begins anew a minute after it
        if about["status"] == "working" or about["status"] == "failed" and failed < 10:
            print(f"{composer}: {about['status']}", flush=True)
            time.sleep(min(30, int(about.get("retryafter") or 10)))
            continue
        if about["status"] != "ok":
            raise SystemExit(f"{composer}: {about['status']}")
        pages, failed = int(about["totalPages"]), 0
        out = {"composer": found["composer"], "work": out["work"] + found["work"]}
        page += 1
    folder.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False), "utf8")
    return out


def people(items: list[str], path: Path) -> dict[str, list[str]]:
    """RISM's numbers of people ("people/2539") by Wikidata item, kept in a file."""
    known = json.loads(path.read_text("utf8")) if path.exists() else {}
    todo = [i for i in items if i and i not in known]
    for i in range(0, len(todo), 50):
        found = _json("https://www.wikidata.org/w/api.php", action="wbgetentities", ids="|".join(todo[i:i + 50]), props="claims", format="json")
        for item, entity in found["entities"].items():
            known[item] = [c["mainsnak"]["datavalue"]["value"] for c in entity.get("claims", {}).get("P5504", []) if "datavalue" in c["mainsnak"]]
        path.write_text(json.dumps(known), "utf8")
        time.sleep(6)
    return known


class Works:
    """The works of a composer as a tree."""

    def __init__(self, found: dict[str, Any]):
        self.composer = found["composer"]
        self.all: list[Work] = [{**w, **{k: int(w[k]) if w.get(k) else None for k in ("number", "position")}} for w in found["work"]]
        self.by_id = {w["mbid"]: w for w in self.all}
        self.parts: dict[str, list[Work]] = defaultdict(list)
        for w in self.all:
            self.parts[w.get("parent") or ""].append(w)

    def movements(self, piece: Work) -> list[Work]:
        """The innermost ones: not the act but the arias."""
        out: list[Work] = []
        for part in self.parts[piece["mbid"]]:
            if part["kind"] == "movement" and not part.get("variant") and not part.get("placed"):
                out += self.movements(part) or [part]
        return out

    def _below(self, work: Work) -> list[Work]:
        return [x for part in self.parts[work["mbid"]] for x in (part, *self._below(part))]

    def _above(self, work: Work) -> list[Work]:
        """The work and what it is a part of, from the inside out."""
        out = [work]
        while (parent := self.by_id.get(out[-1].get("parent") or "")) and parent not in out:
            out.append(parent)
        return out

    def _place(self, work: Work) -> str | None:
        """ "III" also for "III. Sequenz: a. Dies irae", which may be a part of III."""
        return next((w["numeral"] for w in self._above(work) if w.get("numeral")), None)

    def originals(self, work: Work) -> Iterator[Work]:
        """What an arrangement, another version or a second entry is made from, a movement from the same movement."""
        seen = {work["mbid"]}
        for above in self._above(work):
            if re.match(r"(?i)cadenza|cadence|kadenz", above["name"]):  # for a concerto, but it begins with something else
                return
            whole = above
            while (whole := self.by_id.get(whole.get("variantof") or "")) and whole["mbid"] not in seen:
                seen.add(whole["mbid"])
                if above is work:
                    yield whole
                elif work["kind"] == "movement" and (same := self._same_part(work, whole)):
                    yield same

    def _same_part(self, work: Work, whole: Work) -> Work | None:
        def title(one: Work) -> set[str]:
            return words(one.get("part")) | tempos(one.get("part") or "")
        ours = title(work)
        shared = Counter({x["mbid"]: n for x in self._below(whole) if self._place(x) == self._place(work)
                          and (n := len(ours & title(x))) * 2 > min(len(ours), len(title(x)))})
        best = shared.most_common(2)
        return self.by_id[best[0][0]] if best and (len(best) == 1 or best[0][1] > best[1][1]) else None


def from_rism(works: Works, ids: list[str], catalogue_: rism.Rism) -> Iterator[tuple[str, Opening]]:
    for work in works.all:
        if work["kind"] == "piece" and not work.get("variant"):
            for mbid, opening in catalogue_.openings(ids, work, work_numbers(work), works.movements(work)):
                if not rism.clashes(opening.signature.split(" ")[0], works.by_id[mbid].get("key") or ""):
                    yield mbid, opening


def only_once(chosen: dict[str, Opening], by_id: dict[str, Work]) -> dict[str, Opening]:
    """Without the openings that two different pieces got, as at least one of them is wrong."""
    users: dict[tuple[str, str], list[str]] = defaultdict(list)
    for mbid, opening in chosen.items():
        users[opening.url, opening.notation].append(mbid)
    out = {}
    for mbids in users.values():
        outer = [m for m in mbids if by_id[m].get("parent") not in mbids]  # a piece begins like its first movement
        if len({frozenset(words(by_id[m]["name"]) | set(re.findall(r"\d+", by_id[m]["name"]))) for m in outer}) == 1:
            out |= {m: chosen[m] for m in mbids}
    return out


def from_scores(rows: list[scores.Row], tools: scores.Tools, script_dir: Path) -> dict[str, Opening]:
    """Openings by work MBID. Prints the scores that don't work."""
    library = scores.Scores(tools)
    by_file: dict[tuple[str, str], list[scores.Row]] = defaultdict(list)
    for row in rows:
        by_file[row.source, row.file].append(row)

    def cut(key: tuple[str, str]) -> list[tuple[str, str, str]]:
        try:
            text, url, license_ = library.load(*key)
            # Those made by hand are already the line that is wanted.
            return [(text if row.source == "hand" else scores.cut(text, row.bar, row.parts), url, license_) for row in by_file[key]]
        except Exception as exc:  # whatever is wrong with a file from outside, the others are fine
            print(f"!! {' '.join(key)}: {exc!r}"[:300])
            return [("", "", "")] * len(by_file[key])

    with ThreadPoolExecutor(3) as pool:
        found = [one for file in pool.map(cut, by_file) for one in file]
    rows = [row for file in by_file.values() for row in file]
    out = {}
    for row, (_, url, license_), read in zip(rows, found, verovio(script_dir, "mei", [f[0] for f in found])):
        if read and read["notes"]:
            name = NAMES.get(row.source) or ("OpenScore" if row.source.startswith("openscore") else "DCML")
            out[row.mbid] = Opening(name, url, license_, "mei", read["mei"], read["notes"], read["bars"], row.voice)
        elif url:
            print(f"!! {row.source} {row.file}: no music at bar {row.bar}")
    return out


def collect(args: argparse.Namespace) -> None:
    cache: Path = args.cache
    all_works = [Works(catalogue(args.shim, mbid, cache / "works")) for mbid in args.composer]
    ids = people([w.composer.get("wikidata") or "" for w in all_works], cache / "people.json")
    by_composer = [ids.get(w.composer.get("wikidata") or "", []) for w in all_works]
    records = cache / "records.jsonl"
    wanted = sorted({p for found in by_composer for p in found})
    done = cache / "records.done.json"  # from which export, and whose records these are
    export = [args.rism.stat().st_size, args.rism.stat().st_mtime_ns]
    there = json.loads(done.read_text()) if done.exists() else {}
    if there.get("export") != export or set(wanted) - set(there["people"]):
        print("reading RISM's catalogue, about five minutes")
        rism.extract(args.rism, set(wanted), records)
        done.write_text(json.dumps({"export": export, "people": wanted}))
    database = rism.Rism(records)
    here = {mbid for works in all_works for mbid in works.by_id}
    rows = scores.rows()
    by_hand = {r.mbid for r in rows if r.source in ("rism", "none")}
    found: dict[str, list[Opening]] = defaultdict(list)
    for works, numbers in zip(all_works, by_composer):
        for mbid, opening in from_rism(works, numbers, database):
            if mbid not in by_hand:
                found[mbid].append(opening)
    for row in rows:
        if row.source == "rism" and row.mbid in here:
            if opening := database.at(row.file, row.bar):
                found[row.mbid] = [opening]
            else:
                print(f"!! rism {row.file}: nothing at {row.bar}")
    codes = sorted({o.notation for openings in found.values() for o in openings})
    read = dict(zip(codes, verovio(args.verovio, "pae", codes)))
    for openings in found.values():
        for o in openings:
            if r := read[o.notation]:
                o.notes, o.bars = r["notes"], r["bars"]
    chosen = {mbid: got[0] for mbid, openings in found.items() if (got := choose(openings))}

    chosen = {mbid: o for mbid, o in chosen.items() if mbid in by_hand} | only_once(
        {mbid: o for mbid, o in chosen.items() if mbid not in by_hand}, {w["mbid"]: w for works in all_works for w in works.all})
    for row in rows:
        if row.mbid not in here and args.verbose:
            print(f"?? not a work of these composers: {row.mbid} {row.title}")
    for mbid, opening in from_scores([r for r in rows if r.mbid in here and r.mbid not in by_hand], args, args.verovio).items():
        if mbid in chosen and args.verbose and not alike(opening, chosen[mbid]):
            title = next(r.title for r in rows if r.mbid == mbid)
            print(f"?? {title}: {' '.join(opening.notes[:8])} in {opening.url}, {' '.join(chosen[mbid].notes[:8])} in {chosen[mbid].url}")
        chosen[mbid] = opening
    write(args.out, all_works, chosen, {r.mbid for r in rows if r.source == "none"})


def write(path: Path, all_works: list[Works], chosen: dict[str, Opening], without: set[str] = frozenset()) -> None:
    """``without``: works that don't even get the opening of their original."""
    new = path.with_suffix(".new")
    new.unlink(missing_ok=True)
    db = sqlite3.connect(new)
    db.executescript(SCHEMA)
    numbers: dict[tuple[str, ...], int] = {}
    for works in all_works:
        count = Counter()
        db.execute("INSERT OR REPLACE INTO composer VALUES(?,?)", (works.composer["mbid"], works.composer["name"]))
        for place, work in enumerate(works.all):
            of, opening = "", chosen.get(work["mbid"])
            if not opening and work["mbid"] not in without and (original := next((w for w in works.originals(work) if w["mbid"] in chosen), None)):
                opening, of = chosen[original["mbid"]], original["mbid"]
            number = None
            if opening:
                source = opening.source if opening.format == "mei" else "RISM"
                row = opening.format, opening.notation, opening.voice, source, opening.url, opening.license
                if row not in numbers:  # a piece and its first movement have the same
                    numbers[row] = db.execute("INSERT INTO incipit(format,notation,voice,source,url,license) VALUES(?,?,?,?,?,?)", row).lastrowid
                number = numbers[row]
                count[opening.format, bool(of)] += 1
            # A work of two composers is with the one in whose catalogue it has an opening, such as that of its original.
            db.execute("""INSERT INTO work VALUES(?,?,?,?,?) ON CONFLICT(mbid) DO UPDATE SET composer=excluded.composer,
                          place=excluded.place, incipit=excluded.incipit, of=excluded.of WHERE work.incipit IS NULL AND excluded.incipit IS NOT NULL""",
                       (work["mbid"], works.composer["mbid"], place, number, of))
            count["all"] += 1
        print(works.composer["name"], dict(count))
    db.execute(f"PRAGMA user_version={int(time.time())}")  # the shim's "updated"
    db.commit()
    db.execute("VACUUM")
    db.close()
    new.replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("composer", nargs="+", help="artist MBIDs")
    parser.add_argument("--shim", default="http://127.0.0.1:9549", help="where composer.getWorks is asked")
    parser.add_argument("--rism", type=Path, required=True, help="source-latest.xml.gz from https://rism.digital/exports/")
    parser.add_argument("--pdmx", type=Path, default=Path(), help="folder with the .mxl files of PDMX that scores.tsv names")
    parser.add_argument("--musescore", type=Path, default=Path("musescore"))
    parser.add_argument("--lilypond", type=Path, default=Path("lilypond"))
    parser.add_argument("--verovio", type=Path, required=True, help="folder with verovio.mjs and node_modules/verovio")
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--verbose", action="store_true", help="what to check by hand")
    sys.stdout.reconfigure(encoding="utf8", errors="replace")
    collect(parser.parse_args())


if __name__ == "__main__":
    main()
