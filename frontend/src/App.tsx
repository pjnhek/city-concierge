/**
 * THE BILL
 *
 * THESIS: an evening out is a bill of acts, so it is set as one -- an ordered
 * lineup with door times and a small-print block that prints what the system
 * could not promise. It refuses the chat-rail-plus-full-bleed-map-plus-white-
 * cards arrangement this category always ships, and the warm editorial travel
 * magazine that is its predictable opposite.
 *
 * OWN-WORLD: San Francisco dance-hall poster grammar. Ink ground, poster stock
 * where reading happens, a split-fountain masthead, heavy keylines, ticket
 * stubs with a torn edge, a correction slip pasted over what changed. Magenta
 * means committed, cyan means still being considered, marigold is the notice
 * field. Ultra for the headliner, Archivo for interface, Courier Prime for
 * times and stubs.
 *
 * STORY: the visitor asks for an evening in a sentence, watches the system
 * find places before it has written a word about them, reads the plan, and --
 * this is the part that matters -- reads what it had to give up to make it.
 *
 * FIRST VIEWPORT: split-fountain masthead across the top. Three columns
 * beneath it: the ask rail (stage indicator, streamed write-up, composer
 * pinned to the bottom), the map well, and the bill. The primary action sits
 * at the bottom of the left rail, where the request is typed.
 *
 * FORM: SF dance-hall poster, candidate 5 of the resonance-ordered list,
 * assigned by seed key 78b09f54, staged as the poster sheet itself rather than
 * as an app frame quoting one.
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { Bill } from './components/Bill'
import { Composer } from './components/Composer'
import { Marquee } from './components/Marquee'
import { Masthead } from './components/Masthead'
import { MapWell } from './components/MapWell'
import { Narrative } from './components/Narrative'
import { Notice } from './components/Notice'
import { useChatTurn } from './state/useChatTurn'

export default function App() {
  const { state, request, past, send, retry, cancel } = useChatTurn()
  const [activeId, setActiveId] = useState<string | null>(null)
  const narrativeRef = useRef<HTMLDivElement>(null)

  const streaming = state.status === 'streaming'

  // Keep the newest prose in view as it streams, but never yank the page while
  // someone is reading back through an earlier turn.
  useEffect(() => {
    if (!streaming) return
    const rail = narrativeRef.current
    if (!rail) return
    const atBottom = rail.scrollHeight - rail.scrollTop - rail.clientHeight < 120
    if (atBottom) rail.scrollTop = rail.scrollHeight
  }, [state.narrative, streaming])

  // A notice arrives at the foot of the rail, which after two or three turns is
  // below the fold -- and the recovery lives inside it. The streaming scroll
  // above cannot cover this: the turn is over by the time the notice exists.
  // Unconditional, unlike that one, because a failure is worth interrupting a
  // read for and there is nothing further down to lose your place in.
  useEffect(() => {
    if (!state.failure) return
    const rail = narrativeRef.current
    if (rail) rail.scrollTop = rail.scrollHeight
  }, [state.failure])

  const handleSelect = useCallback((placeId: string) => {
    setActiveId((current) => (current === placeId ? null : placeId))
  }, [])

  return (
    <div className="flex min-h-dvh flex-col bg-ink-900 lg:h-dvh lg:overflow-hidden">
      <Masthead stops={state.stops} />

      <main className="grid min-h-0 flex-1 grid-cols-1 lg:grid-cols-[minmax(20rem,25rem)_minmax(0,1fr)_minmax(21rem,27rem)]">
        <section
          aria-label="Conversation"
          className="flex min-h-0 flex-col border-b-2 border-ink-700 lg:border-b-0 lg:border-r-2"
        >
          <Marquee
            phase={state.phase}
            candidates={state.candidates}
            status={state.status}
            stopCount={state.stops.length}
            onStop={cancel}
          />

          <div ref={narrativeRef} className="lg:min-h-0 lg:flex-1 lg:overflow-y-auto">
            {request ? (
              <Narrative
                request={request}
                narrative={state.narrative}
                replaced={state.narrativeReplaced}
                streaming={streaming}
                past={past}
              />
            ) : (
              <Opening />
            )}

            {/* The failure surface. Written from the kind, because a house
                that is full, a box that is down and a request that was refused
                need three different sentences and three different next moves. */}
            {state.failure ? <Notice failure={state.failure} onRetry={retry} /> : null}
          </div>

          {/* One announcement per settled turn. The narrative itself is not a
              live region: it arrives token by token, and announcing every
              fragment would read the write-up aloud one word at a time. */}
          <p aria-live="polite" className="sr-only">
            {state.status === 'settled'
              ? `Plan ready. ${state.stops.length} ${state.stops.length === 1 ? 'stop' : 'stops'}. ${
                  state.caveats.length
                } ${state.caveats.length === 1 ? 'note' : 'notes'} in the small print.`
              : ''}
          </p>

          <Composer onSend={send} streaming={streaming} showOpeners={!request} />
        </section>

        <MapWell state={state} activeId={activeId} onSelect={handleSelect} />

        <Bill state={state} activeId={activeId} onHover={setActiveId} onSelect={handleSelect} />
      </main>
    </div>
  )
}

function Opening() {
  return (
    <div className="px-5 py-6 sm:px-7">
      <p className="font-display text-[1.6rem] leading-[1.1] tracking-tight text-stock">
        One sentence in.
        <br />
        <span className="text-warm">A whole evening out.</span>
      </p>
      <p className="mt-3 max-w-[46ch] text-[0.92rem] leading-relaxed text-stock-shade">
        Real San Francisco places, in walking order, with the time you should turn up. It
        will also tell you what it had to give up to get there — a search it widened, a
        budget it went over, a stop it could not fill.
      </p>
      <p className="mt-3 max-w-[46ch] font-ticket text-[0.7rem] uppercase leading-relaxed tracking-[0.1em] text-fade">
        Places land on the map before the write-up starts.
      </p>
    </div>
  )
}
