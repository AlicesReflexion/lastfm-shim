# Compatibility matrix

What the shim implements of the [Last.fm API 2.0](https://www.last.fm/api), and where it
behaves differently. The shim is **not** Last.fm. It returns Last.fm-shaped responses
built from open data: MusicBrainz, ListenBrainz, Wikipedia/Wikidata, TheAudioDB, Discogs
and the Cover Art Archive. Your listening history, loves and tags come from local storage. Popularity
numbers (`listeners`, `playcount`) are ListenBrainz figures, not Last.fm figures.

`python -m lfmshim methods` prints the same list from the running code. A test
(`tests/test_integration.py`) fails if a registered method is missing here.

## Status levels

| Status | Meaning |
| --- | --- |
| **full** | The Last.fm parameters and response shape are implemented, and the semantics match. Values come from the source listed. |
| **approximate** | The response shape is implemented, but ranking or meaning differs materially (see notes). |
| **stub** | Returns a valid, empty or minimal response, because no upstream data exists. |
| **extension** | Not a Last.fm method; the shim adds it. |
| **unsupported** | Returns error 3 (Invalid Method). |

## Protocol

| Area | Behaviour | Status |
| --- | --- | --- |
| Endpoint | `/2.0/` and `/2.0`, GET query or `application/x-www-form-urlencoded` POST (query and body are merged). | full |
| Method names | Case-insensitive (`artist.getinfo` works). | full |
| Format | XML by default. `format=json` gives JSON. `callback=` gives JSONP (identifier-validated). | full |
| XML envelope | `<lfm status="ok">` / `<lfm status="failed"><error code="N">`. | full (observed) |
| JSON errors | `{"message": …, "error": N}`. Error 6 raised by a method (HTTP 200) also carries `"links": []`; HTTP 400/403 errors do not. | full (observed for errors 3, 6, 10) |
| HTTP status | Error 6 from a method → **200**. Missing `api_key` → error **6** with **400** (checked before the method name). Error 3 → **400**. Error 10 → **403**. All observed. Others (not yet observed): 403 for auth/session/signature, 429 for error 29, 503 for errors 11/16, 500 for error 8. | partly observed |
| JSON scalars | Strings, as on Last.fm, except where Last.fm was seen to send numbers: `album.getInfo` `tracks.track[].duration` and `@attr.rank` are JSON integers (an unknown duration is `null`). Ranks elsewhere, such as `artist.getTopTracks`, stay strings. Other fields were not checked. | partly observed |
| One-item lists | Rendered as JSON arrays by default. This matches live Last.fm for `artist.search`, `artist.getSimilar`, `artist.getTopTracks`, `chart.getTopTracks` and `user.getRecentTracks` with `limit=1` (observed). `api.json_collapse_single = true` renders them as objects instead, for old clients written against that quirk. | full (observed) |
| `opensearch:` XML | The shim declares `xmlns:opensearch`. Live Last.fm does not, so strict parsers reject its XML (observed). | intentional difference |
| `api_key` | Required (error 6, HTTP 400 if missing, as observed). Any key is accepted unless `api.api_keys` allowlists some; others get error 10. | full |
| `api_sig` | Verified when the client's secret is in `api.clients`. Policies: `verify-known` (default), `strict`, `off`. | full |
| Write methods | Must be POST (error 3 otherwise). Signed, with a valid `sk` (error 9 otherwise). | full |
| Cross-site browser requests | Write and auth calls carrying a foreign `Origin` or `Sec-Fetch-Site: cross-site` are refused (error 4). Unknown `Host` headers get HTTP 421 (DNS-rebinding guard). | shim-specific |
| `tagsources=1` | Shim extension, off by default. On `album.getInfo`, `album.getTopTags`, `artist.getInfo` and `artist.getTopTags`, adds `source` elements to the tag list for attribution (see [Tag sources](#tag-sources-and-attribution)). Without it, responses keep the standard shape. | shim-specific |
| Images | Six `image` entries (`small`…`mega`, plus an unsized one), as observed in live XML. | full |
| Upstream outage | When MusicBrainz is down: error 16 (temporary error), so clients retry. Enrichment (popularity, similarity, images, wikis, covers) has a 3 s timeout; on failure those fields are empty or 0, and the failure is cached for 5 min. | shim choice |

## Methods

| Method | Status | Source / notes |
| --- | --- | --- |
| `album.addTags` | full | Stored locally only. |
| `album.getInfo` | full | MusicBrainz release group, plus its earliest official release for the tracklist. `mbid` is the release MBID; release or release-group MBIDs are accepted as input. CAA cover, Wikipedia wiki (found as for `artist.getInfo`, with Wikidata's release-group ID P436; when several items carry the ID, the one named like the album, else none); without a Wikipedia page, TheAudioDB's album description in `upstream.wikipedia_lang` (no CC BY-SA notice, link reads "Read more on TheAudioDB"); else the "about" text of an `*.bandcamp.com` album or track page linked to the release in MusicBrainz (custom-domain Bandcamp pages are skipped). ListenBrainz release-group stats. `tags` as in `album.getTopTags`. |
| `album.getTags` | full | Local personal tags. |
| `album.getTopTags` | approximate | Discogs styles, then genres, of the master linked from the MusicBrainz release group (else of the release linked from the chosen MB release). Else TheAudioDB's album genre, else MusicBrainz release-group tags and genres. Discogs tags are unranked, so each has count 100. See [Tag sources](#tag-sources-and-attribution). |
| `album.removeTag` | full | Local. |
| `album.search` | approximate | MusicBrainz relevance ranking. Covers only when cached. |
| `artist.addTags` | full | Local. |
| `artist.getCorrection` | full | Canonical MusicBrainz name. Returns an empty `corrections` when the input is already canonical. |
| `artist.getInfo` | full | MusicBrainz identity and tags. Bio from Wikipedia via the MusicBrainz wikipedia/wikidata relations, or, when MusicBrainz links no Wikidata item, the item whose MusicBrainz artist ID (P434) is this artist (CC BY-SA attribution included). Image from TheAudioDB. `stats` from ListenBrainz. `similar` from ListenBrainz Labs. `ontour` is always 0. `bio.published` is the Wikipedia revision time. Similar artists come without images (see `artist.getSimilar`). `tags` as in `artist.getTopTags`. |
| `artist.getSimilar` | approximate | ListenBrainz Labs session-based similarity. `match` is the score normalised to the top result (`"1"` for the first). Images appear only for artists whose TheAudioDB image is already cached (for example from an earlier `artist.getInfo`); fetching them would cost about 2 s per artist at TheAudioDB's free-key rate, so the list is usually imageless. |
| `artist.getTags` | full | Local. |
| `artist.getTopAlbums` | approximate | ListenBrainz top release groups (all-time listens). **Needs `listenbrainz.token`**: this endpoint answers HTTP 401 without one (observed 2026-11-19), and the list is then empty. |
| `artist.getTopTags` | approximate | Discogs styles, then genres, each counted once per distinct album over the artist's most-listened studio albums (up to `upstream.discogs_artist_albums`, default 10). Else TheAudioDB's artist genre, else MusicBrainz tags and genres. See [Tag sources](#tag-sources-and-attribution). |
| `artist.getTopTracks` | approximate | ListenBrainz top recordings (all-time listens). **Needs `listenbrainz.token`** (HTTP 401 without one); the list is empty otherwise. |
| `artist.removeTag` | full | Local. |
| `artist.search` | approximate | MusicBrainz relevance, not popularity. `listeners` from ListenBrainz. |
| `auth.getMobileSession` | full | Local username and password, PBKDF2-SHA256 (600k iterations), constant-work checks, 5 failures per 5 minutes then error 29. The legacy `authToken` form is unsupported (error 4). |
| `auth.getSession` | full | Exchanges a token approved at `/api/auth/`. Tokens are single-use and expire after 1 h (error 15). Unapproved tokens give error 14. `api.auto_authorize_user` can skip the browser step. |
| `auth.getToken` | full | 32-hex token. |
| `chart.getTopArtists` | approximate | ListenBrainz sitewide stats (`upstream.chart_range`, default `week`). `listeners` is 0. |
| `chart.getTopTags` | stub | No global tag ranking upstream; lists tags used locally. |
| `chart.getTopTracks` | approximate | ListenBrainz sitewide recordings. `listeners` is 0. |
| `album.getPerformers` | extension | Who plays on each recording of a release, with instrument or voice, and when it was recorded, from MusicBrainz. See [Classical music](#classical-music). |
| `composer.getIncipits` | extension | The opening bars of all works of a composer that have them, as notation, from a file collected by hand. See [Classical music](#classical-music). |
| `composer.getInfo` | extension | Whether an artist is a classical composer, and what speaks for it, from MusicBrainz and Wikidata. See [Classical music](#classical-music). |
| `composer.getWorks` | extension | Everything a classical composer wrote, as collections, pieces and movements, from MusicBrainz and Wikidata. See [Classical music](#classical-music). |
| `geo.getTopArtists` | approximate | No per-country data upstream: returns the global chart. `country` is still required. |
| `geo.getTopTracks` | approximate | Same as above. |
| `library.getArtists` | full | Local scrobbles. |
| `tag.getInfo` | approximate | `reach`/`total` are the count of MusicBrainz artists with the tag. Wiki is empty. |
| `tag.getSimilar` | stub | Always empty. |
| `tag.getTopAlbums` | approximate | MusicBrainz album release groups carrying the tag, by search rank. |
| `tag.getTopArtists` | approximate | MusicBrainz artists carrying the tag, by search rank. |
| `tag.getTopTags` | stub | Tags used locally. |
| `tag.getTopTracks` | approximate | MusicBrainz recordings carrying the tag. |
| `tag.getWeeklyChartList` | approximate | Generated Sunday 12:00 UTC weeks for the last year; there are no tag charts behind them. |
| `track.addTags` | full | Local. |
| `track.getCorrection` | full | Canonical MusicBrainz recording and artist, with `artistcorrected`/`trackcorrected`. |
| `track.getInfo` | full | MusicBrainz recording. Ambiguous titles are resolved by ListenBrainz popularity; videos are excluded. `album` is the canonical official studio release (an `album` parameter is honoured as a hint). `duration` is in ms. `userplaycount`/`userloved` come from local data. |
| `track.getRelations` | extension | Samples, covers, remixes and other links to specific songs, from MusicBrainz and Genius. See [Song relations](#song-relations). |
| `track.getSimilar` | approximate | ListenBrainz Labs similar recordings. `playcount` is 0. |
| `track.getTags` | full | Local. |
| `track.getTopTags` | full | MusicBrainz recording tags and genres. |
| `track.love` | full | Local. Optional ListenBrainz feedback (score 1); the recording MBID is resolved if not given. |
| `track.removeTag` | full | Local. |
| `track.scrobble` | full | Array notation, at most 50 per call. Ignore codes 1 (no artist), 2 (no track), 3 (older than `api.scrobble_max_age`, default 14 days), 4 (more than 10 min in the future). Duplicates are accepted once (safe client retries). Each call, batch included, is stored together with its forwarding in one transaction. `corrected` is always 0. Optional ListenBrainz forwarding: one accepted scrobble is sent as `single`, a batch as one `import`. |
| `track.search` | approximate | MusicBrainz relevance. `artist` narrows results. Images are empty. |
| `track.unlove` | full | Local. Optional ListenBrainz feedback score 0. |
| `track.updateNowPlaying` | full | Local, expires after `duration` (default 10 min), and is cleared when the track is scrobbled. Optional ListenBrainz `playing_now`; dropped rather than retried once stale. |
| `user.getFriends` | stub | No social graph; always empty. |
| `user.getInfo` | full | Local user. `image` is empty. `country` is "None" unless set. |
| `user.getLovedTracks` | full | Local. |
| `user.getPersonalTags` | full | Local. |
| `user.getRecentTracks` | full | Local scrobbles. Now playing comes first on page 1 with `@attr.nowplaying`. Supports `from`, `to` and `extended`. Covers appear once cached; background enrichment fetches them. |
| `user.getTopAlbums` | full | Local. Periods `overall`, `7day`, `1month`, `3month`, `6month`, `12month`. |
| `user.getTopArtists` | full | Local, same periods. |
| `user.getTopTags` | full | Local. |
| `user.getTopTracks` | full | Local, same periods. |
| `user.getWeeklyAlbumChart` | full | Local. The default range is the last complete Sunday-noon week. |
| `user.getWeeklyArtistChart` | full | Local. |
| `user.getWeeklyChartList` | full | Weeks since the first local scrobble. |
| `user.getWeeklyTrackChart` | full | Local. |
| `work.getDescription` | extension | The introduction of the Wikipedia article on a work. See [Classical music](#classical-music). |
| `work.getIncipits` | extension | The opening bars of up to 100 works, as notation, from a file collected by hand. See [Classical music](#classical-music). |
| `work.getInfo` | extension | A work and what it is part of, from MusicBrainz. See [Classical music](#classical-music). |

### Unsupported

- The legacy Audioscrobbler submissions protocol (`post.audioscrobbler.com`, handshake/1.2). Only API 2.0 scrobbling is supported.
- Undocumented or deprecated methods such as `user.getArtistTracks`, `user.getTrackScrobbles`, `user.getRecentStations`, and anything for radio, events, venues, groups or playlists (most of these were removed from Last.fm itself). These return error 3.
- `multipart/form-data` POST bodies.
- `lang` (bio language). Wikipedia language is set globally with `upstream.wikipedia_lang`.
- Spelling corrections in scrobble responses (`corrected="1"`).
- Real Last.fm accounts and data. The shim never contacts Last.fm.

## Tag sources and attribution

Album and artist tags (`album.getInfo`, `album.getTopTags`, `artist.getInfo`,
`artist.getTopTags`) come from **one** source per list, the first that has data:

| Source | Albums | Artists |
| --- | --- | --- |
| 1. Discogs | The master linked from the MusicBrainz release group, else the release linked from the chosen MB release. Styles first, then genres, in Discogs order. Every count is 100, because Discogs does not rank them. | Styles, then genres, of the artist's studio albums: MB release groups with a Discogs link, most ListenBrainz listeners first, up to `upstream.discogs_artist_albums`. A tag counts once per distinct album, and pressings of one master count once. Counts are scaled so the most common tag is 100. Genres follow styles, so counts are not always descending (`alternative rock` 78 can precede `rock` 100). |
| 2. TheAudioDB | Album `strGenre`. | Artist `strGenre`, from the same lookup as the artist image. |
| 3. MusicBrainz | Release-group tags and genres, as before. | Artist tags and genres, as before. |

If TheAudioDB's 30/min limit would hold an API call for more than `upstream.optional_timeout`,
that call skips TheAudioDB for albums and artists alike: it shows MusicBrainz tags this once, and
the next call retries.

The shim reaches Discogs only through links curated on MusicBrainz, never by a name search,
and reads it without a token. Without a token Discogs allows 25 requests per minute, so one
API call makes at most `upstream.discogs_request_budget` (default 2) uncached Discogs lookups.
The rest are queued once for the background worker. Until the worker has fetched them, an
artist's tags are counted over the albums cached so far, or come from the fallback sources.
Repeated calls can therefore show more tags during the first minute or so. Cached lookups last
`upstream.cache_ttl` (30 days, with stale-while-revalidate via `upstream.stale_ttl`). Track tags (`track.getInfo`, `track.getTopTags`) are still
MusicBrainz tags. Personal tags (`*.getTags`, `*.addTags`, `*.removeTag`,
`user.getPersonalTags`) are local and unaffected.

Every tag's `url` is still its Last.fm-style tag page. To show where the tags came from, add
`tagsources=1` to the request. The tag list then also carries one `source` element per page
that supplied tags:

```json
"toptags": {
  "tag": [{"count": "100", "name": "alternative rock", "url": "https://www.last.fm/tag/alternative+rock"}],
  "source": [{"name": "Discogs", "provider": "discogs",
              "url": "https://www.discogs.com/master/3334-Coldplay-Parachutes"}],
  "@attr": {"artist": "Coldplay", "album": "Parachutes"}
}
```

In XML this is `<source><name>Discogs</name><provider>discogs</provider><url>…</url></source>`
inside `<toptags>` or `<tags>`. `provider` is `discogs`, `theaudiodb` or `musicbrainz`. For
an artist the list starts with the Discogs artist page (when MusicBrainz links one), followed
by each album master that contributed. TheAudioDB sources link to `theaudiodb.com/artist/{id}`
or `/album/{id}`, and MusicBrainz sources to the artist or release-group page. Clients that do
not send the parameter never see `source`.

## Song relations

`track.getRelations` is an extension: Last.fm has nothing like it. It lists the songs one song
is directly connected to, and how.

| Parameter | Meaning |
| --- | --- |
| `mbid` | Recording MBID. Required unless `artist` and `track` are given. |
| `artist`, `track` | Used to find the song when the MBID is missing or unknown. |
| `albummbid` | Release MBID, optional. MusicBrainz then answers for the whole album at once, so asking for every song on it costs one request instead of one each. |
| `source` | `musicbrainz` or `genius`: ask only that one. Default: both. `genius` alone needs `artist` and `track`. |

```json
"relations": {
  "relation": [
    {"type": "samples", "name": "Cargo culte", "artist": "Serge Gainsbourg",
     "mbid": "7a460071-71f4-4c02-9586-3b4f9fb60fcb", "work": "", "source": ["musicbrainz", "genius"]}
  ],
  "work": [{"mbid": "…", "name": "Paper Tiger", "cover": "0"}],
  "source": [{"name": "musicbrainz", "status": "ok"},
             {"name": "genius", "status": "failed", "retryafter": "51840"}],
  "@attr": {"artist": "Beck", "track": "Paper Tiger", "mbid": "…"}
}
```

**`relation`** reads from the song asked about to the listed one: `samples` means it samples the
listed song, `sampled_by` that the listed song samples it.

| This song's own origins | The other way round |
| --- | --- |
| `samples` | `sampled_by` |
| `interpolates` (replays or quotes music or lyrics) | `interpolated_by` (Genius only) |
| `cover_of` | `covered_by` (Genius only) |
| `based_on` | not listed: ask for the other song |
| `remix_of` | `remixed_by` |
| `mashes_up` | `mashed_up_by` |
| `live_version_of` | `has_live_version` |
| `edit_of`, `instrumental_of`, `acapella_of`, `karaoke_of` | `has_edit`, `has_instrumental`, `has_acapella`, `has_karaoke` |

- `mbid` is empty when the recording is uncertain. It is one recording of the related song, and
  often not the one in a given library (album, single and remaster differ), so also compare
  `artist` and `name`.
- `work` is set when MusicBrainz links the composition instead of a recording. Any song with that
  work under `work` and `cover` 0 is a match. If the original artist is uncertain, `artist` and
  `mbid` are empty and `name` is the title of the composition.

**`work`** lists the compositions the song performs, and whether as a `cover`. Two songs that
share one are versions of the same composition.

**`source`** says how each lookup went. Relations from the other sources are still returned.

| `status` | Meaning |
| --- | --- |
| `ok` | The source knows the song. No relations from it means it lists none. |
| `unknown` | The source does not know the song. |
| `failed` | The lookup failed: ask again after `retryafter` seconds. What did succeed is cached. |
| `off` | Not configured (Genius without a token). |

**Genius** needs a "Client Access Token" (`upstream.genius_token_file`) and allows 10,000 requests
a day (observed 2026-12-27). A song takes a search, and a lookup if it is found, so that is about
5,000 to 6,000 songs a day. Once the day's requests are used up, every answer is `failed` at once,
with the seconds left in `retryafter`. A search result counts only if title and artist are the
same, apart from spelling. Genius has no MBIDs: they come from ListenBrainz Labs, for exact
matches of artist and title only. Translations are left out.

These lookups run at background priority, so asking for a whole library does not hold up other
requests. They are cached for `upstream.cache_ttl`.

## Classical music

Last.fm knows songs and albums. These extensions describe compositions: what a piece is, what it
belongs to, and what its parts are. Values that are not known are left out, in JSON and in XML.

### `composer.getInfo`

Whether an artist is a classical composer, by artist `mbid`: whether `composer.getWorks` makes sense
for them. It costs two requests to MusicBrainz and two to Wikidata, so a few seconds.

```json
"composer": {
  "mbid": "e1d521ea-…", "name": "Erik Satie", "sortname": "Satie, Erik", "type": "Person",
  "born": "1866-05-17", "died": "1925-07-01",
  "classical": "yes", "sign": ["tags", "wikidata"],
  "works": {"total": "705", "checked": "98", "classical": "2", "songs": "7"},
  "tag": [{"name": "classical", "count": "4"}, {"name": "composer", "count": "4"}, …],
  "wikidata": {"id": "Q187192", "movement": ["avant-garde"], "genre": ["Romantic music", "Impressionism"],
               "occupation": ["composer", "pianist"]},
  "@attr": {"mbid": "e1d521ea-…", "status": "ok"}
}
```

`sign` has what speaks for it:

| `sign` | Meaning |
| --- | --- |
| `works` | At least 5 works, and at least a fifth of all, have an opus or catalogue number, a key, or a classical type such as "Sonata" or "Motet" (`works.classical`). Only the first 100 works are looked at, and of these only the artist's own compositions count (`works.checked`). |
| `tags` | At least 15 % of the votes for tags and genres in MusicBrainz are for classical ones. |
| `wikidata` | A classical genre, movement or occupation in Wikidata. |

`classical` is `yes` with two of them, or with `works` if it is at least half of the works. It is `no` without
any, or with only `tags` or `wikidata` if at least half of at least 5 works are songs. Otherwise it is `unsure`,
mostly for composers between classical and other music. It is also `unsure` if too little is known for a `no`:
fewer than 5 works and no tags or values from Wikidata, or few works of which at least half look classical.
`tag` has the 12 most frequent tags and all classical ones. Traditions like Hindustani classical music don't count.
`status` and `retryafter` are as in `work.getInfo`. If Wikidata does not answer, `@attr` has
`"incomplete": "wikidata"`, and `classical` is `unsure` instead of `no`. Ask again after a minute or more.

### `composer.getWorks`

All works of a composer, by artist `mbid`. `page` (from 1) is optional: an answer has up to 500 works.

MusicBrainz lists 100 works per request and takes one request a second, so Chopin (712 works)
needs about 20 seconds and Bach (8,441) about 6 minutes. The first request starts that in the
background and answers at once. Ask again until `status` is `ok`:

```json
"works": {"work": [], "@attr": {"mbid": "24f1766e-…", "status": "working", "retryafter": "84", "done": "600", "total": "8441"}}
```

| `status` | Meaning |
| --- | --- |
| `ok` | The works are there: `page`, `perPage`, `totalPages`, `total`, and `updated` (Unix time). |
| `working` | Ask again after `retryafter` seconds. `done` of `total` works are loaded. |
| `failed` | The same, after an error. The next request goes on where it stopped, also after a restart. |
| `unknown` | MusicBrainz has no artist with this MBID. |

A finished catalogue is kept for `upstream.cache_ttl`. After that the old one is still returned while
a new one is loaded (`upstream.stale_ttl`). Compare `updated` between pages: if it changed, start
again from page 1.

```json
"works": {
  "composer": {"mbid": "09ff1fe8-…", "name": "Fryderyk Chopin", "born": "1810-03-01", "died": "1849-10-17",
               "begin": "1817", "end": "1849",
               "period": ["Romantic music"], "wikidata": "Q1268"},
  "work": [
    {"mbid": "7f3f7fdf-…", "name": "Sonata for Piano no. 2 in B‐flat minor, op. 35 “Funeral March”",
     "kind": "piece", "set": "Piano Sonata", "number": "2", "key": "B-flat minor", "nickname": "Funeral March",
     "opus": "op. 35", "catalogue": "B. 114",
     "numbers": [{"catalogue": "Works of Fryderyk Chopin by opus number", "number": "op. 35"}, …],
     "form": "sonata", "type": "Sonata", "scoring": ["piano"], "begin": "1839", "end": "1839",
     "sources": {"key": "musicbrainz", "scoring": "musicbrainz", "form": "musicbrainz", "year": "musicbrainz"},
     "listed": "1"},
    {"mbid": "049ff4b5-…", "name": "Sonata for Piano no. 2 in B‐flat minor, op. 35: I. Grave – Doppio movimento",
     "kind": "movement", "parent": "7f3f7fdf-…", "position": "1", "numeral": "I", "number": "1",
     "part": "Grave – Doppio movimento", "opus": "op. 35", "begin": "1839", "end": "1839", …}
  ],
  "@attr": {"mbid": "09ff1fe8-…", "status": "ok", "page": "1", "perPage": "500", "totalPages": "2", "total": "715", "updated": "1798790400"}
}
```

`composer.begin` and `end` are the first and last year of a composition, as opposed to the life dates
`born` and `died`. `period` has the movements Wikidata names, if any: "Romantic music", "Baroque music".

What MusicBrainz does not say is filled in from Wikidata, where its items have the MBID of the work.
That is mostly the scoring, and for some composers the year. Where both have a value MusicBrainz's
counts, and `sources` says which it was. If Wikidata does not answer, the works come without it,
`@attr` has `"incomplete": "wikidata"`, and it is tried again when they are asked for after six hours.

Every work is followed by its parts, in order, and the first composed comes first. Works without a
year are last. The parts of a work can go on on the next page.

| Field | Meaning |
| --- | --- |
| `kind` | `collection`: several pieces together ("Nocturnes, op. 9", "Brandenburg Concertos"). `piece`: a composition of its own. `movement`: part of a piece at any depth, also acts, scenes and variations. |
| `parent`, `position` | The work it is part of, and its place in there from 1. `placed` is `title` if MusicBrainz lacks the link and only the title says so; there is no `position` then, and it can be a second entry of one of the other parts. |
| `name`, `note`, `english` | MusicBrainz's title, its disambiguation, and the English title if it has one. |
| `part` | The title without the parent's: "Andante con moto". `numeral` is the number as written ("II", "4a"), `number` its value. |
| `set`, `number` | For pieces: what it is counted among, and the number: "Piano Sonata", 14. Pieces with the same `set` make up a grid. Sets can also lack a number ("Mazurka" in A minor). |
| `key`, `nickname`, `tempo` | "C-sharp minor", "Moonlight", "Andante". |
| `opus`, `catalogue` | "op. 27 no. 2" and the usual other number ("K. 331", "BWV 988"). `numbers` has all of them by catalogue. |
| `form`, `type`, `scoring` | The form in lower case ("nocturne"), MusicBrainz's work type, and the instruments or ensembles it is for, as far as the title says. |
| `begin`, `end` | Years of composing. `published` and `premiered` are years from Wikidata. |
| `status` | Any of `fragment`, `sketch`, `lost`, `doubtful`, `spurious`. |
| `variant`, `variantof` | For anything but the original: `arrangement`, `version` (another version by the composer, a completion, an edition), `adaptation` (new work on old material) or `duplicate` (a second entry of the same piece or movement), and the original if known. |
| `origins`, `arrangers`, `cocomposers` | What it was made from according to MusicBrainz, and other people who wrote on it. |
| `sources` | Where `key`, `form`, `scoring` and `year` come from: `musicbrainz`, `wikidata`, `alias` (other titles there), `parts` (the year spans those of the parts), or `collection` (the year is that of the whole opus). `opus`, `number` and `nickname` are in there only if they were worked out: from the `title`, the `position` in the opus, or an `alias`. |
| `listed` | 1 for what belongs on a list of the composer's works: pieces and collections that are no variant, lost, doubtful or only a fragment. Of composers whose works have catalogue numbers it leaves out single works about which nothing but the name is known: those are mostly stray entries. To count compositions, count the pieces among them. |

MusicBrainz has one kind of work and one kind of part, so `kind` is worked out from the links, types,
catalogue numbers and titles together. Where MusicBrainz is inconsistent, so is the answer.

### `work.getInfo`

One work by its `mbid`, for works that the composer's catalogue does not have: new ones, arrangements
by others, works without a composer. The answer is like that of `composer.getWorks`, at once and
without values from Wikidata. `work` starts with the outermost thing the work is part of, and ends with
the work itself:

```json
"works": {
  "composer": {"mbid": "09ff1fe8-…", "name": "Fryderyk Chopin"},
  "work": [
    {"mbid": "7f3f7fdf-…", "name": "Sonata for Piano no. 2 in B‐flat minor, op. 35 “Funeral March”", "kind": "piece", …},
    {"mbid": "4c44b1e9-…", "name": "Sonata for Piano no. 2 …: III. Marche funèbre. Lento", "kind": "movement",
     "parent": "7f3f7fdf-…", "position": "3", "numeral": "III", "part": "Marche funèbre. Lento", …}
  ],
  "@attr": {"mbid": "4c44b1e9-…", "status": "ok"}
}
```

This and the following methods take up to a few seconds the first time. `status` is `ok`, `unknown`
(MusicBrainz has nothing with this MBID) or `failed`, with the seconds to wait in `retryafter`.
`@attr.mbid` is the one MusicBrainz has now, which is another one if it merged two entries. `composer` is that
of the work, or of its piece if only that has one. What is by somebody else is left out.

### `work.getDescription`

The introduction of the Wikipedia article on a work, by its `mbid`. If a work has none, it is that of the
nearest work it is part of: for a movement its piece, for a nocturne of op. 9 the article on op. 9.
`work` says which one it is about.

```json
"description": {
  "text": "The Nocturnes, Op. 9 are a set of three nocturnes for solo piano written by Frédéric Chopin …",
  "title": "Nocturnes, Op. 9 (Chopin)", "url": "https://en.wikipedia.org/wiki/Nocturnes%2C_Op._9_(Chopin)",
  "source": "wikipedia", "license": "CC BY-SA 4.0",
  "work": {"mbid": "660d0d25-…", "name": "Nocturnes, op. 9"},
  "@attr": {"mbid": "1e14127f-…", "status": "ok"}
}
```

If there is no article, `status` is `ok` and `text` is missing. The language is `upstream.wikipedia_lang`.

### `work.getIncipits` and `composer.getIncipits`

The opening bars of works, two to four bars or about one line, as notation that
[Verovio](https://www.verovio.org) can draw. They come from `incipits.db` in the data directory, which
is made by hand on another computer: [INCIPITS.md](INCIPITS.md) says how and from what. Nothing is asked
from the internet. Without the file every work is `unknown`. A new file counts from the next request on.

`work.getIncipits` takes up to 100 works as `mbid`, separated by commas:

```json
"incipits": {
  "incipit": [
    {"mbid": "1c1f6b3c-…", "status": "ok", "format": "mei", "notation": "<mei …>",
     "source": "DCML", "url": "https://github.com/DCMLab/…", "license": "CC BY-NC-SA 4.0"},
    {"mbid": "9ac1b0f4-…", "status": "ok", "format": "pae", "notation": "@clef:G-2\n@keysig:xF\n@timesig:c\n@data:…",
     "voice": "violin I", "source": "RISM", "url": "https://rism.online/sources/…", "license": "CC BY 3.0"},
    {"mbid": "5bd01f5a-…", "status": "none"}],
  "@attr": {"updated": "1798790400"}
}
```

- `status` is `ok`, `none` (looked at, but there is no opening for it) or `unknown` (not looked at).
- `format` is `pae` (Plaine & Easie code, one voice, from RISM) or `mei` (from a score, so both hands of the
  piano or all four players of a quartet).
- `voice` says what plays it, if that is not plain from the notation or is only a part of the music.
- `of` is there if the work is an arrangement, another version or a second entry, and this is the opening of
  the work with that MBID. Its key and instruments can be others.
- `source`, `url` and `license` have to be shown with the notation. Some of it is not for commercial use.
- A piece has the opening of its first movement, and each movement its own where one is known.
- `updated` says when the file was made, in Unix time (0: there is no file). Ask again when it changes.

`composer.getIncipits` gives all works of a composer that have an opening, by artist `mbid` and `page`, in
the order of `composer.getWorks`. `@attr` has `status` and `updated`, and if `status` is `ok` and not
`unknown`, also `page`, `perPage` (100), `totalPages` and `total`.

### `album.getPerformers`

Who plays on every recording of a release, by release `mbid`, with one request to MusicBrainz.

```json
"performers": {
  "recording": [
    {"mbid": "…", "name": "Requiem in D minor, K. 626: III. Sequenz: Tuba mirum",
     "performer": [
       {"mbid": "…", "name": "José van Dam", "sortname": "van Dam, José", "role": "voice", "plays": ["bass"]},
       {"mbid": "…", "name": "Wiener Singverein", "sortname": "Wiener Singverein", "role": "choir"},
       {"mbid": "…", "name": "Berliner Philharmoniker", "sortname": "Berliner Philharmoniker", "role": "orchestra"},
       {"mbid": "…", "name": "Herbert von Karajan", "sortname": "Karajan, Herbert von", "role": "conductor"}],
     "composer": [{"mbid": "b972f589-…", "name": "Wolfgang Amadeus Mozart", "sortname": "Mozart, Wolfgang Amadeus"}],
     "work": [{"mbid": "…", "name": "Requiem in D minor, K. 626: III. Sequenz: Tuba mirum"}],
     "begin": "1975-09-27", "end": "1975-09-28", "place": "Berliner Philharmonie", "source": "relations"}
  ],
  "@attr": {"mbid": "ba82a302-…", "status": "ok"}
}
```

- `role` is `voice`, `instrument`, `choir`, `chorusmaster`, `ensemble`, `orchestra`, `concertmaster`,
  `conductor`, or `performer` if no more is known. They come in this order, soloists first. Someone who
  conducts from the harpsichord is listed twice.
- `plays` has the instruments or the voice: "violin II", "transverse flute", "soprano". `solo` is 1 if
  MusicBrainz says so. `credited` is the name on the release, if it is another one.
- `begin`, `end` and `place` are those of the recording sessions. They are missing if nobody entered them;
  the year of the release says little, as it is often a reissue.
- `source` is `relations` (entered for this recording), `release` (for the whole release), or `credit`:
  nothing but the artist credit of the recording or track, without the composers of the album. If there is
  no `composer` either, one of those credited may be the composer. Producers and engineers are left out.

## Session compatibility for existing clients

Clients that already hold a **real Last.fm session key** can keep it. Set
`api.accept_unknown_sessions = true` and `api.default_user`, and any unrecognised `sk`
is adopted for that local user. The key's hash is stored; the key itself never is.
Only enable this on a single-user loopback install: any local process that can reach the
port can then write as that user.

## Live smoke test

On 2026-11-19 the shim ran against the real key-free upstream services (MusicBrainz,
ListenBrainz and ListenBrainz Labs without a token, TheAudioDB's public key `123`, Wikipedia,
Cover Art Archive), with read-only requests only:

| Check | Result |
| --- | --- |
| `artist.getInfo` Cher, Radiohead | MBID, TheAudioDB image, Wikipedia bio, ListenBrainz `stats` and 5 `similar` names all present. |
| `artist.getSimilar` Cher, Radiohead | Works: Madonna, Britney Spears, Michael Jackson… for Cher; Nirvana, Red Hot Chili Peppers, Muse for Radiohead. |
| Similar-artist images | **Gap**: empty in both methods, because they read only cached images. |
| Top `match` | Was `"1."`; fixed to `"1"`. |
| `artist.search` Cher, limit 1 | One-element `artistmatches.artist` array, as live Last.fm. |
| MusicBrainz pacing | Several HTTP 503 responses at 0.9 requests/s, each retried successfully after the backoff. Cold lookups are slow, not failing. |

A second read-only check the same day covered the Discogs tag sources, without a Discogs token:

| Check | Result |
| --- | --- |
| `album.getTopTags` Coldplay / Parachutes | Discogs master 3334: `alternative rock`, `pop rock`, `rock`, with its source URL. 5.9 s cold. |
| `album.getInfo` Cher / Believe | Tags from Discogs master 69294 (`dance-pop`, `downtempo`, `techno`, …). |
| `artist.getTopTags` Radiohead | Cold: 2 albums counted, 6.3 s. The background pass then fetched the queued lookups in 29.8 s. Afterwards: 9 albums, `alternative rock` 78, `experimental` 56, …, `rock` 100, `electronic` 78, answered from the cache. |
| Cold `artist.getInfo` Kylie Minogue | 7.6 s with Discogs (tags `synth-pop`, `house`, `disco`, …). 4.0 s with `discogs_enabled = false` (tags: `pop`). |

`artist.getTopTracks` and `artist.getTopAlbums` were not re-checked: they need a ListenBrainz
token (see their rows above).

## Observations used

`compat-observations.md` (read-only live probes, 2026-11-19) set these choices: HTTP 200
for method-level error 6 with `links: []`, HTTP 400 without `links` for error 3 and for a
missing `api_key` (error 6), HTTP 403 for error 10, integer `duration`/`rank` in
`album.getInfo` tracks, one-element arrays for single results, six images, the
`opensearch:` keys and `@attr.for` on searches, and `similarartists@artist`. Write methods
were not probed live. Their envelopes follow the published documentation.
