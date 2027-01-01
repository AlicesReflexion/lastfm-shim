"""All works of a composer, fetched in the background and kept.

MusicBrainz lists 100 works per request and takes one request a second, so the
8,400 works of Bach need minutes. Nobody waits that long for an answer: the
first request starts the job, and later ones say how far it is. Every page is
stored as it comes, so a job goes on where it was after an error or a restart.
"""

from __future__ import annotations

from dataclasses import dataclass
import itertools
import logging
import math
import queue
import threading
from typing import Any

from .classical import Works, year
from .errors import UpstreamError

log = logging.getLogger("lfmshim.catalogues")

OK, WORKING, FAILED, UNKNOWN = "ok", "working", "failed", "unknown"
RETRY_AFTER = 60        # seconds to wait after a failure that did not say
PAGE_TTL = 7 * 86400    # how long an interrupted job can be resumed
INCOMPLETE_TTL = 6 * 3600  # when to try a source again that failed
# Part of every key: raise it when what is stored changes its meaning.
VERSION = 1


@dataclass
class Job:
    done: int = 0
    total: int = 0
    running: bool = True
    retry_at: float = 0  # after a failure


class Catalogues:
    PER_PAGE = 500  # works per answer, and per stored part

    def __init__(self, app: Any):
        self.app = app
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._closed = False
        # One composer after the other: MusicBrainz is the bottleneck. Those without any works yet
        # come before the ones that are only refreshed.
        self._queue: queue.PriorityQueue[tuple[bool, int, str, Job]] = queue.PriorityQueue()
        self._order = itertools.count()
        self._worker: threading.Thread | None = None

    def close(self) -> None:
        self._closed = True
        # Not for longer: it may be waiting a minute for a busy service, and every page is stored already.
        if self._worker:
            self._queue.put((False, -1, "", Job()))  # wakes it up
            self._worker.join(timeout=2)

    def works(self, composer: str, page: int = 1) -> dict[str, Any]:
        """A page of the works, or how far fetching them is."""
        up = self.app.config.upstream
        store = self.app.store
        about, stale = store.cache_get_with_stale(self._key(composer, "about"), min(up.stale_ttl, up.cache_ttl))
        if about is not None:
            if stale and not up.offline:
                self._start(composer, refresh=True)
            works = []
            if 1 <= page <= about["pages"]:
                works, _ = store.cache_get_with_stale(self._key(composer, page), up.stale_ttl + up.cache_ttl)
            if works is not None:
                return {"status": OK, "page": page, "works": works, **about}
        if up.offline:
            raise UpstreamError("musicbrainz", "offline mode")
        job = self._start(composer)
        wait = job.retry_at - self.app.clock()
        if not job.running:
            return {"status": FAILED, "retryafter": max(1, math.ceil(wait)), "done": job.done, "total": job.total}
        return {"status": WORKING, "retryafter": self._patience(job), "done": job.done, "total": job.total}

    def _key(self, composer: str, part: str | int) -> str:
        return f"works:{VERSION}:{composer}:{part}"

    def _patience(self, job: Job) -> int:
        """Seconds until it is worth asking again."""
        per_page = self.app.mb.WORKS_PER_PAGE
        left = math.ceil((job.total - job.done) / per_page) if job.total else 10
        return min(max(5, left + 5), 120)

    def _start(self, composer: str, refresh: bool = False) -> Job:
        """The running job of a composer; a new one if there is none, unless it just failed."""
        with self._lock:
            job = self._jobs.get(composer)
            if job and (job.running or job.retry_at > self.app.clock()):
                return job
            job = self._jobs[composer] = Job()
            if self._closed:
                raise UpstreamError("musicbrainz", "shutting down")
            self._queue.put((refresh, next(self._order), composer, job))
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, name="lfmshim-works", daemon=True)
                self._worker.start()
            return job

    def _work(self) -> None:
        while True:
            _, _, composer, job = self._queue.get()
            if self._closed:
                return
            self._run(composer, job)
            self._queue.task_done()

    def _run(self, composer: str, job: Job) -> None:
        wait: float = RETRY_AFTER
        try:
            with self.app.http.background():
                finished = self._fetch(composer, job)
            if finished:
                with self._lock:
                    self._jobs.pop(composer, None)
                return
        except UpstreamError as exc:
            log.info("works of %s failed: %s", composer, exc)
            wait = exc.retry_after or RETRY_AFTER
        except Exception:
            if self._closed:  # the database may be closed by now
                return
            log.exception("works of %s failed", composer)
        job.retry_at = self.app.clock() + wait
        job.running = False

    def _fetch(self, composer: str, job: Job) -> bool:
        """Get and store everything. False when interrupted."""
        mb, store = self.app.mb, self.app.store
        artist = mb.artist(composer, cache=False)  # or a new catalogue would have last month's dates
        if artist is None:
            self._save(composer, {"found": False}, [], self.app.config.upstream.negative_cache_ttl)
            return True
        found: dict[str, dict[str, Any]] = {}
        pages, offset = [], 0
        while True:
            if self._closed:
                return False
            key = self._key(composer, f"raw{offset}")
            page = store.cache_get(key)
            if page is None:
                page = mb.works_page(artist["id"], offset, cache=False)
                store.cache_put(key, page, PAGE_TTL)
            pages.append(key)
            if offset and page["total"] != job.total:
                # Works were added or removed, so the pages don't fit together: one could be missing.
                store.cache_delete(pages)
                raise UpstreamError("musicbrainz", "the list changed while it was read")
            found.update((w["id"], w) for w in page["works"])
            offset += mb.WORKS_PER_PAGE
            job.done, job.total = min(offset, page["total"]), page["total"]
            if offset >= page["total"]:
                break
        person, facts, complete = self._from_wikidata(artist)
        if self._closed:
            return False
        life = artist.get("life-span") or {}
        born, died = year(life.get("begin")), year(life.get("end"))
        works = Works(artist["id"], found.values(), facts, born, died)
        first, last = works.composed()
        # What is not known is left out: of the works that is half of the size.
        known = {"born": life.get("begin"), "died": life.get("end"), "begin": first, "end": last,
                 "period": person.get("movement"), "wikidata": person.get("id")}
        about = {"found": True, "composer": {"mbid": artist["id"], "name": artist.get("name") or "",
                                             **{k: v for k, v in known.items() if v}}}
        entries = [{k: v for k, v in entry.items() if v} for entry in works.entries()]
        ttl = self.app.config.upstream.cache_ttl
        if not complete:  # the pages stay, so that only the missing part is fetched again
            about["incomplete"], ttl = "wikidata", min(ttl, INCOMPLETE_TTL)
        self._save(composer, about, entries, ttl)
        if complete:
            store.cache_delete(pages)
        return True

    def _from_wikidata(self, artist: dict[str, Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]], bool]:
        """(about the composer, facts of works by MBID, whether that is all)."""
        wikidata = self.app.wikidata
        try:
            item = wikidata.item_of(artist)
            return (wikidata.artist(item), wikidata.works(item), True) if item else ({}, {}, True)
        except UpstreamError as exc:
            log.info("no facts from wikidata for %s: %s", artist["id"], exc)
            return {}, {}, False

    def _save(self, composer: str, about: dict[str, Any], works: list[dict[str, Any]], ttl: int) -> None:
        pages = [works[i:i + self.PER_PAGE] for i in range(0, len(works), self.PER_PAGE)]
        # Not in one transaction: writing megabytes would hold up everyone else.
        for number, page in enumerate(pages, 1):
            # Kept a little longer than what says that they are there.
            self.app.store.cache_put(self._key(composer, number), page, ttl + 3600)
        self.app.store.cache_put(self._key(composer, "about"), {
            **about, "total": len(works), "pages": len(pages), "updated": self.app.now()}, ttl)
