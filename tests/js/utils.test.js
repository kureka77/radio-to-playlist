import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { formatUptime, formatSessionTime, parseMountPoint, ordinal, geniusSearchUrl, groupStationsByGenre, GENRE_ORDER, logoBackgroundClass, tooltipPosition, posthogInitOptions, listenSeconds, analyticsHeaders, nextListen, LIKED_SONGS, NEW_PLAYLIST, playlistOptions, savedLabel, restoreTarget } from "../../static/utils.js";

// ── formatUptime ──────────────────────────────────────────────────────────────

describe("formatUptime", () => {
  it("shows hours and minutes when under 1 day", () =>
    expect(formatUptime(3 * 3600000 + 45 * 60000)).toBe("3h 45m"));

  it("shows 0h Xm when under 1 hour", () =>
    expect(formatUptime(20 * 60000)).toBe("0h 20m"));

  it("shows days when >= 1 day", () =>
    expect(formatUptime(2 * 86400000 + 3 * 3600000)).toBe("2d 3h"));

  it("shows 1d 0h at exact day boundary", () =>
    expect(formatUptime(86400000)).toBe("1d 0h"));

  it("returns 0h 0m for zero", () =>
    expect(formatUptime(0)).toBe("0h 0m"));

  it("floors sub-minute precision", () =>
    expect(formatUptime(3661000)).toBe("1h 1m"));
});

// ── formatSessionTime ─────────────────────────────────────────────────────────

describe("formatSessionTime", () => {
  it("formats m:ss when under 1 hour", () =>
    expect(formatSessionTime(247)).toBe("4:07 listening"));

  it("zero-pads seconds", () =>
    expect(formatSessionTime(60)).toBe("1:00 listening"));

  it("shows Xh Ym when >= 1 hour", () =>
    expect(formatSessionTime(5400)).toBe("1h 30m listening"));

  it("returns 0:00 listening for zero", () =>
    expect(formatSessionTime(0)).toBe("0:00 listening"));

  it("shows 0m on exact hour", () =>
    expect(formatSessionTime(7200)).toBe("2h 0m listening"));
});

// ── parseMountPoint ───────────────────────────────────────────────────────────

describe("parseMountPoint", () => {
  it("uppercases the MIME subtype", () =>
    expect(parseMountPoint("audio/mpeg")).toBe("MPEG"));

  it("returns — for null", () =>
    expect(parseMountPoint(null)).toBe("—"));

  it("returns — for empty string", () =>
    expect(parseMountPoint("")).toBe("—"));

  it("returns — with no slash", () =>
    expect(parseMountPoint("audiompeg")).toBe("—"));

  it("returns — for trailing slash (empty subtype)", () =>
    expect(parseMountPoint("audio/")).toBe("—"));

  it("handles application/ogg", () =>
    expect(parseMountPoint("application/ogg")).toBe("OGG"));
});

// ── ordinal ───────────────────────────────────────────────────────────────────
// Powers the "heard this before" badge — "3rd play · first heard 21 Aug on …".

describe("ordinal", () => {
  it("uses st/nd/rd for 1, 2, 3", () => {
    expect(ordinal(1)).toBe("1st");
    expect(ordinal(2)).toBe("2nd");
    expect(ordinal(3)).toBe("3rd");
  });

  it("uses th for 4 through 10", () => {
    expect(ordinal(4)).toBe("4th");
    expect(ordinal(9)).toBe("9th");
    expect(ordinal(10)).toBe("10th");
  });

  it("uses th for the 11-13 exception, not st/nd/rd", () => {
    // The reason this isn't a plain last-digit lookup: 13 is "13th", not "13rd".
    expect(ordinal(11)).toBe("11th");
    expect(ordinal(12)).toBe("12th");
    expect(ordinal(13)).toBe("13th");
  });

  it("resumes st/nd/rd past the exception", () => {
    expect(ordinal(21)).toBe("21st");
    expect(ordinal(22)).toBe("22nd");
    expect(ordinal(23)).toBe("23rd");
    expect(ordinal(24)).toBe("24th");
  });

  it("handles the 111-113 exception in the next hundred", () => {
    expect(ordinal(111)).toBe("111th");
    expect(ordinal(112)).toBe("112th");
    expect(ordinal(101)).toBe("101st");
  });
});

// ── geniusSearchUrl ───────────────────────────────────────────────────────────

describe("geniusSearchUrl", () => {
  it("builds a search URL from artist and title", () =>
    expect(geniusSearchUrl("Adriatique", "Closer")).toBe(
      "https://genius.com/search?q=Adriatique%20Closer"));

  it("drops a parenthesised version suffix", () =>
    // Genius indexes songs, not releases — "(Extended Mix)" is the token that
    // makes the search miss.
    expect(geniusSearchUrl("Traumer", "Night Haze (Edit)")).toBe(
      "https://genius.com/search?q=Traumer%20Night%20Haze"));

  it("drops a bracketed suffix and a dashed one alike", () => {
    expect(geniusSearchUrl("Cassius", "1999 [Club Mix]")).toBe(
      "https://genius.com/search?q=Cassius%201999");
    expect(geniusSearchUrl("Nikonn", "Sunday - Original Mix")).toBe(
      "https://genius.com/search?q=Nikonn%20Sunday");
  });

  it("keeps only the primary artist of a multi-artist credit", () => {
    // Measured against Genius's own search: the full credit returned no song at
    // all for 3 of 5 real station tracks; the primary alone got 4 of 5 right.
    expect(geniusSearchUrl("JOEL CORRY x DAVID GUETTA x BRYSON TILLER", "What Would You Do"))
      .toBe("https://genius.com/search?q=JOEL%20CORRY%20What%20Would%20You%20Do");
    expect(geniusSearchUrl("JOEZI FEAT. COCO & PAPE DIOUF", "7 Seconds"))
      .toBe("https://genius.com/search?q=JOEZI%207%20Seconds");
    expect(geniusSearchUrl("Ti\u00ebsto, Karol G", "The Business"))
      .toBe("https://genius.com/search?q=Ti%C3%ABsto%20The%20Business");
  });

  it("does not split a band name on & or and", () =>
    // "&" sits inside band names constantly and Genius resolves a genuine
    // "&" collab anyway, so treating it as a separator only loses information.
    expect(geniusSearchUrl("Hercules & Love Affair", "Blind")).toBe(
      "https://genius.com/search?q=Hercules%20%26%20Love%20Affair%20Blind"));

  it("percent-encodes characters that mean something in a query string", () =>
    // & and ? arrive in real ICY titles and would otherwise start a new
    // parameter rather than stay part of the search.
    expect(geniusSearchUrl("Sam & Dave", "Hold On? I'm Comin'")).toBe(
      "https://genius.com/search?q=Sam%20%26%20Dave%20Hold%20On%3F%20I'm%20Comin'"));

  it("returns empty when there is no title to link to", () => {
    // The hero shows "Now playing live" in this state; an artist alone is not
    // a song, so the anchor must end up with no href at all.
    expect(geniusSearchUrl("Some Station", "")).toBe("");
    expect(geniusSearchUrl("", "")).toBe("");
    expect(geniusSearchUrl("Artist", "(Live Set)")).toBe("");
  });

  it("works with no artist", () =>
    expect(geniusSearchUrl("", "Closer")).toBe(
      "https://genius.com/search?q=Closer"));
});

// ── groupStationsByGenre ──────────────────────────────────────────────────────

describe("groupStationsByGenre", () => {
  const stations = [
    { name: "A", genres: ["House"] },
    { name: "B", genres: ["Chillout", "House"] },
    { name: "C", genres: ["Talk"] },
  ];

  it("places a single-genre station in exactly one group", () => {
    const groups = groupStationsByGenre(stations);
    const house = groups.find(g => g.genre === "House");
    expect(house.stations.map(s => s.name)).toContain("A");
    expect(groups.filter(g => g.stations.some(s => s.name === "A")).length).toBe(1);
  });

  it("places a multi-genre station once, under the first genre it matches in GENRE_ORDER", () => {
    // B is tagged ["Chillout", "House"] — listed Chillout-first in its own
    // genres array — but GENRE_ORDER puts House before Chillout, so B must
    // land under House only, not under the order its own array happens to use.
    const groups = groupStationsByGenre(stations);
    const house = groups.find(g => g.genre === "House").stations.find(s => s.name === "B");
    const chillout = groups.find(g => g.genre === "Chillout");
    expect(house).toBeDefined();
    expect(house.idx).toBe(1);
    expect(chillout).toBeUndefined(); // no Chillout-only station left once B is placed under House
  });

  it("never places the same station in two groups", () => {
    const groups = groupStationsByGenre(stations);
    const occurrences = groups.flatMap(g => g.stations.map(s => s.idx));
    expect(new Set(occurrences).size).toBe(occurrences.length);
  });

  it("orders output by GENRE_ORDER, not input order or alphabetical", () => {
    const groups = groupStationsByGenre(stations);
    const order = groups.map(g => g.genre);
    // House/Chillout appear before Talk in GENRE_ORDER even though the input
    // array lists a Talk-only station (C) before nothing — and "Talk" would
    // sort before "House" alphabetically, so this pins the actual fixed
    // sequence rather than an order that happens to agree with it by chance.
    expect(order).toEqual(GENRE_ORDER.filter(g => order.includes(g)));
    expect(order.indexOf("House")).toBeLessThan(order.indexOf("Talk"));
  });

  it("omits a genre with zero matching stations entirely", () => {
    // Not reachable with today's data (every taxonomy genre has >=1 station),
    // but the taxonomy is static while stations.json can change, so this
    // guards against a future edit that drops the last station in a genre.
    const groups = groupStationsByGenre(stations);
    expect(groups.some(g => g.genre === "Techno")).toBe(false);
  });

  it("carries the original array index, unaffected by position within the group", () => {
    const groups = groupStationsByGenre(stations);
    const talk = groups.find(g => g.genre === "Talk").stations[0];
    expect(talk.idx).toBe(2);
  });

  it("does not mutate or reorder the input array", () => {
    const copy = stations.map(s => ({ ...s }));
    groupStationsByGenre(stations);
    expect(stations).toEqual(copy);
  });
});

// ── logoBackgroundClass ───────────────────────────────────────────────────────

describe("logoBackgroundClass", () => {
  it("maps dark to the on-dark modifier", () =>
    expect(logoBackgroundClass("dark")).toBe(" on-dark"));

  it("maps light to the on-light modifier", () =>
    expect(logoBackgroundClass("light")).toBe(" on-light"));

  it("returns no modifier when the flag is absent", () =>
    expect(logoBackgroundClass(undefined)).toBe(""));

  it("is case-sensitive, so a typo falls back to the default card", () =>
    expect(logoBackgroundClass("Dark")).toBe(""));

  it("ignores unknown values", () =>
    expect(logoBackgroundClass("transparent")).toBe(""));

  it("is not fooled by inherited object keys", () =>
    expect(logoBackgroundClass("constructor")).toBe(""));
});

// ── tooltipPosition ───────────────────────────────────────────────────────────

describe("tooltipPosition", () => {
  const vp = { width: 1280, height: 800 };
  const tip = { width: 100, height: 30 };

  it("centres above the anchor when there is room", () =>
    expect(tooltipPosition({ top: 400, bottom: 440, left: 600, width: 40 }, tip, vp))
      .toEqual({ top: 362, left: 570, placement: "above" }));

  it("flips below when the anchor is near the top edge", () =>
    expect(tooltipPosition({ top: 10, bottom: 42, left: 600, width: 40 }, tip, vp))
      .toEqual({ top: 50, left: 570, placement: "below" }));

  it("clamps to the right edge for a button in the top-right corner", () =>
    expect(tooltipPosition({ top: 10, bottom: 42, left: 1250, width: 28 }, tip, vp).left)
      .toBe(1172));

  it("clamps to the left edge", () =>
    expect(tooltipPosition({ top: 400, bottom: 440, left: 0, width: 20 }, tip, vp).left)
      .toBe(8));
});

describe("posthogInitOptions", () => {
  it("sends events to the host it is given", () => {
    expect(posthogInitOptions("https://eu.i.posthog.com").api_host).toBe("https://eu.i.posthog.com");
  });

  it("keeps the visitor ID in memory, so nothing is written to the device", () => {
    // Switching to cookie/localStorage persistence would need a consent banner: fail loudly here first.
    expect(posthogInitOptions("h").persistence).toBe("memory");
  });

  it("never records sessions", () => {
    expect(posthogInitOptions("h").disable_session_recording).toBe(true);
  });
});

describe("listenSeconds", () => {
  it("rounds the listen to whole seconds", () => {
    expect(listenSeconds(1000, 4600)).toBe(4);
  });

  it("never reports negative time when the clock goes backwards", () => {
    expect(listenSeconds(5000, 1000)).toBe(0);
  });
});

describe("analyticsHeaders", () => {
  const loaded = (overrides = {}) => ({
    __loaded: true,
    get_distinct_id: () => "d1",
    get_session_id: () => "s1",
    ...overrides,
  });

  it("sends nothing when posthog-js never loaded (blocked, or make dev without a token)", () => {
    expect(analyticsHeaders(undefined)).toEqual({});
  });

  it("sends nothing before posthog.init() has run", () => {
    expect(analyticsHeaders({ __loaded: false })).toEqual({});
  });

  it("sends the visitor and session IDs once posthog-js is ready", () => {
    expect(analyticsHeaders(loaded())).toEqual({
      "X-POSTHOG-DISTINCT-ID": "d1",
      "X-POSTHOG-SESSION-ID": "s1",
    });
  });

  it("omits the session header when there is no session yet", () => {
    expect(analyticsHeaders(loaded({ get_session_id: () => undefined }))).toEqual({
      "X-POSTHOG-DISTINCT-ID": "d1",
    });
  });

  it("never lets an analytics failure break the fetch it decorates", () => {
    const broken = loaded({ get_distinct_id: () => { throw new Error("boom"); } });
    expect(analyticsHeaders(broken)).toEqual({});
  });
});

// ── nextListen ────────────────────────────────────────────────────────────────

// Feeds events through a nextListen implementation and records every emit, like the page's applyListen.
function runListen(impl, events) {
  let state = null;
  const emits = [];
  for (const [event, now] of events) {
    const r = impl(state, event, now);
    state = r.state;
    if (r.emit) emits.push(r.emit);
  }
  return { state, emits };
}
const played  = (station) => ({ event: "station_played",  properties: { station }, options: undefined });
const stopped = (station, s, options) => ({ event: "station_stopped", properties: { station, listen_seconds: s }, options });
const P = { type: "playing", station: "A" };
const beacon = { transport: "sendBeacon" };
const pageshow = (persisted, playing, station = "A") => ({ type: "pageshow", persisted, playing, station });
// [name, events as [event, nowMs], expected emits, expected final state]
const LISTEN_SCENARIOS = [
  ["start", [[P, 0]], [played("A")], { station: "A", startedAt: 0 }],
  ["pause from outside the player closes the listen", [[P, 0], [{ type: "pause" }, 5000]], [played("A"), stopped("A", 5)], null],
  ["resume opens a new listen", [[P, 0], [{ type: "pause" }, 5000], [P, 9000]], [played("A"), stopped("A", 5), played("A")], { station: "A", startedAt: 9000 }],
  ["rebuffer does not restart the listen", [[P, 0], [P, 3000], [P, 7000]], [played("A")], { station: "A", startedAt: 0 }],
  ["stop then pause emits one stop", [[P, 0], [{ type: "stop" }, 4000], [{ type: "pause" }, 4001]], [played("A"), stopped("A", 4)], null],
  ["ended closes the listen", [[P, 0], [{ type: "ended" }, 10000]], [played("A"), stopped("A", 10)], null],
  ["pagehide uses sendBeacon", [[P, 0], [{ type: "pagehide" }, 2000]], [played("A"), stopped("A", 2, beacon)], null],
  ["bfcache restore while playing reopens", [[P, 0], [{ type: "pagehide" }, 2000], [pageshow(true, true), 60000]], [played("A"), stopped("A", 2, beacon), played("A")], { station: "A", startedAt: 60000 }],
  ["bfcache restore while paused stays closed", [[P, 0], [{ type: "pagehide" }, 2000], [pageshow(true, false), 60000]], [played("A"), stopped("A", 2, beacon)], null],
  ["normal-load pageshow does nothing", [[pageshow(false, false, null), 0]], [], null],
  ["non-persisted pageshow while playing adds nothing", [[P, 0], [pageshow(false, true), 1000]], [played("A")], { station: "A", startedAt: 0 }],
  ["station switch reports the old station", [[P, 0], [{ type: "stop" }, 8000], [{ type: "playing", station: "B" }, 8500]], [played("A"), stopped("A", 8), played("B")], { station: "B", startedAt: 8500 }],
  ["final retry failure closes, later pause is silent", [[P, 0], [{ type: "error-final" }, 30000], [{ type: "pause" }, 30001]], [played("A"), stopped("A", 30)], null],
  ["first Play via fallback: stop with nothing open is silent", [[{ type: "stop" }, 0], [P, 100]], [played("A")], { station: "A", startedAt: 100 }],
  ["nothing selected opens nothing", [[{ type: "playing", station: null }, 0]], [], null],
  ["pagehide with no listen emits nothing", [[{ type: "pagehide" }, 0]], [], null],
  ["backwards clock reports 0 seconds", [[P, 5000], [{ type: "stop" }, 1000]], [played("A"), stopped("A", 0)], null],
  ["unknown event type is a no-op", [[P, 0], [{ type: "waiting" }, 1000]], [played("A")], { station: "A", startedAt: 0 }],
];

describe("nextListen", () => {
  it.each(LISTEN_SCENARIOS)("%s", (_name, events, emits, state) => {
    const r = runListen(nextListen, events);
    expect(r.emits).toEqual(emits);
    expect(r.state).toEqual(state);
  });

  it("passes no options outside pagehide", () => {
    const open = { station: "A", startedAt: 0 };
    const { emit } = nextListen(open, { type: "stop" }, 1000);
    // toEqual ignores undefined keys, so lock the contract explicitly: key present, value undefined.
    expect("options" in emit).toBe(true);
    expect(emit.options).toBeUndefined();
  });

  it("returns the same state object on a no-op", () => {
    const open = { station: "A", startedAt: 0 };
    expect(nextListen(open, P, 1).state).toBe(open);
  });
});

// Pulls one top-level inline function out of index.html. Relies on the inline style: 4-space indent, closing "    }" line.
function inlineFunction(html, name) {
  const m = html.match(new RegExp(`\\n    function ${name}\\([\\s\\S]*?\\n    }\\n`));
  if (!m) throw new Error(`inline ${name} not found in static/index.html`);
  return m[0];
}
const html = readFileSync(new URL("../../static/index.html", import.meta.url), "utf8");
// Same realm (runInThisContext) so returned objects compare with toEqual like the utils.js ones.
const inlineNextListen = vm.runInThisContext(
  `(() => {${inlineFunction(html, "listenSeconds")}${inlineFunction(html, "nextListen")} return nextListen; })()`
);

describe("inline nextListen in index.html matches utils.js", () => {
  it.each(LISTEN_SCENARIOS)("%s", (_name, events) => {
    expect(runListen(inlineNextListen, events)).toEqual(runListen(nextListen, events));
  });
});

// ── Spotify target dropdown ──────────────────────────────────────────────────

describe("playlistOptions", () => {
  it("is just Liked Songs and New playlist for an empty list", () =>
    expect(playlistOptions([])).toEqual([
      { value: LIKED_SONGS, label: "Liked Songs" },
      { value: NEW_PLAYLIST, label: "+ New playlist…" },
    ]));

  it("keeps order, with Liked first and New last", () => {
    const opts = playlistOptions([{ id: "a", name: "A" }, { id: "b", name: "B" }]);
    expect(opts.map((o) => o.value)).toEqual([LIKED_SONGS, "a", "b", NEW_PLAYLIST]);
    expect(opts[1].label).toBe("A");
  });
});

describe("savedLabel", () => {
  it("keeps the short label for Liked Songs", () => expect(savedLabel("Liked Songs")).toBe("Added ✓"));
  it("names a playlist target", () => expect(savedLabel("Chill")).toBe("Added to Chill ✓"));
});

describe("restoreTarget", () => {
  const pls = [{ id: "a" }];
  it("restores a known playlist", () => expect(restoreTarget("a", pls)).toBe("a"));
  it("falls back to Liked Songs for an unknown id", () => expect(restoreTarget("gone", pls)).toBe(LIKED_SONGS));
  it("falls back to Liked Songs for null", () => expect(restoreTarget(null, pls)).toBe(LIKED_SONGS));
  it("keeps Liked Songs", () => expect(restoreTarget(LIKED_SONGS, pls)).toBe(LIKED_SONGS));
});
