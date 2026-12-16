# Afterhours Éxitos

**[Listen live at radio.kureka.uk →](https://radio.kureka.uk)** · [Project page](https://kureka77.github.io/radio-to-playlist/)

A self-hosted web radio player for 25 Ibiza/house and European dance stations, with
live track identification, album art, persistent play history, and one-click saving
to Spotify.

Track names come from each station's own broadcast metadata where it exists, then from
the broadcaster's published playlist, and from audio fingerprinting only as a last
resort — no paid recognition API on any path.

![The Afterhours Éxitos console: a channel list grouped by genre on the left; in the
centre, the station card with a level meter, the album art, the track title tagged "via
Shazam" and the play bar; on the right, live stream stats (MP3, 192 kbps, 44.1 kHz, 100
listeners, on air 247 days), the track with Add to Spotify and Name this track buttons,
and similar stations.](docs/shot-player.jpg)

<p align="center"><em>A live Shazam match on Pure Ibiza Radio. The "via Shazam" tag marks a
track identified by fingerprinting rather than announced by the broadcaster.</em></p>

## How track identification works

Three sources, tried cheapest-first. Each runs only if the one before it produced no
title:

1. **ICY in-band metadata.** Icecast/SHOUTcast streams interleave a small text block
   into the audio every `icy-metaint` bytes, carrying `StreamTitle='Artist - Title'`.
   The backend opens the stream with `Icy-MetaData: 1`, reads exactly one metadata
   cycle, and closes. Near-instant, free, and it's the broadcaster's own announcement
   rather than a guess.
2. **The broadcaster's published playlist.** Some stations send a useless
   `StreamTitle` (Sunshine Live's is permanently the station name), but publish their
   own playlist on their website. `sunshine_playlist.py` reads that with one JSON GET.
   It is still the broadcaster's own data, and it comes with real cover art. The
   endpoint is undocumented, so every failure falls through to step 3.
3. **Shazam fingerprinting.** The backend captures ~10s of live audio and identifies it
   via [vibra](https://github.com/BayernMuller/vibra), a C++ client for Shazam's
   fingerprint endpoint. A round trip costs 10–15s, so results are cached for 45s per
   station — including negative results, so a station that simply doesn't match well
   isn't retried on every poll. The **Name this track** button (`POST /api/identify`)
   bypasses that cache on demand.

Anything from step 3 is labelled **"via Shazam"** in the UI. A fingerprint match
from a 10-second sample is a guess; the broadcaster's own data isn't, and the
distinction is worth showing.

HLS stations (`.m3u8`) have no ICY metadata, so they skip step 1 and go straight to
the rest of the chain.

## Features

- **25 stations** — Ibiza (Pure Ibiza, Blue Marlin, Ibiza Global, Sonica, Ibiza 1),
  German dance radio (Sunshine Live, Antenne), lounge/latin (Milano Lounge,
  Ondalatina), plus HLS reference stations (BBC Radio 4 FM, m2o)
- **Live stream stats** — format, bitrate and sample rate read from each stream's own
  response headers; listener counts for the three stations with a confirmed Icecast
  mount
- **Album art** — Shazam matches bring their own; ICY-sourced tracks get art via a
  Spotify search, cached indefinitely per track
- **Add to Spotify** — saves the current track to your Liked Songs, any of your
  playlists, or a new one; your choice is remembered, and tracks you already have show
  an *In your library* badge
- **Persistent history** — every identified track is written to PostgreSQL (prod) or
  SQLite (local), tagged with its station, and survives restarts
- **Keyboard control** — <kbd>Space</kbd> toggles play/pause

## Stack

| Layer | Technology | Notes |
|---|---|---|
| Backend | Python 3.14, FastAPI, Uvicorn | One module (`main.py`) holds every route, the ICY reader and the caches |
| HTTP client | httpx (async) | ICY reads, broadcaster playlists, Spotify Web API |
| Recognition | ICY metadata → broadcaster playlist → [vibra](https://github.com/BayernMuller/vibra) (Shazam) | Cheapest-first; see above |
| Database | PostgreSQL 16 (prod), SQLite (local) | Async SQLAlchemy 2 via asyncpg / aiosqlite; no ORM migrations, an idempotent startup guard instead |
| Frontend | Vanilla HTML, CSS and JS | No framework, no build step; all client JS is inline in `static/index.html` |
| Playback | Native `<audio>`, [hls.js](https://github.com/video-dev/hls.js) 1.5 for HLS | hls.js loaded from jsDelivr with subresource integrity |
| Integrations | Spotify Web API | Cover art lookup, and OAuth "Add to Spotify" into each visitor's own Liked Songs or playlists |
| Edge | Caddy 2 (auto-TLS) → nginx | Caddy terminates HTTPS; nginx serves `static/` and proxies `/api/` |
| Hosting | Docker Compose on a DigitalOcean Droplet | London (LON1) region |
| Analytics | PostHog (EU), posthog-js | Cookieless web analytics plus server-side events and logs |
| Observability | OpenTelemetry, Prometheus, Jaeger, Grafana | `/metrics` always on; the trace and dashboard stack runs locally, never on the Droplet |
| Uptime | [Hermes](tooling/hermes/README.md) agent on a Raspberry Pi | Read-only health checks from outside the hosting provider |
| Tests | pytest + pytest-asyncio, Vitest 5 | Backend suite runs against SQLite **and** PostgreSQL in CI |
| CI/CD | GitLab CI, Renovate | SAST, dependency audits, gitleaks, Trivy, SonarQube Cloud; see [Automated checks](#automated-checks) |

## Architecture

### Deployed system

What runs behind [radio.kureka.uk](https://radio.kureka.uk). Audio never passes
through the server: the browser plays each station's stream directly, and the backend
only reads a few bytes of it to find out what's playing.

```mermaid
flowchart LR
    Browser(["Browser<br/>vanilla JS player"])

    subgraph droplet["DigitalOcean Droplet · London · Docker Compose"]
        Caddy["Caddy :443<br/>auto-TLS"]
        NGINX["nginx :80"]
        Static[("static/<br/>HTML · CSS · JS · images")]
        API["FastAPI :8000<br/>main.py"]
        PG[("PostgreSQL 16<br/>play history ·<br/>Spotify sessions")]
    end

    subgraph ext["Third-party services"]
        Streams["Radio stations<br/>Icecast · SHOUTcast · HLS"]
        Playlist["Broadcaster playlist API<br/>sunshine-live.de"]
        Shazam["Shazam via vibra"]
        Spotify["Spotify Web API"]
        PostHog["PostHog EU"]
        CDN["jsDelivr<br/>hls.js · posthog-js"]
    end

    Pi["Hermes on a Raspberry Pi<br/>health checks"]

    Browser -->|"HTTPS"| Caddy
    Caddy --> NGINX
    NGINX -->|"/ and /static/*"| Static
    NGINX -->|"/api/*"| API
    API <-->|"asyncpg"| PG

    Browser ==>|"audio, played directly"| Streams
    Browser -.-> CDN
    Browser -.->|"cookieless analytics"| PostHog

    API -->|"1. ICY read"| Streams
    API -.->|"2. if ICY empty"| Playlist
    API -.->|"3. last resort"| Shazam
    API -.->|"cover art · save track"| Spotify
    API -.->|"events · logs"| PostHog

    Pi -.->|"read-only checks"| Caddy
```

Solid arrows run on every request or poll; dashed ones are conditional. There is no
background polling task: the backend reads a stream only when a browser asks
`/api/now-playing`, and caches the answer per station.

### Identifying the current track

```mermaid
flowchart TD
    Req["GET /api/now-playing?station=…"] --> Lookup{"Name in<br/>stations.json?"}
    Lookup -->|"no"| E404["404<br/>(SSRF allowlist)"]
    Lookup -->|"yes"| HLS{"HLS stream?"}
    HLS -->|"no"| ICY["ICY read<br/>cached 15s"]
    HLS -->|"yes"| PL
    ICY --> T1{"Title?"}
    T1 -->|"yes"| Found
    T1 -->|"no"| PL["Broadcaster playlist<br/>cached 15s"]
    PL --> T2{"Title?"}
    T2 -->|"yes"| Found
    T2 -->|"no"| SZ["Shazam via vibra<br/>~10s capture · cached 45s,<br/>misses included"]
    SZ --> T3{"Title?"}
    T3 -->|"yes"| Found
    T3 -->|"no"| Keep["Keep the last confirmed track<br/>for up to 180s, then show none"]
    Found["New track?"] -->|"yes"| Art["Spotify lookup for cover art + link<br/>(cached per artist|title)"]
    Art --> Save[("Write to play history")]
    Found -->|"same track"| Resp
    Save --> Resp["JSON: track · source ·<br/>history · stream stats"]
    Keep --> Resp
```

The station *name*, never a URL, is what the browser sends. The backend resolves it
against `stations.json`, which is why that file doubles as the SSRF allowlist.

## Quick start

Requires Docker, or Python 3.14 with `ffmpeg` and `cmake` available (vibra compiles a
C++ extension at install time).

```bash
git clone https://github.com/kureka77/radio-to-playlist.git
cd radio-to-playlist
cp .env.example .env     # optional — only needed for the Spotify features
make dev                 # http://localhost:8000 (runs in background; make dev-logs to follow, make down to stop)
```

Playback, track identification and history all work with no configuration. The Spotify
variables are optional and only affect the "Add to Spotify" button and cover art for
ICY-sourced tracks; without them, those degrade quietly rather than erroring.

**Prod stack** — PostgreSQL + nginx on port 80:

```bash
make prod                # requires POSTGRES_PASSWORD in .env
```

**Prod with Caddy (auto-TLS)** — adds automatic Let's Encrypt certificates:

```bash
DOMAIN=afterhours.example.com docker compose -f docker-compose.yml -f docker-compose.caddy.yml up -d
```

See [docs/deploy-runbook.md](docs/deploy-runbook.md) for a full DigitalOcean deployment guide.

**Without Docker:**

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
```

## Configuration

All configuration is environment variables — see `.env.example`. Copy it to `.env`
and it is picked up automatically: `config.py` loads it for local runs, and
docker-compose passes it into the containers. Variables already set in the real
environment win over the file.

| Variable | Required | Purpose |
|---|---|---|
| `POSTGRES_PASSWORD` | prod only | Password for the bundled PostgreSQL container |
| `DATABASE_URL` | no | SQLAlchemy async URL. Defaults to `sqlite+aiosqlite:///./app.db`; set by docker-compose in prod |
| `SPOTIFY_CLIENT_ID` | no | From a Spotify app at [developer.spotify.com](https://developer.spotify.com/dashboard) |
| `SPOTIFY_CLIENT_SECRET` | no | As above |
| `SPOTIFY_REDIRECT_URI` | no | `https://<domain>/api/spotify/callback`, also registered on the Spotify app. Needed for "Add to Spotify" sign-in |
| `POSTHOG_PROJECT_TOKEN` | no | PostHog project token for server-side analytics |
| `POSTHOG_HOST` | no | PostHog host (default: `https://eu.i.posthog.com`) |
| `OTLP_ENDPOINT` | no | OpenTelemetry collector endpoint for distributed tracing |
| `OTLP_API_KEY` | no | API key for authenticated OTLP endpoints (e.g. Arize AX) |

Shazam recognition needs no key — vibra talks to Shazam's endpoint directly.

## Security notes

This is a **single-user, self-hosted** app, and a few things follow from that. If you
put it on a public address, read this first.

- **"Add to Spotify" saves to the visitor's own account.** Each visitor signs in with
  Spotify (Authorization Code flow, scope `user-library-modify` only). Their tokens stay
  in the `spotify_sessions` table; the browser holds just a random session id in an
  `httpOnly`, `SameSite=Lax` cookie, so page scripts can't read it and other sites can't
  make a save on the visitor's behalf. Four things follow:
  - **At most 5 people can sign in.** Spotify's Development Mode caps an app at 5
    allowlisted users (owner needs Premium). Add each one under the app's User
    Management in the Spotify dashboard; anyone else gets "Not on allowlist".
  - **Tokens are stored unencrypted** in the database. Their scope is only "add to
    library", but treat a database backup as sensitive.
  - **Cookies are `Secure` only when `SPOTIFY_REDIRECT_URI` is `https://`.** Use TLS
    (`make prod-tls`) on any public address.
  - **Sessions are never swept.** Signing in again replaces the browser's old row; only
    rows behind a cleared cookie linger, and with 5 users at most that stays a handful.
- **Stream URLs are resolved server-side.** `/api/now-playing` takes a station *name*
  and looks the URL up in `stations.json`. It deliberately does not accept a URL from
  the client — that would be an SSRF hole, letting a caller point the backend at
  `http://169.254.169.254/` (cloud instance metadata) or any other internal address the
  server can reach but they can't.
- **Secrets are environment-only.** Nothing reads a credential from source, and `.env`
  is git-ignored. `.env.example` documents the variables with no real values.
- **Station logos are hotlinked**, never re-hosted — see `.claude/references/adding-a-station.md` for the reasoning.
- **The CDN script is pinned with subresource integrity.** hls.js carries an `integrity`
  hash, so a compromised CDN cannot silently serve different JavaScript.
- **Every station stream and logo is `https://`.** The browser plays stream URLs directly,
  so an `http://` URL breaks on the HTTPS deployment under mixed-content rules. A station
  with no HTTPS endpoint is not added (Deep Vibes was removed for this reason).

### Automated checks

Every merge request and every push to `main` runs, alongside the tests:

| Check | Tool | What it covers |
|---|---|---|
| SAST | GitLab SAST (Semgrep) | Python + JS, report as a job artifact, plus a weekly scheduled re-scan |
| Python SAST | Bandit | hardcoded credentials, injection, weak crypto |
| Python deps | pip-audit | published CVEs in `requirements*.txt` |
| JS deps | npm audit | published CVEs |
| Secrets | gitleaks | credentials anywhere in commit *history*, not just at the tip |
| Base image | Trivy | Debian CVEs in `python:3.14-slim`, which no other scanner here sees |
| Quality gate | SonarQube Cloud | bugs, smells, duplication and coverage, blocking on new code |
| Updates | Renovate | weekly pip/npm, monthly CI images + docker |

Every one of them runs on each merge request. The Trivy and SonarQube jobs are the
only two that can be red for reasons outside the diff, so both are scoped: Trivy
to fixable OS-package CVEs, SonarQube to *new* code.

### SonarQube

Analysis runs against [SonarQube Cloud](https://sonarcloud.io/dashboard?id=kureka77_afterhours-fm)
from the `sonarqube` job in `.gitlab-ci.yml`, and blocks on the quality gate rather than
uploading and passing regardless.

The job skips itself when `SONAR_TOKEN` is absent, so a fork never goes red for
want of a credential it cannot have. To point it at your own organisation, set
`sonar.organization` and `sonar.projectKey` in `sonar-project.properties` (Cloud
generates the key as `<org>_<repo>`), add `SONAR_TOKEN` as a masked CI/CD variable (not protected, or MR pipelines cannot see it),
and turn **Automatic Analysis off** for the project — Cloud refuses a CI scan
while its own scanning is enabled. Leave `SONAR_HOST_URL` unset for Cloud; set it
as a CI/CD variable only for a self-hosted server.

Current state on `main`: **0 bugs, 0 vulnerabilities, 0 security hotspots**,
87.5% coverage, quality gate OK.

## Adding a station

Append an entry to `stations.json` — it's the single source of truth, read by the
backend as an allowlist and served to the frontend via `/api/stations`:

```json
{ "name": "My Station", "url": "https://example.com/stream.mp3", "format": "MP3" }
```

`format`, `bitrate`, `sampleRate` and `logo` are optional. Live values from the
stream's own headers overwrite the static ones on the first poll; they're mainly
useful for HLS stations, which never report live stats. Check `streams.md` first —
it's a log of every station tried, including ones that send fake or static metadata.

## Project structure

```
radio-to-playlist/
├── main.py              # FastAPI app: routes, ICY reader, caching, schema guard
├── stations.json        # Station registry — single source of truth + SSRF allowlist
├── spotify.py           # Spotify search + save-to-Liked-Songs
├── sunshine_playlist.py # Broadcaster playlist reader (identification step 2)
├── shazam_fallback.py   # Shazam-via-vibra recognition (identification step 3)
├── posthog_client.py    # Server-side PostHog client
├── posthog_logs.py      # PostHog log export via OpenTelemetry
├── otel_client.py       # OpenTelemetry tracing setup + middleware
├── config.py            # Loads .env — imported by database.py and spotify.py
├── database.py          # Async SQLAlchemy engine and session factory
├── models.py            # PlayedTrack ORM model
├── nginx/nginx.conf     # Static file serving, gzip, cache headers, /api/ proxy
├── Caddyfile            # Caddy config for automatic TLS
├── prometheus.yml       # Prometheus scrape config
├── static/
│   ├── index.html       # DJ console UI + all client-side JS (inline)
│   ├── style.css        # Translucent green glass theme styles
│   ├── utils.js         # Pure helpers, covered by Vitest
│   ├── hero-cove.{jpg,webp}               # Background photo
│   ├── logo*.{png,webp}, wordmark.png     # Branding
│   └── sfx/jingle.mp3                     # Station-change jingle
├── tests/               # pytest (backend) + Vitest (frontend)
├── docs/
│   ├── index.html        # Project page (GitLab Pages)
│   └── deploy-runbook.md # DigitalOcean + Caddy deployment guide
├── tooling/hermes/      # External health checks run from a Raspberry Pi
├── streams.md           # Working log of every station tried and what it sends
├── Dockerfile           # Multi-stage: base → dev or prod
├── docker-compose.yml           # dev, db, prod, nginx + observability services
├── docker-compose.caddy.yml     # Caddy overlay for auto-TLS
└── Makefile             # make help
```

## API

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/stations` | The station registry the frontend builds its picker from |
| `GET` | `/api/now-playing?station=` | Current track + recent history + live stream stats for one station. 404 on an unknown station name. Persists to the DB on a track change |
| `GET` | `/api/track-history` | Last 50 tracks across all stations |
| `GET` | `/api/track-stats?artist=&title=` | Play history for one exact track (the "heard this before" badge) |
| `GET` | `/api/similar-stations?station=` | Stations whose played artists overlap this one's, by Jaccard similarity |
| `POST` | `/api/identify?station=` | "Name this track": forces a fresh Shazam recognition, bypassing the cache |
| `GET` | `/api/analytics-config` | PostHog token and host for the page, or `null` when analytics is off |
| `GET` | `/api/spotify/login` | Redirects to Spotify's consent screen; sets a short-lived state cookie |
| `GET` | `/api/spotify/callback` | Spotify's redirect target: stores the visitor's tokens, sets the `spotify_session` cookie, redirects to `/?spotify=connected` (or `denied` / `error`) |
| `GET` | `/api/spotify/me` | `{"connected": bool}`: whether this browser is signed in |
| `POST` | `/api/spotify/save` | `{"artist","title"}` → saves the best Spotify match to the **signed-in visitor's** Liked Songs. 401 not signed in, 403 account not on the app's allowlist, 404 no match, 502 upstream error, 503 not configured |
| `GET` | `/metrics` | Prometheus metrics endpoint |

## Observability

The app exports metrics and traces for production monitoring:

- **Prometheus metrics** at `/metrics` — request counts, latencies, track identification stats
- **OpenTelemetry traces** — distributed tracing to Jaeger, Tempo, or any OTLP-compatible backend

To run the full observability stack locally:

```bash
make observability   # services sit behind the `observability` compose profile
# Then set OTLP_ENDPOINT=http://localhost:14268/v1/traces in .env
```

| Service | URL | Purpose |
|---|---|---|
| Jaeger UI | http://localhost:16686 | Trace viewer |
| Prometheus | http://localhost:9090 | Metrics queries |
| Grafana | http://localhost:3000 | Dashboards (admin/admin) |

## Development

```bash
make test            # both suites
make test-backend    # pytest
make test-frontend   # Vitest
make security        # bandit + npm audit
make db-shell        # psql into the running prod database
make help            # all targets
```

Backend tests use `pytest-asyncio` in auto mode, against in-memory SQLite by default.
Point them at a real PostgreSQL with:

```bash
TEST_DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/db pytest
```

CI runs the suite **both ways** — `Backend tests (pytest · SQLite)` and
`Backend tests (pytest · PostgreSQL)`. That's not redundancy. Prod runs Postgres while
dev runs SQLite, and the engines disagree: `started_at` is a naive `TIMESTAMP`, and
asyncpg rejects a timezone-aware datetime outright where SQLite silently accepts one.
That gap shipped a bug to production once, because every local check passed. Running
both engines is what closes the dev/prod parity gap rather than just documenting it.

Two things follow from testing against Postgres, both handled in `tests/conftest.py`:

- `test_engine` is **function-scoped**. An asyncpg connection is bound to the event
  loop that opened it, and pytest-asyncio gives each test a fresh loop — a
  session-scoped engine hands test two a pool from test one's dead loop. SQLite hides
  this because aiosqlite proxies to a worker thread.
- Row ids climb across the session rather than restarting at 1, since Postgres keeps
  the sequence running through a `DELETE`. Nothing asserts on id values.

There is no Alembic. `_ensure_station_column()` in `main.py` is a hand-rolled,
idempotent startup guard that adds the `station` column if missing and backfills old
rows. It takes an optional engine argument purely so the tests can point it at a test
database — it runs from the FastAPI lifespan, which httpx's `ASGITransport` never
fires, so it would otherwise be unreachable from the suite. It is also the only code
here that issues genuinely different SQL per dialect (`PRAGMA table_info` on SQLite,
`information_schema.columns` on Postgres), which is why
`tests/test_migration_guard.py` matters on both CI database jobs rather than one.

## Style guide

The palette lives in `:root` at the top of `static/style.css` — that file is the only
source for it.

| CSS variable | Hex | Role |
|---|---|---|
| `--accent` | `#66E6D8` | Shallow-water turquoise: active states, links (aliased as `--turquoise`) |
| `--on-air` | `#FF6B75` | ON AIR indicator |
| `--sand` | `#E8D5A3` | Deck artist line (`--text-warm`) |
| `--deep` | `#0A2840` | Deepest surface |
| `--text-primary` | `#EEF6F8` | Body text, 6.6:1 against the blurred photo at its worst |

Panels are translucent glass (`--bg-panel`, `rgba(7,44,58,0.30)`) over the background
photo, with an opaque `--bg-panel-solid` fallback where `backdrop-filter` is unsupported.

## License

MIT — see [LICENSE](LICENSE).

Station logos and audio streams belong to their respective broadcasters. This project
links to publicly-advertised stream endpoints; it does not host, rebroadcast, or
redistribute any audio.
