# Adding a station

Append an entry to `stations.json` — it's the single source of truth, read by the backend as
the SSRF allowlist (`main.py` resolves `?station=` names against it, never a client-supplied
URL) and served to the frontend via `/api/stations`. Nothing else needs updating. Set `format`/
`bitrate`/`sampleRate` if known; otherwise the stats panel shows `—` until the first live poll
fills them in from the stream's own headers. Check `streams.md` first — it's a working log of
every station already tried, including ones that send fake/static `StreamTitle` metadata.

**Stream and logo URLs must be `https://`.** The page is served over HTTPS and `audio.src` is set
directly, so plain-http entries are blocked as mixed content. Don't work around this with an nginx
proxy — the `/api/` boundary is fixed. (Deep Vibes was removed in KAN-9 for this reason.)

**Logos** (optional `logo` field) must be hotlinked, never downloaded/re-hosted into the repo —
nominative use (identifying the station) is the low-risk posture; storing a copy isn't. Verify
a candidate URL with a real HTTP request checking both status *and* `content-type` (a redirect
to a homepage still 200s as `text/html`), and reject signed CDN URLs (`Expires=`/`Signature=`
params expire within days). A wrong or absent logo falls back to styled text via `onerror` on
the `<img>` — don't add one you can't verify.

**Every station now has a logo.** If re-auditing later: check `content-type`, not just status (a favicon that 301s to a homepage
still 200s as `text/html`), and re-verify the station *name* in any result — radio-browser.info
is crowd-sourced and has returned a same-named but different station's logo before.

`logoBackground` is an optional per-station override with two values, enforced by
`tests/test_stations.py`:

- `"light"` — a pure-white card (`#ffffff`) for dark or black artwork on a transparent background
  (BBC Radio 1 Dance, Ibiza Global Classics). The default card is already light (`#f4f7f4`) since KAN-15, so the
  flag's real job is `object-fit: contain` for wide wordmarks; drop it for square dark logos (Blue Marlin).
- `"dark"` — the `#1a1d21` card, for light/lime artwork that vanishes on the light default (Pure Ibiza Radio).

Both switch the logo to `object-fit: contain` so wide wordmarks aren't cropped. Both need a real
alpha channel — an opaque logo covers the card, so the flag does nothing and the 1px edge ring
is what keeps it visible. Check with
`./venv/bin/python -c "from PIL import Image; print(Image.open(p).mode)"` (look for `RGBA`/`LA`/`P`
with transparency, not `RGB`).
