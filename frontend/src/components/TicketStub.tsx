/**
 * The booking link, as the stub torn off the bottom of a ticket.
 *
 * The label is never generic. The backend's booking service has a three-tier
 * fallback and the tiers promise different things: a real reservation, the
 * venue's own site, and a map search that is only a way to find the place. A
 * button reading "Book" over a Google Maps link is a small lie, and it is the
 * kind users remember.
 */

import { bookingLabel } from '../lib/format'
import type { BookingProvider } from '../api/types'

interface TicketStubProps {
  url: string
  provider: BookingProvider | null | undefined
  placeName: string
}

export function TicketStub({ url, provider, placeName }: TicketStubProps) {
  const label = bookingLabel(provider)
  const reserves = provider === 'resy' || provider === 'tock' || provider === 'opentable'

  return (
    <a
      href={url}
      target="_blank"
      rel="noreferrer noopener"
      className="group mt-3 block w-fit"
      // The visible label says the provider; the accessible name has to say
      // which venue it belongs to, since a screen reader user hitting the link
      // list gets four stubs and no context.
      aria-label={`${label} for ${placeName}`}
    >
      <span
        className={
          'stub-edge flex items-baseline gap-2 border-x-2 border-b-2 border-soot px-3 pb-1.5 pt-3 transition-transform duration-150 group-hover:-translate-y-px ' +
          (reserves ? 'bg-warm' : 'bg-stock-shade')
        }
      >
        <span className="font-ticket text-[0.7rem] font-bold uppercase tracking-[0.14em] text-soot">
          {label}
        </span>
        <span aria-hidden="true" className="font-ticket text-[0.7rem] text-soot">
          &rarr;
        </span>
      </span>
    </a>
  )
}
