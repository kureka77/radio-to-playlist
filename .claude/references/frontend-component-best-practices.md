# Frontend conventions — Afterhours Éxitos

On-demand context for changing the UI in `static/`. There are no components or framework: one
page, `static/index.html`, with inline vanilla JS and `static/style.css`. Where new behaviour and
its tested mirror go is in `where-new-code-goes.md`; this file covers how the page behaves.

## Data comes from the API
- The station list comes from `GET /api/stations`; the page holds no second copy of
  `stations.json`.
- Calls to the backend send the station *name* (`/api/now-playing?station=...`), never a stream
  URL: the backend only fetches allowlisted stations.
- The Spotify save posts what the hero currently shows, as JSON `{artist, title}` read from the
  hero's `textContent`.

## Writing to the DOM
- Text that came from a stream (artist, title, ICY metadata) goes in with `textContent`. It is
  third-party input, and `innerHTML` would inject it as markup.
- `innerHTML` is for static strings and fields from `stations.json` (repo-owned, trusted).
- `"—"` is the empty placeholder for a text field.
- A link with nothing to point at drops its `href` (`removeAttribute`, see `setHeroTitle`), so the
  placeholder isn't a focusable dead link.

## Button states
- An action button carries `data-state` (`idle`, then `listening`/`saving`, `done`, `error`), and
  `style.css` styles each state off the attribute selector.
- The click handler returns early while the button is busy, so a double click sends one request.
- A click in `done` opens the result (Shazam or Spotify URL from `dataset`) with
  `window.open(url, "_blank", "noopener")`, so the opened tab gets no handle back to this page.
- An error resets to `idle` after 4000 ms, and only if the state is still `error`.
- A status with its own meaning gets its own label (a 429 from identify means "already
  listening", a 401 from save means "Sign-in needed").
- On a route nginx can answer itself (the basic-auth 401 on save), check `resp.status` before
  `resp.json()`: nginx's body is HTML, and parsing it throws into the generic network-error path.

## Errors and accessibility
- Page-level failures go through `showError(msg)`, which fills the `role="alert"` banner.
- Icon-only buttons carry an `aria-label`; decorative hints are `aria-hidden`.

## Assets and libraries
- The `?v=` on the `style.css` link is the first 8 hex of the file's sha256. nginx caches
  `/static/` for a day, so after editing `style.css` update `?v=` too;
  `tests/test_asset_version.py` fails while they differ.
- No bundler: a library is a `<script defer>` from jsdelivr with an exact version and an
  `integrity` hash (pattern: hls.js; the hash command sits in the comment above it).
