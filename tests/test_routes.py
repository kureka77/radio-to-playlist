"""Tests for the API routes."""
import asyncio
import hashlib
import time
from datetime import date, datetime, timezone, timedelta

from sqlalchemy import select
import httpx
import pytest
import main
import spotify
from models import PlayedTrack, SpotifySession
from posthog_client import PostHogSettings


# ── Helpers ────────────────────────────────────────────────────────────────────

def make_track(title="Song", artist="Artist", offset_seconds=0):
    # .replace(tzinfo=None) mirrors what the route does at main.py:344, and is
    # not optional: started_at is a naive TIMESTAMP column, and asyncpg refuses
    # a tz-aware value outright while SQLite quietly stores it. Seeding rows
    # tz-aware here passed for months on SQLite and only failed once the suite
    # was pointed at real Postgres — the same parity gap that shipped the
    # original production bug, reproduced in the test helper.
    started_at = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return PlayedTrack(
        title=title,
        artist=artist,
        started_at=started_at.replace(tzinfo=None),
    )


EMPTY_READ = {"artist": "", "title": "", "format": None, "bitrate": None, "sample_rate": None}

# Captured before any fixture patches it: the autouse stub below replaces this
# attribute on `main`, so the two wrapper tests at the end of this file need a
# handle on the genuine implementation to exercise it.
_REAL_PLAYLIST_CACHED = main._playlist_now_playing_cached


@pytest.fixture(autouse=True)
def _register_test_stations(monkeypatch):
    """The route resolves a station name to a URL via main._STATION_URLS (the
    SSRF fix — clients no longer pass URLs). These tests use invented station
    names, so register them; monkeypatch restores the real registry after."""
    monkeypatch.setattr(main, "_STATION_URLS", {
        **main._STATION_URLS,
        "Test FM":    "http://x",
        "Station A":  "http://a",
        "Station B":  "http://b",
        "Ibiza Pura": "http://x",
        # HLS: the URL serves a playlist, not audio. Shazam is its only track
        # source — see the HLS section at the end of this file.
        "HLS FM":     "http://cdn/radio/master.m3u8",
    })


@pytest.fixture(autouse=True)
def _clear_now_playing_state():
    """Each test starts with clean in-memory now-playing state — this state
    is process-global (keyed by station name), so tests would otherwise leak
    into each other."""
    main._station_state.clear()
    main._meta_cache.clear()
    main._icecast_cache.clear()
    main._shazam_cache.clear()
    main._spotify_cache.clear()
    main._playlist_cache.clear()
    main._identify_in_flight.clear()
    main._visitor_seen.clear()
    yield


@pytest.fixture(autouse=True)
def _no_shazam_or_cover_art_by_default(monkeypatch):
    """Shazam and cover-art lookups do real network calls (or, for Shazam, a
    real ~10s audio capture) — default them to "nothing found" so route tests
    stay fast and hermetic. Tests that actually exercise the fallback/cover
    paths override these explicitly via _mock_shazam / _mock_cover_art."""
    _mock_shazam(monkeypatch, None)
    _mock_cover_art(monkeypatch, None)
    _mock_playlist(monkeypatch, None)


def _mock_icy(monkeypatch, **overrides):
    """Stub out the actual network read — these are route tests, not tests
    of ICY parsing itself (see test_poll.py for that). Any field not
    overridden defaults to the "nothing to report" shape."""
    result = {**EMPTY_READ, **overrides}
    async def fake(url):
        return result
    monkeypatch.setattr(main, "_read_icy_now_playing_cached", fake)


def _mock_listeners(monkeypatch, value):
    async def fake(station):
        return value
    monkeypatch.setattr(main, "_read_icecast_listeners_cached", fake)


def _mock_shazam(monkeypatch, result):
    async def fake(station, url):
        return result
    monkeypatch.setattr(main, "_shazam_fallback_cached", fake)


def _mock_cover_art(monkeypatch, cover_url, spotify_url=None):
    """Stub the Spotify lookup. It returns cover art *and* the track URL now —
    the URL is persisted on the row, so tests that assert on what's stored need
    to be able to set it."""
    async def fake(artist, title):
        if cover_url is None and spotify_url is None:
            return None
        return {"cover_url": cover_url, "spotify_url": spotify_url}
    monkeypatch.setattr(main, "_spotify_lookup_cached", fake)


def _mock_playlist(monkeypatch, result):
    async def fake(station):
        return result
    monkeypatch.setattr(main, "_playlist_now_playing_cached", fake)


# ── GET /api/now-playing ───────────────────────────────────────────────────────

async def test_now_playing_requires_station_param(client):
    r = await client.get("/api/now-playing")
    assert r.status_code == 422


async def test_now_playing_rejects_unknown_station(client):
    """The SSRF guard: only names in the registry resolve to a URL the server
    will open. An unknown name is a 404, not an outbound request."""
    r = await client.get("/api/now-playing", params={"station": "Totally Made Up"})
    assert r.status_code == 404


async def test_now_playing_ignores_client_supplied_url(client, monkeypatch):
    """A stray ?url= must not steer the server anywhere — it is not a parameter
    any more, so FastAPI drops it and the registry URL is used regardless."""
    seen = {}
    async def fake(url):
        seen["url"] = url
        return EMPTY_READ
    monkeypatch.setattr(main, "_read_icy_now_playing_cached", fake)
    _mock_listeners(monkeypatch, None)

    r = await client.get(
        "/api/now-playing",
        params={"station": "Test FM", "url": "http://169.254.169.254/latest/meta-data/"},
    )
    assert r.status_code == 200
    assert seen["url"] == "http://x"


# ── GET /api/stations ──────────────────────────────────────────────────────────

async def test_stations_returns_registry(client):
    r = await client.get("/api/stations")
    assert r.status_code == 200
    body = r.json()
    assert len(body) > 0
    assert all("name" in s and "url" in s for s in body)


async def test_now_playing_no_metadata(client, monkeypatch):
    _mock_icy(monkeypatch)
    _mock_listeners(monkeypatch, None)
    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.status_code == 200
    body = r.json()
    assert body["current"] == {}
    assert body["history"] == []
    assert body["stream_info"] == {"format": None, "bitrate": None, "sample_rate": None, "listeners": None}


async def test_now_playing_with_track(client, monkeypatch):
    _mock_icy(monkeypatch, artist="DJ Test", title="Sunrise")
    _mock_listeners(monkeypatch, None)
    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.status_code == 200
    assert r.json()["current"]["title"]  == "Sunrise"
    assert r.json()["current"]["artist"] == "DJ Test"


async def test_now_playing_includes_stream_info(client, monkeypatch):
    _mock_icy(monkeypatch, format="MP3", bitrate=128, sample_rate=44100)
    _mock_listeners(monkeypatch, 42)
    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.json()["stream_info"] == {"format": "MP3", "bitrate": 128, "sample_rate": 44100, "listeners": 42}


async def test_now_playing_state_is_isolated_per_station(client, monkeypatch):
    calls = {"n": 0}
    async def fake(url):
        calls["n"] += 1
        return {**EMPTY_READ, "artist": "A", "title": f"Track {calls['n']}"}
    monkeypatch.setattr(main, "_read_icy_now_playing_cached", fake)
    _mock_listeners(monkeypatch, None)

    r1 = await client.get("/api/now-playing", params={"station": "Station A"})
    r2 = await client.get("/api/now-playing", params={"station": "Station B"})
    assert r1.json()["current"]["title"] != r2.json()["current"]["title"]


async def test_now_playing_repeated_track_does_not_duplicate_history(client, monkeypatch):
    _mock_icy(monkeypatch, artist="A", title="Same Track")
    _mock_listeners(monkeypatch, None)
    await client.get("/api/now-playing", params={"station": "Test FM"})
    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.json()["current"]["title"] == "Same Track"
    assert r.json()["history"] == []  # never changed, so nothing pushed into history


async def test_now_playing_track_change_appends_to_history(client, monkeypatch):
    async def fake(url):
        fake.calls += 1
        return {**EMPTY_READ, "artist": "A", "title": f"Track {fake.calls}"}
    fake.calls = 0
    monkeypatch.setattr(main, "_read_icy_now_playing_cached", fake)
    _mock_listeners(monkeypatch, None)

    await client.get("/api/now-playing", params={"station": "Test FM"})
    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.json()["current"]["title"] == "Track 2"
    assert len(r.json()["history"]) == 1
    assert r.json()["history"][0]["title"] == "Track 1"


async def test_now_playing_persists_to_db_with_station(client, monkeypatch, db_session):
    _mock_icy(monkeypatch, artist="DB Artist", title="DB Title")
    _mock_listeners(monkeypatch, None)
    await client.get("/api/now-playing", params={"station": "Test FM"})

    result = await db_session.execute(select(PlayedTrack).where(PlayedTrack.title == "DB Title"))
    row = result.scalar_one()
    assert row.artist  == "DB Artist"
    assert row.station == "Test FM"


async def test_now_playing_stores_naive_started_at(client, monkeypatch, db_session):
    """Regression test: started_at is a naive TIMESTAMP column. asyncpg (unlike
    sqlite) rejects a tz-aware datetime outright on insert — this caught a real
    bug on first deploy against Postgres. SQLite alone wouldn't catch it."""
    _mock_icy(monkeypatch, artist="TZ Artist", title="TZ Title")
    _mock_listeners(monkeypatch, None)
    await client.get("/api/now-playing", params={"station": "Test FM"})

    result = await db_session.execute(select(PlayedTrack).where(PlayedTrack.title == "TZ Title"))
    row = result.scalar_one()
    assert row.started_at.tzinfo is None


# ── Shazam fallback + cover art ─────────────────────────────────────────────────

async def test_shazam_not_called_when_icy_has_a_track(client, monkeypatch):
    """The fallback must only fire when ICY gives nothing — never run
    alongside a working ICY read (that would double the cost for no reason)."""
    _mock_icy(monkeypatch, artist="Real Artist", title="Real Title")
    _mock_listeners(monkeypatch, None)
    calls = {"n": 0}
    async def fake_shazam(station, url):
        calls["n"] += 1
        return {"artist": "Shazam Artist", "title": "Shazam Title", "cover_url": None}
    monkeypatch.setattr(main, "_shazam_fallback_cached", fake_shazam)

    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.json()["current"]["title"] == "Real Title"
    assert calls["n"] == 0


async def test_shazam_used_when_icy_gives_nothing(client, monkeypatch):
    _mock_icy(monkeypatch)  # empty — e.g. Pure Ibiza Radio, Ibiza Pura, Deep Vibes
    _mock_listeners(monkeypatch, None)
    _mock_shazam(monkeypatch, {"artist": "D2ear", "title": "Pieona", "cover_url": "https://example.com/cover.jpg"})

    r = await client.get("/api/now-playing", params={"station": "Ibiza Pura"})
    body = r.json()
    assert body["current"]["artist"] == "D2ear"
    assert body["current"]["title"]  == "Pieona"
    assert body["current"]["source"] == "shazam"
    assert body["current"]["cover_url"] == "https://example.com/cover.jpg"
    # Shazam's own art must not be credited to Spotify.
    assert body["current"]["cover_source"] == "shazam"


async def test_shazam_no_match_leaves_current_empty(client, monkeypatch):
    _mock_icy(monkeypatch)
    _mock_listeners(monkeypatch, None)
    _mock_shazam(monkeypatch, None)  # no match found

    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.json()["current"] == {}


async def test_shazam_track_persists_to_db(client, monkeypatch, db_session):
    _mock_icy(monkeypatch)
    _mock_listeners(monkeypatch, None)
    _mock_shazam(monkeypatch, {"artist": "D2ear", "title": "Shazam Persisted", "cover_url": None})

    await client.get("/api/now-playing", params={"station": "Test FM"})

    result = await db_session.execute(select(PlayedTrack).where(PlayedTrack.title == "Shazam Persisted"))
    row = result.scalar_one()
    assert row.artist == "D2ear"
    assert row.station == "Test FM"


async def test_cover_art_fetched_for_icy_sourced_track(client, monkeypatch):
    """ICY tracks don't come with their own cover art — must fall through to
    the Spotify-search lookup, unlike Shazam tracks which bring their own."""
    _mock_icy(monkeypatch, artist="Duck Sauce", title="Barbra Streisand")
    _mock_listeners(monkeypatch, None)
    _mock_cover_art(monkeypatch, "https://example.com/duck-sauce.jpg")

    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.json()["current"]["cover_url"] == "https://example.com/duck-sauce.jpg"
    assert r.json()["current"]["source"] == "icy"
    # The page shows an "Art: Spotify" credit off this field (Spotify Developer Policy).
    assert r.json()["current"]["cover_source"] == "spotify"


async def test_cover_source_is_none_when_no_source_has_art(client, monkeypatch):
    """No artwork anywhere -> no credit to show, so cover_source must be None,
    not "spotify" just because a lookup was attempted."""
    _mock_icy(monkeypatch, artist="Nobody", title="No Art")
    _mock_listeners(monkeypatch, None)
    _mock_cover_art(monkeypatch, None, spotify_url="https://open.spotify.com/track/x")

    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.json()["current"]["cover_url"] is None
    assert r.json()["current"]["cover_source"] is None


async def test_shazam_cover_art_not_overridden_by_spotify_search(client, monkeypatch):
    """Shazam returns its own cover art, which must win.

    The Spotify lookup *is* still made — it's the only source of the
    spotify_url that gets persisted on the row — but its cover must not clobber
    the one Shazam already supplied.
    """
    _mock_icy(monkeypatch)
    _mock_listeners(monkeypatch, None)
    _mock_shazam(monkeypatch, {"artist": "A", "title": "B", "cover_url": "https://shazam.example/cover.jpg"})
    calls = {"n": 0}
    async def fake_lookup(artist, title):
        calls["n"] += 1
        return {"cover_url": "https://spotify.example/should-not-be-used.jpg",
                "spotify_url": "https://open.spotify.com/track/abc"}
    monkeypatch.setattr(main, "_spotify_lookup_cached", fake_lookup)

    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.json()["current"]["cover_url"] == "https://shazam.example/cover.jpg"
    assert calls["n"] == 1


# ── GET /api/track-history ─────────────────────────────────────────────────────

async def test_track_history_empty(client):
    r = await client.get("/api/track-history")
    assert r.status_code == 200
    assert r.json() == []


async def test_track_history_returns_rows(client, db_session):
    tracks = [make_track(f"Track {i}", offset_seconds=i) for i in range(3)]
    for t in tracks:
        db_session.add(t)
    await db_session.commit()

    r = await client.get("/api/track-history")
    assert r.status_code == 200
    titles = [row["title"] for row in r.json()]
    assert "Track 0" in titles
    assert "Track 1" in titles
    assert "Track 2" in titles


async def test_track_history_limit_50(client, db_session):
    for i in range(60):
        db_session.add(make_track(f"Bulk {i}", offset_seconds=i))
    await db_session.commit()

    r = await client.get("/api/track-history")
    assert r.status_code == 200
    assert len(r.json()) <= 50


# ── Spotify sign-in + POST /api/spotify/save ────────────────────────────────────

@pytest.fixture
def spotify_env(monkeypatch):
    """Spotify app config for the sign-in routes. Set explicitly, because
    config.py loads the developer's real .env and tests must not depend on it."""
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "https://radio.test/api/spotify/callback")


async def _seed_session(db_session, *, sid="sess-1", expires_in=3600, scope=spotify.SCOPE):
    """A signed-in visitor: one spotify_sessions row, returned for assertions.
    Defaults to the full scope; stale-session tests pass scope=None."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    row = SpotifySession(id=sid, access_token="visitor-token", refresh_token="visitor-refresh",
                         expires_at=now + timedelta(seconds=expires_in), created_at=now, scope=scope)
    db_session.add(row)
    await db_session.commit()
    return row


def _fake_save(monkeypatch, seen=None):
    async def fake(access_token, artist, title, playlist_id=None):
        if seen is not None:
            # Record the playlist only when given, so library-save tests keep comparing plain tokens.
            seen.append(access_token if playlist_id is None else (access_token, playlist_id))
        return {"matched_artist": artist, "matched_title": title,
                "spotify_url": "https://open.spotify.com/track/abc123"}
    monkeypatch.setattr(spotify, "save_current_track", fake)


def _spotify_status_error(code):
    request = httpx.Request("PUT", "https://api.spotify.com/v1/me/library")
    return httpx.HTTPStatusError("boom", request=request, response=httpx.Response(code, request=request))


async def test_spotify_login_redirects_to_consent_with_matching_state_cookie(client, spotify_env):
    r = await client.get("/api/spotify/login")

    assert r.status_code == 302
    location = r.headers["location"]
    assert location.startswith("https://accounts.spotify.com/authorize?")
    assert "scope=user-library-modify" in location and "playlist-modify-private" in location
    state_cookie = r.cookies["spotify_oauth_state"]
    # The state in the URL and the cookie must be the same value: that pairing
    # is the whole CSRF check the callback performs.
    assert f"state={state_cookie}" in location
    set_cookie = r.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "secure" in set_cookie and "samesite=lax" in set_cookie


async def test_spotify_login_unconfigured_returns_to_page(client, monkeypatch):
    monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
    r = await client.get("/api/spotify/login")
    assert r.status_code == 302
    assert r.headers["location"] == "/?spotify=unavailable"


async def test_spotify_callback_creates_session_and_sets_cookie(client, spotify_env, monkeypatch, db_session):
    async def fake_exchange(code):
        assert code == "the-code"
        return {"access_token": "at", "refresh_token": "rt", "expires_in": 3600,
                "scope": "user-library-modify user-library-read"}
    monkeypatch.setattr(spotify, "exchange_code", fake_exchange)
    client.cookies.set("spotify_oauth_state", "s1")

    r = await client.get("/api/spotify/callback", params={"code": "the-code", "state": "s1"})

    assert r.status_code == 302
    assert r.headers["location"] == "/?spotify=connected"
    sid = r.cookies["spotify_session"]
    row = await db_session.get(SpotifySession, sid)
    assert row.access_token == "at" and row.refresh_token == "rt"
    assert row.scope == "user-library-modify user-library-read"   # stored as Spotify granted it
    # httpOnly: page JS (and so any injected script) can't read the session id.
    session_cookie = next(h for h in r.headers.get_list("set-cookie") if h.startswith("spotify_session="))
    assert "httponly" in session_cookie.lower()


async def test_spotify_callback_replaces_the_browsers_previous_session(client, spotify_env, monkeypatch, db_session):
    await _seed_session(db_session, sid="old-sess")
    async def fake_exchange(code):
        return {"access_token": "at2", "refresh_token": "rt2", "expires_in": 3600}
    monkeypatch.setattr(spotify, "exchange_code", fake_exchange)
    client.cookies.set("spotify_session", "old-sess")
    client.cookies.set("spotify_oauth_state", "s1")

    r = await client.get("/api/spotify/callback", params={"code": "c", "state": "s1"})

    new_sid = r.cookies["spotify_session"]
    assert new_sid != "old-sess"   # fresh id: a pre-sign-in id is never promoted
    db_session.expire_all()
    rows = (await db_session.execute(select(SpotifySession))).scalars().all()
    assert [row.id for row in rows] == [new_sid]


async def test_spotify_callback_rejects_state_mismatch(client, spotify_env, monkeypatch, db_session):
    async def must_not_exchange(code):
        raise AssertionError("code exchanged despite a failed state check")
    monkeypatch.setattr(spotify, "exchange_code", must_not_exchange)
    client.cookies.set("spotify_oauth_state", "mine")

    r = await client.get("/api/spotify/callback", params={"code": "c", "state": "attackers"})

    assert r.headers["location"] == "/?spotify=error"
    assert (await db_session.execute(select(SpotifySession))).first() is None


async def test_spotify_callback_without_state_cookie_is_rejected(client, spotify_env):
    r = await client.get("/api/spotify/callback", params={"code": "c", "state": "s"})
    assert r.headers["location"] == "/?spotify=error"


async def test_spotify_callback_user_denied(client, spotify_env):
    r = await client.get("/api/spotify/callback", params={"error": "access_denied", "state": "s"})
    assert r.headers["location"] == "/?spotify=denied"


async def test_spotify_callback_exchange_failure(client, spotify_env, monkeypatch, db_session):
    async def failing_exchange(code):
        raise _spotify_status_error(400)
    monkeypatch.setattr(spotify, "exchange_code", failing_exchange)
    client.cookies.set("spotify_oauth_state", "s1")

    r = await client.get("/api/spotify/callback", params={"code": "bad", "state": "s1"})

    assert r.headers["location"] == "/?spotify=error"
    assert (await db_session.execute(select(SpotifySession))).first() is None


async def test_spotify_save_without_session_returns_401(client, monkeypatch):
    _fake_save(monkeypatch)
    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})
    assert r.status_code == 401


async def test_spotify_save_with_unknown_session_returns_401(client, monkeypatch):
    _fake_save(monkeypatch)
    client.cookies.set("spotify_session", "forged")
    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})
    assert r.status_code == 401


async def test_spotify_save_uses_the_visitors_token(client, monkeypatch, db_session):
    await _seed_session(db_session)
    seen = []
    _fake_save(monkeypatch, seen)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/save", json={"artist": "Energy 52", "title": "Café Del Mar"})

    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["spotify_url"] == "https://open.spotify.com/track/abc123"
    assert seen == ["visitor-token"]


async def test_spotify_save_refreshes_an_expired_token(client, spotify_env, monkeypatch, db_session):
    await _seed_session(db_session, expires_in=-10)
    async def fake_refresh(refresh_token):
        assert refresh_token == "visitor-refresh"
        return {"access_token": "fresh-token", "expires_in": 3600, "refresh_token": "rotated"}
    monkeypatch.setattr(spotify, "refresh_user_token", fake_refresh)
    seen = []
    _fake_save(monkeypatch, seen)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})

    assert r.status_code == 200
    assert seen == ["fresh-token"]
    db_session.expire_all()   # re-read what the route committed, not this session's cached copy
    row = await db_session.get(SpotifySession, "sess-1")
    assert row.access_token == "fresh-token" and row.refresh_token == "rotated"


async def test_spotify_save_revoked_refresh_drops_session(client, spotify_env, monkeypatch, db_session):
    await _seed_session(db_session, expires_in=-10)
    async def revoked(refresh_token):
        raise spotify.SpotifyAuthRevoked("revoked")
    monkeypatch.setattr(spotify, "refresh_user_token", revoked)
    _fake_save(monkeypatch)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})

    assert r.status_code == 401
    db_session.expire_all()
    assert await db_session.get(SpotifySession, "sess-1") is None


async def test_spotify_me_reports_sign_in_state(client, db_session):
    assert (await client.get("/api/spotify/me")).json() == {"connected": False, "scopes_current": False}
    await _seed_session(db_session)
    client.cookies.set("spotify_session", "sess-1")
    assert (await client.get("/api/spotify/me")).json() == {"connected": True, "scopes_current": True}


async def test_spotify_me_flags_a_stale_scope_session(client, db_session):
    await _seed_session(db_session, scope=None)
    client.cookies.set("spotify_session", "sess-1")
    assert (await client.get("/api/spotify/me")).json() == {"connected": True, "scopes_current": False}


async def test_spotify_save_refresh_network_failure_returns_502(client, spotify_env, monkeypatch, db_session):
    await _seed_session(db_session, expires_in=-10)
    async def unreachable(refresh_token):
        raise httpx.ConnectTimeout("timed out")
    monkeypatch.setattr(spotify, "refresh_user_token", unreachable)
    _fake_save(monkeypatch)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})
    assert r.status_code == 502


async def test_spotify_save_requires_artist_and_title(client):
    r = await client.post("/api/spotify/save", json={"artist": "A"})
    assert r.status_code == 422


async def test_spotify_save_no_match_returns_404(client, monkeypatch, db_session):
    await _seed_session(db_session)
    async def fake_save(access_token, artist, title, playlist_id=None):
        raise spotify.SpotifyNoMatch("no match")
    monkeypatch.setattr(spotify, "save_current_track", fake_save)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})
    assert r.status_code == 404


async def test_spotify_save_not_allowlisted_returns_403_with_explanation(client, monkeypatch, db_session):
    await _seed_session(db_session)
    async def fake_save(access_token, artist, title, playlist_id=None):
        raise _spotify_status_error(403)
    monkeypatch.setattr(spotify, "save_current_track", fake_save)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})

    assert r.status_code == 403
    assert "allowlist" in r.json()["detail"]


async def test_spotify_save_upstream_error_returns_502(client, monkeypatch, db_session):
    await _seed_session(db_session)
    async def fake_save(access_token, artist, title, playlist_id=None):
        raise _spotify_status_error(500)
    monkeypatch.setattr(spotify, "save_current_track", fake_save)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})
    assert r.status_code == 502


PL_ID = "a" * 22   # a well-formed 22-char base62 Spotify id


async def test_spotify_save_to_playlist_reaches_spotify_with_the_id(client, monkeypatch, db_session):
    await _seed_session(db_session)
    seen = []
    _fake_save(monkeypatch, seen)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B", "playlist_id": PL_ID})

    assert r.status_code == 200 and r.json()["target"] == "playlist"
    assert seen == [("visitor-token", PL_ID)]


async def test_spotify_save_to_library_reports_target_library(client, monkeypatch, db_session):
    await _seed_session(db_session)
    _fake_save(monkeypatch)
    client.cookies.set("spotify_session", "sess-1")
    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})
    assert r.json()["target"] == "library"


@pytest.mark.parametrize("bad_id", ["../me", "a" * 21, "a" * 23, "../me/library" + "a" * 10, "a" * 21 + "!"])
async def test_spotify_save_rejects_malformed_playlist_id(client, monkeypatch, db_session, bad_id):
    await _seed_session(db_session)
    _fake_save(monkeypatch)
    client.cookies.set("spotify_session", "sess-1")
    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B", "playlist_id": bad_id})
    assert r.status_code == 422


async def test_spotify_playlist_save_from_stale_session_needs_reconsent_and_keeps_row(client, monkeypatch, db_session):
    await _seed_session(db_session, scope=None)
    _fake_save(monkeypatch)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B", "playlist_id": PL_ID})

    assert r.status_code == 401 and r.json()["detail"] == "reconsent"
    db_session.expire_all()
    assert await db_session.get(SpotifySession, "sess-1") is not None   # nobody is signed out


async def test_spotify_library_save_from_stale_session_still_works(client, monkeypatch, db_session):
    await _seed_session(db_session, scope=None)
    _fake_save(monkeypatch)
    client.cookies.set("spotify_session", "sess-1")
    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})
    assert r.status_code == 200


def _fake_playlists(monkeypatch, result=None, error=None):
    async def fake(access_token):
        if error:
            raise error
        return result
    monkeypatch.setattr(spotify, "list_playlists", fake)


async def test_spotify_playlists_requires_sign_in(client):
    assert (await client.get("/api/spotify/playlists")).status_code == 401


async def test_spotify_playlists_stale_session_needs_reconsent(client, db_session):
    await _seed_session(db_session, scope=None)
    client.cookies.set("spotify_session", "sess-1")
    r = await client.get("/api/spotify/playlists")
    assert r.status_code == 401 and r.json()["detail"] == "reconsent"


async def test_spotify_playlists_returns_the_list(client, monkeypatch, db_session):
    await _seed_session(db_session)
    _fake_playlists(monkeypatch, [{"id": PL_ID, "name": "Chill"}])
    client.cookies.set("spotify_session", "sess-1")
    r = await client.get("/api/spotify/playlists")
    assert r.status_code == 200 and r.json() == {"playlists": [{"id": PL_ID, "name": "Chill"}]}


@pytest.mark.parametrize("code,expected", [(403, 403), (500, 502)])
async def test_spotify_playlists_maps_upstream_errors(client, monkeypatch, db_session, code, expected):
    await _seed_session(db_session)
    _fake_playlists(monkeypatch, error=_spotify_status_error(code))
    client.cookies.set("spotify_session", "sess-1")
    r = await client.get("/api/spotify/playlists")
    assert r.status_code == expected
    if code == 403:
        assert "allowlist" in r.json()["detail"]


async def test_spotify_create_playlist_returns_id_and_name(client, monkeypatch, db_session):
    await _seed_session(db_session)
    seen = []
    async def fake_create(access_token, name):
        seen.append(name)
        return {"id": PL_ID, "name": name}
    monkeypatch.setattr(spotify, "create_playlist", fake_create)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/playlists", json={"name": "  Finds  "})

    assert r.status_code == 200 and r.json() == {"id": PL_ID, "name": "Finds"}
    assert seen == ["Finds"]   # stripped before it reaches Spotify


@pytest.mark.parametrize("name", ["", "   ", "x" * 101])
async def test_spotify_create_playlist_rejects_bad_names(client, monkeypatch, db_session, name):
    await _seed_session(db_session)
    client.cookies.set("spotify_session", "sess-1")
    r = await client.post("/api/spotify/playlists", json={"name": name})
    assert r.status_code == 422


async def test_spotify_create_playlist_stale_session_needs_reconsent(client, db_session):
    await _seed_session(db_session, scope=None)
    client.cookies.set("spotify_session", "sess-1")
    r = await client.post("/api/spotify/playlists", json={"name": "x"})
    assert r.status_code == 401 and r.json()["detail"] == "reconsent"


@pytest.mark.parametrize("flag", [True, False])
async def test_spotify_saved_reports_library_membership(client, monkeypatch, db_session, flag):
    await _seed_session(db_session)
    async def fake_lookup(artist, title):
        return {"cover_url": None, "spotify_url": f"https://open.spotify.com/track/{'b' * 22}"}
    seen = []
    async def fake_contains(access_token, track_id):
        seen.append(track_id)
        return flag
    monkeypatch.setattr(main, "_spotify_lookup_cached", fake_lookup)
    monkeypatch.setattr(spotify, "is_in_library", fake_contains)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.get("/api/spotify/saved", params={"artist": "A", "title": "B"})

    assert r.status_code == 200 and r.json() == {"in_library": flag}
    assert seen == ["b" * 22]


async def test_spotify_saved_is_null_without_a_match(client, monkeypatch, db_session):
    await _seed_session(db_session)
    async def no_lookup(artist, title):
        return None
    monkeypatch.setattr(main, "_spotify_lookup_cached", no_lookup)
    client.cookies.set("spotify_session", "sess-1")
    r = await client.get("/api/spotify/saved", params={"artist": "A", "title": "B"})
    assert r.json() == {"in_library": None}


async def test_spotify_saved_stale_session_needs_reconsent(client, db_session):
    await _seed_session(db_session, scope=None)
    client.cookies.set("spotify_session", "sess-1")
    r = await client.get("/api/spotify/saved", params={"artist": "A", "title": "B"})
    assert r.status_code == 401 and r.json()["detail"] == "reconsent"


async def test_spotify_saved_requires_title(client, db_session):
    await _seed_session(db_session)
    client.cookies.set("spotify_session", "sess-1")
    assert (await client.get("/api/spotify/saved", params={"artist": "A"})).status_code == 422


# ── Broadcaster playlist fallback (Sunshine Live) ──────────────────────────────

async def test_playlist_not_called_when_icy_has_a_track(client, monkeypatch):
    """Same rule as Shazam: the cheap ICY read wins, and nothing else runs."""
    _mock_icy(monkeypatch, artist="Real Artist", title="Real Title")
    _mock_listeners(monkeypatch, None)
    calls = {"n": 0}
    async def fake_playlist(station):
        calls["n"] += 1
        return {"artist": "P", "title": "T", "cover_url": None}
    monkeypatch.setattr(main, "_playlist_now_playing_cached", fake_playlist)

    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert r.json()["current"]["title"] == "Real Title"
    assert calls["n"] == 0


async def test_playlist_used_when_icy_gives_nothing(client, monkeypatch):
    """The Sunshine Live case: ICY only ever announced the station name, so
    _read_icy_now_playing now returns empty and the playlist supplies the
    track — including cover art, which ICY-sourced tracks never carry."""
    _mock_icy(monkeypatch)
    _mock_listeners(monkeypatch, None)
    _mock_playlist(monkeypatch, {
        "artist": "Anna Reusch", "title": "Triplet King",
        "cover_url": "https://img.example/xl.jpg",
    })

    body = (await client.get("/api/now-playing", params={"station": "Test FM"})).json()
    assert body["current"]["artist"] == "Anna Reusch"
    assert body["current"]["title"] == "Triplet King"
    assert body["current"]["source"] == "playlist"
    assert body["current"]["cover_url"] == "https://img.example/xl.jpg"


async def test_playlist_takes_precedence_over_shazam(client, monkeypatch):
    """Ordering matters: the playlist is the broadcaster's own data and one
    JSON GET, Shazam is a fingerprint guess costing a ~10s audio capture. If
    the playlist answers, Shazam must not run at all."""
    _mock_icy(monkeypatch)
    _mock_listeners(monkeypatch, None)
    _mock_playlist(monkeypatch, {"artist": "P", "title": "Playlist Track", "cover_url": None})
    calls = {"n": 0}
    async def fake_shazam(station, url):
        calls["n"] += 1
        return {"artist": "S", "title": "Shazam Track", "cover_url": None}
    monkeypatch.setattr(main, "_shazam_fallback_cached", fake_shazam)

    body = (await client.get("/api/now-playing", params={"station": "Test FM"})).json()
    assert body["current"]["title"] == "Playlist Track"
    assert calls["n"] == 0


async def test_shazam_still_runs_when_playlist_has_nothing(client, monkeypatch):
    """Between tracks, or on the main simulcast where the feed carries shows
    rather than songs, the playlist returns None — Shazam is still the last
    resort, not skipped."""
    _mock_icy(monkeypatch)
    _mock_listeners(monkeypatch, None)
    _mock_playlist(monkeypatch, None)
    _mock_shazam(monkeypatch, {"artist": "S", "title": "Shazam Track", "cover_url": None})

    body = (await client.get("/api/now-playing", params={"station": "Test FM"})).json()
    assert body["current"]["title"] == "Shazam Track"
    assert body["current"]["source"] == "shazam"


async def test_playlist_cover_art_not_overridden_by_spotify_search(client, monkeypatch):
    """The playlist brings its own cover art, so the Spotify lookup that
    exists for bare ICY tracks must not run and overwrite it."""
    _mock_icy(monkeypatch)
    _mock_listeners(monkeypatch, None)
    _mock_playlist(monkeypatch, {
        "artist": "A", "title": "B", "cover_url": "https://playlist.example/cover.jpg",
    })
    calls = {"n": 0}
    async def fake_lookup(artist, title):
        calls["n"] += 1
        return {"cover_url": "https://spotify.example/cover.jpg",
                "spotify_url": "https://open.spotify.com/track/xyz"}
    monkeypatch.setattr(main, "_spotify_lookup_cached", fake_lookup)

    body = (await client.get("/api/now-playing", params={"station": "Test FM"})).json()
    # Playlist cover wins; the lookup still runs, for the spotify_url.
    assert body["current"]["cover_url"] == "https://playlist.example/cover.jpg"
    assert calls["n"] == 1


async def test_playlist_track_persists_to_db(client, monkeypatch, db_session):
    _mock_icy(monkeypatch)
    _mock_listeners(monkeypatch, None)
    _mock_playlist(monkeypatch, {"artist": "Prospa", "title": "This Rhythm", "cover_url": None})

    await client.get("/api/now-playing", params={"station": "Test FM"})

    rows = (await db_session.execute(select(PlayedTrack))).scalars().all()
    assert [(r.artist, r.title, r.station) for r in rows] == [
        ("Prospa", "This Rhythm", "Test FM")
    ]


async def test_playlist_wrapper_skips_stations_without_a_feed(monkeypatch):
    """_playlist_now_playing_cached short-circuits on stations not in
    sunshine_playlist.CHANNELS, so the ~20 stations with no feed never pay for
    a request. Tests the real wrapper directly — the route-level tests above
    stub it out, so nothing else covers this branch."""
    calls = {"n": 0}
    async def fake_fetch(station):
        calls["n"] += 1
        return {"artist": "A", "title": "B", "cover_url": None}
    monkeypatch.setattr(main.sunshine_playlist, "fetch_for_station", fake_fetch)

    assert await _REAL_PLAYLIST_CACHED("Antenne Bayern") is None
    assert calls["n"] == 0


async def test_playlist_wrapper_caches_including_negative_results(monkeypatch):
    """A station between tracks must not be re-queried on every 20s poll."""
    calls = {"n": 0}
    async def fake_fetch(station):
        calls["n"] += 1
        return None
    monkeypatch.setattr(main.sunshine_playlist, "fetch_for_station", fake_fetch)

    assert await _REAL_PLAYLIST_CACHED("Sunshine Live Techno") is None
    assert await _REAL_PLAYLIST_CACHED("Sunshine Live Techno") is None
    assert calls["n"] == 1


# ── HLS stations ───────────────────────────────────────────────────────────────
# m2o, m2o Dance and Dub Ninja serve .m3u8 playlists rather than an audio
# stream with interleaved metadata. There is no ICY concept to read, so the
# route must not spend a request trying, and Shazam is their only track source.

async def test_hls_station_does_not_attempt_an_icy_read(client, monkeypatch):
    """An ICY read against a playlist URL would parse .m3u8 markup as audio and
    always come back empty — one wasted request per poll, every poll."""
    calls = {"n": 0}

    async def fake_icy(url):
        calls["n"] += 1
        return dict(EMPTY_READ)

    monkeypatch.setattr(main, "_read_icy_now_playing_cached", fake_icy)
    _mock_shazam(monkeypatch, {"artist": "A", "title": "T", "cover_url": None})

    r = await client.get("/api/now-playing", params={"station": "HLS FM"})
    assert r.status_code == 200
    assert calls["n"] == 0


async def test_non_hls_station_still_reads_icy(client, monkeypatch):
    """The other side of the branch above — the ICY path must be untouched."""
    calls = {"n": 0}

    async def fake_icy(url):
        calls["n"] += 1
        return {**EMPTY_READ, "artist": "Real", "title": "Track"}

    monkeypatch.setattr(main, "_read_icy_now_playing_cached", fake_icy)

    r = await client.get("/api/now-playing", params={"station": "Test FM"})
    assert calls["n"] == 1
    assert r.json()["current"]["title"] == "Track"


async def test_hls_station_gets_its_track_from_shazam(client, monkeypatch):
    _mock_shazam(monkeypatch, {
        "artist": "Unit 2", "title": "Sunshine (Kink Remix)",
        "cover_url": "https://img/cover.jpg",
    })
    r = await client.get("/api/now-playing", params={"station": "HLS FM"})
    current = r.json()["current"]
    assert current["title"] == "Sunshine (Kink Remix)"
    assert current["artist"] == "Unit 2"
    assert current["source"] == "shazam"
    # Shazam supplies its own cover art, so no Spotify lookup is needed.
    assert current["cover_url"] == "https://img/cover.jpg"


async def test_hls_station_reports_empty_stream_info(client, monkeypatch):
    """No ICY read means no format/bitrate headers. These must come back None
    rather than stale or invented values — the frontend falls back to the
    static per-station values in stations.json when they do."""
    _mock_shazam(monkeypatch, {"artist": "A", "title": "T", "cover_url": None})
    r = await client.get("/api/now-playing", params={"station": "HLS FM"})
    info = r.json()["stream_info"]
    assert info["format"] is None
    assert info["bitrate"] is None
    assert info["sample_rate"] is None


async def test_hls_station_with_no_shazam_match_returns_no_track(client, monkeypatch):
    """Speech radio (BBC Radio 4) legitimately never matches. That's an empty
    result, not an error — the frontend shows its generic live placeholder."""
    _mock_shazam(monkeypatch, None)
    r = await client.get("/api/now-playing", params={"station": "HLS FM"})
    assert r.status_code == 200
    assert r.json()["current"] == {}


# ── GET /api/track-stats ("heard this before") ─────────────────────────────────

def _played(artist, title, station, offset_seconds=0):
    """A PlayedTrack with a station, for the history-derived features."""
    started = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return PlayedTrack(title=title, artist=artist, station=station,
                       started_at=started.replace(tzinfo=None))


async def _seed(db_session, rows):
    for r in rows:
        db_session.add(r)
    await db_session.commit()


async def test_track_stats_unknown_track_returns_zero(client):
    r = await client.get("/api/track-stats", params={"artist": "Nobody", "title": "Nothing"})
    assert r.status_code == 200
    assert r.json() == {"plays": 0, "first_heard": None, "last_heard": None,
                        "first_station": None, "stations": []}


async def test_track_stats_counts_plays_across_stations(client, db_session):
    await _seed(db_session, [
        _played("Anyma", "Eternity", "Station A", -300),
        _played("Anyma", "Eternity", "Station B", -200),
        _played("Anyma", "Eternity", "Station A", -100),
    ])
    body = (await client.get("/api/track-stats",
                             params={"artist": "Anyma", "title": "Eternity"})).json()
    assert body["plays"] == 3
    assert {s["station"]: s["plays"] for s in body["stations"]} == {"Station A": 2, "Station B": 1}


async def test_track_stats_first_station_is_the_earliest_play(client, db_session):
    """"First heard on X" must follow started_at, not insertion order."""
    await _seed(db_session, [
        _played("Anyma", "Eternity", "Station B", -100),   # inserted first, played later
        _played("Anyma", "Eternity", "Station A", -900),   # the actual first play
    ])
    body = (await client.get("/api/track-stats",
                             params={"artist": "Anyma", "title": "Eternity"})).json()
    assert body["first_station"] == "Station A"


async def test_track_stats_timestamps_carry_an_explicit_utc_offset(client, db_session):
    """started_at is a naive TIMESTAMP holding UTC. Serialised bare it reads as
    "2026-08-21T14:03:00", which JavaScript's Date() parses as *local* time —
    the same naive/aware trap that shipped a bug against Postgres, pointed the
    other way. The offset must be explicit at the API boundary."""
    await _seed(db_session, [_played("Anyma", "Eternity", "Station A")])
    body = (await client.get("/api/track-stats",
                             params={"artist": "Anyma", "title": "Eternity"})).json()
    assert body["first_heard"].endswith("+00:00")
    assert body["last_heard"].endswith("+00:00")


async def test_track_stats_matches_exactly_not_by_prefix(client, db_session):
    await _seed(db_session, [
        _played("Anyma", "Eternity", "Station A"),
        _played("Anyma", "Eternity (Remix)", "Station A"),
        _played("Anyma & Someone", "Eternity", "Station A"),
    ])
    body = (await client.get("/api/track-stats",
                             params={"artist": "Anyma", "title": "Eternity"})).json()
    assert body["plays"] == 1


# ── GET /api/similar-stations ──────────────────────────────────────────────────

async def test_similar_stations_rejects_unknown_station(client):
    r = await client.get("/api/similar-stations", params={"station": "Totally Made Up"})
    assert r.status_code == 404


async def test_similar_stations_empty_without_history(client):
    body = (await client.get("/api/similar-stations", params={"station": "Test FM"})).json()
    assert body == {"station": "Test FM", "similar": []}


async def test_similar_stations_ranks_by_jaccard_not_shared_count(client, db_session):
    """The whole reason for Jaccard rather than a raw shared-artist count.

    Station A shares *more* artists in absolute terms but has a huge catalogue,
    so the overlap is a small fraction of it. Station B is a near-perfect match.
    Ranking by count would put A first, which is how "the station with the most
    history wins every list" happens — in the real data Pure Ibiza Radio holds
    ~60% of all rows.
    """
    rows = [_played("Anyma", "T1", "Test FM"),
            _played("Argy", "T2", "Test FM"),
            _played("Bedouin", "T3", "Test FM")]
    # Station A: shares all 3, but 40 artists in total -> 3/40 = 0.075
    rows += [_played(a, f"x{i}", "Station A") for i, a in enumerate(["Anyma", "Argy", "Bedouin"])]
    rows += [_played(f"Filler {i}", f"f{i}", "Station A") for i in range(37)]
    # Station B: shares 2, and has only those 2 -> 2/3 = 0.667
    rows += [_played("Anyma", "y1", "Station B"), _played("Argy", "y2", "Station B")]
    await _seed(db_session, rows)

    similar = (await client.get("/api/similar-stations",
                                params={"station": "Test FM"})).json()["similar"]
    assert [s["station"] for s in similar] == ["Station B", "Station A"]
    assert similar[0]["shared_artists"] == 2   # fewer shared...
    assert similar[1]["shared_artists"] == 3   # ...but ranked higher
    assert similar[0]["score"] > similar[1]["score"]


async def test_similar_stations_excludes_itself(client, db_session):
    await _seed(db_session, [
        _played("Anyma", "T1", "Test FM"),
        _played("Anyma", "T2", "Station A"),
    ])
    similar = (await client.get("/api/similar-stations",
                                params={"station": "Test FM"})).json()["similar"]
    assert [s["station"] for s in similar] == ["Station A"]


async def test_similar_stations_excludes_stations_not_in_the_registry(client, db_session):
    """The table also holds rows for stations since removed from stations.json.
    Recommending one the picker can't select would be a dead end."""
    await _seed(db_session, [
        _played("Anyma", "T1", "Test FM"),
        _played("Anyma", "T2", "Retired Station"),
    ])
    similar = (await client.get("/api/similar-stations",
                                params={"station": "Test FM"})).json()["similar"]
    assert similar == []


async def test_similar_stations_matches_artists_case_insensitively(client, db_session):
    """Broadcasters are wildly inconsistent about capitalisation — the real
    data has both "ANYMA" and "Anyma" styles across stations."""
    await _seed(db_session, [
        _played("Anyma", "T1", "Test FM"),
        _played("ANYMA", "T2", "Station A"),
    ])
    similar = (await client.get("/api/similar-stations",
                                params={"station": "Test FM"})).json()["similar"]
    assert len(similar) == 1
    assert similar[0]["shared_artists"] == 1


async def test_similar_stations_returns_example_artists(client, db_session):
    await _seed(db_session, [
        _played("Anyma", "T1", "Test FM"), _played("Argy", "T2", "Test FM"),
        _played("Anyma", "T3", "Station A"), _played("Argy", "T4", "Station A"),
    ])
    similar = (await client.get("/api/similar-stations",
                                params={"station": "Test FM"})).json()["similar"]
    assert similar[0]["examples"] == ["Anyma", "Argy"]


async def test_similar_stations_respects_limit(client, db_session):
    rows = [_played("Anyma", "T1", "Test FM")]
    rows += [_played("Anyma", f"t{i}", s) for i, s in enumerate(["Station A", "Station B", "Ibiza Pura"])]
    await _seed(db_session, rows)

    similar = (await client.get("/api/similar-stations",
                                params={"station": "Test FM", "limit": 2})).json()["similar"]
    assert len(similar) == 2


# ── spotify_url persistence ────────────────────────────────────────────────────

async def test_spotify_url_is_persisted_on_the_row(client, monkeypatch, db_session):
    """The column existed from the first schema and nothing ever wrote to it —
    all 1,548 rows logged before this had it NULL while this exact lookup was
    being made and its URL discarded."""
    _mock_icy(monkeypatch, artist="Anyma", title="Eternity")
    _mock_listeners(monkeypatch, None)
    _mock_cover_art(monkeypatch, "https://img/cover.jpg",
                    spotify_url="https://open.spotify.com/track/abc123")

    await client.get("/api/now-playing", params={"station": "Test FM"})

    row = (await db_session.execute(select(PlayedTrack))).scalars().one()
    assert row.spotify_url == "https://open.spotify.com/track/abc123"


async def test_no_spotify_match_leaves_url_null(client, monkeypatch, db_session):
    _mock_icy(monkeypatch, artist="Anyma", title="Eternity")
    _mock_listeners(monkeypatch, None)
    _mock_cover_art(monkeypatch, None)

    await client.get("/api/now-playing", params={"station": "Test FM"})

    row = (await db_session.execute(select(PlayedTrack))).scalars().one()
    assert row.spotify_url is None


# ── Cover-art lookup caching ───────────────────────────────────────────────────
# Captured at import, before the autouse fixture stubs it out: these tests are
# about the real caching wrapper, not about a route that happens to call it.
_REAL_SPOTIFY_LOOKUP = main._spotify_lookup_cached


@pytest.fixture
def spotify_lookup(monkeypatch):
    monkeypatch.setattr(main, "_spotify_lookup_cached", _REAL_SPOTIFY_LOOKUP)
    return _REAL_SPOTIFY_LOOKUP


async def test_spotify_lookup_caches_a_real_answer(spotify_lookup, monkeypatch):
    """A hit is settled — neither a cover nor a Spotify URL changes — so the
    second call must not re-query."""
    calls = []

    async def fake_search(artist, title):
        calls.append((artist, title))
        return {"cover_url": "https://img/c.jpg", "spotify_url": "https://sp/1"}

    monkeypatch.setattr(spotify, "search_track", fake_search)

    first  = await spotify_lookup("Anyma", "Eternity")
    second = await spotify_lookup("Anyma", "Eternity")

    assert first == second == {"cover_url": "https://img/c.jpg", "spotify_url": "https://sp/1"}
    assert len(calls) == 1


async def test_spotify_lookup_caches_a_genuine_no_match(spotify_lookup, monkeypatch):
    """A verified no-match is also settled: Spotify simply doesn't carry the
    track. Retrying it every poll would spend a search to learn nothing."""
    calls = []

    async def fake_search(artist, title):
        calls.append((artist, title))
        return None

    monkeypatch.setattr(spotify, "search_track", fake_search)

    assert await spotify_lookup("Unknown Artist", "Materie Prima") is None
    assert await spotify_lookup("Unknown Artist", "Materie Prima") is None
    assert len(calls) == 1


async def test_spotify_lookup_does_not_cache_a_transient_failure(spotify_lookup, monkeypatch):
    """This cache has no TTL, so caching a 429 blanked that track's cover for
    the life of the process. Flipping quickly through stations bursts enough
    searches to trip Spotify's rate limit, which is exactly when a run of
    tracks would otherwise lose their art permanently."""
    calls = []

    async def flaky_search(artist, title):
        calls.append((artist, title))
        if len(calls) == 1:
            raise httpx.HTTPStatusError(
                "429", request=httpx.Request("GET", "https://api.spotify.com"),
                response=httpx.Response(429))
        return {"cover_url": "https://img/c.jpg", "spotify_url": "https://sp/1"}

    monkeypatch.setattr(spotify, "search_track", flaky_search)

    assert await spotify_lookup("Anyma", "Eternity") is None
    assert await spotify_lookup("Anyma", "Eternity") == {
        "cover_url": "https://img/c.jpg", "spotify_url": "https://sp/1"}
    assert len(calls) == 2


async def test_spotify_lookup_caches_missing_credentials(spotify_lookup, monkeypatch):
    """Unlike a rate limit, this won't resolve mid-run — credentials come from
    the environment, so an unconfigured install shouldn't retry per track."""
    calls = []

    async def unconfigured(artist, title):
        calls.append((artist, title))
        raise spotify.SpotifyNotConfigured("no credentials")

    monkeypatch.setattr(spotify, "search_track", unconfigured)

    assert await spotify_lookup("Anyma", "Eternity") is None
    assert await spotify_lookup("Anyma", "Eternity") is None
    assert len(calls) == 1


# ── POST /api/identify (the "Name this track" button) ──────────────────────────
# Replaces a link to shazam.com's homepage, where the user had to click Shazam's
# mic button and let it listen through the *device microphone* — so it heard the
# room, not the stream. This runs the recognition the server already does.

def _mock_recognize(monkeypatch, result, calls=None):
    async def fake(url):
        if calls is not None:
            calls["n"] += 1
            calls["url"] = url
        return result
    monkeypatch.setattr(main.shazam_fallback, "recognize_stream", fake)


async def test_identify_rejects_unknown_station(client):
    """Same SSRF reasoning as /api/now-playing — a name, never a URL."""
    r = await client.post("/api/identify", params={"station": "Totally Made Up"})
    assert r.status_code == 404


async def test_identify_returns_the_match(client, monkeypatch):
    _mock_recognize(monkeypatch, {"artist": "Anyma", "title": "Eternity",
                                  "cover_url": "https://img/c.jpg",
                                  "shazam_url": "https://www.shazam.com/track/123"})
    body = (await client.post("/api/identify", params={"station": "Test FM"})).json()
    assert body["match"]["artist"] == "Anyma"
    assert body["match"]["title"] == "Eternity"
    # The deep link is the point: the old button could only reach shazam.com's
    # front page, never the identified track.
    assert body["match"]["shazam_url"] == "https://www.shazam.com/track/123"


async def test_identify_bypasses_the_negative_cache(client, monkeypatch):
    """The whole reason this endpoint exists rather than reusing
    _shazam_fallback_cached.

    The automatic path caches *misses* for SHAZAM_CACHE_TTL, and the user
    presses this button precisely because the automatic path came back empty.
    Replaying the cached miss would make the button look broken.
    """
    main._shazam_cache["Test FM"] = (time.monotonic(), None)   # a fresh cached miss
    calls = {"n": 0}
    _mock_recognize(monkeypatch, {"artist": "A", "title": "B", "cover_url": None,
                                  "shazam_url": None}, calls)

    body = (await client.post("/api/identify", params={"station": "Test FM"})).json()

    assert calls["n"] == 1          # actually re-listened
    assert body["match"]["title"] == "B"


async def test_identify_primes_the_cache_for_the_next_poll(client, monkeypatch):
    """On success the result goes into _shazam_cache, so the next
    /api/now-playing picks it up through the normal path and persists it —
    rather than this endpoint carrying a second copy of the persistence logic."""
    _mock_recognize(monkeypatch, {"artist": "Anyma", "title": "Eternity",
                                  "cover_url": None, "shazam_url": None})

    await client.post("/api/identify", params={"station": "Test FM"})

    cached = main._shazam_cache.get("Test FM")
    assert cached is not None and cached[1]["title"] == "Eternity"


async def test_identify_no_match_is_200_not_an_error(client, monkeypatch):
    """A miss is a normal outcome — speech radio, a DJ talking over the intro,
    a track Shazam doesn't hold. The frontend needs to say "no match", not
    "request failed"."""
    _mock_recognize(monkeypatch, None)
    r = await client.post("/api/identify", params={"station": "Test FM"})
    assert r.status_code == 200
    assert r.json() == {"match": None}


async def test_identify_blank_title_counts_as_no_match(client, monkeypatch):
    _mock_recognize(monkeypatch, {"artist": "A", "title": "", "cover_url": None})
    body = (await client.post("/api/identify", params={"station": "Test FM"})).json()
    assert body == {"match": None}


async def test_identify_does_not_cache_a_miss(client, monkeypatch):
    """A no-match must not poison the cache — otherwise pressing the button
    would suppress the automatic fallback for the next SHAZAM_CACHE_TTL."""
    _mock_recognize(monkeypatch, None)
    await client.post("/api/identify", params={"station": "Test FM"})
    assert "Test FM" not in main._shazam_cache


async def test_identify_rejects_a_concurrent_request_for_the_same_station(client, monkeypatch):
    """A recognition is a real ~10-15s capture. Without the guard, tapping the
    button repeatedly stacks concurrent captures against the same stream."""
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(url):
        started.set()
        await release.wait()
        return {"artist": "A", "title": "B", "cover_url": None, "shazam_url": None}

    monkeypatch.setattr(main.shazam_fallback, "recognize_stream", slow)

    first = asyncio.create_task(client.post("/api/identify", params={"station": "Test FM"}))
    await started.wait()
    second = await client.post("/api/identify", params={"station": "Test FM"})
    release.set()

    assert second.status_code == 429
    assert (await first).status_code == 200


async def test_identify_allows_a_different_station_concurrently(client, monkeypatch):
    """The guard is per station, not global — two stations can be identified at
    once."""
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(url):
        started.set()
        await release.wait()
        return {"artist": "A", "title": "B", "cover_url": None, "shazam_url": None}

    monkeypatch.setattr(main.shazam_fallback, "recognize_stream", slow)

    first = asyncio.create_task(client.post("/api/identify", params={"station": "Station A"}))
    await started.wait()
    release.set()
    second = await client.post("/api/identify", params={"station": "Station B"})

    assert second.status_code == 200
    assert (await first).status_code == 200


async def test_identify_releases_the_guard_when_recognition_raises(client, monkeypatch):
    """recognize_stream is documented never to raise, but if it ever did, a
    leaked flag would make that station permanently unidentifiable."""
    async def boom(url):
        raise RuntimeError("vibra exploded")

    monkeypatch.setattr(main.shazam_fallback, "recognize_stream", boom)

    with pytest.raises(RuntimeError):
        await client.post("/api/identify", params={"station": "Test FM"})

    assert "Test FM" not in main._identify_in_flight


async def test_identify_works_for_hls_stations(client, monkeypatch):
    """HLS stations have no broadcaster metadata at all, so the manual button
    matters most there."""
    calls = {"n": 0}
    _mock_recognize(monkeypatch, {"artist": "A", "title": "B", "cover_url": None,
                                  "shazam_url": None}, calls)

    body = (await client.post("/api/identify", params={"station": "HLS FM"})).json()

    assert body["match"]["title"] == "B"
    assert calls["url"].endswith(".m3u8")


# ── Stale current-track expiry ─────────────────────────────────────────────────
# state["current"] used to be written and never cleared, so the first track a
# station ever matched stayed on screen indefinitely — a Shazam-only station
# like Radio Panama could sit on one stale, possibly wrong, guess for hours.

async def _poll(client, station="Test FM"):
    return (await client.get("/api/now-playing", params={"station": station})).json()


def _freeze(monkeypatch, at):
    monkeypatch.setattr(main.time, "monotonic", lambda: at)


async def test_current_track_expires_when_nothing_confirms_it(client, monkeypatch):
    _mock_icy(monkeypatch, artist="Anyma", title="Eternity")
    _mock_listeners(monkeypatch, None)
    assert (await _poll(client))["current"]["title"] == "Eternity"

    # The station goes quiet and more than the TTL passes.
    _mock_icy(monkeypatch)
    _freeze(monkeypatch, time.monotonic() + main.CURRENT_TRACK_TTL + 1)

    assert (await _poll(client))["current"] == {}


async def test_current_track_survives_a_brief_gap(client, monkeypatch):
    """A couple of failed recognitions mid-track — a DJ talking over an intro,
    a bad transition — must not blank a correct answer."""
    _mock_icy(monkeypatch, artist="Anyma", title="Eternity")
    _mock_listeners(monkeypatch, None)
    await _poll(client)

    _mock_icy(monkeypatch)
    _freeze(monkeypatch, time.monotonic() + main.CURRENT_TRACK_TTL - 10)

    assert (await _poll(client))["current"]["title"] == "Eternity"


async def test_a_confirming_poll_refreshes_the_expiry(client, monkeypatch):
    """Why confirmed_at updates on every poll that yields a title, not only on
    a *change*: a working ICY station repeats its StreamTitle on every read, so
    a long track must keep being renewed rather than ageing out mid-play."""
    _mock_icy(monkeypatch, artist="Anyma", title="Eternity")
    _mock_listeners(monkeypatch, None)
    t0 = time.monotonic()
    await _poll(client)

    # Nearly the whole TTL passes, then the same track is reported again.
    _freeze(monkeypatch, t0 + main.CURRENT_TRACK_TTL - 5)
    await _poll(client)

    # Another near-TTL passes with silence. Without the refresh above, the
    # total elapsed (~2x TTL) would have expired it.
    _mock_icy(monkeypatch)
    _freeze(monkeypatch, t0 + 2 * (main.CURRENT_TRACK_TTL - 5))

    assert (await _poll(client))["current"]["title"] == "Eternity"


async def test_expired_track_is_moved_to_history(client, monkeypatch):
    """It did play — same as when a new track displaces it."""
    _mock_icy(monkeypatch, artist="Anyma", title="Eternity")
    _mock_listeners(monkeypatch, None)
    await _poll(client)

    _mock_icy(monkeypatch)
    _freeze(monkeypatch, time.monotonic() + main.CURRENT_TRACK_TTL + 1)
    body = await _poll(client)

    assert body["current"] == {}
    assert [h["title"] for h in body["history"]] == ["Eternity"]


async def test_expiry_does_not_fire_when_there_is_no_current_track(client, monkeypatch):
    """A station that has never matched anything must not push an empty dict
    into history on every poll."""
    _mock_icy(monkeypatch)
    _mock_listeners(monkeypatch, None)
    _freeze(monkeypatch, time.monotonic() + main.CURRENT_TRACK_TTL * 10)

    body = await _poll(client)
    assert body["current"] == {}
    assert body["history"] == []


async def test_a_working_icy_station_never_expires(client, monkeypatch):
    """The safety property that makes a blanket TTL acceptable: a healthy
    station reports its title on every read, so it re-confirms continuously.
    Verified against the real streams — Antenne Bayern and Milano Lounge both
    return the same title on three consecutive uncached reads."""
    _mock_icy(monkeypatch, artist="Anyma", title="Eternity")
    _mock_listeners(monkeypatch, None)
    t = time.monotonic()
    for _ in range(6):
        t += main.CURRENT_TRACK_TTL - 1
        _freeze(monkeypatch, t)
        body = await _poll(client)

    assert body["current"]["title"] == "Eternity"


# ── PostHog wiring ─────────────────────────────────────────────────────────────
# Every PostHog call sits behind "is a client configured?", and the suite never
# configures one, so without these the analytics paths would only ever run in
# production.

# posthog-js generates UUIDv7 IDs for anonymous visitors and sessions: the only shape the server accepts.
VISITOR_ID = "019b1a2c-3d4e-7f80-9a1b-2c3d4e5f6a7b"
SESSION_ID = "019b1a2c-3d4e-7f80-8a1b-2c3d4e5f6a7c"


class _FakePostHog:
    def __init__(self):
        self.events = []
        self.exceptions = []
        self.flushed = False
        self.shut_down = False

    def capture(self, event, **kwargs):
        # Keep every keyword (distinct_id, options, disable_geoip...): the tests pin how events are attributed.
        self.events.append((event, kwargs))

    def capture_exception(self, exc):
        self.exceptions.append(exc)

    def flush(self):
        self.flushed = True

    def shutdown(self):
        self.shut_down = True


async def test_lifespan_starts_and_stops_posthog(monkeypatch, test_engine):
    from types import SimpleNamespace

    fake = _FakePostHog()
    logs_shut_down = []
    monkeypatch.setattr(main, "initialize_posthog", lambda: fake)
    monkeypatch.setattr(main, "initialize_posthog_logs", lambda: True)
    monkeypatch.setattr(main, "shutdown_posthog_logs", lambda: logs_shut_down.append(True))
    # The startup guards are covered by test_migration_guard.py; here they'd
    # only touch the dev database, so point the lifespan at the test engine.
    monkeypatch.setattr(main, "engine", test_engine)
    async def noop():
        pass
    for guard in ("_ensure_station_column", "_drop_rating_column",
                  "_ensure_indexes", "_purge_ident_rows"):
        monkeypatch.setattr(main, guard, noop)

    app = SimpleNamespace(state=SimpleNamespace())
    async with main.lifespan(app):
        assert app.state.posthog_client is fake
        assert app.state.posthog_logs_enabled is True

    # Shutdown flushes before closing, so events from the last requests ship.
    assert fake.flushed and fake.shut_down
    assert logs_shut_down == [True]


async def test_identify_reports_the_request_to_posthog(client, monkeypatch):
    fake = _FakePostHog()
    monkeypatch.setattr(main.app.state, "posthog_client", fake, raising=False)
    _mock_recognize(monkeypatch, None)

    await client.post("/api/identify", params={"station": "Test FM"})

    # No visitor headers (posthog-js blocked or not loaded): today's personless event, unchanged.
    assert fake.events == [("track_identification_requested", {
        "distinct_id": None,
        "properties": {"station": "Test FM"},
        "options": {"process_person_profile": False},
        "disable_geoip": True,
    })]


async def test_identify_links_the_event_to_the_browser_visitor(client, monkeypatch):
    fake = _FakePostHog()
    monkeypatch.setattr(main.app.state, "posthog_client", fake, raising=False)
    _mock_recognize(monkeypatch, None)

    await client.post("/api/identify", params={"station": "Test FM"},
                      headers={"X-POSTHOG-DISTINCT-ID": VISITOR_ID, "X-POSTHOG-SESSION-ID": SESSION_ID})

    [(event, kwargs)] = fake.events
    assert kwargs["distinct_id"] == VISITOR_ID
    assert kwargs["properties"] == {"station": "Test FM", "$session_id": SESSION_ID}
    # Still personless: linking to a visit must not create a person profile for an anonymous listener.
    assert kwargs["options"] == {"process_person_profile": False}


async def test_spotify_save_reports_the_save_to_posthog(client, monkeypatch, db_session):
    fake = _FakePostHog()
    monkeypatch.setattr(main.app.state, "posthog_client", fake, raising=False)
    await _seed_session(db_session)
    _fake_save(monkeypatch)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.post("/api/spotify/save", json={"artist": "A", "title": "B"})

    assert r.status_code == 200
    assert [e for e, _ in fake.events] == ["spotify_track_saved"]
    # No session header: the only property is the save target (never a playlist name or id).
    assert fake.events[0][1]["properties"] == {"target": "library"}


async def test_spotify_playlist_save_reports_target_playlist_to_posthog(client, monkeypatch, db_session):
    fake = _FakePostHog()
    monkeypatch.setattr(main.app.state, "posthog_client", fake, raising=False)
    await _seed_session(db_session)
    _fake_save(monkeypatch)
    client.cookies.set("spotify_session", "sess-1")

    await client.post("/api/spotify/save", json={"artist": "A", "title": "B", "playlist_id": PL_ID})

    assert fake.events[0][1]["properties"] == {"target": "playlist"}


async def test_spotify_save_links_the_event_to_the_browser_visitor(client, monkeypatch, db_session):
    fake = _FakePostHog()
    monkeypatch.setattr(main.app.state, "posthog_client", fake, raising=False)
    await _seed_session(db_session)
    _fake_save(monkeypatch)
    client.cookies.set("spotify_session", "sess-1")

    await client.post("/api/spotify/save", json={"artist": "A", "title": "B"},
                      headers={"X-POSTHOG-DISTINCT-ID": VISITOR_ID, "X-POSTHOG-SESSION-ID": SESSION_ID})

    [(event, kwargs)] = fake.events
    assert kwargs["distinct_id"] == VISITOR_ID
    assert kwargs["properties"] == {"target": "library", "$session_id": SESSION_ID}


# ── Return-usage: visitor_session_seen (KAN-10) ────────────────────────────────

def _hash(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def _install_fake_posthog(monkeypatch) -> _FakePostHog:
    fake = _FakePostHog()
    monkeypatch.setattr(main.app.state, "posthog_client", fake, raising=False)
    return fake


def test_first_sighting_today_throttles_per_day_and_prunes():
    day1, day2 = date(2026, 1, 1), date(2026, 1, 2)
    assert main._first_sighting_today("k", day1)
    assert not main._first_sighting_today("k", day1)
    assert main._first_sighting_today("k", day2)
    # The day-1 entry was pruned on the day-2 write.
    assert main._visitor_seen == {"k": day2}


async def test_spotify_me_reports_a_signed_in_visitor_to_posthog(client, monkeypatch, db_session):
    fake = _install_fake_posthog(monkeypatch)
    await _seed_session(db_session)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.get("/api/spotify/me")

    assert r.json()["connected"] is True  # only the flag; KAN-13 adds scopes_current
    [(event, kwargs)] = fake.events
    assert event == "visitor_session_seen"
    assert kwargs["distinct_id"] == _hash("sess-1")
    assert kwargs["properties"] == {"visitor_key": _hash("sess-1")}
    assert kwargs["options"] == {"process_person_profile": False}
    assert kwargs["disable_geoip"] is True
    assert "sess-1" not in repr(fake.events)


async def test_spotify_me_does_not_report_anonymous_visitors(client, monkeypatch):
    fake = _install_fake_posthog(monkeypatch)

    r = await client.get("/api/spotify/me")

    assert r.json()["connected"] is False  # only the flag; KAN-13 adds scopes_current
    assert fake.events == []


async def test_spotify_me_does_not_report_an_unknown_session(client, monkeypatch):
    fake = _install_fake_posthog(monkeypatch)
    client.cookies.set("spotify_session", "nope")

    await client.get("/api/spotify/me")

    assert fake.events == []
    assert _hash("nope") not in main._visitor_seen


async def test_spotify_me_reports_each_session_once_per_day(client, monkeypatch, db_session):
    fake = _install_fake_posthog(monkeypatch)
    await _seed_session(db_session)
    client.cookies.set("spotify_session", "sess-1")

    for _ in range(3):
        await client.get("/api/spotify/me")

    assert len(fake.events) == 1


async def test_spotify_me_reports_again_on_a_new_day(client, monkeypatch, db_session):
    fake = _install_fake_posthog(monkeypatch)
    await _seed_session(db_session)
    client.cookies.set("spotify_session", "sess-1")

    monkeypatch.setattr(main, "_utcnow_naive", lambda: datetime(2026, 1, 1, 12))
    await client.get("/api/spotify/me")
    monkeypatch.setattr(main, "_utcnow_naive", lambda: datetime(2026, 1, 2, 12))
    await client.get("/api/spotify/me")

    assert len(fake.events) == 2
    assert fake.events[0][1]["distinct_id"] == fake.events[1][1]["distinct_id"]


async def test_spotify_me_counts_two_sessions_separately(client, monkeypatch, db_session):
    fake = _install_fake_posthog(monkeypatch)
    await _seed_session(db_session, sid="sess-1")
    await _seed_session(db_session, sid="sess-2")

    for sid in ("sess-1", "sess-2"):
        client.cookies.set("spotify_session", sid)
        await client.get("/api/spotify/me")

    assert len(fake.events) == 2
    assert fake.events[0][1]["distinct_id"] != fake.events[1][1]["distinct_id"]


async def test_spotify_me_without_posthog_still_answers(client, monkeypatch, db_session):
    monkeypatch.setattr(main.app.state, "posthog_client", None, raising=False)
    await _seed_session(db_session)
    client.cookies.set("spotify_session", "sess-1")

    r = await client.get("/api/spotify/me")

    assert r.status_code == 200
    assert r.json()["connected"] is True  # only the flag; KAN-13 adds scopes_current


async def test_spotify_me_keeps_the_browser_session_link(client, monkeypatch, db_session):
    fake = _install_fake_posthog(monkeypatch)
    await _seed_session(db_session)
    client.cookies.set("spotify_session", "sess-1")

    await client.get("/api/spotify/me",
                     headers={"X-POSTHOG-DISTINCT-ID": VISITOR_ID, "X-POSTHOG-SESSION-ID": SESSION_ID})

    [(event, kwargs)] = fake.events
    # The server-derived key wins over the browser id; the session link is kept.
    assert kwargs["distinct_id"] == _hash("sess-1")
    assert kwargs["properties"]["$session_id"] == SESSION_ID


# b"caf\xe9" as raw bytes: httpx won't encode a non-ASCII str, and a real client's bytes reach Starlette as latin-1.
@pytest.mark.parametrize("value", [
    "", "x" * 201, "a\tb", b"caf\xe9",
    "d1",                                          # printable but not a UUID
    VISITOR_ID.replace("-", ""),                   # UUID without hyphens: not the shape posthog-js sends
    "{" + VISITOR_ID + "}",                        # braced form uuid.UUID() would accept
    VISITOR_ID + "x",                              # a UUID with trailing junk
])
async def test_forged_visitor_header_falls_back_to_a_personless_event(client, monkeypatch, value):
    # The header is client-controlled: an empty, oversized, control-char or non-ASCII value is dropped, never stored.
    fake = _FakePostHog()
    monkeypatch.setattr(main.app.state, "posthog_client", fake, raising=False)
    _mock_recognize(monkeypatch, None)

    await client.post("/api/identify", params={"station": "Test FM"},
                      headers={"X-POSTHOG-DISTINCT-ID": value})

    assert fake.events[0][1]["distinct_id"] is None


async def test_unhandled_exception_is_sent_to_posthog_then_reraised():
    """Reporting must not swallow the error: re-raising is what still gets the
    caller FastAPI's normal 500."""
    from types import SimpleNamespace

    fake = _FakePostHog()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(posthog_client=fake)))
    boom = RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await main.capture_unhandled_exception(request, boom)

    assert fake.exceptions == [boom]


# ── /api/analytics-config ──────────────────────────────────────────────────────

@pytest.mark.parametrize("token,host", [(None, "https://eu.i.posthog.com"), ("phc_test", None), (None, None)])
async def test_analytics_config_is_null_without_full_posthog_settings(client, monkeypatch, token, host):
    # Either half missing must mean "no browser analytics", never a half-built init.
    monkeypatch.setattr(main, "get_posthog_settings",
                        lambda: PostHogSettings(project_token=token, host=host))
    res = await client.get("/api/analytics-config")
    assert res.status_code == 200
    assert res.json() == {"posthog": None}


async def test_analytics_config_returns_token_and_host_when_configured(client, monkeypatch):
    monkeypatch.setattr(main, "get_posthog_settings",
                        lambda: PostHogSettings(project_token="phc_test", host="https://eu.i.posthog.com"))
    res = await client.get("/api/analytics-config")
    assert res.json() == {"posthog": {"token": "phc_test", "host": "https://eu.i.posthog.com"}}
