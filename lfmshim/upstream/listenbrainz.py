"""ListenBrainz API (popularity, sitewide stats, submissions, feedback) and
ListenBrainz Labs (similar artists / recordings)."""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

from ..errors import UpstreamError
from .http import FAILED, NOT_FOUND

log = logging.getLogger("lfmshim.upstream")

MAX_LISTENS_PER_REQUEST = 1000
LISTEN_MINIMUM_TS = 1033430400
_COOLDOWN_SKIPPED = object()


def _flatten(data: Any) -> list[dict[str, Any]]:
    """Labs endpoints have returned both flat lists and lists of lists."""
    out: list[dict[str, Any]] = []
    if isinstance(data, dict):
        for key in ("payload", "data", "results"):
            if key in data:
                return _flatten(data[key])
        return [data]
    if isinstance(data, list):
        for item in data:
            if isinstance(item, list):
                out.extend(_flatten(item))
            elif isinstance(item, dict):
                out.append(item)
    return out


class ListenBrainz:
    def __init__(self, http, cfg):
        self.http = http
        self.cfg = cfg
        self.api = cfg.api_url.rstrip("/")
        self.labs = cfg.labs_url.rstrip("/")
        self._pop_locks_guard = threading.Lock()
        self._pop_locks: dict[str, threading.Lock] = {}
        self._pop_swr_lock = threading.Lock()
        self._pop_swr_inflight: set[tuple[str, str]] = set()
        self._pop_swr_cooldown: dict[tuple[str, str], float] = {}

    # ---- popularity --------------------------------------------------------
    def _pop_key(self, entity: str, mbid: str) -> str:
        return f"lbpop:{entity}:{mbid}"

    def _pop_lock(self, entity: str) -> threading.Lock:
        with self._pop_locks_guard:
            return self._pop_locks.setdefault(entity, threading.Lock())

    def _prune_pop_cooldown(self, now: float) -> None:
        if len(self._pop_swr_cooldown) > 512:
            self._pop_swr_cooldown = {k: v for k, v in self._pop_swr_cooldown.items() if v > now}
            while len(self._pop_swr_cooldown) > 512:
                self._pop_swr_cooldown.pop(next(iter(self._pop_swr_cooldown)))

    def _read_legacy_popularity(self, entity: str, field: str, mbids: list[str], ttl: int) -> dict[str, dict[str, int]]:
        """Read pre-upgrade HTTP-cached popularity batches (for seamless offline upgrades)."""
        out: dict[str, dict[str, int]] = {}
        for i in range(0, len(mbids), 100):
            chunk = mbids[i:i + 100]
            data = self.http.get_json("listenbrainz", f"{self.api}/1/popularity/{entity}", method="POST",
                                      json_body={f"{field}s": chunk}, ttl=ttl, cache_only=True, optional=True)
            if data is None:
                continue
            for row in _flatten(data):
                mbid = row.get(field)
                if mbid:
                    out[mbid] = {"listeners": int(row.get("total_user_count") or 0),
                                 "playcount": int(row.get("total_listen_count") or 0)}
        return out

    def _fetch_popularity_chunks(self, entity: str, field: str, mbids: list[str], ttl: int,
                                 *, overwrite_on_failure: bool = True
                                 ) -> tuple[dict[str, dict[str, int]], set[str], set[str]]:
        store = self.http.app.store
        out: dict[str, dict[str, int]] = {}
        failed_mbids: set[str] = set()
        skipped_mbids: set[str] = set()
        for i in range(0, len(mbids), 100):
            chunk = mbids[i:i + 100]
            try:
                data = self.http.get_json("listenbrainz", f"{self.api}/1/popularity/{entity}", method="POST",
                                          json_body={f"{field}s": chunk}, cache=False, optional=True,
                                          cooldown_default=_COOLDOWN_SKIPPED)
            except UpstreamError as exc:
                log.info("listenbrainz popularity failed: %s", exc)
                data = None
            if data is _COOLDOWN_SKIPPED:
                skipped_mbids.update(chunk)
                continue
            if data is None:
                failed_mbids.update(chunk)
                if overwrite_on_failure:
                    for m in chunk:
                        store.cache_put(self._pop_key(entity, m), FAILED, self.http.cfg.failure_cache_ttl)
                continue
            found: dict[str, dict[str, int]] = {}
            for row in _flatten(data):
                mbid = row.get(field)
                if mbid:
                    found[mbid] = {"listeners": int(row.get("total_user_count") or 0),
                                   "playcount": int(row.get("total_listen_count") or 0)}
            for m in chunk:
                if m in found:
                    val = found[m]
                    store.cache_put(self._pop_key(entity, m), val, ttl)
                    out[m] = val
                else:
                    store.cache_put(self._pop_key(entity, m), NOT_FOUND, min(ttl, self.http.cfg.negative_cache_ttl))
        return out, failed_mbids, skipped_mbids

    def _schedule_pop_swr(self, entity: str, field: str, stale_mbids: list[str], ttl: int) -> None:
        now = self.http.app.clock()
        claimed: list[str] = []
        with self._pop_swr_lock:
            self._prune_pop_cooldown(now)
            for m in stale_mbids:
                k = (entity, m)
                if k in self._pop_swr_inflight:
                    continue
                if self._pop_swr_cooldown.get(k, 0.0) > now:
                    continue
                self._pop_swr_inflight.add(k)
                claimed.append(m)
        if not claimed:
            return

        def _run() -> None:
            failed: set[str] = set(claimed)
            skipped: set[str] = set()
            try:
                store = self.http.app.store
                with self._pop_lock(entity):
                    still_stale = [m for m in claimed if store.cache_get(self._pop_key(entity, m)) is None]
                    if not still_stale:
                        failed = set()
                    else:
                        _, failed, skipped = self._fetch_popularity_chunks(
                            entity, field, still_stale, ttl, overwrite_on_failure=False
                        )
            finally:
                end_now = self.http.app.clock()
                with self._pop_swr_lock:
                    self._prune_pop_cooldown(end_now)
                    for m in claimed:
                        k = (entity, m)
                        self._pop_swr_inflight.discard(k)
                        if m in failed:
                            self._pop_swr_cooldown[k] = end_now + self.http.cfg.failure_cache_ttl
                        elif m not in skipped:
                            self._pop_swr_cooldown.pop(k, None)

        if not self.http.submit_background(_run):
            with self._pop_swr_lock:
                for m in claimed:
                    self._pop_swr_inflight.discard((entity, m))

    def _popularity(self, entity: str, field: str, mbids: list[str], ttl: int,
                    *, cache_only: bool = False) -> dict[str, dict[str, int]]:
        mbids = [m for m in dict.fromkeys(mbids) if m]
        if not mbids:
            return {}
        store = self.http.app.store
        stale_window = self.http._stale_window(ttl)
        out: dict[str, dict[str, int]] = {}
        missing: list[str] = []
        stale: list[str] = []
        for m in mbids:
            hit, is_stale = store.cache_get_with_stale(self._pop_key(entity, m), stale_window)
            if hit is None:
                missing.append(m)
            elif hit in (FAILED, NOT_FOUND):
                if is_stale:
                    missing.append(m)
            elif isinstance(hit, dict):
                out[m] = hit
                if is_stale:
                    stale.append(m)
        if stale and not cache_only and not self.http.cfg.offline and not self.http.service_in_cooldown("listenbrainz"):
            self._schedule_pop_swr(entity, field, stale, ttl)
        if missing:
            legacy = self._read_legacy_popularity(entity, field, mbids, ttl)
            if legacy:
                still_missing: list[str] = []
                for m in missing:
                    if m in legacy:
                        out[m] = legacy[m]
                        store.cache_put(self._pop_key(entity, m), legacy[m], ttl)
                    else:
                        still_missing.append(m)
                missing = still_missing
        if missing and not cache_only and not self.http.cfg.offline and not self.http.service_in_cooldown("listenbrainz"):
            with self._pop_lock(entity):
                # Re-check under the entity lock so concurrent cold lookups coalesce.
                truly_missing: list[str] = []
                for m in missing:
                    hit, is_stale = store.cache_get_with_stale(self._pop_key(entity, m), stale_window)
                    if hit is None:
                        truly_missing.append(m)
                    elif hit in (FAILED, NOT_FOUND):
                        if is_stale:
                            truly_missing.append(m)
                    elif isinstance(hit, dict):
                        out[m] = hit
                if truly_missing:
                    fetched, _, _ = self._fetch_popularity_chunks(
                        entity, field, truly_missing, ttl, overwrite_on_failure=True
                    )
                    out.update(fetched)
        return out

    def artist_popularity(self, mbids: list[str], ttl: int, *, cache_only: bool = False) -> dict[str, dict[str, int]]:
        return self._popularity("artist", "artist_mbid", mbids, ttl, cache_only=cache_only)

    def recording_popularity(self, mbids: list[str], ttl: int, *, cache_only: bool = False) -> dict[str, dict[str, int]]:
        return self._popularity("recording", "recording_mbid", mbids, ttl, cache_only=cache_only)

    def release_group_popularity(self, mbids: list[str], ttl: int,
                                 *, cache_only: bool = False) -> dict[str, dict[str, int]]:
        return self._popularity("release-group", "release_group_mbid", mbids, ttl, cache_only=cache_only)

    def _read_headers(self) -> dict[str, str]:
        """Some read endpoints now require a token (HTTP 401 otherwise)."""
        try:
            token = self.cfg.resolved_token()
        except Exception:
            token = ""
        return self._auth(token) if token else {}

    def top_recordings_for_artist(self, artist_mbid: str, ttl: int) -> list[dict[str, Any]]:
        data = self.http.get_json("listenbrainz", f"{self.api}/1/popularity/top-recordings-for-artist/{artist_mbid}",
                                  ttl=ttl, headers=self._read_headers(), optional=True)
        return _flatten(data)

    def top_release_groups_for_artist(self, artist_mbid: str, ttl: int) -> list[dict[str, Any]]:
        data = self.http.get_json(
            "listenbrainz", f"{self.api}/1/popularity/top-release-groups-for-artist/{artist_mbid}", ttl=ttl,
            headers=self._read_headers(), optional=True)
        return _flatten(data)

    # ---- stats -------------------------------------------------------------
    def sitewide(self, entity: str, count: int, offset: int, range_: str, ttl: int) -> dict[str, Any]:
        data = self.http.get_json("listenbrainz", f"{self.api}/1/stats/sitewide/{entity}",
                                  {"count": count, "offset": offset, "range": range_}, ttl=ttl)
        return (data or {}).get("payload") or {}

    # ---- labs similarity ---------------------------------------------------
    def similar_artists(self, artist_mbid: str, ttl: int) -> list[dict[str, Any]]:
        data = self.http.get_json("labs", f"{self.labs}/similar-artists/json",
                                  {"artist_mbids": artist_mbid, "algorithm": self.cfg.similar_artists_algorithm},
                                  ttl=ttl, optional=True)
        rows = [r for r in _flatten(data) if (r.get("artist_mbid") or "") != artist_mbid]
        rows.sort(key=lambda r: -float(r.get("score") or 0))
        return rows

    def similar_recordings(self, recording_mbid: str, ttl: int) -> list[dict[str, Any]]:
        data = self.http.get_json("labs", f"{self.labs}/similar-recordings/json",
                                  {"recording_mbids": recording_mbid,
                                   "algorithm": self.cfg.similar_recordings_algorithm}, ttl=ttl, optional=True)
        rows = [r for r in _flatten(data) if (r.get("recording_mbid") or "") != recording_mbid]
        rows.sort(key=lambda r: -float(r.get("score") or 0))
        return rows

    def recording_mbids(self, names: list[tuple[str, str]], ttl: int) -> dict[tuple[str, str], str]:
        """Recording MBIDs of (artist, title) pairs, in one request. Exact names only."""
        if not names:
            return {}
        rows = self.http.get_json(
            "labs", f"{self.labs}/acr-lookup/json", method="POST", ttl=ttl, retries=0,
            json_body=[{"artist_credit_name": artist, "recording_name": title} for artist, title in names],
            parse=lambda body: [(r["artist_credit_arg"], r["recording_arg"], r["recording_mbid"])
                                for r in _flatten(json.loads(body)) if r.get("recording_mbid")])
        return {(artist, title): mbid for artist, title, mbid in rows or []}

    # ---- writes (opt-in) ---------------------------------------------------
    def _auth(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Token {token}"}

    def submit(self, token: str, listen_type: str, payload: list[dict[str, Any]]) -> None:
        if listen_type not in ("single", "import", "playing_now"):
            raise ValueError(listen_type)
        if listen_type != "import" and len(payload) != 1:
            raise ValueError(f"{listen_type} takes exactly one listen")
        if len(payload) > MAX_LISTENS_PER_REQUEST:
            raise ValueError("too many listens")
        self.http.get_json("listenbrainz", f"{self.api}/1/submit-listens", method="POST",
                           json_body={"listen_type": listen_type, "payload": payload},
                           headers=self._auth(token), cache=False, retries=1)

    def feedback(self, token: str, recording_mbid: str, score: int) -> None:
        self.http.get_json("listenbrainz", f"{self.api}/1/feedback/recording-feedback", method="POST",
                           json_body={"recording_mbid": recording_mbid, "score": score},
                           headers=self._auth(token), cache=False, retries=1)

    def validate_token(self, token: str) -> dict[str, Any]:
        return self.http.get_json("listenbrainz", f"{self.api}/1/validate-token", headers=self._auth(token),
                                  cache=False) or {}


def listen_payload(s: dict[str, Any], *, include_ts: bool = True, client: str = "lfmshim",
                   client_version: str = "") -> dict[str, Any]:
    """Convert a Last.fm scrobble dict into a ListenBrainz listen."""
    info: dict[str, Any] = {"submission_client": client}
    if client_version:
        info["submission_client_version"] = client_version
    if s.get("duration"):
        info["duration_ms"] = int(s["duration"]) * 1000
    if s.get("trackNumber"):
        info["tracknumber"] = str(s["trackNumber"])
    if s.get("mbid"):
        info["recording_mbid"] = s["mbid"]
    if s.get("album_mbid"):
        info["release_mbid"] = s["album_mbid"]
    if s.get("artist_mbid"):
        info["artist_mbids"] = [s["artist_mbid"]]
    meta: dict[str, Any] = {"artist_name": s["artist"], "track_name": s["track"], "additional_info": info}
    if s.get("album"):
        meta["release_name"] = s["album"]
    listen: dict[str, Any] = {"track_metadata": meta}
    if include_ts:
        listen["listened_at"] = int(s["timestamp"])
    # MAX_LISTEN_SIZE is 10240 bytes; trim optional data if a listen is huge.
    if len(json.dumps(listen)) > 10000:
        meta["additional_info"] = {"submission_client": client}
    return listen
