# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Primary: a hiring engineer or technical reviewer, on a laptop, watching one or two
queries get typed. Their job is to judge whether the system is real, and their read
lasts a couple of minutes. Confirmed by the user, 2026-08-06.

The laptop is the scene that gets designed for. A phone must not break and must stay
usable, but it is not a first-class target and does not get equal design investment
(confirmed 2026-08-06).

Secondary, and genuinely served rather than simulated: a person planning an evening
in San Francisco. Every affordance must actually work (real corpus, real bookings,
real routing), because a demo that only survives a scripted path is the thing the
reviewer is looking for.

## Product Purpose

Turn one sentence ("dinner in the Mission then somewhere quiet for a drink") into an
ordered, timed, walkable itinerary of real San Francisco places, and say out loud
everything it could not do while getting there. Success is a reviewer who understands
the architecture without a narrator.

## Positioning

Two things a neighboring product could not truthfully copy:

1. **It admits its compromises.** The pipeline emits `caveats` (prose) and
   `relaxations` (structured: `{slot, step, detail}` where step is
   `radius | specificity | price | slot_dropped`). Every widened search radius,
   loosened price ceiling and dropped stop is reported. A stop that fails validation
   after repair and a bounded retry is dropped rather than shipped, and the prose is
   rewritten so it never describes a venue that is not in the plan. The whole backend
   is built to prevent the silent compromise.
2. **It shows its work while working.** Answering takes 4-6 seconds, but the first
   frame lands in ~0.2s and the map can draw candidate pins before the composer has
   written a word. The intermediate events are the product, not a loading state.

## Operating Context

One HTTP request per turn: `POST /chat`, streamed as Server-Sent Events (SSE over
POST, not `EventSource`, because the body carries the message plus the prior
itinerary). The event sequence, in order:

| event | payload | note |
|---|---|---|
| `phase` | `{phase: parsing\|retrieving\|composing\|validating\|routing}` | may repeat (`composing` and `validating` recur across compose attempts) |
| `candidates` | `{slot, places:[{place_id,name,lat,lng}]}` | one per slot, fires BEFORE composing |
| `delta` | `{text}` | narrative prose, token by token |
| `narrative_replaced` | `{text}` | rare, load-bearing: REPLACE the streamed prose, never append |
| `itinerary` | `{stops:[PlaceCard], narrative}` | |
| `done` | `{conversation_state, caveats, unresolved_checks, relaxations}` | |
| `error` | `{detail}` | terminal, in-band, because the response already returned 200 |

`conversation_state` is the serialized prior itinerary. It is round-tripped verbatim
on the next turn: the server reads `stops[].arrival_time` off it to hold the plan's
start time across a refinement.

**How a reviewer reaches it** (confirmed 2026-08-06). One Oracle A1 box serves
everything: Caddy terminates TLS and serves the built frontend, FastAPI runs behind
it, Postgres is bound to localhost. Frontend and API are same-origin, so CORS never
enters the picture.

No domain will be purchased. Oracle's free tier assigns no public hostname to a
compute instance (`*.oraclevcn.com` resolves inside the VCN only), so the public name
comes from a free provider: DuckDNS, or `<public-ip>.sslip.io`. Either gets a valid
Let's Encrypt certificate over HTTP-01. Which one is phase 07's call; DuckDNS is the
better of the two, because a name survives the instance changing its IP.

The consequence that binds design: the address bar will read as hobby infrastructure.
The surface has to earn its credibility on its own and cannot borrow any from the URL.

## Capabilities and Constraints

- Corpus: 5,855 real San Francisco places with embeddings, Postgres 18 + pgvector.
- An itinerary can legitimately be SHORTER than requested, or EMPTY with a narrative
  and caveats explaining why. Both are correct answers, not errors.
- `unresolved_checks` is a list of internal check names. Diagnostic, never rendered
  raw to a user.
- Walking budget is reported, not enforced (recorded product call, PROGRESS.md
  2026-08-06). Roughly 1 city-wide request in 5 exceeds it and says so.
- `GOOGLE_DIRECTIONS_API_KEY` is empty in local development, so backend arrival times
  are haversine estimates. The map's own Directions render is a separate browser-side
  key (`VITE_GOOGLE_MAPS_API_KEY`).
- No LLM agent loop, no model registry: two model calls (three at most) per request.
- The public deployment is **rate-limited to a bounded spend** (confirmed 2026-08-06).
  Every turn spends the owner's OpenAI key, and anyone holding the URL can spend it.
  A visitor who hits the cap must get a designed, specific answer that says so, in the
  product's own voice. It is a state the system chose, not a failure, so it is never
  rendered as a generic error. Whether the limit is per IP, per day, or both is
  phase 07's call and is not yet decided.

## Brand Commitments

Name: City Concierge. No logo, wordmark or palette is inherited: the v1 look
(inline style objects over CSS custom properties) is explicitly not being carried
forward. Copy voice follows the backend's: plain, specific, never overclaiming.

## Evidence on Hand

Real and usable in the build: the live corpus, live booking deep-links
(`resy | tock | opentable | google_maps | unknown`, four different affordances),
real ratings and price levels, real arrival times.

Deliberately absent, and not to be fabricated: user reviews, photography of venues,
user counts, any latency or quality number not produced by `evals/` or
`scripts/smoke_chat.py`. `user_query_log` is empty and always has been, so no
"popular searches" or demand signal exists to display.

## Product Principles

1. An itinerary is never rendered without its caveats. Design for a caveat list that
   is sometimes four items long, not for a decorative footnote.
2. Intermediate state is content. A spinner until the final event throws away the
   architecture and the perceived-latency win.
3. Never show the user something the server has superseded. `narrative_replaced`
   replaces; it does not append.
4. Fewer stops than asked for, or none, is an answer. Render it as one.
5. The server owns the schema. `conversation_state` goes back verbatim, including
   fields the UI does not render.

## Accessibility & Inclusion

Streaming text must be announced without spamming a screen reader on every token
(one polite live region per phase change and one for the settled narrative, not per
`delta`). Colour is never the only carrier of a caveat's severity. Full keyboard path
from the composer to a stop card to its booking link.
