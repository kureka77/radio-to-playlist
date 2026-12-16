# PRD: Shareable Player Redesign

## 1. Problem Statement

Afterhours Éxitos only runs via `make dev` on Adrian's machine — there is no link that exists to send
anyone. On top of that, the station list is a flat, visually plain list with no genre/mood
grouping, so even Adrian has to already know which station he wants before clicking in; a friend
with no context has even less to go on. The cost of not solving this: the tool stays a personal
local utility that nobody else can ever actually open, no matter how useful it is.

## 2. Evidence

- Assumption — validated by the requester directly (Adrian is the primary user and reporting his
  own friction): the station list is "boring" and lacks genre grouping, and the app has no public
  URL today.
- Assumption — not yet validated with friends: that curated stations + an in-player Spotify save
  action is enough of a "switch" reason for a friend to prefer this over opening Spotify directly.
  This is the core thing the MVP is designed to test.

## 3. Thesis (why build it)

Right now even Adrian can't send this to anyone — there's nothing to click. Separately, the
station list doesn't help a first-time visitor (friend, not Adrian) pick something quickly: no
genre/mood grouping, no visual hierarchy, nothing that signals "this is curated, trust it."

**Why now:** the trigger is wanting to actually use this with friends, not keep it as a
local-only tool.

**Why this beats the alternative (switch test):** today, if a friend wants background music
while working late, they'd just open Spotify. The cope works fine for raw listening. What it
doesn't do is hand them a *curated* set of radio stations (Adrian has already done the work of
finding good ones, vs. a friend building a Spotify playlist from scratch) plus a one-click way to
capture a track they like into their own Spotify library without leaving the player. That's the
bet: curation + frictionless save beats "open Spotify and figure it out yourself."

**Copyright constraint (not a design decision, a guardrail):** the player streams existing
broadcaster feeds — it does not rehost or rebroadcast content. Sharing the link publicly must not
change that boundary. This PRD does not prescribe how the architecture enforces it, only that it
must remain true after this change ships.

## 4. Hypothesis

We believe **redesigning the station list (genre/mood grouping + visual refresh), adding a
prominent Spotify save action in the top section, and deploying the player to a public
DigitalOcean-hosted URL** will cause **friends Adrian shares the link with** to **open it, pick a
station without hesitating, and come back to it as background music while working late**,
resulting in **Afterhours Éxitos becoming something people in Adrian's circle actually use, not just
something that exists on his laptop**.

We'll know we're **RIGHT** if: at least a couple of the friends who received the link use it again
in the following 1-2 weeks, without being reminded.

We'll know we're **WRONG** if: friends open the link once when Adrian first sends it, and never
open it again.

## 5. Target User & JTBD

**Primary user:** a friend in Adrian's own circle — someone he'd personally send the link to, not
a stranger landing on a public site with no connection to him.

**JTBD:** When I'm **working late and want background music**, I want to **put on something good
without having to think about it or build a playlist myself**, so I can **stay focused and still
discover/save tracks I like**.

**Non-users (explicitly not for):**
- People who want on-demand playback or playlist control — that's Spotify's job, not this
  player's.
- Strangers/public audience with no relationship to Adrian — this is a "send the link to friends"
  product, not a public launch.

## 6. MVP

The thinnest end-to-end slice that can actually test the hypothesis — all three pieces are
required together, because "do friends return" can't be tested unless the app is both reachable
and good enough to return to:

1. Station list redesigned with genre/mood grouping and a visual refresh (replaces the current
   flat, plain list).
2. A visible, prominent Spotify save action in the top section of the player (not buried below
   the fold or inside a secondary menu).
3. The app deployed to a public URL on a DigitalOcean host, so there is an actual link to send.

Door check: deploying publicly on DigitalOcean is a **two-way door** here — low stakes (a handful
of friends, a cheap droplet), easy to take down or change if it doesn't land. No spike needed
before building.

## 7. Success Metrics

| Metric | Target | How measured |
|---|---|---|
| Returning friend usage | At least 2 of the friends sent the link return and use the player again within 1-2 weeks, unprompted | Adrian's own observation / asking friends directly (no analytics instrumentation specified by this PRD) |
| One-and-done rate | Low — most friends who open the link should not be one-time-only visitors | Same as above |

Note: this PRD does not specify analytics/tracking implementation — if usage needs to be measured
more precisely than "ask your friends," that's an engineering decision for the architecture phase.

## 8. Non-goals

- On-demand playback or playlist building/control — explicitly Spotify's job, not this player's.
- Reaching a public, non-friend audience — this is scoped to people Adrian would personally share
  the link with, not a general launch.
- Any change to how tracks are identified or sourced (ICY metadata / broadcaster playlist /
  Shazam fallback chain) — out of scope, this PRD is about presentation and reachability, not the
  identification pipeline.
- Rehosting or rebroadcasting station audio — the player must keep acting as a client of existing
  broadcaster streams.

## 9. Open Questions

- [x] How should stations be grouped — resolved in Architecture below: `genres: string[]` added
  to `stations.json` via a one-off LLM-assisted tagging pass, reviewed by Adrian.
- [x] Is "ask friends directly" sufficient for measuring the return-usage metric, or does this
  need lightweight analytics? Resolved — add a PostHog capture (see Architecture, Key decisions).
- [x] Exact domain/subdomain, and TLS approach (Caddy vs. certbot in front of the existing nginx
  container) — resolved: Caddy.
- [x] Session lifetime / cleanup policy for `spotify_sessions` rows — resolved: no cleanup for
  MVP (see Architecture, Missing pieces).

---

Architecture decisions for this PRD live in a separate document:
[Architecture: Shareable Player Redesign](shareable-player-redesign.architecture.md).

