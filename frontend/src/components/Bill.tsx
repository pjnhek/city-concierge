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
  // The previous turn's plan, held while THIS turn has not produced one of its
  // own. It is not enough to check for a stream in flight: a refinement that
  // fails or gets stopped leaves the old evening on the panel, and presenting
  // it at full strength answers the new question with the old answer.
  const superseded =
    !state.itineraryReceived &&
    state.stops.length > 0 &&
    (streaming || state.status === 'failed' || state.status === 'cancelled')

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
          // A stamp, not a caption. This label is the only thing telling the
          // reader that the plan under it answers a question they have already
          // moved past, and at the weight of the stop count it was the quietest
          // element on the panel doing the loudest job.
          <p className="shrink-0 border-2 border-soot bg-warm px-1.5 py-0.5 font-ticket text-[0.64rem] font-bold uppercase tracking-[0.14em] text-soot">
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

      {/* Dimmed WITH the stops, never on its own. These caveats qualify the
          plan above them, so leaving the marigold at full strength beside a
          faded itinerary made the loudest block on the panel look like the
          answer to the question that just failed. Equal, which is what
          "never quieter than the itinerary it qualifies" actually asks for. */}
      <SmallPrint
        caveats={state.caveats}
        orphanedRelaxations={orphaned}
        superseded={superseded}
      />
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
        // Not "on the left": on a phone the write-up is above this panel, not
        // beside it, and a direction that is wrong on the smaller screen is
        // worse than no direction at all.
        body="Nothing was booked and nothing was lost. The notice with the write-up says what happened and offers the request again."
      />
    )
  }

  if (state.status === 'cancelled') {
    return (
      <Placard
        heading="Stopped"
        body="You ended the request before it produced a bill. Nothing was kept from it; ask again whenever you like."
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
