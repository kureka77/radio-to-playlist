# Where new code goes

On-demand context for adding a route, track source, DB column, frontend behaviour or external
integration. Each section is one task type; read the one you are doing.

## New API route
- A new `@app.<verb>("/api/...")` handler in `main.py`, next to the others. The project has no
  router or blueprint split.
- DB access goes through `session: AsyncSession = Depends(get_session)` (`database.py`). The test
  suite swaps the database by overriding that dependency (`tests/conftest.py`), so a raw
  `SessionLocal()` bypasses that override and the route escapes the test database.
- FastAPI's own query/path typing is the input boundary. Pydantic body models (`SpotifySaveIn`,
  `SpotifyPlaylistCreateIn`) exist only for routes that take a JSON body; add a `BaseModel` only for
  such a route.

## New track source
Another identification method, e.g. another station's own playlist feed.
- Its own module alongside `shazam_fallback.py` / `sunshine_playlist.py`.
- Slot it into the cheapest-first chain inside `now_playing()` in `main.py`: each step runs only
  when the previous one produced no title, so position = cost order.

## New persisted field
- Add the column to `PlayedTrack` in `models.py`.
- Add a matching idempotent startup guard in `main.py` (pattern: `_ensure_station_column`) and
  call it from `lifespan`. There is no Alembic; these guards are the migrations.
- A guard whose assumption doesn't hold refuses to run rather than touch data (pattern:
  `_drop_rating_column`).

## New frontend behaviour
- Inline in `static/index.html`, wired with `addEventListener` alongside the existing listeners
  near the bottom of the script.
- Pure, testable logic also goes in `static/utils.js` as a mirrored copy, with a case in
  `tests/js/utils.test.js`. The page never loads `utils.js`, so the inline copy is the one that
  runs: change both.

## New external integration
Another save target or metadata source.
- Its own top-level module (pattern: `spotify.py`).
- `import config` first: the import loads `.env` as a side effect.
- Signal "not configured" with a dedicated exception (pattern: `SpotifyNotConfigured`) for the
  route to catch.
