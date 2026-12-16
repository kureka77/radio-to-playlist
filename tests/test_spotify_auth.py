"""Token handling in spotify.py, against a fake accounts.spotify.com.

httpx.MockTransport answers requests in-process, so these exercise the real
request-building and response-parsing code without touching the network.
"""
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

import spotify


@pytest.fixture(autouse=True)
def _app_config(monkeypatch):
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "https://radio.test/api/spotify/callback")
    # The app-token cache is module state; reset it so tests can't leak into each other.
    monkeypatch.setattr(spotify, "_app_token", None)


def _route_to(monkeypatch, handler):
    """Make every httpx.AsyncClient spotify.py opens talk to `handler`."""
    real_client = httpx.AsyncClient
    monkeypatch.setattr(spotify.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))


def test_build_auth_url_asks_for_exactly_the_required_scopes():
    url = spotify.build_auth_url("st")
    assert url.startswith(spotify.AUTHORIZE_URL)
    query = parse_qs(urlparse(url).query)
    # Exactly the set, so no playback scope can sneak in unnoticed.
    assert set(query["scope"][0].split()) == spotify.REQUIRED_SCOPES
    assert not any("playback" in sc for sc in spotify.REQUIRED_SCOPES)
    assert query["state"] == ["st"]
    assert "redirect_uri=https%3A%2F%2Fradio.test%2Fapi%2Fspotify%2Fcallback" in url


def test_build_auth_url_needs_redirect_uri(monkeypatch):
    monkeypatch.delenv("SPOTIFY_REDIRECT_URI")
    with pytest.raises(spotify.SpotifyNotConfigured):
        spotify.build_auth_url("st")


async def test_refresh_keeps_old_refresh_token_when_spotify_does_not_rotate(monkeypatch):
    _route_to(monkeypatch, lambda req: httpx.Response(200, json={"access_token": "new", "expires_in": 3600}))
    fresh = await spotify.refresh_user_token("old-refresh")
    assert fresh == {"access_token": "new", "expires_in": 3600, "refresh_token": "old-refresh"}


async def test_refresh_rejected_token_raises_auth_revoked(monkeypatch):
    _route_to(monkeypatch, lambda req: httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(spotify.SpotifyAuthRevoked):
        await spotify.refresh_user_token("revoked")


async def test_search_uses_one_cached_app_token(monkeypatch):
    """Cover-art search runs on every new ICY track, so the Client Credentials
    token must be fetched once and reused, not requested per search."""
    token_calls = []

    def handler(req):
        if req.url.path == "/api/token":
            token_calls.append(req.content.decode())
            return httpx.Response(200, json={"access_token": "app", "expires_in": 3600})
        assert req.headers["authorization"] == "Bearer app"
        return httpx.Response(200, json={"tracks": {"items": []}})

    _route_to(monkeypatch, handler)
    await spotify.search_track("Artist", "Title")
    await spotify.search_track("Artist", "Title")

    assert token_calls == ["grant_type=client_credentials"]


# ── KAN-13: scopes, playlists, library check ────────────────────────────────────

PL = "p" * 22


def test_has_required_scopes():
    full = spotify.SCOPE
    assert spotify.has_required_scopes(None) is False
    assert spotify.has_required_scopes("user-library-modify") is False
    assert spotify.has_required_scopes(" ".join(reversed(full.split()))) is True
    assert spotify.has_required_scopes(full + " extra-scope") is True


async def test_exchange_code_returns_the_granted_scope(monkeypatch):
    _route_to(monkeypatch, lambda req: httpx.Response(200, json={
        "access_token": "a", "refresh_token": "r", "expires_in": 3600, "scope": "x y"}))
    assert (await spotify.exchange_code("c"))["scope"] == "x y"


async def test_exchange_code_tolerates_a_missing_scope(monkeypatch):
    _route_to(monkeypatch, lambda req: httpx.Response(200, json={
        "access_token": "a", "refresh_token": "r", "expires_in": 3600}))
    assert (await spotify.exchange_code("c"))["scope"] == ""


async def test_list_playlists_keeps_owned_and_collaborative_only(monkeypatch):
    seen = {}

    def handler(req):
        if req.url.path == "/v1/me":
            return httpx.Response(200, json={"id": "me"})
        seen["limit"] = req.url.params["limit"]
        seen["path"] = req.url.path
        return httpx.Response(200, json={"items": [
            {"id": "1", "name": "Mine", "owner": {"id": "me"}},
            {"id": "2", "name": "Followed", "owner": {"id": "other"}},
            None,
            {"id": "3", "name": "Shared", "owner": {"id": "other"}, "collaborative": True},
        ]})
    _route_to(monkeypatch, handler)

    result = await spotify.list_playlists("tok")

    assert result == [{"id": "1", "name": "Mine"}, {"id": "3", "name": "Shared"}]
    assert seen == {"limit": "50", "path": "/v1/me/playlists"}


async def test_create_playlist_posts_a_private_playlist(monkeypatch):
    seen = {}

    def handler(req):
        seen["method"], seen["path"] = req.method, req.url.path
        seen["body"] = json.loads(req.content)
        return httpx.Response(201, json={"id": "new", "name": "Finds", "extra": 1})
    _route_to(monkeypatch, handler)

    assert await spotify.create_playlist("tok", "Finds") == {"id": "new", "name": "Finds"}
    assert (seen["method"], seen["path"]) == ("POST", "/v1/me/playlists")
    assert seen["body"]["public"] is False and seen["body"]["name"] == "Finds"


def _search_then(seen):
    """Handler: search returns one matching track; anything else is recorded."""
    def handler(req):
        if req.url.path == "/v1/search":
            return httpx.Response(200, json={"tracks": {"items": [{
                "id": "t" * 22, "name": "Song", "artists": [{"name": "Artist"}],
                "external_urls": {"spotify": "https://open.spotify.com/track/" + "t" * 22},
                "album": {"images": []},
            }]}})
        seen["method"], seen["path"] = req.method, req.url.path
        seen["content"] = req.content
        return httpx.Response(201, json={"snapshot_id": "s"})
    return handler


async def test_save_to_playlist_posts_uris_to_items(monkeypatch):
    seen = {}
    _route_to(monkeypatch, _search_then(seen))

    await spotify.save_current_track("tok", "Artist", "Song", playlist_id=PL)

    assert (seen["method"], seen["path"]) == ("POST", f"/v1/playlists/{PL}/items")
    assert json.loads(seen["content"]) == {"uris": ["spotify:track:" + "t" * 22]}


async def test_save_without_playlist_still_puts_to_library(monkeypatch):
    seen = {}
    _route_to(monkeypatch, _search_then(seen))
    await spotify.save_current_track("tok", "Artist", "Song")
    assert (seen["method"], seen["path"]) == ("PUT", "/v1/me/library")


@pytest.mark.parametrize("bad_id", [
    "../me",
    "A" * 22 + "\n",  # `re.match` with `$` accepts a trailing newline; fullmatch must not
])
async def test_save_rejects_a_bad_playlist_id_before_any_request(monkeypatch, bad_id: str):
    _route_to(monkeypatch, lambda req: pytest.fail("no request should be made"))
    with pytest.raises(ValueError):
        await spotify.save_current_track("tok", "A", "B", playlist_id=bad_id)


@pytest.mark.parametrize("flag", [True, False])
async def test_is_in_library(monkeypatch, flag):
    seen = {}

    def handler(req):
        seen["path"], seen["uris"] = req.url.path, req.url.params["uris"]
        return httpx.Response(200, json=[flag])
    _route_to(monkeypatch, handler)

    assert await spotify.is_in_library("tok", "t" * 22) is flag
    assert seen == {"path": "/v1/me/library/contains", "uris": "spotify:track:" + "t" * 22}


def test_track_id_from_url():
    tid = "t" * 22
    assert spotify.track_id_from_url(f"https://open.spotify.com/track/{tid}") == tid
    assert spotify.track_id_from_url(None) is None
    assert spotify.track_id_from_url(f"https://evil.example/track/{tid}") is None
    assert spotify.track_id_from_url(f"https://open.spotify.com/album/{tid}") is None
