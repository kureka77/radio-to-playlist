from contextlib import asynccontextmanager
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import hashlib
import json
import re
import secrets
import time

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from prometheus_client import (
    Counter,
    Histogram,
    generate_latest,
    CONTENT_TYPE_LATEST,
)
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy import func, select

from database import engine, Base, get_session
import models  # noqa: F401 — registers ORM models
from models import PlayedTrack, SpotifySession
from posthog_client import get_posthog_settings, initialize_posthog
from posthog_logs import (
    initialize_posthog_logs,
    posthog_log_logger,
    shutdown_posthog_logs,
)
from otel_client import initialize_otel
import spotify
import shazam_fallback
import sunshine_playlist

# ── Config ────────────────────────────────────────────────────────────────────
META_CACHE_TTL = 15    # seconds — avoid re-hitting a station's origin on rapid re-polls
# Shazam fallback is expensive (a real ~10s audio capture + network round trip,
# vs a near-instant header read) — cache aggressively, including negative
# results, so a station stuck with no ICY metadata doesn't get hammered every
# poll. Deliberately >= the frontend's 20s poll interval so most polls hit cache.
SHAZAM_CACHE_TTL = 45  # seconds

# How long a track stays "current" without any source confirming it again.
#
# Safe to apply to every station because a working ICY stream repeats its
# StreamTitle on *every* read, not only when the track changes — verified
# directly against Antenne Bayern and Milano Lounge, three consecutive
# uncached reads each, all returning the same title. So a healthy station
# refreshes this on every poll and never expires; only a station that has
# genuinely stopped producing a title ages out.
#
# 180s is roughly four failed Shazam attempts (recognition is re-tried at most
# every SHAZAM_CACHE_TTL): long enough that a couple of misses mid-track — a DJ
# talking over an intro, a bad transition — don't blank a correct answer, short
# enough that a wrong or long-finished guess doesn't sit there indefinitely.
CURRENT_TRACK_TTL = 180  # seconds
# The station's own published playlist (sunshine_playlist.py) is a plain JSON
# GET, so it's cached like the ICY read rather than as aggressively as Shazam.
PLAYLIST_CACHE_TTL = 15  # seconds

# ── Station registry ─────────────────────────────────────────────────────────
# stations.json is the single source of truth for which streams this app knows
# about. The frontend fetches it via /api/stations rather than hardcoding its
# own copy, so there's exactly one list to keep current.
#
# It is also the security boundary. /api/now-playing takes a station *name*,
# never a URL: the server resolves the name to a URL from this file. An earlier
# version accepted `?url=` straight from the client and opened it server-side —
# a server-side request forgery (SSRF) hole, where an attacker passes something
# like http://169.254.169.254/ (cloud instance-metadata) or http://localhost:5432
# and makes the backend fetch internal endpoints it can reach but they can't.
# Resolving names server-side removes the attacker's control over the URL
# entirely, which is why the parameter was dropped rather than filtered.
STATIONS: list[dict] = json.loads((Path(__file__).parent / "stations.json").read_text())
_STATION_URLS: dict[str, str] = {s["name"]: s["url"] for s in STATIONS}

# station name -> (Icecast status-json.xsl URL, mount substring to match).
# Only stations where the mount could be confidently identified by inspecting
# control.streaming-pro.com's status-json.xsl directly and matching listenurl
# to the station's actual stream filename. Sonica deliberately excluded —
# its port has 4 mounts (AutoDj.mp3, ibizaglobalclassics.mp3, livemain.mp3,
# radiojar) and none match "ibizasonica" closely enough to be sure which one
# it actually is; better to show "—" than a confidently-wrong number.
ICECAST_STATUS: dict[str, tuple[str, str]] = {
    "Pure Ibiza Radio":      ("https://control.streaming-pro.com:8028/status-json.xsl", "stream.mp3"),
    "Ibiza Global Classics": ("https://control.streaming-pro.com:8000/status-json.xsl", "ibizaglobalclassics.mp3"),
    "Ibiza Global Radio":    ("https://control.streaming-pro.com:8024/status-json.xsl", "stream.aac"),
}

# ── In-memory state ──────────────────────────────────────────────────────────
# e.g. {"Pure Ibiza Radio": {"current": {...}, "history": deque([...])}}
_station_state: dict[str, dict] = {}
_meta_cache: dict[str, tuple[float, dict]] = {}          # stream url -> (fetched_at, result)
_icecast_cache: dict[str, tuple[float, dict | None]] = {}  # status url -> (fetched_at, parsed json)
_shazam_cache: dict[str, tuple[float, dict | None]] = {}   # station -> (fetched_at, result)
_playlist_cache: dict[str, tuple[float, dict | None]] = {} # station -> (fetched_at, result)
_spotify_cache: dict[str, str | None] = {}               # "artist|title" -> cover_url (no TTL — a song's art doesn't change)


# ── Stream format (from the ICY response's own headers) ────────────────────────
def _parse_stream_format(headers) -> dict:
    """Format/bitrate/sample-rate straight from the stream's own HTTP headers —
    available on any successful ICY connection, regardless of whether a track
    title is (title needs a broadcaster that bothers sending one; these are
    just properties of the encoder itself).

    Two real-world messes confirmed by hitting actual stations, not guessed:
    - icy-br is sometimes a plain number, sometimes a comma-joined duplicate
      like "256, 256" (some Icecast encoders send the header twice and httpx
      merges duplicates with a comma) — int() on that raises ValueError.
    - icy-audio-info's param names vary by encoder: laut.fm sends
      "ice-channels=2;ice-samplerate=44100;ice-bitrate=128" (ice- prefixed),
      Pure Ibiza Radio sends "bitrate=256;samplerate=48000;channels=2" (no
      prefix). Both need matching, or bitrate/sample_rate silently stay None
      for anything using the second style.
    An uncaught exception anywhere in here previously blew up the *entire*
    read (caught by the outer try/except in _read_icy_now_playing) and wiped
    out the track title too, not just the format fields — hence the
    conservative regex + _first_int rather than a bare int(header).
    """
    ctype = (headers.get("content-type") or "").lower()
    fmt_map = {"audio/mpeg": "MP3", "audio/aac": "AAC", "audio/aacp": "AAC+", "audio/ogg": "OGG"}
    fmt = fmt_map.get(ctype) or (ctype.split("/")[-1].upper() if "/" in ctype else None)

    # Header *name* itself is inconsistent too, not just its internal params —
    # laut.fm sends "icy-audio-info", Pure Ibiza Radio sends "ice-audio-info"
    # (no y). Confirmed against both real streams, not guessed.
    audio_info = headers.get("icy-audio-info") or headers.get("ice-audio-info") or ""
    br = _first_int(headers.get("icy-br")) or _regex_int(r"(?:ice-)?bitrate=(\d+)", audio_info)
    sr = _first_int(headers.get("icy-sr")) or _regex_int(r"(?:ice-)?samplerate=(\d+)", audio_info)

    return {"format": fmt, "bitrate": br, "sample_rate": sr}


def _regex_int(pattern: str, text: str) -> int | None:
    m = re.search(pattern, text)
    return int(m.group(1)) if m else None


def _first_int(value: str | None) -> int | None:
    if not value:
        return None
    m = re.search(r"\d+", value)
    return int(m.group()) if m else None


# ── ICY in-band metadata reader ─────────────────────────────────────────────────
async def _read_icy_now_playing(url: str, timeout: float = 10.0) -> dict:
    """Read live info from an ICY stream: track title (if the broadcaster sends
    one and it just changed) plus format/bitrate/sample_rate (from the stream's
    own headers).

    Always returns a dict, never None. "artist"/"title" are empty strings when
    there's no (new) track to report — that's a normal state (no title change
    since the last read, or this station never sends real titles at all), not
    a failure. format/bitrate/sample_rate are None only on a hard connection
    failure or a stream that genuinely doesn't send those headers.
    """
    result = {"artist": "", "title": "", "format": None, "bitrate": None, "sample_rate": None}
    try:
        # follow_redirects: several of these stations 302 to a geo-nearest edge
        # node (e.g. stream.rcs.revma.com -> nXX-eu.rcs.revma.com) — unlike
        # curl -L or urllib, httpx does NOT follow redirects by default. Without
        # this, we'd silently read the 302 response itself (no icy-metaint at
        # all) instead of the actual stream.
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            async with client.stream(
                "GET", url,
                headers={"Icy-MetaData": "1", "User-Agent": "afterhours-fm/1.0"},
            ) as resp:
                result.update(_parse_stream_format(resp.headers))

                # Kept to reject stations that broadcast their own name as the
                # "current track" forever — see the icy_name check below.
                icy_name = (resp.headers.get("icy-name") or "").strip()

                metaint = int(resp.headers.get("icy-metaint", 0))
                if not metaint:
                    return result   # e.g. non-ICY server — format info above still stands

                buf = bytearray()
                target = metaint + 1        # phase 1: audio bytes + the 1 length byte
                length = None
                async for chunk in resp.aiter_bytes(chunk_size=4096):
                    buf += chunk
                    if length is None and len(buf) >= target:
                        length = buf[metaint] * 16   # length byte * 16 = metadata block size
                        if length == 0:
                            return result   # no title change since the broadcaster's last block
                        target = metaint + 1 + length   # phase 2: + the metadata bytes
                    if length is not None and len(buf) >= target:
                        meta_bytes = bytes(buf[metaint + 1 : metaint + 1 + length])
                        break
                else:
                    return result   # stream ended before a full metadata block arrived
    except Exception:
        return result

    decoded = meta_bytes.decode("utf-8", errors="replace")
    m = re.search(r"StreamTitle='([^;]*)';", decoded)
    if not m or not m.group(1):
        return result
    raw = m.group(1).strip()
    if icy_name and raw.casefold() == icy_name.casefold():
        # The broadcaster is announcing itself, not a track. All three Sunshine
        # Live streams do this permanently: icy-name and StreamTitle are both
        # e.g. "SUNSHINE LIVE - Techno", forever. Left unfiltered it was worse
        # than sending nothing — the " - " split below turned it into
        # artist="SUNSHINE LIVE" / title="Techno", which looked like a real
        # track, got persisted as a PlayedTrack row, and (being a non-empty
        # title) suppressed the fallbacks in now_playing() that would have
        # found the actual song.
        #
        # Matching against this station's own icy-name rather than a hardcoded
        # list of bad titles: it needs no per-station upkeep, and it was
        # verified against every station in stations.json — the three Sunshine
        # streams are the only ones where the two headers are equal, so no
        # working station changes behaviour.
        return result
    if "{" in raw:
        # some broadcasters stuff a raw JSON blob in here instead of a plain title —
        # e.g. Pure Ibiza Radio sends StreamTitle='NOW ON AIR   {"autor":"...",...}'
        return result
    if " - " not in raw:
        # No "Artist - Title" separator: a show or station ident, not a track.
        # Verified against the 1,548 rows already logged — every artist-less row
        # was junk: 31x Blue Marlin's "Djs Blue Marlin Sessions", 2x a bare "-",
        # and one Deep Vibes show name. That Blue Marlin ident was the single
        # most "played" track in the database, which would have quietly skewed
        # both the play counts and the station-similarity scores below.
        #
        # Distinct from the icy_name check above: this catches a broadcaster
        # announcing a *show* rather than repeating its own station name, which
        # is why Blue Marlin slipped past that guard.
        return result
    artist, title = raw.split(" - ", 1)
    result["artist"], result["title"] = artist.strip(), title.strip()
    return result


async def _read_icy_now_playing_cached(url: str) -> dict:
    """Same as _read_icy_now_playing, but skips the network round-trip if we
    fetched this exact URL within the last META_CACHE_TTL seconds."""
    now = time.monotonic()
    cached = _meta_cache.get(url)
    if cached and now - cached[0] < META_CACHE_TTL:
        return cached[1]
    result = await _read_icy_now_playing(url)
    _meta_cache[url] = (now, result)
    return result


# ── Icecast listener counts (only for stations in ICECAST_STATUS) ──────────────
async def _read_icecast_listeners_cached(station: str) -> int | None:
    entry = ICECAST_STATUS.get(station)
    if not entry:
        return None
    status_url, mount = entry

    now = time.monotonic()
    cached = _icecast_cache.get(status_url)
    if cached and now - cached[0] < META_CACHE_TTL:
        data = cached[1]
    else:
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(status_url)
                data = resp.json()
        except Exception:
            data = None
        _icecast_cache[status_url] = (now, data)

    if not data:
        return None
    # Icecast returns icestats.source as a dict when there's exactly one mount
    # on that port, or a list when there are several — normalize to a list.
    src = data.get("icestats", {}).get("source", [])
    if isinstance(src, dict):
        src = [src]
    for s in src:
        if mount in (s.get("listenurl") or ""):
            return s.get("listeners")
    return None


# ── Broadcaster playlist (only when ICY gives nothing) ─────────────────────────
async def _playlist_now_playing_cached(station: str) -> dict | None:
    """Rate-limited wrapper around sunshine_playlist.fetch_for_station().
    Returns None for stations that have no playlist feed, so the caller can
    call it unconditionally. Negative results are cached too — a station
    between tracks shouldn't be re-queried on every poll."""
    if station not in sunshine_playlist.CHANNELS:
        return None
    now = time.monotonic()
    cached = _playlist_cache.get(station)
    if cached and now - cached[0] < PLAYLIST_CACHE_TTL:
        return cached[1]
    result = await sunshine_playlist.fetch_for_station(station)
    _playlist_cache[station] = (now, result)
    return result


# ── Shazam fallback (only when ICY gives nothing) ───────────────────────────────
# Manual identify requests currently running, keyed by station. A recognition
# is a real ~10-15s audio capture, so without this a user tapping the button
# repeatedly would stack concurrent captures against the same stream.
_identify_in_flight: set[str] = set()


async def _shazam_fallback_cached(station: str, url: str) -> dict | None:
    """Rate-limited wrapper around shazam_fallback.recognize_stream() — see
    SHAZAM_CACHE_TTL. Caches negative results too, so a station that just
    doesn't match well isn't retried every single poll."""
    now = time.monotonic()
    cached = _shazam_cache.get(station)
    if cached and now - cached[0] < SHAZAM_CACHE_TTL:
        return cached[1]
    result = await shazam_fallback.recognize_stream(url)
    _shazam_cache[station] = (now, result)
    return result


# ── Cover art (Spotify search, for ICY-sourced tracks — Shazam brings its own) ──
async def _spotify_lookup_cached(artist: str, title: str) -> dict | None:
    """Best-effort Spotify search — never raises. Returns
    {"cover_url", "spotify_url"} or None.

    This was cover-art-only. It now also returns the track's Spotify URL so it
    can be persisted on the PlayedTrack row: that column has existed since the
    first schema and nothing ever wrote to it, so all 1,548 rows logged before
    this had spotify_url NULL *while this very lookup was being made and its
    URL thrown away*.

    Cached indefinitely per artist|title — neither a song's cover nor its
    Spotify URL changes — with a simple size cap so it can't grow forever over
    a long-running process.
    """
    key = f"{artist}|{title}"
    if key in _spotify_cache:
        return _spotify_cache[key]
    if len(_spotify_cache) > 1000:
        _spotify_cache.clear()
    try:
        match = await spotify.search_track(artist, title)
        result = {"cover_url": match.get("cover_url"),
                  "spotify_url": match.get("spotify_url")} if match else None
    except spotify.SpotifyNotConfigured:
        # A settled answer for the life of the process: credentials are read
        # from the environment at call time and won't appear mid-run. Cache it
        # so an unconfigured install doesn't retry on every new track.
        result = None
    except Exception:
        # Rate limit (429), timeout, upstream 5xx — the lookup never completed,
        # so there is no answer to remember. Returning without caching is the
        # whole point: this cache has no TTL, so storing a transient failure
        # blanked that track's cover *permanently*. Flipping quickly through
        # stations bursts enough searches to trip Spotify's rate limit, which
        # is exactly when a run of tracks would otherwise lose their art for
        # good. The next poll simply tries again.
        return None
    _spotify_cache[key] = result
    return result


# ── Schema migration guards ─────────────────────────────────────────────────────
async def _table_columns(conn, is_sqlite: bool) -> set[str]:
    """Column names currently on played_tracks.

    The one genuinely dialect-specific read in the codebase: SQLite has no
    information_schema, and Postgres has no PRAGMA. Shared by the guards below
    so that difference lives in exactly one place.
    """
    if is_sqlite:
        result = await conn.exec_driver_sql("PRAGMA table_info(played_tracks)")
        return {row[1] for row in result}
    result = await conn.exec_driver_sql(
        "SELECT column_name FROM information_schema.columns WHERE table_name='played_tracks'"
    )
    return {row[0] for row in result}


async def _ensure_station_column(db_engine: AsyncEngine | None = None) -> None:
    """Add played_tracks.station if it's missing, and backfill old rows.

    No Alembic in this project (see README) — this is a hand-rolled, idempotent
    guard that runs on every startup. Safe to leave in place indefinitely; once
    the column exists it's a no-op read-then-skip. Old rows predate
    multi-station support and were always Pure Ibiza Radio, hence the backfill.

    `db_engine` defaults to the app engine; the parameter exists so the test
    suite can point it at a test database. Without it this reached straight
    for the module-level engine and was effectively untestable, which left the
    SQLite/Postgres branch below unexercised — the one place in the codebase
    where the two engines need genuinely different SQL.

    The dialect is read off the engine rather than by string-matching
    DATABASE_URL: the engine is the thing actually being migrated, and asking
    it directly can't drift from whatever URL happens to be in the environment.
    """
    target = db_engine if db_engine is not None else engine
    is_sqlite = target.dialect.name == "sqlite"
    async with target.begin() as conn:
        existing = await _table_columns(conn, is_sqlite)
        if "station" not in existing:
            await conn.exec_driver_sql("ALTER TABLE played_tracks ADD COLUMN station VARCHAR")
            await conn.exec_driver_sql(
                "UPDATE played_tracks SET station = 'Pure Ibiza Radio' WHERE station IS NULL"
            )


async def _drop_rating_column(db_engine: AsyncEngine | None = None) -> None:
    """Drop played_tracks.rating — the thumbs up/down feature was removed.

    Idempotent like the guard above: once the column is gone this is a
    read-then-skip.

    It refuses to drop the column if *any* row has a non-NULL rating. The
    column was confirmed 100% empty before removal (1,548 rows, zero ratings),
    so that branch should never fire — but a migration that silently destroys
    data when its assumption turns out wrong is a bad trade for tidiness. An
    unused column costs nothing; deleted ratings are unrecoverable.

    SQLite has supported DROP COLUMN since 3.35 (2021); the app image ships
    3.46 and CI is newer still.
    """
    target = db_engine if db_engine is not None else engine
    is_sqlite = target.dialect.name == "sqlite"
    async with target.begin() as conn:
        if "rating" not in await _table_columns(conn, is_sqlite):
            return
        result = await conn.exec_driver_sql(
            "SELECT count(*) FROM played_tracks WHERE rating IS NOT NULL"
        )
        if list(result)[0][0]:
            return  # real ratings exist — keep the column rather than lose them
        await conn.exec_driver_sql("ALTER TABLE played_tracks DROP COLUMN rating")


async def _ensure_indexes(db_engine: AsyncEngine | None = None) -> None:
    """Create the read indexes if they're missing.

    Base.metadata.create_all() only emits indexes alongside a table it is
    creating, so declaring them on the model does nothing for a database that
    already exists — which is every deployed one. CREATE INDEX IF NOT EXISTS is
    supported by both SQLite and Postgres, making this the one migration here
    that needs no dialect branch.

    See models.py for why started_at is indexed ascending.
    """
    target = db_engine if db_engine is not None else engine
    async with target.begin() as conn:
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_played_tracks_started_at "
            "ON played_tracks (started_at)"
        )
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_played_tracks_artist_title "
            "ON played_tracks (artist, title)"
        )


async def _ensure_spotify_scope_column(db_engine: AsyncEngine | None = None) -> None:
    """Add spotify_sessions.scope if it's missing (KAN-13).

    Same idempotent read-then-skip shape as _ensure_station_column. No backfill:
    NULL honestly means "granted before the scope was recorded", and
    spotify.has_required_scopes treats that as stale.

    Literal SQL per dialect rather than a table-name parameter on
    _table_columns: f-stringing a table name into SQL would trip bandit B608.
    """
    target = db_engine if db_engine is not None else engine
    is_sqlite = target.dialect.name == "sqlite"
    async with target.begin() as conn:
        if is_sqlite:
            result = await conn.exec_driver_sql("PRAGMA table_info(spotify_sessions)")
            existing = {row[1] for row in result}
        else:
            result = await conn.exec_driver_sql(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='spotify_sessions'"
            )
            existing = {row[0] for row in result}
        if "scope" not in existing:
            await conn.exec_driver_sql("ALTER TABLE spotify_sessions ADD COLUMN scope VARCHAR")


async def _purge_ident_rows(db_engine: AsyncEngine | None = None) -> None:
    """Delete rows that are station/show idents rather than tracks.

    Both parser guards now reject these at the source, but rows persisted
    before they existed are still in the table, and they corrupt precisely the
    two features added alongside this — an ident is by definition the most
    repeated "track" on its station, so it tops any play count and creates
    fake artist overlap between stations.

    Two shapes, both verified against the real table before this was written:

    1. No artist at all (34 rows) — 31x Blue Marlin's "Djs Blue Marlin
       Sessions", 2x a bare "-", one Deep Vibes show name.
    2. The artist is a prefix of its own station's name (8 rows) — the
       icy-name split, e.g. artist "SUNSHINE LIVE" / title "Techno" on
       "Sunshine Live Techno", plus Milano Lounge's tagline logged under its
       own name. These have a non-empty artist, so rule 1 misses them.

    Rule 2 uses substr/length rather than LIKE deliberately: an artist
    containing % or _ would turn a LIKE pattern into a wildcard and could
    delete real rows. The 3-character floor guards the degenerate case of a
    one-letter artist matching every station starting with that letter.

    Idempotent, and narrow by construction: it removes only what the current
    parser would refuse to create.
    """
    target = db_engine if db_engine is not None else engine
    async with target.begin() as conn:
        await conn.exec_driver_sql(
            "DELETE FROM played_tracks "
            "WHERE artist IS NULL OR trim(artist) = '' "
            "   OR (station IS NOT NULL AND length(artist) >= 3 "
            "       AND upper(substr(station, 1, length(artist))) = upper(artist))"
        )


# ── Prometheus metrics ─────────────────────────────────────────────────────────
# These live at module level so they persist across requests. The /metrics
# endpoint is added further down, next to the static-file mount.
REQUEST_COUNT = Counter(
    "app_http_requests_total",
    "Total HTTP requests",
    ["method", "endpoint", "status"],
)
REQUEST_LATENCY = Histogram(
    "app_http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "endpoint"],
)


# ── App lifespan ──────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.posthog_client = initialize_posthog()
    app.state.posthog_logs_enabled = initialize_posthog_logs()
    initialize_otel()  # start OpenTelemetry trace exporter (if configured)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _ensure_station_column()
    await _drop_rating_column()
    await _ensure_indexes()
    await _ensure_spotify_scope_column()
    await _purge_ident_rows()
    yield

    if app.state.posthog_client:
        app.state.posthog_client.flush()
        app.state.posthog_client.shutdown()
    if app.state.posthog_logs_enabled:
        shutdown_posthog_logs()

app = FastAPI(lifespan=lifespan)

# Wrap every request in an OpenTelemetry span (no-op if OTLP_ENDPOINT is unset).
from otel_client import otel_middleware

otel_middleware(app)


@app.exception_handler(Exception)
async def capture_unhandled_exception(request: Request, exc: Exception) -> None:
    """Send uncaught application exceptions to PostHog before FastAPI returns 500."""
    client = getattr(request.app.state, "posthog_client", None)
    if client:
        client.capture_exception(exc)
    raise exc


# ── Visitor-linked analytics ───────────────────────────────────────────────────
# The page sends PostHog's in-memory visitor and session IDs on identify/save
# requests (header names match PostHog's own tracing headers), so these
# server-side events join the visit that caused them instead of each looking
# like a new anonymous visitor.
# posthog-js gives anonymous visitors and sessions lowercase hyphenated UUIDs (v7).
# Used a strict pattern, not uuid.UUID(): that also accepts braces, "urn:uuid:" and
# no-hyphen forms the page never sends, so they could only come from a forger.
_POSTHOG_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _browser_analytics_id(request: Request, header: str) -> str | None:
    """A PostHog ID the page sent in `header`, or None if absent or not UUID-shaped.

    The value is client-controlled. It can only label the sender's own
    analytics events, so it is never used for anything else, and a bad
    value is dropped rather than rejected: analytics never fails a request.
    """
    value = request.headers.get(header, "")
    # fullmatch, not match/search: trailing junk or a newline after a valid UUID must fail too.
    # The fixed 36-char shape also rules out oversized, control-char and non-ASCII values.
    if not _POSTHOG_ID_RE.fullmatch(value):
        return None
    return value


def _capture_visitor_event(
    request: Request,
    event: str,
    properties: dict[str, str] | None = None,
    *,
    distinct_id: str | None = None,
) -> None:
    """Send a backend event to PostHog, joined to the browser visitor when the page said who that is."""
    client = getattr(request.app.state, "posthog_client", None)
    if not client:
        return
    props: dict[str, str] = dict(properties or {})  # copy: never mutate the caller's dict
    session_id = _browser_analytics_id(request, "X-POSTHOG-SESSION-ID")
    if session_id:
        props["$session_id"] = session_id  # PostHog's reserved property that places the event in a session
    client.capture(
        event,
        # A server-derived id (the return-usage key) wins over the per-page-load browser id, which
        # posthog-js's memory persistence regenerates on every visit.
        # None keeps the old behaviour: the SDK generates a UUID and marks the event personless.
        distinct_id=distinct_id or _browser_analytics_id(request, "X-POSTHOG-DISTINCT-ID"),
        # None, not {}, when there is nothing to send, so a property-less event keeps its old shape.
        properties=props or None,
        # Matches the page's person_profiles "identified_only": no profile for an anonymous listener.
        options={"process_person_profile": False},
        # PostHog geolocates the sender's IP, which here is the Droplet, not the visitor.
        disable_geoip=True,
    )


# ── Return-usage (KAN-10) ──────────────────────────────────────────────────────
# visitor_session_seen fires at most once per signed-in session per UTC day, so
# PostHog can split returning from one-time visitors by counting distinct days
# per key. Keyed on the Spotify session cookie because it is the only identity
# that survives between visits (posthog-js runs with memory persistence).

def _visitor_key(session_id: str) -> str:
    """Stable pseudonymous analytics key for a session cookie value."""
    # The raw id is a bearer credential for the visitor's Spotify tokens, so only a
    # one-way hash leaves the server. Plain SHA-256, not HMAC: the input is 256 random
    # bits, so there is nothing to brute-force and no extra secret to manage.
    return hashlib.sha256(session_id.encode()).hexdigest()


# In-process, not a DB column: production runs one uvicorn worker, and a restart
# costs at most one duplicate event per visitor per day, which the per-day count ignores.
_visitor_seen: dict[str, date] = {}


def _first_sighting_today(key: str, today: date) -> bool:
    """True the first time `key` is seen on `today`; records the sighting."""
    if _visitor_seen.get(key) == today:
        return False
    # Drop other days' entries on write, so the dict never outgrows one day's visitors.
    for stale in [k for k, d in _visitor_seen.items() if d != today]:
        del _visitor_seen[stale]
    _visitor_seen[key] = today
    return True


# ── API routes ────────────────────────────────────────────────────────────────
@app.get("/api/stations")
async def stations():
    """The station registry — the frontend builds its picker from this rather
    than carrying a second copy of the list."""
    return STATIONS


@app.get("/api/analytics-config")
async def analytics_config() -> dict[str, dict[str, str] | None]:
    """What the page needs to start browser analytics, or null to skip it.

    Served from the server's .env, not hardcoded in index.html: one token
    source for backend and browser, and `make dev` without a token sends
    nothing, so local clicking never lands in the production project.
    The project token is a write-only public key (PostHog expects it in page
    source), so returning it unauthenticated is safe.
    """
    settings = get_posthog_settings()
    if not settings.project_token or not settings.host:
        return {"posthog": None}
    return {"posthog": {"token": settings.project_token, "host": settings.host}}


@app.get("/api/now-playing")
async def now_playing(
    station: str = Query(...),
    session: AsyncSession = Depends(get_session),
):
    """Live stream info for one station: track (if the broadcaster sent one
    and it's new, or Shazam identified one when ICY gave nothing), plus
    format/bitrate/sample-rate/listeners where available.

    Takes a station *name*, not a URL — see the STATIONS comment above for why
    (SSRF). Unknown names are rejected rather than fetched.
    """
    url = _STATION_URLS.get(station)
    if url is None:
        raise HTTPException(status_code=404, detail=f"Unknown station: {station}")

    state = _station_state.setdefault(
        station, {"current": {}, "history": deque(maxlen=10), "confirmed_at": 0.0}
    )
    if shazam_fallback.is_hls(url):
        # HLS has no ICY metadata concept at all: the URL serves a text
        # playlist rather than an audio stream with interleaved metadata, so an
        # ICY read here would parse .m3u8 markup as audio and always come back
        # empty — a wasted request per poll. Skip to the recognition chain.
        # format/bitrate stay None, which is why stations.json carries static
        # values for these stations.
        read = {"artist": "", "title": "", "format": None,
                "bitrate": None, "sample_rate": None}
    else:
        read = await _read_icy_now_playing_cached(url)
    listeners = await _read_icecast_listeners_cached(station)

    artist, title, cover_url, source = read["artist"], read["title"], None, "icy"

    if not title:
        # ICY gave nothing usable. Try the broadcaster's own published playlist
        # before Shazam: it's one JSON GET rather than a ~10s audio capture,
        # it's the station's own data rather than a fingerprint guess, and it
        # arrives with real cover art. Only a few stations publish one
        # (sunshine_playlist.CHANNELS); for everything else this is a no-op.
        playlist = await _playlist_now_playing_cached(station)
        if playlist and playlist.get("title"):
            artist, title, cover_url, source = (
                playlist["artist"], playlist["title"],
                playlist.get("cover_url"), "playlist",
            )

    if not title:
        # Still nothing — fall back to Shazam (rate-limited, see
        # SHAZAM_CACHE_TTL). Deliberately only reached when both cheaper paths
        # failed; never runs alongside a working ICY or playlist read.
        shazam = await _shazam_fallback_cached(station, url)
        if shazam and shazam.get("title"):
            artist, title, cover_url, source = shazam["artist"], shazam["title"], shazam.get("cover_url"), "shazam"

    if title:
        # Refreshed on every poll that produces a title, not only on a change —
        # that is what keeps a still-playing track alive past CURRENT_TRACK_TTL.
        state["confirmed_at"] = time.monotonic()
        key     = f"{artist}|{title}"
        cur     = state["current"]
        cur_key = f"{cur.get('artist', '')}|{cur.get('title', '')}"
        if key != cur_key:
            # ICY-sourced tracks don't come with cover art — Shazam-sourced
            # ones already do (fetched above, straight from Shazam's own data).
            # One Spotify lookup per *new* track, whatever the source. ICY
            # tracks need it for cover art; Shazam- and playlist-sourced tracks
            # already carry a cover but not a Spotify URL, and persisting that
            # is what makes the stored history clickable. Cached per
            # artist|title, so a repeat play costs nothing.
            # Where the artwork came from, tracked separately from `source`
            # (where the *title* came from): an ICY title can carry Spotify
            # art, and Spotify's Developer Policy wants its content attributed
            # wherever it is shown, so the page needs to know which is which.
            cover_source = source if cover_url else None
            match = await _spotify_lookup_cached(artist, title)
            if not cover_url and match:
                cover_url = match.get("cover_url")
                # Only "spotify" if the lookup actually supplied an image.
                cover_source = "spotify" if cover_url else None

            started_at = datetime.now(timezone.utc)
            db_track = PlayedTrack(
                title=title,
                artist=artist,
                album=None,
                station=station,
                spotify_url=match.get("spotify_url") if match else None,
                # started_at is a naive TIMESTAMP column (no tz stored) — asyncpg
                # rejects a tz-aware value outright ("can't subtract offset-naive
                # and offset-aware datetimes"), unlike sqlite which silently
                # accepts it. Strip tzinfo; the naive value is UTC by convention
                # throughout this app (matches the existing dev-DB rows).
                started_at=started_at.replace(tzinfo=None),
            )
            session.add(db_track)
            await session.commit()
            await session.refresh(db_track)

            if cur.get("title"):
                state["history"].appendleft({**cur})
            state["current"] = {
                "artist": artist,
                "title": title,
                "id": db_track.id,
                "started_at": started_at.isoformat(),
                "cover_url": cover_url,
                "cover_source": cover_source,
                "source": source,
            }
    elif state["current"] and (
        time.monotonic() - state.get("confirmed_at", 0.0) > CURRENT_TRACK_TTL
    ):
        # Nothing has confirmed this track for CURRENT_TRACK_TTL, so stop
        # claiming it is playing. Without this, state["current"] was only ever
        # written and never cleared: the first track a station ever matched
        # stayed on screen indefinitely, which is why a Shazam-only station
        # like Radio Panama could sit on a single stale — and possibly wrong —
        # guess for hours. Clearing it lets the UI fall back to the honest
        # "Now playing live".
        #
        # It still goes to history: it did play, exactly as when a new track
        # displaces it.
        state["history"].appendleft({**state["current"]})
        state["current"] = {}

    return {
        "current": state["current"],
        "history": list(state["history"]),
        "stream_info": {
            "format": read["format"],
            "bitrate": read["bitrate"],
            "sample_rate": read["sample_rate"],
            "listeners": listeners,
        },
    }

@app.get("/api/track-history")
async def track_history(session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(PlayedTrack).order_by(PlayedTrack.started_at.desc()).limit(50)
    )
    return result.scalars().all()


def _as_utc(value: datetime | None) -> str | None:
    """Serialise a stored started_at as an explicit UTC ISO timestamp.

    The column is naive TIMESTAMP holding UTC by convention. Serialising it
    bare gives "2026-08-21T14:03:00", which JavaScript's Date() parses as
    *local* time — the same naive/aware trap that shipped a bug against
    Postgres, pointed the other way. Attaching the offset costs nothing and
    removes the ambiguity at the boundary.
    """
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


@app.get("/api/track-stats")
async def track_stats(
    artist: str = Query(...),
    title: str = Query(...),
    session: AsyncSession = Depends(get_session),
):
    """Play history for one exact track — powers the "heard this before" badge.

    Served by ix_played_tracks_artist_title; before that index existed this was
    a full table scan on every track change.
    """
    match_track = (PlayedTrack.artist == artist, PlayedTrack.title == title)

    plays, first_at, last_at = (await session.execute(
        select(func.count(PlayedTrack.id),
               func.min(PlayedTrack.started_at),
               func.max(PlayedTrack.started_at)).where(*match_track)
    )).one()

    if not plays:
        return {"plays": 0, "first_heard": None, "last_heard": None,
                "first_station": None, "stations": []}

    stations = [
        {"station": st, "plays": c}
        for st, c in (await session.execute(
            select(PlayedTrack.station, func.count(PlayedTrack.id))
            .where(*match_track, PlayedTrack.station.is_not(None))
            .group_by(PlayedTrack.station)
            .order_by(func.count(PlayedTrack.id).desc())
        ))
    ]

    first_station = (await session.execute(
        select(PlayedTrack.station).where(*match_track)
        .order_by(PlayedTrack.started_at.asc()).limit(1)
    )).scalar_one_or_none()

    return {
        "plays": plays,
        "first_heard": _as_utc(first_at),
        "last_heard": _as_utc(last_at),
        "first_station": first_station,
        "stations": stations,
    }


@app.get("/api/similar-stations")
async def similar_stations(
    station: str = Query(...),
    limit: int = Query(4, ge=1, le=10),
    session: AsyncSession = Depends(get_session),
):
    """Stations whose played artists overlap this one's.

    Scored by Jaccard similarity on the distinct artist sets: |A n B| / |A u B|.
    Ranking by raw shared-artist count instead would just surface whichever
    station has the longest history — Pure Ibiza Radio alone holds ~60% of all
    rows and would top every list regardless of genre. Jaccard normalises by
    how much each station has been heard, so a small station that overlaps
    heavily still scores.

    The set maths runs in Python over a single query of distinct
    (station, artist) pairs rather than as a SQL self-join. At this size
    (~1.5k rows, 23 stations) that's a few thousand tuples, and it is far
    easier to follow than the equivalent CTE. If the table reaches six figures,
    push the intersection into SQL.
    """
    if station not in _STATION_URLS:
        raise HTTPException(status_code=404, detail=f"Unknown station: {station}")

    rows = await session.execute(
        select(PlayedTrack.station, PlayedTrack.artist)
        .where(PlayedTrack.station.is_not(None), PlayedTrack.artist != "")
        .distinct()
    )

    by_station: dict[str, set[str]] = {}
    display: dict[str, str] = {}
    for st, artist in rows:
        # Case-fold for matching so "ANYMA" and "Anyma" count as one artist —
        # broadcasters are wildly inconsistent about capitalisation — but keep
        # one display spelling for the UI.
        key = artist.casefold()
        by_station.setdefault(st, set()).add(key)
        display.setdefault(key, artist)

    mine = by_station.get(station, set())
    if not mine:
        return {"station": station, "similar": []}

    scored = []
    for other, theirs in by_station.items():
        # Only recommend stations still in the registry — the table also holds
        # rows for stations since removed from stations.json, and offering one
        # the picker can't select would be a dead end.
        if other == station or other not in _STATION_URLS or not theirs:
            continue
        shared = mine & theirs
        if not shared:
            continue
        scored.append({
            "station": other,
            "score": round(len(shared) / len(mine | theirs), 4),
            "shared_artists": len(shared),
            "examples": sorted(display[k] for k in shared)[:3],
        })

    scored.sort(key=lambda r: (r["score"], r["shared_artists"]), reverse=True)
    return {"station": station, "similar": scored[:limit]}


@app.post("/api/identify")
async def identify(request: Request, station: str = Query(...)):
    """Force a fresh Shazam recognition of a station's live audio — what the
    "Name this track" button calls.

    Deliberately bypasses _shazam_cache. The automatic path caches *negative*
    results for SHAZAM_CACHE_TTL, and the user presses this button precisely
    because that came back empty; replaying the cached miss would make the
    button look broken.

    On success the result is written *into* that cache, so the next
    /api/now-playing poll picks it up through the normal path and persists it
    as a PlayedTrack. That keeps persistence in one place rather than
    duplicating it here.

    Takes a station name, not a URL — same SSRF reasoning as /api/now-playing.
    """
    url = _STATION_URLS.get(station)
    if url is None:
        raise HTTPException(status_code=404, detail=f"Unknown station: {station}")

    if station in _identify_in_flight:
        raise HTTPException(status_code=429, detail="Already listening to this station")

    _capture_visitor_event(request, "track_identification_requested", {"station": station})

    _identify_in_flight.add(station)
    try:
        result = await shazam_fallback.recognize_stream(url)
    finally:
        # discard, not remove: the guard must come off even if recognition
        # raised, or the station would be permanently unidentifiable.
        _identify_in_flight.discard(station)

    if not result or not result.get("title"):
        # A no-match is a normal outcome (speech radio, a DJ talkover, a track
        # Shazam doesn't hold), not an error — 200 with an explicit null so the
        # frontend can say "no match" rather than "request failed".
        posthog_log_logger.info(
            "Track identification completed",
            extra={
                "event": "track_identification_completed",
                "station": station,
                "outcome": "no_match",
            },
        )
        return {"match": None}

    _shazam_cache[station] = (time.monotonic(), result)
    posthog_log_logger.info(
        "Track identification completed",
        extra={
            "event": "track_identification_completed",
            "station": station,
            "outcome": "matched",
        },
    )
    return {"match": result}

# ── Spotify: per-visitor sign-in + save ────────────────────────────────────────
# Authorization Code grant. The visitor's tokens stay in spotify_sessions; the
# browser gets one httpOnly cookie holding a random id that points at the row.
# Used Starlette's own set_cookie, not a session-middleware library: one opaque
# id is all there is to store, and a signed-cookie session would put the tokens
# themselves in the browser.
SESSION_COOKIE = "spotify_session"
STATE_COOKIE   = "spotify_oauth_state"
# Machine-readable 401 detail the frontend matches on to show "Enable playlists".
RECONSENT_DETAIL = "reconsent"
SESSION_MAX_AGE = 60 * 60 * 24 * 365   # a year: refresh tokens don't expire, so neither need the sign-in


def _cookie_secure() -> bool:
    """Secure flag for both cookies.

    Read from the registered redirect URI, not request.url.scheme: behind
    Caddy -> nginx the app only ever sees plain http, so the scheme would say
    "not secure" in production. `make dev` registers an http://127.0.0.1
    redirect, where a Secure cookie would never be sent back at all.
    """
    try:
        return spotify.redirect_uri().startswith("https://")
    except spotify.SpotifyNotConfigured:
        return True


def _utcnow_naive() -> datetime:
    # Naive UTC to match the TIMESTAMP columns; see SpotifySession.expires_at.
    return datetime.now(timezone.utc).replace(tzinfo=None)


@app.get("/api/spotify/login")
async def spotify_login():
    """Send the visitor to Spotify's consent screen.

    A top-level navigation, not a fetch, so failures redirect back to the page
    with a ?spotify= flag the frontend turns into a message, instead of
    stranding the visitor on a raw JSON error.
    """
    state = secrets.token_urlsafe(32)
    try:
        auth_url = spotify.build_auth_url(state)
    except spotify.SpotifyNotConfigured:
        return RedirectResponse("/?spotify=unavailable", status_code=302)

    response = RedirectResponse(auth_url, status_code=302)
    # Ten minutes is plenty to click "Agree"; the cookie only has to outlive
    # the round trip through Spotify. SameSite=Lax (not Strict) because the
    # callback is a cross-site top-level redirect *from* accounts.spotify.com,
    # and Strict would withhold the cookie on exactly that request.
    response.set_cookie(STATE_COOKIE, state, max_age=600, httponly=True,
                        secure=_cookie_secure(), samesite="lax")
    return response


@app.get("/api/spotify/callback")
async def spotify_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    """Spotify redirects here after the consent screen. Exchange the code for
    tokens, store them, and give the browser a session cookie."""
    if error:
        # "access_denied" when the visitor clicks Cancel. Not echoed back into
        # the page: it is attacker-controllable query text.
        return RedirectResponse("/?spotify=denied", status_code=302)

    expected = request.cookies.get(STATE_COOKIE)
    # compare_digest, not ==: constant time, so response timing can't be used
    # to guess the state one character at a time.
    if not (code and state and expected and secrets.compare_digest(state, expected)):
        return RedirectResponse("/?spotify=error", status_code=302)

    try:
        tokens = await spotify.exchange_code(code)
    except (httpx.HTTPError, spotify.SpotifyNotConfigured):
        return RedirectResponse("/?spotify=error", status_code=302)

    # Signing in again (after a revoke, or to switch account) replaces this
    # browser's old row instead of orphaning it with a live refresh token.
    # A fresh id rather than reusing the old one: an id issued *before* sign-in
    # must never become a signed-in id (session fixation).
    old_id = request.cookies.get(SESSION_COOKIE)
    old_row = await session.get(SpotifySession, old_id) if old_id else None
    if old_row is not None:
        await session.delete(old_row)

    now = _utcnow_naive()
    session_id = secrets.token_urlsafe(32)
    session.add(SpotifySession(
        id=session_id,
        access_token=tokens["access_token"],
        refresh_token=tokens["refresh_token"],
        expires_at=now + timedelta(seconds=tokens["expires_in"]),
        created_at=now,
        scope=tokens.get("scope"),
    ))
    await session.commit()

    response = RedirectResponse("/?spotify=connected", status_code=302)
    response.set_cookie(SESSION_COOKIE, session_id, max_age=SESSION_MAX_AGE, httponly=True,
                        secure=_cookie_secure(), samesite="lax")
    # Single use: a replayed callback URL now fails the state check.
    response.delete_cookie(STATE_COOKIE)
    return response


@app.get("/api/spotify/me")
async def spotify_me(request: Request, session: AsyncSession = Depends(get_session)):
    """Is this browser signed in to Spotify? The page asks once on load so a
    click can open the sign-in popup *synchronously*: browsers only allow
    window.open inside the click itself, not after an awaited 401."""
    session_id = request.cookies.get(SESSION_COOKIE)
    row = await session.get(SpotifySession, session_id) if session_id else None
    # Hash only after the row exists, so forged cookies never enter _visitor_seen.
    if row is not None:
        key = _visitor_key(session_id)
        # Once per session per UTC day: this route runs once per page load, and the
        # per-day count is what separates returning from one-time visitors.
        if _first_sighting_today(key, _utcnow_naive().date()):
            _capture_visitor_event(request, "visitor_session_seen",
                                   {"visitor_key": key}, distinct_id=key)
    return {
        "connected": row is not None,
        # Lets the page offer "Enable playlists" *before* a click, so the popup
        # can still open synchronously inside it.
        "scopes_current": row is not None and spotify.has_required_scopes(row.scope),
    }


def _spotify_upstream_error(e: httpx.HTTPError) -> HTTPException:
    """Map a Spotify call failure to the HTTP error the frontend expects."""
    if isinstance(e, httpx.HTTPStatusError):
        if e.response.status_code == 403:
            # In Development Mode, Spotify lets anyone through the consent
            # screen but answers 403 on every API call for an account that
            # isn't on the app's allowlist (max 5 users). The only fix is in
            # the Spotify dashboard, so say that instead of "API error".
            return HTTPException(
                status_code=403,
                detail="This Spotify account isn't on the app's allowlist. Ask the site owner to add it.",
            )
        return HTTPException(status_code=502, detail=f"Spotify API error: {e.response.status_code}")
    # Timeout or connection failure: Spotify unreachable, not our bug.
    return HTTPException(status_code=502, detail="Spotify unreachable")


async def _visitor_access_token(
    request: Request, session: AsyncSession, *, require_full_scope: bool = False,
) -> str:
    """The signed-in visitor's live access token, refreshed if near expiry.
    Raises a 401 HTTPException when there is no usable sign-in.

    With `require_full_scope`, a row that predates the wider scopes gets a 401
    with RECONSENT_DETAIL. The row is kept: Liked Songs saves still work for it,
    and the next sign-in replaces it anyway.
    """
    sign_in_needed = HTTPException(status_code=401, detail="Sign in to Spotify first")

    session_id = request.cookies.get(SESSION_COOKIE)
    row = await session.get(SpotifySession, session_id) if session_id else None
    if row is None:
        raise sign_in_needed
    if require_full_scope and not spotify.has_required_scopes(row.scope):
        raise HTTPException(status_code=401, detail=RECONSENT_DETAIL)

    # Access tokens last an hour. The 60s margin covers the search + save
    # round trips that follow, so the token can't lapse halfway through.
    if row.expires_at - timedelta(seconds=60) <= _utcnow_naive():
        try:
            fresh = await spotify.refresh_user_token(row.refresh_token)
        except spotify.SpotifyAuthRevoked:
            # The visitor removed the app in their Spotify settings. The row
            # can never work again; dropping it turns the next click into a
            # clean sign-in instead of the same failure every time.
            await session.delete(row)
            await session.commit()
            raise sign_in_needed
        except spotify.SpotifyNotConfigured as e:
            raise HTTPException(status_code=503, detail=str(e))
        except httpx.HTTPStatusError as e:
            raise HTTPException(status_code=502, detail=f"Spotify API error: {e.response.status_code}")
        except httpx.RequestError:
            # Timeout or connection failure: Spotify unreachable, not our bug.
            raise HTTPException(status_code=502, detail="Spotify unreachable")
        row.access_token  = fresh["access_token"]
        row.refresh_token = fresh["refresh_token"]
        row.expires_at    = _utcnow_naive() + timedelta(seconds=fresh["expires_in"])
        await session.commit()

    return row.access_token


class SpotifySaveIn(BaseModel):
    artist: str
    title: str
    # 22-char base62 only: the id is formatted into a Spotify URL path, so a
    # malformed one is rejected (422) before any Spotify call.
    playlist_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{22}$")

@app.post("/api/spotify/save")
async def spotify_save(
    request: Request,
    payload: SpotifySaveIn,
    session: AsyncSession = Depends(get_session),
):
    """Save the given artist/title to the signed-in visitor's Liked Songs, or
    to `playlist_id` when given.

    401 without a sign-in: the frontend answers it by starting
    /api/spotify/login and finishing the save when the visitor comes back.
    Only playlist saves need the wider scopes (401 "reconsent" otherwise), so
    a stale session can still save to Liked Songs.
    """
    access_token = await _visitor_access_token(
        request, session, require_full_scope=payload.playlist_id is not None,
    )
    try:
        result = await spotify.save_current_track(
            access_token, payload.artist, payload.title, playlist_id=payload.playlist_id,
        )
    except spotify.SpotifyNoMatch as e:
        raise HTTPException(status_code=404, detail=str(e))
    except httpx.HTTPError as e:
        raise _spotify_upstream_error(e)

    target = "playlist" if payload.playlist_id else "library"
    # Only the target kind: never playlist names or ids.
    _capture_visitor_event(request, "spotify_track_saved", {"target": target})

    posthog_log_logger.info(
        "Spotify track saved",
        extra={"event": "spotify_track_saved"},
    )
    return {"ok": True, "target": target, **result}


@app.get("/api/spotify/playlists")
async def spotify_playlists(request: Request, session: AsyncSession = Depends(get_session)):
    """Playlists the signed-in visitor can add to (owned or collaborative)."""
    access_token = await _visitor_access_token(request, session, require_full_scope=True)
    try:
        return {"playlists": await spotify.list_playlists(access_token)}
    except httpx.HTTPError as e:
        raise _spotify_upstream_error(e)


class SpotifyPlaylistCreateIn(BaseModel):
    # Bounded because any signed-in visitor can send it; no real name needs more.
    name: str = Field(min_length=1, max_length=100)


@app.post("/api/spotify/playlists")
async def spotify_create_playlist(
    request: Request,
    payload: SpotifyPlaylistCreateIn,
    session: AsyncSession = Depends(get_session),
):
    """Create a private playlist for the signed-in visitor."""
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Playlist name is empty")
    access_token = await _visitor_access_token(request, session, require_full_scope=True)
    try:
        return await spotify.create_playlist(access_token, name)
    except httpx.HTTPError as e:
        raise _spotify_upstream_error(e)


@app.get("/api/spotify/saved")
async def spotify_saved(
    request: Request,
    artist: str = Query(..., max_length=300),  # bounds regex work in the matcher
    title: str = Query(..., max_length=300),
    session: AsyncSession = Depends(get_session),
):
    """Is the playing track already in the visitor's Liked Songs?

    Reuses the now-playing poll's cached match, so the indicator refers to the
    same recording the cover art shows, with no extra search. `in_library` is
    null when Spotify has no match: unknown is not "no".
    """
    access_token = await _visitor_access_token(request, session, require_full_scope=True)
    lookup = await _spotify_lookup_cached(artist, title)
    track_id = spotify.track_id_from_url(lookup and lookup.get("spotify_url"))
    if track_id is None:
        return {"in_library": None}
    try:
        return {"in_library": await spotify.is_in_library(access_token, track_id)}
    except httpx.HTTPError as e:
        raise _spotify_upstream_error(e)

# ── Prometheus middleware ──────────────────────────────────────────────────────
# Records request count + latency for every HTTP request. Placed after the
# metrics definitions above so the counters are visible to the /metrics endpoint.
@app.middleware("http")
async def _prometheus_middleware(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    # Normalise the path so /api/stations, /api/now-playing?station=..., etc.
    # collapse to a few buckets — without this every distinct station name would
    # be its own metric label and blow up the Prometheus cardinality budget.
    endpoint = request.url.path
    if endpoint.startswith("/api/now-playing"):
        endpoint = "/api/now-playing"
    elif endpoint.startswith("/api/spotify/save"):
        endpoint = "/api/spotify/save"
    REQUEST_COUNT.labels(
        method=request.method,
        endpoint=endpoint,
        status=response.status_code,
    ).inc()
    REQUEST_LATENCY.labels(
        method=request.method,
        endpoint=endpoint,
    ).observe(time.perf_counter() - start)
    return response


# ── Prometheus /metrics endpoint ──────────────────────────────────────────────
# Scraped by Prometheus (or Grafana Agent, or any OpenTelemetry collector with
# the prometheus receiver). The endpoint is intentionally unauthenticated —
# metrics are internal telemetry, not user data. If you want to lock it down,
# add a route-level dependency (e.g. Basic Auth) or bind it to a separate port.
@app.get("/metrics")
async def metrics():
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ── Static files (last — catches everything else) ─────────────────────────────
app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
async def root():
    return FileResponse("static/index.html")
