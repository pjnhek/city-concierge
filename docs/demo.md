# Recording the README demo

The one thing a recruiter will actually look at. Aim for a **GIF under 8 MB** that shows
the whole loop in 15–25 seconds, autoplaying silently in the README.

## Before you hit record

```bash
docker start cc-pg
DATABASE_URL=postgresql://cc:localdev@127.0.0.1:5435/city_concierge make dev   # terminal 1
cd frontend && npm run dev                                                     # terminal 2
```

Open **`http://localhost:5173`** — not `127.0.0.1:5173`. The Google Maps browser key is
referrer-locked to `localhost:5173`, and on the wrong host the map silently falls back to
the printed-plate placeholder. That fallback is a designed state, so nothing will look
broken; you will just have recorded a demo with no map.

Then:

- **Resize the window to 1280×800.** Bigger records fine and reads as an unreadable
  postage stamp in a GIF.
- **Hide anything personal** — bookmarks bar, other tabs, notifications. `⌘⇧B` hides
  bookmarks; turn on Do Not Disturb.
- **Do one throwaway run first.** It warms the connection pool and lets you check the
  answer is good before you commit to recording it.

## The script — one turn, then a refinement

The refinement is what separates this from a search box. Don't skip it.

1. Land on the empty state. Hold ~1 s so the layout registers.
2. Type: **`vegan dinner in the Mission around 7, then somewhere quieter for a drink`**
   Type it live — the streaming is the point, and a paste looks like a cut.
3. Let it stream. Do not touch anything: the stage strip, the candidate plates and the
   narrative appearing token by token *are* the demo. ~5 s.
4. Hold ~2 s on the finished plan — stops, walking times, map route, caveats.
5. Send a refinement: **`make the second stop cheaper`**
6. Hold ~2 s on the updated plan. End.

If a run produces a boring answer (no caveats, no interesting relaxation), record again.
A visible caveat is worth more than a clean plan — it shows the honesty surface, which is
the part nobody else's demo has.

## Recording

**macOS built-in** — no install:

`⌘⇧5` → **Record Selected Portion** → drag around the browser viewport only (exclude the
URL bar and your tabs) → Record → stop from the menu bar. Saves a `.mov` to the Desktop.

**Better cursor** — `brew install --cask kap`. Kap records straight to GIF, and its
cursor rendering is noticeably cleaner. Export at **1000 px wide, 15 fps**.

## Converting to a GIF that isn't 40 MB

```bash
brew install ffmpeg gifsicle

ffmpeg -i demo.mov -vf "fps=15,scale=1000:-1:flags=lanczos,split[s0][s1];\
[s0]palettegen=max_colors=192[p];[s1][p]paletteuse=dither=bayer:bayer_scale=3" \
  -loop 0 docs/demo.gif

gifsicle -O3 --lossy=60 docs/demo.gif -o docs/demo.gif
du -h docs/demo.gif
```

Over 8 MB? In order: cut the clip shorter, drop to `fps=12`, then `scale=800`. Lower the
resolution last — text going unreadable defeats the purpose.

## Wiring it into the README

Replace the `<!-- DEMO: ... -->` comment near the top with:

```markdown
![City Concierge planning an evening, streaming, then refining it](docs/demo.gif)
```

Then commit `docs/demo.gif`. It is a build artifact, but GitHub only renders images it
hosts, so it has to be in the repo.

Write real alt text. Some people reading your README use a screen reader, and
`![demo](demo.gif)` tells them nothing.

## Also worth capturing

A **static PNG** of a finished itinerary, for places a GIF won't autoplay — LinkedIn,
a PDF portfolio, a slide. `⌘⇧4` then space, then click the window.

If you want a second GIF, record **the failure state**: stop the backend and send a query.
The house notice naming the failure kind — rather than a spinner that never resolves — is
a genuinely uncommon thing to show, and it is already built.

## Once it is deployed

Re-record against the real URL with the address bar **visible**. A demo on a public
hostname is worth more than the same demo on `localhost`, and until then the recording
should not imply otherwise.
