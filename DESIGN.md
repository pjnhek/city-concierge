# Design

<!-- impeccable:design-schema 1 -->

Scope: the `frontend/` web client. The Python service has no visual surface.

## The world: THE BILL

San Francisco dance-hall poster grammar, in the Fillmore / Avalon lineage, held to
task discipline. The reasoning is not decorative: an evening out **is** a bill of
acts, and the poster is the artifact that tradition built to communicate an ordered
lineup, a venue and a door time densely, at a glance. Every load-bearing behavior of
this product already has a name in that world.

| product behavior | the world's own notation |
|---|---|
| ordered stops with arrival times | the billing hierarchy: headliner, then support |
| `caveats` | the small-print block at the foot of the sheet |
| `narrative_replaced`, dropped stop | a correction slip pasted over the affected line |
| booking deep-link | a perforated ticket stub |
| candidate pins, pre-composition | the second ink, unresolved |
| `phase` | the marquee status line |

**What it refuses:** the chat-rail-plus-full-bleed-map-plus-white-rounded-cards
arrangement every product in this category ships, and the warm-editorial travel
magazine that is its predictable opposite.

## Color

Strategy: **Committed.** Saturated ink owns whole regions. The page ground is printing
ink, not paper; paper appears only where sustained reading happens, which is the
physical truth of a poster pasted on a dark wall.

The use scene decided dark-vs-light and then overrode it in one place: a reviewer
reads this on a laptop in daytime office light, so every string longer than a label
sits on paper stock at high contrast, inside an ink-ground page.

| token | value | role |
|---|---|---|
| `--ink-900` | `#15101A` | page ground. Ink black with a violet cast, never pure black |
| `--ink-800` | `#201829` | raised ink: rails, the map well |
| `--ink-700` | `#2E2339` | hairline rules on ink |
| `--stock` | `#F4EAD5` | poster stock. The bill, stop cards, the narrative |
| `--stock-shade` | `#E3D5B8` | stock in shadow, stub perforations |
| `--hot` | `#E2286B` | first ink. Committed, decided, present |
| `--warm` | `#F2A007` | second half of the split fountain; the small-print field |
| `--cool` | `#17BEBB` | third ink. **Unresolved**: candidates, in-flight phases |
| `--soot` | `#1A1119` | text on stock and on `--warm` |

`--hot` and `--cool` are a semantic pair, not a palette pair: cyan means the system
has not committed yet, magenta means it has. A candidate pin that turns from cyan to
magenta is reporting a state change, and no element may use either hue against that
meaning.

The split fountain (`--hot` → `--warm` at 100deg) is a real two-ink roll, not a
gradient effect. It appears exactly twice: the masthead band and the primary action.
Anywhere else it is decoration.

## Type

Three faces, each with a job no other could do.

- **Ultra** — display only. An ultra-heavy Egyptian slab in the wood-type poster
  register. The masthead and the headliner's name. Capped at `4rem`; this is an
  Operate surface and display type here names things, it does not perform.
- **Archivo Variable** — every interface string. Billing lines run tight all-caps at
  weight 700+; body runs 400 at 15-16px, measure capped near 68ch.
- **Courier Prime** — box-office paper. Times, ratings, prices, walking distances,
  stub text, place ids. Monospace here is measurement and ticket stock, never a
  costume for "technical".

Faces load from `@fontsource*` packages, self-hosted. No CDN request, no external
font host.

## Components

- **Masthead band** — split-fountain field, product name in Ultra, city and date in
  Courier Prime, closed by a 3px `--soot` keyline.
- **Marquee** — the phase indicator. `--cool`, Courier Prime, one line, names the
  stage in the product's language ("searching the city"), never a spinner. Every
  terminal state closes the line rather than leaving it on the last stage that ran,
  which was true and read as still working: a finished turn says "bill printed", or
  "nothing to print" when the answer was that nothing fits. A halted turn drops to
  `--fade` and reads "stopped · building the bill": the strip keeps the stage it
  reached, because a failure in `retrieving` and one in `routing` are different
  problems, but it never stays lit in the in-flight ink. A turn that failed before its
  first stage shows no strip at all. Carries the one Stop control, right aligned, only
  while a turn is in flight.
- **Billing block** — the itinerary. Stop 1 is `HEADLINING` with its name in Ultra;
  later stops are `WITH` / `AND` in Archivo 800. Ordinals are printed because they
  carry route order and match the map pin numbers.
- **Ticket stub** — booking links. A perforated edge (`repeating-linear-gradient`
  plus notch masks), one variant per provider, and the three-tier fallback keeps
  three different labels because they are three different affordances.
- **Small-print block** — caveats. `--soot` on `--warm`, heavy top rule, headed
  `SMALL PRINT`. Never collapsed, never behind a disclosure, never truncated.
  Designed to hold four items without apology.
- **Correction slip** — pastes over on `narrative_replaced` and on a dropped stop.
  Slight rotation, real offset shadow, and it says what changed.
- **Notice** — the turn that produced no bill, pasted on in the same slip family.
  Written from the failure's kind, in two registers that must not be mixed. A HOUSE
  POLICY (the rate limit) prints `--soot` on `--warm`, the small print's own field,
  because the deployment chose it and nothing broke; it carries a countdown in Courier
  Prime and holds its action shut until the doors reopen. A FAULT prints on `--ink-800`
  behind a `--hot` keyline. Both stamp the kind in one tracked word, print the raw
  cause underneath in Courier Prime, and offer exactly one action — omitted entirely
  when asking again cannot help, as it cannot for a request the server refused.

## Motion

One authored moment: **the paste-on**. A correction slip and a newly committed stop
both arrive by pasting down — a short rotate-and-settle with an exponential ease-out
from an already-visible default. Candidate ink dots drop staggered on the map.
Nothing else animates. `prefers-reduced-motion` replaces both with an instant state
change, never a fade.

## The map

Google's tiles arrive in Google's visual world, and the honest way to sit them in
this one is as an inset plate rather than a tinted layer. `colorScheme` is LIGHT:
the map is paper, like every other surface here that carries something to read.
Dark was tried first and looked at, and Google's dark scheme against the ink ground
produced a map whose labels sat a few percent off the page background -- the whole
well read as a void. Route and markers use the poster inks directly, so the only
thing overlaid on the tiles is information.
When `VITE_GOOGLE_MAPS_API_KEY` is absent the region becomes a printed plate: the
stops listed in billing order with their coordinates in Courier Prime, which is
information the map would have carried anyway. It is a degraded surface, not a
disabled one, and it says which variable is missing. The plate also catches the
deployed failure: a browser key is referrer-restricted, so Google's script can load
and then refuse the first time the app answers on a new hostname. That prints the
same plate with different words, because a missing variable is something to go and
set and a refused key is something to go and allow.

## Rules that outrank the world

1. Legibility wins every conflict with the poster voice. Body and placeholder text
   holds 4.5:1; labels hold 3:1.
2. Caveats are never styled quieter than the itinerary they qualify.
3. No element may contradict the `--hot` / `--cool` commitment semantics.
4. `unresolved_checks` never reaches the page.
5. A limit the deployment chose prints on the notice field, never in the fault
   register, and a turn the user stopped prints as neither. Only something that
   actually broke gets the committed keyline.
6. Every failure prints its raw cause. The kind decides the sentence and the next
   move; it never replaces the evidence, because the server's own words are the one
   detail that makes a failure fixable.
