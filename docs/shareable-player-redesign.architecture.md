# Architecture: Shareable Player Redesign

Architecture decisions for [PRD: Shareable Player Redesign](shareable-player-redesign.prd.md).

## Problem & goals

Three couplings this PRD's scope created: (1) stations have no genre/mood metadata today —
`stations.json` is a flat, ungrouped list of 25 entries; (2) the existing "Add to Spotify" button
saves to **Adrian's own** Spotify library via one long-lived refresh token in `.env` — a friend
using it needs it to save to **their own** library instead, which this app has no mechanism for
yet; (3) the app only runs via `make dev` locally — there is no public URL to share. Every
decision below is judged against: can a friend open a public link, pick a station quickly by
genre, and save a track to *their own* Spotify account, while listening/browsing still works
fully for anyone who hasn't logged in.

## Approaches considered

**Genre/mood metadata** — a one-time LLM-assisted tagging pass that adds a `genres` field to
each of the 25 `stations.json` entries, reviewed by Adrian before committing. Considered and
rejected: live/runtime inference per request (adds latency + an external dependency to a value
that never changes once a station exists) and pure keyword heuristics (too blunt — misses
stations like "Pure Ibiza Radio" or "Sonica" that don't spell out genre in the name).

**Spotify save — per-visitor identity** — move from a single stored refresh token to Spotify's
Authorization Code OAuth flow per visitor, with a new session table holding each visitor's
tokens. Considered and rejected: keep the single shared token (would mean every friend's saves
land in Adrian's library, not theirs — fails the actual requirement); make Spotify login a
blanket gate before using the player at all (rejected — raises friction for the "just listening"
case covered under Non-goals' spirit of lightweight use; login should only gate the save action).

**Deploy** — a DigitalOcean Droplet running the existing `docker-compose.yml` stack (`db` +
`prod` + `nginx`) as-is, with a TLS-terminating layer added in front. Considered and rejected:
DigitalOcean App Platform (would require re-plumbing `db`/`nginx` out of compose into the
platform's managed equivalents — real rework for no benefit at this scale).

## Recommended approach

Four slices that plug into the existing system with minimal new surface:

1. **Station grouping**: a one-off script (throwaway, not shipped code) sends each station's
   name/known description to an LLM once, Adrian reviews/edits the output, and the result is
   written into `stations.json` as a new `genres: string[]` field per entry. `stations.json`
   remains the single source of truth per the existing convention
   (`.claude/references/adding-a-station.md`) — no DB involved. `/api/stations` already serves
   the file verbatim, so this needs zero backend code change. The frontend groups `STATIONS` by
   `genres` client-side when rendering `#stationsList`.

2. **Spotify — split into two separate auth concerns** (this is the one real architectural
   addition):
   - *Cover art / search* (shown to every visitor, logged in or not): moves to Spotify's
     **Client Credentials** flow — an app-level token with no user identity, replacing the
     current reliance on Adrian's personal refresh token for this read-only, non-library action.
   - *Save to Liked Songs* (per-visitor): moves to Spotify's **Authorization Code** flow.
     Clicking "Add to Spotify" without an active session redirects the visitor to Spotify's
     consent screen (scope `user-library-modify`); Spotify redirects back to a new
     `/api/spotify/callback` route with a code; the backend exchanges it for that visitor's
     access + refresh token, creates a session row, and sets an **httpOnly, Secure,
     SameSite=Lax** cookie holding only a random session id — tokens never reach the browser.
     Listening, browsing, and track info all keep working fully with no login at all; login is
     triggered only by the save action.
   - The button itself relocates from the hero into `#mainNav`'s `nav-right`, restyled for the
     nav context — the state machine (idle/saving/done/error) is unchanged, just re-homed and
     branched on "logged in?" first.

3. **Public deploy**: a DigitalOcean Droplet running Docker, the repo cloned, `make prod` run
   as-is (reuses `db` + `prod` + `nginx` unchanged), with **Caddy** added as a TLS-terminating
   reverse proxy in front (chosen over certbot: automatic cert issuance/renewal out of the box,
   one extra container traded for no ongoing renewal-cron/hook maintenance against the existing
   nginx config), bound to a domain pointed at the Droplet's IP. The Spotify OAuth redirect URI
   must point at this public domain, which means the per-visitor login flow can't be tested
   end-to-end until this piece lands — these two slices are coupled at that one point.

4. **Return-usage measurement**: once slice 2's session cookie exists, add one PostHog
   `capture()` call (pattern already established at `main.py:886`, `spotify_track_saved`) fired
   on each request that carries a valid session cookie — e.g. `visitor_session_seen` — so
   returning vs. one-time visitors show up in PostHog instead of relying on "ask your friends."
   Coupled to slice 2 landing first, since there's no per-visitor identity to key it on before
   that.

## Key decisions

- **Stack & libraries**: no new runtime dependencies for slices 1 or 3. Slice 2 needs FastAPI
  session/cookie handling, which doesn't exist anywhere in `main.py` today — likely FastAPI's
  own `Response.set_cookie` / `Request.cookies` (already available via the installed
  FastAPI/Starlette, no new package) rather than pulling in a full session middleware library,
  given the app only needs one cookie holding one opaque id.
- **Data model**: `stations.json` gains one optional field, `genres: string[]`, no schema change.
  A new `SpotifySession` table joins `PlayedTrack` in `models.py` — `id` (session id, PK),
  `access_token`, `refresh_token`, `expires_at`, `created_at`. Picked up automatically by the
  existing `Base.metadata.create_all()` call in `lifespan()` (main.py) — no new migration-guard
  function needed, unlike `_ensure_station_column`, since this is a new table, not a new column
  on an existing one.
- **Boundaries & contracts**: `/api/spotify/save` currently has, by its own docstring, "no auth
  of its own" — this changes with slice 2; the route now requires a valid session cookie and
  acts on that visitor's tokens, not a blanket refresh token. Two separate Spotify OAuth
  registrations now exist: Client Credentials (search, no redirect URI needed) and
  Authorization Code (save, redirect URI = the production domain from slice 3). Cookies are
  httpOnly/Secure/SameSite=Lax; raw Spotify tokens never leave the server. The `/api/` proxy
  boundary in nginx stays exactly as restrictive as today — no new routes opened beyond the one
  new `/api/spotify/callback`.
- **Other**: cover-art search losing its dependency on Adrian's personal refresh token means that
  token's env vars (`SPOTIFY_REFRESH_TOKEN` for the *old* single-user flow) can likely be retired
  once slice 2 ships — worth confirming nothing else still reads it.

## Missing pieces

- The one-off genre-tagging script (throwaway).
- FastAPI cookie/session handling — net-new.
- A second Spotify app registration/config for the Authorization Code flow (redirect URI,
  `user-library-modify` scope), alongside the existing Client Credentials setup for search.
- A domain name pointed at the Droplet, and **Caddy** added in front of the existing nginx
  container (currently plain HTTP, port 80 only) for TLS termination.
- `.env` secrets need to exist on the Droplet, not just locally — and the new Spotify Client
  Credentials + Authorization Code app credentials need to be added, replacing the existing
  single-token ones (`SPOTIFY_REFRESH_TOKEN` removed once confirmed unused — see PRD open
  questions).
- No cleanup policy for `spotify_sessions` rows for MVP — a handful of friends' rows is fine to
  leave; revisit if the table ever grows past a few dozen rows.
- A `visitor_session_seen`-style PostHog capture for the return-usage metric (see Recommended
  approach, slice 4) — net-new, coupled to slice 2's session cookie existing first.

## Spikes & experiments

None required. The deploy target was confirmed as a two-way door (cheap to undo), and the
genre-tagging and button-relocation work are both low-risk, easily-redone changes. The one
genuinely new mechanism — per-visitor Spotify OAuth — follows Spotify's documented Authorization
Code flow directly; no uncertainty here worth timeboxing before building.

## Open questions

All resolved — see Recommended approach / Missing pieces above for the decisions (Caddy for TLS,
no `spotify_sessions` cleanup for MVP, `SPOTIFY_REFRESH_TOKEN` removed once confirmed unused, a
PostHog capture added for return-usage measurement). The one remaining action, not a decision:
grep the diff for `SPOTIFY_REFRESH_TOKEN` right before deleting it, in case something still reads
it beyond `spotify.py`'s single-user flow.
