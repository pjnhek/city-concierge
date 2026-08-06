/**
 * The poster's head: who is presenting, where, and on what night.
 *
 * The date comes from the itinerary's own first arrival time rather than from
 * the browser clock. On a plan for tomorrow evening those are different days,
 * and a dateline that disagrees with the door times printed below it is worse
 * than no dateline.
 */

import { formatDay } from '../lib/format'
import type { PlaceCard } from '../api/types'

export function Masthead({ stops }: { stops: PlaceCard[] }) {
  const dateline = formatDay(stops.find((stop) => stop.arrival_time)?.arrival_time)

  return (
    <header className="split-fountain keyline">
      <div className="flex flex-wrap items-baseline justify-between gap-x-6 gap-y-1 px-5 py-3 sm:px-7">
        <h1 className="font-display text-2xl leading-none tracking-tight text-soot sm:text-[1.75rem]">
          City Concierge
        </h1>
        <p className="font-ticket text-[0.72rem] font-bold uppercase tracking-[0.22em] text-soot">
          San Francisco
          {dateline ? <span className="ml-3">{dateline}</span> : null}
        </p>
      </div>
    </header>
  )
}
