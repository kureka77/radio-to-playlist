/**
 * Pure utility functions — no DOM, no fetch, no globals.
 * Mirrored from the inline script in index.html and covered by
 * tests/js/utils.test.js.
 */

/**
 * Formats elapsed milliseconds into a human-readable uptime string.
 * @param {number} ms — elapsed milliseconds (>= 0)
 * @returns {string} — e.g. "2d 3h" or "1h 45m"
 */
export function formatUptime(ms) {
  const d = Math.floor(ms / 86400000);
  const h = Math.floor((ms % 86400000) / 3600000);
  const m = Math.floor((ms % 3600000) / 60000);
  return d > 0 ? `${d}d ${h}h` : `${h}h ${m}m`;
}

/**
 * Formats a listening session duration in seconds.
 * @param {number} seconds — total elapsed seconds
 * @returns {string} — e.g. "4:07 listening" or "1h 23m listening"
 */
export function formatSessionTime(seconds) {
  const h   = Math.floor(seconds / 3600);
  const m   = Math.floor((seconds % 3600) / 60);
  const sec = seconds % 60;
  return h > 0
    ? `${h}h ${m}m listening`
    : `${m}:${String(sec).padStart(2, "0")} listening`;
}

/**
 * Parses a MIME-style server_type string into an uppercase format label.
 * @param {string} serverType — e.g. "audio/mpeg"
 * @returns {string} — e.g. "MPEG" or "—" if unparseable
 */
export function parseMountPoint(serverType) {
  if (!serverType || typeof serverType !== "string") return "—";
  const part = serverType.split("/")[1];
  return part ? part.toUpperCase() : "—";
}

/**
 * Formats a play count as an English ordinal — powers the "heard this before"
 * badge ("3rd play"). The 11/12/13 exception is why this isn't just a lookup
 * on the last digit: 13 is "13th", not "13rd".
 * @param {number} n — a positive integer
 * @returns {string} — e.g. "1st", "2nd", "3rd", "4th", "13th", "21st"
 */
export function ordinal(n) {
  const teens = n % 100;
  if (teens >= 11 && teens <= 13) return `${n}th`;
  return `${n}${["th", "st", "nd", "rd"][n % 10] || "th"}`;
}

/**
 * Fixed display order for the station picker's genre sections — the same
 * sequence the taxonomy was specified in during tagging.
 */
export const GENRE_ORDER = ["House", "Techno", "Chillout", "Lounge", "Latin", "Dance", "Classics", "Talk"];

/**
 * Groups stations by genre for the picker, in a fixed section order. A
 * multi-genre station is placed once, under the first genre it matches in
 * `order` — e.g. a station tagged ["Chillout", "House"] renders only under
 * House, since House precedes Chillout in GENRE_ORDER — so no station
 * appears twice. Each entry carries its original array index — callers rely
 * on that index for dataset.idx and for selectStation(), so the input array
 * is never reordered or mutated.
 * @param {Array<{genres?: string[]}>} stations
 * @param {string[]} [order] — section display order, defaults to GENRE_ORDER
 * @returns {Array<{genre: string, stations: Array<Object & {idx: number}>}>}
 *   — empty genres (no matching station) are omitted entirely
 */
export function groupStationsByGenre(stations, order = GENRE_ORDER) {
  const placed = new Set();
  const indexed = stations.map((s, idx) => ({ ...s, idx }));
  return order
    .map(genre => {
      const matches = indexed.filter(s => !placed.has(s.idx) && (s.genres || []).includes(genre));
      matches.forEach(s => placed.add(s.idx));
      return { genre, stations: matches };
    })
    .filter(group => group.stations.length > 0);
}

/**
 * Builds the Genius search URL for a track — the hero title links to it.
 * Genius has no keyless "page for this song" endpoint, so this is its search
 * page with the query pre-filled. Version suffixes are dropped ("Closer
 * (Extended Mix)" -> "Closer") because Genius indexes songs, not releases, and
 * the remix name is exactly the token that makes the search miss. Only the
 * primary artist is used: a full "A x B x C" credit returns no song at all.
 * @param {string} artist
 * @param {string} title
 * @returns {string} — the URL, or "" when there is no song to link to
 */
const GENIUS_ARTIST_SEP = /\s+(?:x|vs\.?|feat\.?|ft\.?|featuring|with)\s+|,\s*/i;

export function geniusSearchUrl(artist, title) {
  const track = String(title || "").replace(/[([][^)\]]*[)\]]/g, " ").split(" - ")[0].trim();
  if (!track) return "";
  // Primary artist only — a full "A x B x C" credit makes Genius's search miss.
  const who = String(artist || "").split(GENIUS_ARTIST_SEP)[0].trim();
  const q = `${who} ${track}`.replace(/\s+/g, " ").trim();
  return `https://genius.com/search?q=${encodeURIComponent(q)}`;
}

/**
 * Maps a station's optional logoBackground flag to the CSS modifier class
 * appended to its logo <img>. Unknown/absent values get no modifier, so a
 * typo degrades to the default card rather than a broken class.
 * @param {string|undefined} logoBackground — "dark" | "light" | undefined
 * @returns {string} — " on-dark", " on-light", or ""
 */
export function logoBackgroundClass(logoBackground) {
  if (logoBackground === "dark")  return " on-dark";
  if (logoBackground === "light") return " on-light";
  return "";
}

/**
 * Places a tooltip next to its anchor without leaving the viewport.
 * Prefers above the anchor; flips below when there isn't room above.
 * @param {{top:number,bottom:number,left:number,width:number}} anchor — anchor's bounding rect
 * @param {{width:number,height:number}} tip — tooltip's measured size
 * @param {{width:number,height:number}} viewport — window inner size
 * @param {number} [gap=8] — space between anchor and tooltip, and min margin to the viewport edge
 * @returns {{top:number,left:number,placement:"above"|"below"}}
 */
export function tooltipPosition(anchor, tip, viewport, gap = 8) {
  // Above unless that would cross the top edge; below is the only fallback (side placement isn't needed for this layout).
  const placement = anchor.top - tip.height - gap >= gap ? "above" : "below";
  const top = placement === "above" ? anchor.top - tip.height - gap : anchor.bottom + gap;
  // Centre on the anchor, then clamp so a tip on an edge button (e.g. top-right help) stays fully on screen.
  const centred = anchor.left + anchor.width / 2 - tip.width / 2;
  const left = Math.min(Math.max(centred, gap), viewport.width - tip.width - gap);
  return { top, left, placement };
}

/**
 * Options for posthog.init() on this page. A pure function so the privacy
 * choices are pinned by a test instead of living only in the inline script.
 * @param {string} apiHost — ingestion host from /api/analytics-config (EU: https://eu.i.posthog.com)
 * @returns {object}
 */
export function posthogInitOptions(apiHost) {
  return {
    api_host: apiHost,
    // Memory only: no cookie or localStorage ID, so no consent banner is needed under PECR.
    // Cost: a returning listener counts as a new visitor on each page load.
    persistence: "memory",
    // Only visitors' clicks and page loads; never record the screen (that would need consent).
    disable_session_recording: true,
    // Uncaught browser errors land next to the backend's exceptions in Error Tracking.
    capture_exceptions: true,
    // No person profiles for anonymous listeners: cheaper, and there is no identity to attach anyway.
    person_profiles: "identified_only",
  };
}

/**
 * Whole seconds between two Date.now() readings, for the station_stopped event.
 * @param {number} startMs — when the listen started (ms since epoch)
 * @param {number} endMs — when it ended (ms since epoch)
 * @returns {number}
 */
export function listenSeconds(startMs, endMs) {
  // Clamp at 0: a system clock adjusted backwards mid-listen must not report negative time.
  return Math.max(0, Math.round((endMs - startMs) / 1000));
}

/**
 * Headers that tell our own backend which PostHog visitor and session made a request,
 * so server-side events (identify, Spotify save) join that visitor's pageviews.
 * Header names match PostHog's own tracing headers, so its built-in injection could replace this later.
 * @param {object|undefined} ph — window.posthog (undefined when the script never loaded)
 * @returns {Record<string, string>}
 */
export function analyticsHeaders(ph) {
  // __loaded is posthog-js's own "init() has run" flag; before that there is no ID to send.
  if (!ph || !ph.__loaded) return {};
  try {
    // Memory persistence: this ID lives only as long as the page, so nothing identifies the device.
    const headers = { "X-POSTHOG-DISTINCT-ID": String(ph.get_distinct_id()) };
    const sessionId = ph.get_session_id();
    // No session yet (or recording-independent session tracking off): send only the visitor ID.
    if (sessionId) headers["X-POSTHOG-SESSION-ID"] = String(sessionId);
    return headers;
  } catch {
    // Analytics must never break the request it decorates.
    return {};
  }
}

/**
 * The listen lifecycle as a pure reducer: decides whether an audio/page event opens or closes a listen,
 * and which analytics event (if any) that produces. index.html stores `state` and passes `emit` to track().
 * @param {{station: string, startedAt: number} | null} state — the listen in progress, or null
 * @param {{type: string, station?: string|null, persisted?: boolean, playing?: boolean}} event
 * @param {number} now — Date.now() at the time of the event
 * @returns {{state: {station: string, startedAt: number} | null,
 *            emit: {event: string, properties: object, options: object|undefined} | null}}
 */
export function nextListen(state, event, now) {
  // pageshow only matters on a bfcache restore with audio still going; "playing" won't re-fire then.
  const opens = event.type === "playing"
    || (event.type === "pageshow" && event.persisted && event.playing);
  if (opens) {
    // Already open (rebuffer, retry, restore after a pagehide that didn't fire) or nothing selected: no-op.
    if (state || !event.station) return { state, emit: null };
    const opened = { station: event.station, startedAt: now };
    return { state: opened, emit: { event: "station_played", properties: { station: opened.station }, options: undefined } };
  }
  const closes = ["pause", "ended", "stop", "error-final", "pagehide"].includes(event.type);
  // Nothing open (e.g. the pause that audio.pause() fires inside stopPlay()): emit nothing, so one stop only.
  if (!closes || !state) return { state, emit: null };
  return {
    state: null,
    emit: {
      event: "station_stopped",
      properties: { station: state.station, listen_seconds: listenSeconds(state.startedAt, now) },
      // pagehide may cancel a normal request; sendBeacon survives the page unloading.
      options: event.type === "pagehide" ? { transport: "sendBeacon" } : undefined,
    },
  };
}

/** Option value for "save to Liked Songs". The empty string can never collide with a 22-char Spotify id. */
export const LIKED_SONGS = "";
/** Option value for "+ New playlist…". Not 22 base62 chars, so it can never be a real playlist id. */
export const NEW_PLAYLIST = "__new__";

/**
 * Builds the target dropdown's options: Liked Songs first (the default), the
 * visitor's playlists in Spotify's order, then the create-new entry last.
 * @param {{id: string, name: string}[]} playlists
 * @returns {{value: string, label: string}[]}
 */
export function playlistOptions(playlists) {
  return [
    { value: LIKED_SONGS, label: "Liked Songs" },
    ...playlists.map((p) => ({ value: p.id, label: p.name })),
    { value: NEW_PLAYLIST, label: "+ New playlist…" },
  ];
}

/**
 * Label for the save button once a track is saved. Liked Songs keeps the
 * original short "Added ✓"; a playlist names its target so the visitor can see where it went.
 * @param {string} targetName — the selected option's text
 * @returns {string}
 */
export function savedLabel(targetName) {
  return targetName === "Liked Songs" ? "Added ✓" : `Added to ${targetName} ✓`;
}

/**
 * Which dropdown value to restore from localStorage. A remembered playlist
 * that has since been deleted in Spotify silently falls back to Liked Songs.
 * @param {string|null} savedId
 * @param {{id: string}[]} playlists
 * @returns {string}
 */
export function restoreTarget(savedId, playlists) {
  if (savedId === LIKED_SONGS || savedId == null) return LIKED_SONGS;
  return playlists.some((p) => p.id === savedId) ? savedId : LIKED_SONGS;
}
