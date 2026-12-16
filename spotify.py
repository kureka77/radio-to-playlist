"""Spotify integration — cover-art search, plus saving a track to the
*visitor's own* Liked Songs or one of their playlists, and checking whether it
is already in their library.

Two OAuth grants against one Spotify app, because the two jobs need different
identities:

- **Search** (cover art for every ICY track) acts as the app itself, via the
  Client Credentials grant. No user, no login, no refresh token to keep alive.
- **Save / playlists / library check** act as a signed-in visitor, via the
  Authorization Code grant. The
  visitor's tokens live server-side in the spotify_sessions table; the browser
  only ever holds a random session id (see main.py's /api/spotify/* routes).

Used one app, not two: a Development Mode app allows at most 5 signed-in
users, allowlisted by hand in the Spotify dashboard, and a second app would
mean a second allowlist to keep in step for no gain.

Written async on httpx to fit FastAPI's request path — a blocking call here
would stall the event loop for the whole Spotify round trip.
"""
import base64
import os
import re
import time
from urllib.parse import urlencode

import config  # noqa: F401 — import for its side effect: loads .env

import httpx

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL     = "https://accounts.spotify.com/api/token"
SEARCH_URL    = "https://api.spotify.com/v1/search"
# Feb 2026 API migration: PUT /me/tracks (ids=) was deprecated in favor of a
# generic library endpoint taking full Spotify URIs; /playlists/{id}/tracks became
# /playlists/{id}/items and /me/tracks/contains became /me/library/contains. Worth
# knowing if you hit this yourself — the old endpoints fail with a bare 403 and no
# deprecation notice, so it reads like a scope problem rather than a moved endpoint.
SAVE_URL             = "https://api.spotify.com/v1/me/library"
ME_URL               = "https://api.spotify.com/v1/me"
PLAYLISTS_URL        = "https://api.spotify.com/v1/me/playlists"  # GET lists, POST creates
PLAYLIST_ITEMS_URL   = "https://api.spotify.com/v1/playlists/{playlist_id}/items"
LIBRARY_CONTAINS_URL = "https://api.spotify.com/v1/me/library/contains"
# What a visitor is asked to grant: save to the library, check the library, list
# their playlists and add to / create playlists. The consent screen still promises
# exactly what the app does. playlist-modify-public is needed because a visitor
# can pick one of their *public* playlists as the save target.
SCOPE         = ("user-library-modify user-library-read playlist-read-private "
                 "playlist-modify-private playlist-modify-public")
# Set form of SCOPE, so a stored grant can be compared with a subset test.
REQUIRED_SCOPES: frozenset[str] = frozenset(SCOPE.split())
# Spotify ids are 22-char base62. Routes use this to stop a crafted id from
# rewriting the API path (e.g. "../me/...") once it is formatted into a URL.
PLAYLIST_ID_RE = re.compile(r"[A-Za-z0-9]{22}")  # use with fullmatch: `$` would accept a trailing "\n"
TRACK_URL_RE   = re.compile(r"^https://open\.spotify\.com/track/([A-Za-z0-9]{22})")


def has_required_scopes(granted: str | None) -> bool:
    """True when a stored scope string covers every scope the app now needs.
    None (rows from before KAN-13 never recorded it) counts as stale."""
    return granted is not None and REQUIRED_SCOPES <= set(granted.split())


class SpotifyNotConfigured(Exception):
    """SPOTIFY_CLIENT_ID / SECRET (or REDIRECT_URI, for sign-in) missing."""


class SpotifyNoMatch(Exception):
    """Spotify's search returned nothing for this artist/title."""


class SpotifyAuthRevoked(Exception):
    """Spotify rejected a visitor's refresh token: they revoked the app's
    access, or the token was otherwise invalidated. Only a fresh sign-in fixes it."""


def _app_creds() -> tuple[str, str]:
    client_id     = os.getenv("SPOTIFY_CLIENT_ID")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
    if not (client_id and client_secret):
        raise SpotifyNotConfigured("SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET missing from .env")
    return client_id, client_secret


def redirect_uri() -> str:
    """Where Spotify sends the visitor back to. Must match, character for
    character, a redirect URI registered on the app in the Spotify dashboard."""
    uri = os.getenv("SPOTIFY_REDIRECT_URI")
    if not uri:
        raise SpotifyNotConfigured("SPOTIFY_REDIRECT_URI missing from .env")
    return uri


def _basic_auth() -> dict:
    # Spotify's token endpoint authenticates the *app* with HTTP Basic on every
    # grant type; the grant-specific fields go in the form body.
    client_id, client_secret = _app_creds()
    encoded = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    return {"Authorization": f"Basic {encoded}"}


# App token cache: (access_token, monotonic expiry). Client Credentials tokens
# last an hour; without this every cover-art lookup would cost an extra round
# trip to accounts.spotify.com first.
_app_token: tuple[str, float] | None = None


async def _get_app_token(client: httpx.AsyncClient) -> str:
    global _app_token
    # 60s margin so a token can't expire between this check and its use.
    if _app_token and _app_token[1] - 60 > time.monotonic():
        return _app_token[0]
    resp = await client.post(TOKEN_URL, data={"grant_type": "client_credentials"}, headers=_basic_auth())
    resp.raise_for_status()
    body = resp.json()
    _app_token = (body["access_token"], time.monotonic() + body["expires_in"])
    return _app_token[0]


# ── Visitor sign-in (Authorization Code grant) ──────────────────────────────────

def build_auth_url(state: str) -> str:
    """Spotify consent-screen URL. `state` is a random value the caller also
    stores in a short-lived cookie; the callback compares the two, which stops
    another site from completing a sign-in into *its* account on your browser."""
    client_id, _ = _app_creds()
    return f"{AUTHORIZE_URL}?" + urlencode({
        "client_id":     client_id,
        "response_type": "code",
        "redirect_uri":  redirect_uri(),
        "scope":         SCOPE,
        "state":         state,
    })


async def exchange_code(code: str) -> dict:
    """Trade the one-time code from the callback for the visitor's tokens.

    Returns {"access_token", "refresh_token", "expires_in", "scope"}; scope is
    the space-separated string Spotify actually granted. Raises
    httpx.HTTPStatusError if Spotify rejects the code (expired, reused, or a
    redirect_uri that doesn't match the one used to get it).
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            TOKEN_URL,
            # redirect_uri is sent again only so Spotify can check it matches
            # the authorize request; nobody is redirected by this call.
            data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri()},
            headers=_basic_auth(),
        )
        resp.raise_for_status()
        body = resp.json()
        tokens = {k: body[k] for k in ("access_token", "refresh_token", "expires_in")}
        # .get, not []: a missing scope must not break sign-in; it just reads as
        # stale and the visitor can reconnect.
        tokens["scope"] = body.get("scope", "")
        return tokens


async def refresh_user_token(refresh_token: str) -> dict:
    """New access token for a signed-in visitor.

    Returns {"access_token", "expires_in", "refresh_token"}. Spotify *may*
    rotate the refresh token; when it doesn't, the old one stays valid and is
    returned unchanged so the caller can always store what comes back.
    Raises SpotifyAuthRevoked on a 400 (invalid_grant): retrying can't fix it.
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            TOKEN_URL,
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            headers=_basic_auth(),
        )
        if resp.status_code == 400:
            raise SpotifyAuthRevoked("Spotify rejected the refresh token")
        resp.raise_for_status()
        body = resp.json()
        return {
            "access_token":  body["access_token"],
            "expires_in":    body["expires_in"],
            "refresh_token": body.get("refresh_token", refresh_token),
        }


# ── Matching ICY metadata to a Spotify track ────────────────────────────────────
# Broadcaster metadata is not a search query. It arrives ALL CAPS, uses "x" /
# "FEAT." / "&" as artist separators, and carries version suffixes the release
# may not use ("(Extended Mix)", "[Club Mix]", "(Radio Edit)"). Spotify's
# free-text search never says "no" to a loose query — it ranks *something* — so
# taking items[0] blind returned confidently wrong art. Measured against real
# station output: 6 of 8 matched results were a different song entirely
# (SUGARDADDY "Don't Look Any Further" -> Nelly "Batter Up"), and one was a
# karaoke backing version. The wrong cover was the visible half; the wrong
# spotify_url was persisted on the row, which outlives it.
# Both take request-body input from /api/spotify/save (any signed-in visitor), so
# they must stay linear: excluding the opening brackets from the inner class,
# and taking one leading whitespace char rather than \s+ (callers strip the
# pieces), stops a long "((((" or "a     b" from backtracking quadratically
# (a 20k-char title took 3.7s / 12s with the earlier patterns).
_PARENTHETICAL = re.compile(r"[\(\[][^()\[\]]*[\)\]]")
_ARTIST_SEP    = re.compile(r"\s(?:x|&|vs\.?|feat\.?|ft\.?|featuring|with|and)\s+|,\s*", re.I)
_NON_WORD      = re.compile(r"[^a-z0-9]+")
# A search for a track Spotify doesn't carry often lands on a soundalike whose
# artist literally advertises itself as a stand-in. None of these ever appear in
# a broadcaster's own artist field, so their presence on only one side is a
# reliable reject.
_IMPOSTOR = ("karaoke", "tribute", "made popular by", "backing track",
             "backing version", "originally performed", "in the style of")


def _norm(text: str) -> str:
    """Lowercase, punctuation-flattened form used for all comparisons."""
    return _NON_WORD.sub(" ", text.lower()).strip()


def _core_title(title: str) -> str:
    """Title with version suffixes removed — "Night Haze (Edit)" -> "night haze".

    Both sides get this treatment, so an ICY "(Extended Mix)" can still match a
    Spotify release that spells the same version " - Extended Mix" (Spotify puts
    it after a dash, not in brackets, which is why a raw string compare fails on
    tracks that are in fact the same recording).
    """
    return _norm(_PARENTHETICAL.sub(" ", title).split(" - ")[0])


def _artist_names(artist: str) -> list[str]:
    """Split a multi-artist ICY credit into individual normalized names."""
    return [n for n in (_norm(p) for p in _ARTIST_SEP.split(artist)) if n]


def _name_match(a: str, b: str) -> bool:
    """Do two names agree, allowing either to be the longer credit?

    Compared as *whole-token runs*, not raw substrings: the station may credit
    "Adriatique" where Spotify credits "Adriatique x GENESI", or the reverse.
    A plain `in` test would also call "&ME" (normalized to "me") a match for
    "Megamen", which is the kind of near-miss this whole matcher exists to
    reject.
    """
    ta, tb = _norm(a).split(), _norm(b).split()
    if not ta or not tb:
        return False
    outer, inner = (ta, tb) if len(ta) >= len(tb) else (tb, ta)
    span = len(inner)
    return any(outer[i:i + span] == inner for i in range(len(outer) - span + 1))


def _is_match(artist: str, title: str, candidate: dict) -> bool:
    """Does this Spotify result actually correspond to what the station played?

    Requires agreement on *both* artist and title. Artist alone is too weak
    (broadcasters credit remixers inconsistently) and title alone is far too
    weak — "Show Me Love" matched a different song of the same name by a
    different artist.
    """
    cand_artists = [_norm(a["name"]) for a in candidate.get("artists", [])]
    cand_title   = candidate.get("name", "")

    joined = " ".join(cand_artists)
    if any(word in joined for word in _IMPOSTOR) and not any(
        word in artist.lower() for word in _IMPOSTOR
    ):
        return False

    wanted = _artist_names(artist)
    if not wanted or not cand_artists:
        return False
    if not any(_name_match(w, c) for w in wanted for c in cand_artists):
        return False

    return _name_match(_core_title(title), _core_title(cand_title))


def _pick(artist: str, title: str, items: list[dict]) -> dict | None:
    for track in items:
        if _is_match(artist, title, track):
            images = track.get("album", {}).get("images", [])
            return {
                "id":             track["id"],
                "matched_artist": track["artists"][0]["name"],
                "matched_title":  track["name"],
                "spotify_url":    track["external_urls"]["spotify"],
                "cover_url":      images[0]["url"] if images else None,
            }
    return None


async def _query(client: httpx.AsyncClient, headers: dict, q: str) -> list[dict]:
    resp = await client.get(
        SEARCH_URL,
        # limit 5, not 1: the top hit for a messy ICY string is often junk while
        # the right release sits a place or two below it. Verification decides,
        # so asking for more costs nothing and rescues real matches.
        params={"q": q, "type": "track", "limit": 5},
        headers=headers,
    )
    resp.raise_for_status()
    return resp.json().get("tracks", {}).get("items", [])


async def _search(client: httpx.AsyncClient, headers: dict, artist: str, title: str) -> dict | None:
    """Best verified Spotify match for an artist/title, or None.

    Two queries, strictest first. The field-filtered form (artist:"…" track:"…")
    tells Spotify which half is which, so it stops ranking on accidental word
    overlap; it is also brittle when the broadcaster's spelling differs, which
    is what the free-text retry is for. Both results go through the same
    verification, so the fallback can't smuggle in a wrong track.
    """
    names = _artist_names(artist)
    attempts = []
    if names and title:
        # Quotes are the filter's own delimiter, so a title like 'Say "Yes"'
        # would close it early and make Spotify 400 the whole request.
        primary = _ARTIST_SEP.split(artist)[0].strip().replace('"', "")
        track   = _PARENTHETICAL.sub(" ", title).strip().replace('"', "")
        attempts.append(f'artist:"{primary}" track:"{track}"')
    attempts.append(f"{artist} {title}")

    for q in attempts:
        match = _pick(artist, title, await _query(client, headers, q))
        if match:
            return match
    return None


async def search_track(artist: str, title: str) -> dict | None:
    """Search only, no save — used to fetch cover art for whatever's showing
    in the now-playing panel, regardless of whether the user has clicked
    "Add to Spotify". Returns None on no match; raises SpotifyNotConfigured
    if credentials are missing (callers treat that as "no cover art
    available", same as a no-match — see main.py)."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        app_token = await _get_app_token(client)
        return await _search(client, {"Authorization": f"Bearer {app_token}"}, artist, title)


async def save_current_track(
    access_token: str, artist: str, title: str, playlist_id: str | None = None,
) -> dict:
    """Search Spotify for artist/title and save the best match to the Liked
    Songs (default) or the playlist `playlist_id` of whoever `access_token`
    belongs to — a signed-in visitor.

    `playlist_id` should already be validated by the caller; it is re-checked
    here (ValueError) as defence in depth because it is formatted into a URL path.

    Returns {"matched_artist", "matched_title", "spotify_url", "cover_url"}.
    Raises SpotifyNoMatch (route -> 404); any other httpx error propagates as
    a raw HTTPStatusError for the route to translate (403 = not allowlisted).
    """
    if playlist_id is not None and not PLAYLIST_ID_RE.fullmatch(playlist_id):
        raise ValueError("playlist_id is not a valid Spotify id")

    async with httpx.AsyncClient(timeout=10.0) as client:
        # The visitor's token searches too: one token, no extra call for an
        # app token, and the result is the same catalogue either way.
        headers = {"Authorization": f"Bearer {access_token}"}

        match = await _search(client, headers, artist, title)
        if not match:
            raise SpotifyNoMatch(f"No Spotify match for '{artist} - {title}'")

        uri = f"spotify:track:{match['id']}"
        if playlist_id:
            # JSON body, not ?uris=: the docs recommend it and it avoids URL-encoding concerns.
            resp = await client.post(
                PLAYLIST_ITEMS_URL.format(playlist_id=playlist_id),
                json={"uris": [uri]}, headers=headers,
            )
        else:
            resp = await client.put(SAVE_URL, params={"uris": uri}, headers=headers)
        resp.raise_for_status()

        return match


async def list_playlists(access_token: str) -> list[dict]:
    """Playlists the visitor can add to, as [{"id", "name"}] in Spotify's order.

    Only owned or collaborative ones: /me/playlists also returns playlists the
    visitor merely follows, and adding to those 403s — which the save route
    would then mis-report as the allowlist error.
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        me = await client.get(ME_URL, headers=headers)
        me.raise_for_status()
        me_id = me.json()["id"]

        # One page of 50 only: Development Mode allows <=5 users, so paging is
        # not worth the complexity yet.
        resp = await client.get(PLAYLISTS_URL, params={"limit": 50}, headers=headers)
        resp.raise_for_status()
        items = resp.json().get("items", [])

    return [
        {"id": p["id"], "name": p["name"]}
        for p in items
        # Spotify can return null entries in a page; skip rather than crash.
        if p and (p["owner"]["id"] == me_id or p.get("collaborative"))
    ]


async def create_playlist(access_token: str, name: str) -> dict:
    """Create a private playlist for the visitor; returns {"id", "name"}."""
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            PLAYLISTS_URL,
            # Private by default: the app should not publish to a visitor's profile unasked.
            json={"name": name, "public": False, "description": "Saved from Afterhours Éxitos radio"},
            headers=headers,
        )
        resp.raise_for_status()
        body = resp.json()
        return {"id": body["id"], "name": body["name"]}


def track_id_from_url(url: str | None) -> str | None:
    """Spotify track id from an open.spotify.com track URL, else None."""
    if not url:
        return None
    m = TRACK_URL_RE.match(url)
    return m.group(1) if m else None


async def is_in_library(access_token: str, track_id: str) -> bool:
    """Is this track in the visitor's Liked Songs?"""
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            LIBRARY_CONTAINS_URL, params={"uris": f"spotify:track:{track_id}"}, headers=headers,
        )
        resp.raise_for_status()
        # The response is a bare JSON array of booleans, not an object.
        return bool(resp.json()[0])
