# Deploying lfmshim

lfmshim needs only Python 3.11 or newer (standard library only, no packages to install).
Its state is one SQLite file in the data directory.

## 1. Local loopback (recommended)

```sh
python -m lfmshim adduser me              # prompts for a password (min. 8 chars)
python -m lfmshim --config config.toml serve
# lfmshim 0.1.0 listening on http://localhost:9549/2.0/
```

Set `upstream.contact` to an email address or URL. MusicBrainz asks every client to identify
itself in the User-Agent.

Then point the client's API base URL at `http://localhost:9549/2.0/`. Many scrobblers have a
"custom Last.fm/Libre.fm server" setting; set its auth URL to `http://localhost:9549/api/auth/`.

### Signing in from a client

| Client flow | What to do |
| --- | --- |
| Desktop auth (`auth.getToken`, browser, `auth.getSession`) | When the client opens `/api/auth/?api_key=…&token=…`, sign in with your **local** shim account. If the client hardcodes `www.last.fm/api/auth`, set `api.auto_authorize_user = "me"`; `auth.getSession` then approves tokens itself. |
| Web auth (`/api/auth/?api_key=…&cb=…`) | Approve on the page. You are redirected to `cb?token=…`. |
| Mobile auth (`auth.getMobileSession`) | Use your local username and password. |
| Client already holding a real Last.fm session key | Set `api.accept_unknown_sessions = true` and `api.default_user = "me"`. Single-user loopback installs only. |

If you know the client's API secret, add it to `api.clients` so signatures are verified. With
`signature_policy = "verify-known"`, a signature from an unknown key is required but cannot
be checked. Sessions are what really authorise writes.

### Forwarding to ListenBrainz (optional)

1. Copy your user token from https://listenbrainz.org/settings/ into a file only you can read.
2. Set `listenbrainz.scrobble = true` (and `feedback = true` for loves), plus
   `listenbrainz.token_file = "…"` or the environment variable `LFMSHIM_LISTENBRAINZ_TOKEN`.
3. If several local users share the install, set `listenbrainz.local_user`.

Each scrobble call (a whole batch included) is committed in one SQLite transaction together
with its `outbox` items. A crash can never leave a stored scrobble that is not queued for
forwarding; a call that fails is rolled back completely, and the client's retry stores and
queues everything. Delivery happens in the background, with retries. ListenBrainz downtime
never fails a client's scrobble.

The worker applies the configuration that is current when it delivers. If you turn
`scrobble` or `feedback` off, or point `local_user` at someone else, matching queued items are
**held**: never sent and never retried, but kept, so turning forwarding back on delivers them.
`python -m lfmshim outbox` lists queued work as deliverable or held, and
`python -m lfmshim outbox --drop-held` deletes the held items. Stale now-playing updates are
dropped automatically. Scrobble enrichment (MBIDs and covers) is queued separately, so held or
failing ListenBrainz items never delay it.

Databases written by earlier versions may contain scrobbles stored before this guarantee
existed whose forwarding was never queued. The shim cannot detect these; resubmit them from
the client or import them into ListenBrainz if needed.

## 2. HTTPS on a fixed host name

Some clients hardcode `ws.audioscrobbler.com` (or `https://…`) and cannot be pointed
elsewhere. lfmshim can serve that name over TLS:

```toml
[server]
host = "127.0.0.1"
port = 443
tls_cert = "certs/ws.audioscrobbler.com.pem"
tls_key  = "certs/ws.audioscrobbler.com-key.pem"
public_url = "https://ws.audioscrobbler.com"
```

The shim **does not** change your system for you. Diverting the name takes two steps,
which you perform yourself, and both have system-wide effects:

1. **Name resolution.** Map the host to loopback, for example in
   `C:\Windows\System32\drivers\etc\hosts` or `/etc/hosts`:
   `127.0.0.1 ws.audioscrobbler.com`. Every program on the machine then stops reaching
   real Last.fm under that name. Revert it by removing the line.
2. **Certificate trust.** The client must trust a certificate for that name. Issue one from
   a private CA you control (for example `mkcert ws.audioscrobbler.com`) and trust that CA
   only where needed. Prefer the client's own trust setting over the OS store. Protect the
   CA key: anyone holding it can impersonate any site to that machine.

Binding port 443 may need elevated rights. Alternatively, keep the shim on 9549 and use a
local reverse proxy you already run.

`tests/test_integration.py::HttpsFixedHostTests` exercises this mode with a throwaway
certificate that only the test trusts.

## 3. Operations

| Task | Command |
| --- | --- |
| List users | `python -m lfmshim users` |
| Set a password | `python -m lfmshim adduser me` (existing users keep their data) |
| Revoke all sessions | `python -m lfmshim revoke me` |
| List methods | `python -m lfmshim methods` |
| Inspect queued forwarding | `python -m lfmshim outbox` (`--drop-held` deletes held items) |
| Back up | Copy `lfmshim.sqlite3` while the server is stopped, or use `sqlite3 .backup`. |

What lfmshim logs: registered method names, error codes, and upstream failures. When a method
crashes, it also logs an allowlist of metadata parameters (such as `artist`, `track`, `limit`,
`page`) and only counts the rest. It never logs `api_key`, passwords, session keys, tokens,
`api_sig` values, unrecognised parameters or the ListenBrainz token. Session keys and
tokens are stored as SHA-256 digests; passwords as salted PBKDF2.

### Local artist identity

For an artist with several MusicBrainz namesakes, add an exact, case-sensitive
name to `upstream.artist_mbids` in the config and restart the shim. See
[config.example.toml](../config.example.toml). A direct MBID lookup still takes
precedence. Keep names shared by several artists in your library unpinned.
Clients need to send the MBID to distinguish those artists reliably.

The shim keeps a joined track credit intact and returns an empty artist MBID
for a collaboration. A scrobble naming a single participant can still get that
participant's ID. After upgrading, name choices are recomputed on demand using
the existing HTTP cache. Offline installations should warm those choices before
switching offline again.

### Repairing a Gonic index

Gonic reads release types and artist names from file tags independently of the
shim. For Gonic versions with `album_credits` and `track_credits`, preview with
`python tools/repair_gonic.py /path/to/gonic.db`. This recognizes character lists
like `a, l, b, u, m` and joined lists like `album; live` stored one character at a time.
It leaves unrecognized values and music files alone.

To repair artist names, pass `--artists reviewed.json` with a mapping keyed by
the artist MBID. Check the artist's identity and file credits before adding a pair.

```json
{
  "a670e05a-cea8-4b37-bce9-d82daf1a0fa4": {
    "from": "Feist + Benjamin Gibbard",
    "to": "Feist"
  }
}
```

Supply `name_u_dec` for a transliterated search spelling. A conflicting name
blocks the repair. Only for a verified duplicate with no MBID, add its numeric
Gonic ID as `merge_id`. The tool moves its credits and removes that name-only
row. It refuses overlapping credits, stars or ratings. Renamed artists lose
their stale info cache so Gonic can refresh it.

After reviewing the preview, repeat the command with `--apply` during a quiet
period. It verifies a private SQLite backup before taking a writer lock and
aborts if another writer committed during the preview or backup. Include
`--guard-releases` on that same run to install two SQLite triggers correcting
the exact malformed values found in that run on later inserts and updates.
Later runs add any newly reviewed spellings to the same lookup table. To undo
the guard, drop the triggers `lfmshim_release_INSERT` and `lfmshim_release_UPDATE`
before dropping the table `lfmshim_release_types`. A database rebuild can discard
the guards and restore bad file tags. Recheck the preview after rebuilding.

### Upstream etiquette

| Service | Limit enforced by the shim |
| --- | --- |
| MusicBrainz | 0.9 requests/s (policy: 1/s average), honours 503 + `Retry-After` |
| TheAudioDB | 0.5 requests/s (free key: 30/min) |
| Discogs | 24/min without a token (Discogs allows 25), 58/min with `upstream.discogs_token` (allows 60). At most `upstream.discogs_request_budget` uncached lookups per API call. A 429 slows later requests down. |
| Genius | 1/s, and 10,000 a day (Genius's own limit). Only for `track.getRelations`, and only with `upstream.genius_token_file`. |
| ListenBrainz | 2 requests/s, honours 429 + `X-RateLimit-Reset-In` |
| Cover Art Archive, Wikipedia, Wikidata | 5 requests/s |
| Wikidata, for whole catalogues (`composer.getWorks`) | 1 request/s. Set `upstream.contact`: without it Wikidata takes only about 10 a minute (observed 2027-01-01). |
| Bandcamp (album pages, for wikis only) | 1 request/s; only the description is cached, not the page |

Successful responses are cached for 30 days (`upstream.cache_ttl`, popularity for 1 day) and 404s for
1 day, in SQLite (with an in-memory LRU). Positive entries past their TTL are served immediately
while refreshed in the background for up to `min(upstream.stale_ttl, ttl)` seconds (stale-while-revalidate;
set `upstream.stale_ttl = 0` to disable). In a live check (2026-11-19), a cold `artist.getInfo` made about 8 upstream requests and
took about 3.5 s. A cold `track.getInfo` took 4–10 s, because MusicBrainz pacing serialises the
artist search, recording search(es) and lookup. Cached responses are immediate, and background
enrichment warms the cache for everything you scrobble. Enrichment sources (ListenBrainz popularity
and similarity, TheAudioDB, Wikipedia, Bandcamp, CAA) get a 3 s timeout (`upstream.optional_timeout`). If one
is slow or down, its fields come back empty for `upstream.failure_cache_ttl` seconds. TheAudioDB
lookups (artist images, tag fallbacks, album descriptions, which share its 30/min) and Bandcamp
pages are also skipped, uncached, when the service's rate limit would hold an API call longer than
this timeout, so a burst of uncached artists or albums cannot stall `artist.getInfo` or
`album.getInfo`. That response shows no image, MusicBrainz tags or the next description source;
the next call retries. Background warming and scrobble enrichment still wait for the rate limit.

Discogs adds about 3–4 s to a cold `artist.getInfo` or `artist.getTopTags`: one MusicBrainz
album browse, then up to two Discogs lookups paced 2.5 s apart. Once cached, it adds nothing.
The background worker fetches the remaining album lookups. To trade freshness for latency, you
can:

- set `upstream.discogs_request_budget = 0`, so every Discogs lookup runs in the background, or
  raise it;
- add a [Discogs personal access token](https://www.discogs.com/settings/developers) as
  `upstream.discogs_token_file` or `LFMSHIM_UPSTREAM_DISCOGS_TOKEN` (60 requests/min instead
  of 25);
- set `upstream.discogs_enabled = false`.

The token is optional, because the shim uses only Discogs' public release and master lookups.
It is sent only to Discogs and is never logged.

The ListenBrainz token, if configured, is also sent on the read endpoints that now require
it (`artist.getTopTracks`/`getTopAlbums`).
