"""Wikipedia/Wikidata summaries, TheAudioDB artist art and album descriptions, Bandcamp album
descriptions, Cover Art Archive."""

from __future__ import annotations

from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import logging
import re
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from ..errors import UpstreamError
from ..metadata import norm
from .wikidata import decode

log = logging.getLogger("lfmshim.upstream")


def _rels(entity: dict[str, Any] | None, rel_type: str) -> list[str]:
    out = []
    for rel in (entity or {}).get("relations") or []:
        if rel.get("type") == rel_type and (rel.get("url") or {}).get("resource"):
            if rel.get("ended"):
                continue
            out.append(rel["url"]["resource"])
    return out


_QID_RE = re.compile(r"^Q[1-9][0-9]*$")
_DISAMBIGUATOR_RE = re.compile(r"\s*\([^)]*\)$")

# Wikidata properties holding MusicBrainz IDs, by MB entity kind.
_MBID_PROPERTIES = {"artist": "P434", "release-group": "P436", "work": "P435"}
# Sitelink badges "sitelink to redirect" and "intentional sitelink to redirect":
# an album item's page that redirects to its artist's article, typically.
_REDIRECT_BADGES = frozenset({"Q70893996", "Q70894304"})


def _title_key(title: str) -> str:
    """A page title as MediaWiki compares them (underscores, first letter)."""
    title = " ".join(title.replace("_", " ").split())
    return title[:1].upper() + title[1:]


def _named_like(title: str, entity: dict[str, Any]) -> bool:
    """True when a page title, as is or minus a "(disambiguator)", is the entity's name.

    Names may end in parentheses themselves: "1989 (Taylor's Version)".
    """
    want = norm(entity.get("title") or entity.get("name"))
    plain = title.replace("_", " ")
    return bool(want) and (norm(plain) == want or norm(_DISAMBIGUATOR_RE.sub("", plain)) == want)


class Wikipedia:
    """Resolves an MB entity's Wikipedia/Wikidata relations to a page summary."""

    def __init__(self, http, lang: str, wikipedia_url: str, wikidata_url: str):
        self.http = http
        self.lang = lang
        self.wp_base = (wikipedia_url or f"https://{lang}.wikipedia.org").rstrip("/")
        self.wd_base = wikidata_url.rstrip("/")

    def _get(self, service: str, url: str, params: dict[str, Any] | None = None, *, optional: bool, parse: Any = None) -> Any:
        """What must not fail silently is for lists of works, which mustn't hold up the lookups someone waits for."""
        return self.http.get_json(service if optional else f"{service}-bulk", url, params, optional=optional, retries=0, parse=parse)

    def _sitelinks(self, qids: list[str], optional: bool = True) -> dict[str, tuple[str, str]]:
        """{requested QID: (page title, item's QID)} for the QIDs with an article on this wiki.

        The item's QID differs from the requested one when Wikidata merged it.
        Sitelinks badged as pointing at a redirect are left out.
        """
        # wbgetentities with a sitelink filter is a few hundred bytes; the
        # full Special:EntityData dump can be megabytes for famous artists.
        data = self._get("wikidata", f"{self.wd_base}/w/api.php",
                         {"action": "wbgetentities", "ids": "|".join(qids), "props": "sitelinks",
                          "sitefilter": f"{self.lang}wiki", "format": "json"}, optional=optional, parse=decode)
        entities = (data or {}).get("entities") or {}
        out = {}
        for key, ent in entities.items():
            if not isinstance(ent, dict):
                continue
            site = (ent.get("sitelinks") or {}).get(f"{self.lang}wiki") or {}
            link = site.get("title")
            if link and not _REDIRECT_BADGES.intersection(site.get("badges") or ()):
                # A redirected QID comes back under its target's id.
                out[(ent.get("redirects") or {}).get("from") or key] = (link, str(ent.get("id") or key))
        if len(qids) == 1 and out and qids[0] not in out:
            out = {qids[0]: next(iter(out.values()))}
        return out

    def _qids_by_mbid(self, prop: str, mbid: str, optional: bool = True) -> list[str]:
        """Wikidata items whose MusicBrainz ID property names this MBID, best match first."""
        data = self._get("wikidata", f"{self.wd_base}/w/api.php",
                         {"action": "query", "list": "search", "srsearch": f"haswbstatement:{prop}={mbid}",
                          "srlimit": 3, "srprop": "", "format": "json"}, optional=optional, parse=decode)
        hits = ((data or {}).get("query") or {}).get("search") or []
        return [h["title"] for h in hits if isinstance(h, dict) and _QID_RE.match(str(h.get("title") or ""))]

    def _unlinked_page(self, entity: dict[str, Any], kind: str, optional: bool = True) -> tuple[str, str] | None:
        """(page title, QID) found from Wikidata's side when MusicBrainz has no Wikidata link."""
        prop, mbid = _MBID_PROPERTIES.get(kind), entity.get("id")
        if not prop or not mbid:
            return None
        qids = self._qids_by_mbid(prop, mbid, optional)
        if not qids:
            return None
        links = self._sitelinks(qids, optional)
        pages = [links[q] for q in qids if q in links]
        if len(qids) == 1:
            return pages[0] if pages else None
        # Several items can carry one MBID (an album and its reissue, or a
        # title track given the album's ID by mistake): take the one named
        # like the entity, else nothing rather than a guess.
        return next((page for page in pages if _named_like(page[0], entity)), None)

    def _page_for(self, entity: dict[str, Any] | None, kind: str, optional: bool = True) -> tuple[str, str] | None:
        """(page title, QID or "" when MusicBrainz links the page itself)."""
        host = urlsplit(self.wp_base).hostname
        for url in _rels(entity, "wikipedia"):
            parts = urlsplit(url)
            if parts.hostname == host and parts.path.startswith("/wiki/"):
                return unquote(parts.path[len("/wiki/"):]), ""
        wikidata_rels = _rels(entity, "wikidata")
        for url in wikidata_rels:
            qid = url.rstrip("/").rsplit("/", 1)[-1]
            if not _QID_RE.match(qid):
                continue
            page = self._sitelinks([qid], optional).get(qid)
            if page:
                return page
        # A linked Wikidata item is the item that would carry the MBID, so a
        # reverse search is only worth it when MusicBrainz links none.
        if not wikidata_rels and entity and kind:
            return self._unlinked_page(entity, kind, optional)
        return None

    @staticmethod
    def _same_subject(data: dict[str, Any], title: str, qid: str, entity: dict[str, Any] | None) -> bool:
        """False when the summary is of another article than the entity's.

        The summary endpoint follows redirects, and album or song titles often
        redirect to the artist's article.
        """
        if qid:
            page_qid = data.get("wikibase_item")
            return not page_qid or page_qid == qid
        # Linked by MusicBrainz, so no item to compare: a redirect (a renamed
        # page, say) is fine while the target is still named like the entity,
        # unless it is also named like a credited artist. A self-titled album
        # redirecting to "Foo (band)" looks like a rename otherwise; losing a
        # renamed self-titled album page is the lesser harm.
        landed = (data.get("titles") or {}).get("normalized") or data.get("title") or title
        if _title_key(landed) == _title_key(title):
            return True
        entity = entity or {}
        credits = entity.get("artist-credit") or []
        artists = [{"name": c.get("name")} for c in credits if isinstance(c, dict)]
        artists += [{"name": (c.get("artist") or {}).get("name")} for c in credits if isinstance(c, dict)]
        return _named_like(landed, entity) and not any(_named_like(landed, a) for a in artists)

    def summary(self, entity: dict[str, Any] | None, kind: str = "", optional: bool = True) -> dict[str, Any] | None:
        """Returns {"title", "extract", "url", "timestamp"} or None.

        ``kind`` ("artist", "release-group" or "work") also allows finding a page
        that MusicBrainz does not link, through the MBID stored on Wikidata.
        With ``optional=False`` a failed lookup raises instead of passing for no page.
        """
        try:
            page = self._page_for(entity, kind, optional)
            if not page:
                return None
            title, qid = page
            data = self._get("wikipedia", f"{self.wp_base}/api/rest_v1/page/summary/"
                             + quote(title.replace(" ", "_"), safe=""), optional=optional)
        except UpstreamError as exc:
            if not optional:
                raise
            log.info("wikipedia lookup failed: %s", exc)
            return None
        if not data or data.get("type") == "disambiguation" or not data.get("extract"):
            return None
        if not self._same_subject(data, title, qid, entity):
            log.info("wikipedia page %r led to %r; not used", title, data.get("title"))
            return None
        url = (((data.get("content_urls") or {}).get("desktop") or {}).get("page")
               or f"{self.wp_base}/wiki/{quote(title.replace(' ', '_'))}")
        return {"title": data.get("title") or title, "extract": data["extract"], "url": url,
                "timestamp": data.get("timestamp") or ""}


_BLANK_LINES_RE = re.compile(r"\n\s*\n")

# TheAudioDB's strDescriptionXX suffixes that are not the upper-cased ISO 639-1 code.
_TADB_LANGS = {"ja": "JP", "zh": "CN", "sv": "SE", "he": "IL", "nb": "NO", "nn": "NO"}
# Paragraphs go into a summary until it is at least this long, so a one-line
# opener ("Out now on vinyl!") is not all a client shows.
_SUMMARY_MIN_CHARS = 200


def split_description(text: str) -> tuple[str, str]:
    """(summary, whole text) of a plain-text description, whitespace tidied.

    The summary is the leading paragraphs, up to the first that brings it to
    ``_SUMMARY_MIN_CHARS``.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = [" ".join(p.split()) for p in _BLANK_LINES_RE.split(text)]
    paragraphs = [p for p in paragraphs if p]
    lead: list[str] = []
    for paragraph in paragraphs:
        lead.append(paragraph)
        if sum(map(len, lead)) >= _SUMMARY_MIN_CHARS:
            break
    return "\n\n".join(lead), "\n\n".join(paragraphs)


class TheAudioDB:
    def __init__(self, http, base_url: str, key: str, enabled: bool = True):
        self.http = http
        self.base = base_url.rstrip("/")
        self.key = key
        self.enabled = enabled

    WEB = "https://www.theaudiodb.com"

    def _lookup(self, endpoint: str, list_key: str, mbid: str, **kw) -> dict[str, Any]:
        if not self.enabled or not mbid:
            return {}
        # The free key's 30/min window is shared by images, tags and album
        # descriptions. An API call skips a lookup (uncached; the next call
        # retries) rather than queue behind a full window; background work
        # (cache warming, scrobble enrichment) still waits its turn.
        if "max_wait" not in kw and self.http._current_priority() == 0:
            kw["max_wait"] = self.http.cfg.optional_timeout
        try:
            data = self.http.get_json("theaudiodb", f"{self.base}/{self.key}/{endpoint}", {"i": mbid},
                                      optional=True, **kw)
        except UpstreamError as exc:
            log.info("theaudiodb lookup failed: %s", exc)
            return {}
        items = (data or {}).get(list_key) if isinstance(data, dict) else None
        return items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}

    def artist(self, mbid: str, **kw) -> dict[str, Any]:
        """Raw TheAudioDB artist for an MB artist MBID (the request artist_images makes)."""
        return self._lookup("artist-mb.php", "artists", mbid, **kw)

    def album(self, rg_mbid: str, **kw) -> dict[str, Any]:
        """Raw TheAudioDB album for an MB release-group MBID."""
        return self._lookup("album-mb.php", "album", rg_mbid, **kw)

    def album_description(self, rg_mbid: str, lang: str = "en", **kw) -> dict[str, Any] | None:
        """Album description for an MB release-group MBID, as a wiki summary, or None."""
        album = self.album(rg_mbid, **kw)
        if not album:
            return None
        suffix = _TADB_LANGS.get(lang.lower(), lang.upper())
        # English text is in strDescriptionEN on some albums and the unsuffixed
        # strDescription on others (observed live for OK Computer).
        fields = [f"strDescription{suffix}"] + (["strDescription"] if suffix == "EN" else [])
        text = next((album[f] for f in fields if isinstance(album.get(f), str) and album[f].strip()), "")
        if not text:
            return None
        extract, content = split_description(text)
        ident = str(album.get("idAlbum") or "")
        return {"title": album.get("strAlbum") or "", "extract": extract, "content": content,
                "url": f"{self.WEB}/album/{ident}" if ident.isdigit() else self.WEB,
                "timestamp": "", "source": "TheAudioDB"}

    def genre(self, kind: str, item: dict[str, Any]) -> tuple[str, str] | None:
        """(strGenre, public page URL) of an artist/album lookup, or None."""
        name = (item.get("strGenre") or "").strip() if isinstance(item.get("strGenre"), str) else ""
        ident = str(item.get("idArtist" if kind == "artist" else "idAlbum") or "")
        if not name:
            return None
        return name, f"{self.WEB}/{kind}/{ident}" if ident.isdigit() else self.WEB

    def artist_images(self, mbid: str, **kw) -> dict[str, str]:
        a = self.artist(mbid, **kw)
        if not a:
            return {}
        out = {}
        for field in ("strArtistThumb", "strArtistFanart", "strArtistWideThumb", "strArtistBanner",
                      "strArtistLogo", "strArtistCutout"):
            if a.get(field):
                out[field] = a[field]
        return out


_OPTIONAL_ERROR = object()

_LD_JSON_RE = re.compile(rb"<script[^>]*\btype=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)
# ASCII only: MusicBrainz URLs are user-edited, and http.client cannot send
# a non-ASCII request line.
_BANDCAMP_HOST_RE = re.compile(r"^(?!www\.)[a-z0-9-]+\.bandcamp\.com$")
_BANDCAMP_PATH_RE = re.compile(r"^/(album|track)/[A-Za-z0-9._~%-]+/?$")


def bandcamp_urls(*entities: dict[str, Any] | None) -> list[str]:
    """Bandcamp album/track page URLs among MB entities' URL relations (any relation type)."""
    out: list[str] = []
    for entity in entities:
        for rel in (entity or {}).get("relations") or []:
            url = (rel.get("url") or {}).get("resource") or ""
            if rel.get("ended") or not url:
                continue
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            # Only artist subdomains: custom domains and bandcamp.com itself are skipped.
            if (parts.scheme in ("http", "https") and _BANDCAMP_HOST_RE.match(host)
                    and _BANDCAMP_PATH_RE.match(parts.path)):
                page = f"https://{host}{parts.path.rstrip('/')}"
                if page not in out:
                    out.append(page)
    return out


def parse_bandcamp_page(body: bytes) -> dict[str, str] | None:
    """{"name", "description", "modified"} from a Bandcamp page's JSON-LD, or None without any.

    A page without a description still yields a dict (cached as "no text"),
    so only pages missing the structured data at all are retried soon.
    """
    for match in _LD_JSON_RE.finditer(body):
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") not in ("MusicAlbum", "MusicRecording"):
            continue
        description = data.get("description")
        modified = ""
        try:
            stamp = parsedate_to_datetime(str(data.get("dateModified") or ""))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            modified = stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError, IndexError, OverflowError):
            pass
        return {"name": str(data.get("name") or ""), "modified": modified,
                "description": description if isinstance(description, str) else ""}
    return None


class Bandcamp:
    """The "about" text of the Bandcamp pages MusicBrainz links to a release."""

    def __init__(self, http, enabled: bool = True):
        self.http = http
        self.enabled = enabled

    def description(self, *entities: dict[str, Any] | None) -> dict[str, Any] | None:
        """Wiki summary from the first linked Bandcamp page with a description, or None."""
        if not self.enabled:
            return None
        failed = False
        for url in bandcamp_urls(*entities)[:2]:
            try:
                # A redirect means a custom domain, which bounces cookieless
                # clients between hosts; treat it as no page. After one failure
                # (Bandcamp down or slow), only the cache is asked, so a
                # request never waits out two timeouts.
                page = self.http.get_json("bandcamp", url, optional=True, parse=parse_bandcamp_page,
                                          headers={"Accept": "text/html"}, follow_redirects=False,
                                          cache_only=failed, error_default=_OPTIONAL_ERROR,
                                          cooldown_default=_OPTIONAL_ERROR,
                                          max_wait=self.http.cfg.optional_timeout)
            except UpstreamError as exc:  # offline: try the next page's cache entry
                log.info("bandcamp lookup failed: %s", exc)
                page = _OPTIONAL_ERROR
            if page is _OPTIONAL_ERROR:
                failed = True
                continue
            if not isinstance(page, dict) or not page.get("description", "").strip():
                continue
            extract, content = split_description(page["description"])
            return {"title": page.get("name") or "", "extract": extract, "content": content, "url": url,
                    "timestamp": page.get("modified") or "", "source": "Bandcamp"}
        return None


class CoverArtArchive:
    def __init__(self, http, base_url: str):
        self.http = http
        self.base = base_url.rstrip("/")

    def front_status(self, kind: str, mbid: str, **kw) -> tuple[dict[str, str], bool]:
        """Return (images, failed). ``failed`` is True on error/timeout/cooldown, False on hit or clean 404."""
        if not mbid:
            return {}, False
        try:
            data = self.http.get_json(
                "coverart", f"{self.base}/{kind}/{mbid}", optional=True,
                cooldown_default=_OPTIONAL_ERROR, error_default=_OPTIONAL_ERROR, **kw
            )
        except UpstreamError as exc:
            log.info("cover art lookup failed: %s", exc)
            return {}, True
        if data is _OPTIONAL_ERROR:
            return {}, True
        for img in (data or {}).get("images") or []:
            if img.get("front"):
                thumbs = img.get("thumbnails") or {}
                out = {"image": img.get("image", "")}
                for size, alias in (("250", "small"), ("500", "large"), ("1200", None)):
                    url = thumbs.get(size) or (thumbs.get(alias) if alias else None)
                    if url:
                        out[size] = url
                return {k: _https(v) for k, v in out.items() if v}, False
        return {}, False

    def front(self, kind: str, mbid: str, **kw) -> dict[str, str]:
        """kind: 'release-group' | 'release'. Returns {"250","500","1200","image"}."""
        return self.front_status(kind, mbid, **kw)[0]


def _https(url: str) -> str:
    return "https://" + url[len("http://"):] if url.startswith("http://") else url
