/**
 * The itinerary panel: the bill itself.
 *
 * Three states this has to render as first-class answers rather than as
 * failures, because the pipeline produces all three on purpose:
 *
 *  - fewer stops than were asked for, with the small print saying which slot
 *    could not be filled;
 *  - NO stops at all, with a narrative and caveats explaining why. That is a
 *    correct answer to an over-constrained question, not an error;
 *  - a plan from the previous turn, still on screen while the next one
 *    streams, so a refinement does not blank the panel for five seconds.
 */

import { SmallPrint } from './SmallPrint'
import { StopEntry } from './StopEntry'
import { selectRelaxationsForSlot, type StreamState } from '../state/streamReducer'

interface BillProps {
  state: StreamState
  activeId: string | null
  onHover: (placeId: string | null) => void
  onSelect: (placeId: string) => void
}

export function Bill({ state, activeId, onHover, onSelect }: BillProps) {
  const streaming = state.status === 'streaming'
  // The previous turn's plan, held while the next one is still being written.
  const superseded = streaming && !state.itineraryReceived && state.stops.length > 0

  const slotsOnTheBill = new Set(state.stops.map((stop) => stop.slot))
  // A relaxation for a slot with no stop -- most often a dropped one -- has no
  // entry to sit beside, so it goes in the small print instead of vanishing.
  const orphaned = state.relaxations.filter((relaxation) => !slotsOnTheBill.has(relaxation.slot))

  return (
    <section
      aria-label="Itinerary"
      className="flex min-h-0 flex-col border-l-0 border-ink-700 bg-stock lg:border-l-2"
    >
      <header className="flex items-baseline justify-between gap-3 border-b-4 border-soot px-4 py-3 sm:px-5">
        <h2 className="font-display text-lg leading-none tracking-tight text-soot">
          Tonight&rsquo;s bill
        </h2>
        {superseded ? (
          <p className="font-ticket text-[0.64rem] font-bold uppercase tracking-[0.14em] text-soot/70">
            Previous plan
          </p>
        ) : state.stops.length > 0 ? (
          <p className="font-ticket text-[0.64rem] font-bold uppercase tracking-[0.14em] text-soot/70">
            {state.stops.length} {state.stops.length === 1 ? 'stop' : 'stops'}
          </p>
        ) : null}
      </header>

      <div className={'lg:min-h-0 lg:flex-1 lg:overflow-y-auto ' + (superseded ? 'opacity-55' : '')}>
        {state.stops.length > 0 ? (
          state.stops.map((stop, index) => (
            <StopEntry
              key={stop.place_id + stop.slot}
              stop={stop}
              position={index}
              relaxations={selectRelaxationsForSlot(state, stop.slot)}
              onHover={onHover}
              onSelect={onSelect}
              active={activeId === stop.place_id}
            />
          ))
        ) : (
          <EmptyBill state={state} />
        )}
      </div>

      <SmallPrint caveats={state.caveats} orphanedRelaxations={orphaned} />
    </section>
  )
}

function EmptyBill({ state }: { state: StreamState }) {
  if (state.status === 'idle') {
    return (
      <Placard
        heading="No bill yet"
        body="Ask for an evening and the stops appear here as they are chosen, with the reasoning and whatever had to be compromised to get them."
      />
    )
  }

  if (state.status === 'failed') {
    return (
      <Placard
        heading="The plan did not finish"
        body="Nothing was booked and nothing was lost. The detail is under the write-up on the left; asking again is safe."
      />
    )
  }

  if (state.status === 'streaming') {
    return (
      <Placard
        heading="Casting"
        body="Candidates are being gathered. They land on the map before anything is chosen, which is why pins appear before the write-up does."
      />
    )
  }

  // Settled with zero stops. Not a failure: the request was answered, and the
  // answer was that nothing in the city fits it. The small print below carries
  // the reason and stays visible.
  return (
    <Placard
      heading="Nothing fit"
      body="Every candidate failed a constraint that cannot be loosened — an opening hour, a dietary requirement, or a place being permanently closed. The small print says which."
    />
  )
}

function Placard({ heading, body }: { heading: string; body: string }) {
  return (
    <div className="px-4 py-6 sm:px-5">
      <p className="font-ticket text-[0.68rem] font-bold uppercase tracking-[0.2em] text-soot/70">
        {heading}
      </p>
      <p className="mt-2 max-w-[46ch] text-[0.88rem] leading-relaxed text-soot/80">{body}</p>
    </div>
  )
}
