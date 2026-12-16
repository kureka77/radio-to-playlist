# Backend API conventions — Afterhours Éxitos

On-demand context for building or changing a route in `main.py`. Where a new route, source,
column or integration goes is in `where-new-code-goes.md`; this file covers how a route behaves.

## Inputs
- A route that touches a stream takes the station *name* (`station: str = Query(...)`) and
  checks it against `_STATION_URLS` (`.get(station)` when it needs the URL, `in` when it only
  validates); an unknown name is a 404 `"Unknown station: {station}"`. A caller-supplied URL
  would reopen the SSRF hole that the name-only rule closed.
- Bound numeric query params in the signature (`limit: int = Query(4, ge=1, le=10)`), so
  FastAPI rejects out-of-range values with its own 422.
- A POST that carries content rather than a station takes a Pydantic body model declared just
  above the route (`SpotifySaveIn` for artist/title).

## Errors
- The route maps each domain outcome to an `HTTPException`, and the body stays FastAPI's default
  `{"detail": "..."}`; the Spotify save button shows `data.detail` as its error label. Current
  mapping:

  | Outcome | Status |
  |---|---|
  | Unknown station | 404 |
  | Identify already running for this station (`_identify_in_flight`) | 429 |
  | `SpotifyNotConfigured` | 503 |
  | `SpotifyNoMatch` | 404 |
  | Upstream `httpx.HTTPStatusError` | 502 `"Spotify API error: {code}"` |

- A "nothing found" that is a normal outcome is a 200 with an explicit null (`/api/identify`
  returns `{"match": None}`), so the UI can say "no match" rather than "request failed".
- `capture_unhandled_exception` only reports to PostHog and re-raises, so FastAPI still returns
  its 500. Status mapping lives in the route.

## Upstream fetches degrade
- A helper that reads a stream, status page or broadcaster feed catches its own failures and
  returns `None` (or the partial result), so `now_playing()` falls through to the next source.
  The route sees "no answer", and the poll stays a 200.

## Caches
- Module-level dicts in `main.py`, shaped `key -> (time.monotonic() fetched_at, result)`, with
  the TTL as a named constant at the top of the file (`META_CACHE_TTL`, `SHAZAM_CACHE_TTL`, ...).
- Cache *settled* answers, including `None` for "not configured". Return without caching on
  transient failures (429, timeout, 5xx): `_spotify_cache` has no TTL, and storing a rate-limit
  failure once blanked covers permanently.
- A cache with no TTL gets a size cap (`_spotify_cache` clears past 1000 entries).
- An expensive per-station action takes an in-flight guard (`_identify_in_flight`), released in
  `finally` with `discard` so a raised error can't leave the station locked.

## Analytics and logs
- `posthog_client = getattr(request.app.state, "posthog_client", None)` and capture only
  `if posthog_client:`. The client is unset when PostHog isn't configured.
- Outcomes are logged through `posthog_log_logger.info("<Message>", extra={"event": "<snake_case>",
  ...})`. When a capture marks the same moment, the two share the event name
  (`spotify_track_saved`).

## Auth is per visitor, via a Spotify session cookie
Everything is public except the one route that writes to an account, `POST /api/spotify/save`.
It needs the `spotify_session` cookie set by `/api/spotify/callback`, and acts on *that visitor's*
tokens from the `spotify_sessions` table via `_visitor_access_token()` (which refreshes near-expiry
tokens and answers 401 when there is no usable sign-in). There is no nginx basic auth any more.

A new route that writes to a visitor's external account takes `session: AsyncSession =
Depends(get_session)`, calls `_visitor_access_token(request, session)` first, and its frontend
handler treats 401 as "start sign-in" (see the Add to Spotify block in `static/index.html`).
## Testing a route
- Use the `client` fixture (`tests/conftest.py`): an `httpx.AsyncClient` over `ASGITransport`
  with the DB dependency already overridden.
- Mock upstreams with `monkeypatch.setattr(main, "_spotify_lookup_cached", fake)`: patch the
  name in the module that *calls* it, since that is where Python looks it up at runtime. The
  suite has no HTTP-mocking library. Moving a helper out of `main.py` means retargeting every
  patch of it.
- Clear the module caches the route reads at the start of the test (`main._meta_cache.clear()`),
  or a previous test's cached answer leaks in.
- `TEST_DATABASE_URL` runs the suite on Postgres; SQLite in memory is the default. The engine
  fixture is function-scoped for asyncpg's event loop; keep new DB fixtures on it.
- The autouse `_clean_played_tracks` fixture empties `played_tracks` after each test. On Postgres
  the database outlives the test, so a new table needs its own `DELETE` there or its rows leak
  into later tests.
