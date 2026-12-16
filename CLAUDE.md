# CLAUDE.md — Afterhours Éxitos

## What this is
A FastAPI + vanilla-JS internet radio player. It streams a curated list of stations,
identifies the playing track cheapest-first (ICY metadata → broadcaster playlist →
Shazam fingerprint), persists play history to SQLite/Postgres, and saves tracks to Spotify.

## Layout facts `ls` won't tell you
- `main.py` holds the whole backend: every route, the ICY reader, caches and migration
  guards. It stays one file; splitting it is the user's call.
- `stations.json` is the station registry and the SSRF allowlist: the backend fetches
  only streams listed there, by name.
- `static/index.html` carries all client JS inline, with no build step. `static/utils.js`
  is a tested mirror of its pure helpers; the page does not load it.

## Done means
`make test` (pytest + Vitest) passes and `make security` is clean.

## On-demand context
- Adding a route, track source, DB column, frontend behaviour or external integration
  → `.claude/references/where-new-code-goes.md`
- Adding or editing a station → `.claude/references/adding-a-station.md`
- Debugging ICY metadata or broadcaster quirks → `.claude/references/stream-quirks.md`
