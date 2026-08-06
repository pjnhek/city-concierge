# 06 — Frontend rebuild (streaming-first)

**Goal:** A fresh Vite + React + **TypeScript** frontend built around the SSE contract
from phase 04: narrative streams in as tokens, map pins drop as each slot's candidates
resolve, itinerary + route render on the final event. Port the three proven v1 pieces;
regenerate all visuals.

**Prereqs:** Phase 04 merged (needs the SSE contract live). Parallel-safe with phase 05.

**Port from v1 (adapt, don't copy blindly):**
- `frontend/src/api/chat.js` → `src/api/chat.ts`, rewritten for SSE-over-POST
  (fetch + `ReadableStream` reader parsing `event:`/`data:` frames — **not** `EventSource`,
  which is GET-only). Keep its tested response-shape discipline.
- `frontend/src/state/places.js` + `state/chatTurn.js` reducers → TS, plus a new
  `streamReducer` handling the event sequence (`phase`→`candidates`→`delta`→`itinerary`→`done`).
- `MapView.jsx` wiring pattern: `@vis.gl/react-google-maps`, `APIProvider` key read at
  render time, graceful placeholder when `VITE_GOOGLE_MAPS_API_KEY` is missing, and the
  v1 lesson that a `DirectionsRenderer` must `setMap` on every effect re-run.

**Design pass:** before writing components, load the `ui-ux-pro-max` (or
`make-interfaces-feel-better`) skill in the executing session and pick one coherent
direction — the v1 look (inline style objects, CSS custom props) is not worth carrying.
Use Tailwind for v2 (utility CSS beats 15 inline-style objects for regenerated UI).

## Tasks

- [x] **1.** Scaffold `frontend/` (Vite react-ts template), Tailwind, vitest +
  testing-library. Commit. *(Vite 8, React 19, Tailwind v4 via `@tailwindcss/vite`,
  vitest 4, eslint 10. TypeScript pinned to 5.9 rather than 7: `typescript-eslint`
  declares `typescript <6.1.0`.)*
- [x] **2.** `src/api/chat.ts` SSE client + `streamReducer` — TDD with a fake
  `ReadableStream` fixture replaying a full event sequence (incl. mid-stream `error`).
  This is the highest-risk module; do it first. *(Split into `sse.ts` framing +
  `chat.ts` transport. 47 tests. The abort test found a real gap: nothing
  interrupted a pending `read()`, so cancellation depended on the transport tearing
  the body down.)*
- [x] **3.** Chat panel: streamed narrative rendering (append `delta` events), phase
  indicator ("finding spots…" per `phase` event) instead of a dead spinner. *(Plus
  per-slot candidate counts, and the `narrative_replaced` correction slip.)*
- [~] **4.** Map: pins from `candidates` events (dim), solidify to numbered stops on
  `itinerary`; route via Directions renderer. Keep-alive the v1 no-key fallback.
  *Built and unit-tested (cyan candidate pins, numbered magenta stop plates,
  `RouteInk` with a dashed straight-line fallback when Directions declines). The
  no-key path is verified live and is what ran throughout this phase. **The Google
  SDK path has not been seen in a browser**: no browser Maps key existed, and the
  three that do exist sit in a GCP project with billing unlinked (see PROGRESS.md).
  A new referrer-locked key was created; the live pass is outstanding.*
- [x] **5.** Itinerary panel: stop cards (name, time, rationale, booking link), caveats
  from `done`. *(Caveats are a pinned small-print block with a count; relaxations are
  badged per stop by joining on `slot`, which required adding `slot` to `PlaceCard`.)*
- [x] **6.** Multi-turn: round-trip `conversation_state` from `done` into the next request
  (opaque, one `useRef` — same discipline as v1). *(Held by reference in the reducer and
  read through an effect-synced ref; writing a ref during render is unsafe under
  concurrent rendering and eslint's react-hooks v7 rules reject it.)*
- [x] **7.** Polish pass with the design skill; empty/error/loading states for every
  region. PR. *(Direction "THE BILL", contract in `App.tsx`'s header, system in
  `DESIGN.md`. Running it live found three defects: a contrast floor breach on every
  muted label, the small print covering the itinerary at nine caveats, and a duplicate
  dietary caveat in the backend.)*

## Verification

```bash
cd frontend && npm test        # green, incl. SSE client fixture tests
npm run build                  # clean production build
# Manual (backend running with live keys):
npm run dev                    # then in browser:
#  - send a query: phase indicator changes; pins appear BEFORE narrative finishes;
#    narrative streams visibly; route draws; booking links work
#  - refinement turn ("make stop 2 cheaper"): only stop 2 changes on the map
#  - kill VITE_GOOGLE_MAPS_API_KEY: placeholder renders, chat still works
```

**Exit criteria:** all above verified (screen-record the manual pass for the PR). Perceived
latency note for the course demo: first visible activity < 1s even though total ~5s.

## Starter prompt

> Read `rebuild_plan/README.md`, `PROGRESS.md`, `rebuild_plan/06-frontend.md`, and the SSE
> contract in `rebuild_plan/04-pipeline-backend.md`. Execute phase 06. Load the
> ui-ux-pro-max skill for the design pass and show me 2 direction options before building
> components. TDD the SSE client and reducers; manual-verify the rest per the phase file.
