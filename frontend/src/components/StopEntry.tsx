/**
 * One act on the bill.
 *
 * The billing hierarchy is doing real work, not costume: the first stop is
 * where the evening is anchored and gets the display face, the rest are
 * support and get the same information at a size you scan rather than read.
 * The ordinal is printed because it is the map pin's number, and the walk
 * between stops depends on the order.
 */

import { formatArrival, formatPrice, formatRating, formatType, relaxationBadge } from '../lib/format'
import { TicketStub } from './TicketStub'
import type { PlaceCard, Relaxation } from '../api/types'

const BILLING = ['Headlining', 'With', 'And'] as const

interface StopEntryProps {
  stop: PlaceCard
  position: number
  /** Relaxations for THIS stop's slot. Joined on slot, never on position. */
  relaxations: Relaxation[]
  onHover: (placeId: string | null) => void
  onSelect: (placeId: string) => void
  active: boolean
}

export function StopEntry({ stop, position, relaxations, onHover, onSelect, active }: StopEntryProps) {
  const arrival = formatArrival(stop.arrival_time)
  const meta = [formatType(stop.primary_type), formatRating(stop.rating), formatPrice(stop.price_level)].filter(
    (value): value is string => Boolean(value),
  )
  const headliner = position === 0

  return (
    <article
      onMouseEnter={() => onHover(stop.place_id)}
      onMouseLeave={() => onHover(null)}
      // Focus does what hover does. React's focus events bubble, so tabbing to
      // the venue name or its stub lights the matching pin -- without this the
      // map/bill connection existed only for people using a mouse.
      onFocus={() => onHover(stop.place_id)}
      onBlur={() => onHover(null)}
      // Not styling: the highlighted stop is a state a test can assert on
      // without reaching for a colour class.
      data-active={active ? 'true' : undefined}
      className={
        'paste-on border-b-2 border-soot/25 px-4 py-4 last:border-b-0 sm:px-5 ' +
        (active ? 'bg-stock-shade' : '')
      }
    >
      <div className="flex items-baseline justify-between gap-3">
        <p className="min-w-0 font-ticket text-[0.68rem] font-bold uppercase tracking-[0.2em] text-soot/70">
          <span className="mr-2 inline-flex h-5 w-5 items-center justify-center bg-hot text-stock">
            {position + 1}
          </span>
          {BILLING[Math.min(position, BILLING.length - 1)]}
        </p>
        {arrival ? (
          <p className="shrink-0 font-ticket text-[0.72rem] font-bold uppercase tracking-[0.12em] text-soot">
            Doors {arrival}
          </p>
        ) : null}
      </div>

      <h3 className="mt-1.5">
        <button
          type="button"
          onClick={() => onSelect(stop.place_id)}
          // The corpus is real, so the names are real: some are three words and
          // some are a restaurant, a hotel and a street in one line. Breaking
          // inside a word is ugly; a name pushing the panel sideways is worse.
          className={
            'text-left leading-[1.05] break-words text-soot hover:underline hover:decoration-hot hover:decoration-2 hover:underline-offset-4 ' +
            (headliner
              ? 'font-display text-[1.9rem] tracking-tight sm:text-[2.15rem]'
              : 'font-sans text-[1.4rem] font-extrabold tracking-tight')
          }
        >
          {stop.name}
        </button>
      </h3>

      {meta.length > 0 ? (
        <p className="mt-1 font-ticket text-[0.72rem] uppercase tracking-[0.1em] break-words text-soot/75">
          {meta.join('  ·  ')}
        </p>
      ) : null}

      {relaxations.length > 0 ? (
        <ul className="mt-2 flex flex-wrap gap-1.5">
          {relaxations.map((relaxation) => (
            <li key={`${relaxation.step}-${relaxation.detail}`}>
              {/* Rendered from `step`, never by reading the caveat prose. That
                  is the entire reason phase 05 added the structured half. */}
              <span
                title={relaxation.detail}
                className="inline-block border-2 border-soot bg-warm px-1.5 py-0.5 font-ticket text-[0.62rem] font-bold uppercase tracking-[0.12em] text-soot"
              >
                {relaxationBadge(relaxation.step)}
              </span>
            </li>
          ))}
        </ul>
      ) : null}

      <p className="mt-2 max-w-[52ch] text-[0.88rem] leading-relaxed break-words text-soot/85">
        {stop.rationale}
      </p>

      {stop.address ? (
        <p className="mt-1 font-ticket text-[0.7rem] leading-snug break-words text-soot/70">
          {stop.address}
        </p>
      ) : null}

      {stop.booking_url ? (
        <TicketStub url={stop.booking_url} provider={stop.booking_provider} placeName={stop.name} />
      ) : null}
    </article>
  )
}
