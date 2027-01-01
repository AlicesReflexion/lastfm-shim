"""Application object wiring configuration, storage and upstream services."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time
from typing import Any, Callable

from .config import Config
from .store import Store


class App:
    def __init__(self, config: Config, store: Store | None = None, transport: Any = None,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        self.config = config
        self.clock = clock
        self.sleep = sleep
        if store is None:
            data = config.effective_data_dir()
            store = Store(data / "lfmshim.sqlite3", clock=clock)
        self.store = store
        self.transport = transport
        self.pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="lfmshim-up")
        self.discogs_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="lfmshim-dg")
        self._init_services()

    def _init_services(self) -> None:
        from . import api  # noqa: F401  (registers methods)
        from .catalogues import Catalogues
        from .composers import Composers
        from .compositions import Compositions
        from .incipits import FILE, Incipits
        from .metadata import Resolver
        from .relations import Relations
        from .tags import TagSources
        from .upstream.discogs import Discogs
        from .upstream.genius import Genius
        from .upstream.http import HttpClient
        from .upstream.listenbrainz import ListenBrainz
        from .upstream.musicbrainz import MusicBrainz
        from .upstream.sources import Bandcamp, CoverArtArchive, TheAudioDB, Wikipedia
        from .upstream.wikidata import Wikidata

        up = self.config.upstream
        self.http = HttpClient(self)
        self.mb = MusicBrainz(self.http, up.musicbrainz_url)
        self.lb = ListenBrainz(self.http, self.config.listenbrainz)
        self.wiki = Wikipedia(self.http, up.wikipedia_lang, up.wikipedia_url, up.wikidata_url)
        self.wikidata = Wikidata(self.http, up.wikidata_url)
        self.tadb = TheAudioDB(self.http, up.theaudiodb_url, up.theaudiodb_key, up.theaudiodb_enabled)
        self.caa = CoverArtArchive(self.http, up.coverart_url)
        self.bandcamp = Bandcamp(self.http, up.bandcamp_enabled)
        self.discogs = Discogs(self.http, up.discogs_url, up.resolved_discogs_token(), up.discogs_enabled)
        self.genius = Genius(self.http, up.genius_url, up.resolved_genius_token())
        self.tag_sources = TagSources(self)
        self.resolver = Resolver(self)
        self.relations = Relations(self)
        self.catalogues = Catalogues(self)
        self.composers = Composers(self)
        self.compositions = Compositions(self)
        self.incipits = Incipits(self.config.effective_data_dir() / FILE)
        from .sync import Sync
        from .webauth import WebAuth

        from .api.auth import LoginThrottle

        self.login_throttle = LoginThrottle()
        self.sync = Sync(self)
        self.web_auth = WebAuth(self)

    # Hooks used by the scrobble methods.
    def scrobbled(self, user: str, records: list) -> None:
        self.sync.scrobbled(user, records)

    def now_playing(self, user: str, record: dict) -> None:
        self.sync.now_playing(user, record)

    def feedback(self, user: str, artist: str, track: str, mbid: str, score: int) -> None:
        self.sync.feedback(user, artist, track, mbid, score)

    def start_background(self) -> None:
        self.sync.start()

    def now(self) -> int:
        return int(self.clock())

    def close(self) -> None:
        self.sync.stop()
        self.wikidata.closed = True
        self.catalogues.close()
        self.discogs_pool.shutdown(wait=True, cancel_futures=True)
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.http.close()
        self.store.close()
