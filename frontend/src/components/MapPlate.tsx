/**
 * The map region when there is no map.
 *
 * Deliberately not a disabled state or an error. It prints the same
 * information the map would have carried -- the stops in billing order, their
 * coordinates, the straight-line distance between them -- and names what would
 * turn it back into a map. Everything else on the page keeps working, because
 * the tiles are a rendering detail and the plan is not.
 *
 * Two ways to get here, and they need different words. No key configured is a
 * local development state. Google's script loading and then refusing is a
 * DEPLOYED state: a browser key is restricted by referrer, and the day this
 * app answers on a new hostname is the day that restriction stops matching.
 * Both print the plate; only one of them is something to go and fix.
 */

import { formatArrival } from '../lib/format'
import type { PlaceCard } from '../api/types'

const EARTH_RADIUS_M = 6_371_000

/** Haversine, matching `app/geo.py`. Straight-line, and labelled as such. */
function straightLineMeters(a: PlaceCard, b: PlaceCard): number | null {
  if (
    typeof a.latitude !== 'number' ||
    typeof a.longitude !== 'number' ||
    typeof b.latitude !== 'number' ||
    typeof b.longitude !== 'number'
  ) {
    return null
  }
  const toRad = (deg: number): number => (deg * Math.PI) / 180
  const dLat = toRad(b.latitude - a.latitude)
  const dLng = toRad(b.longitude - a.longitude)
  const h =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(toRad(a.latitude)) * Math.cos(toRad(b.latitude)) * Math.sin(dLng / 2) ** 2
  return 2 * EARTH_RADIUS_M * Math.asin(Math.min(1, Math.sqrt(h)))
}

export type PlateReason = 'missing-key' | 'load-failed'

export function MapPlate({ stops, reason }: { stops: PlaceCard[]; reason: PlateReason }) {
  return (
    // Flows from the top rather than justifying to both ends: on a tall
    // viewport `justify-between` stranded the notice at the ceiling and the
    // stops at the floor with a screen of nothing between them.
    <section
      aria-label="Route"
      className="flex min-h-[18rem] flex-col gap-6 bg-ink-800 px-5 py-6 sm:px-7 lg:overflow-y-auto"
    >
      <div>
        <h2 className="font-ticket text-[0.7rem] font-bold uppercase tracking-[0.22em] text-warm">
          Printed plate
        </h2>
        {reason === 'missing-key' ? (
          <>
            <p className="mt-2 max-w-[46ch] text-[0.86rem] leading-relaxed text-stock-shade">
              No Google Maps key is configured, so the route is set in type rather than drawn.
              The plan itself is unaffected.
            </p>
            <p className="mt-2 font-ticket text-[0.72rem] text-cool">VITE_GOOGLE_MAPS_API_KEY</p>
          </>
        ) : (
          <>
            <p className="mt-2 max-w-[46ch] text-[0.86rem] leading-relaxed text-stock-shade">
              Google Maps did not load, so the route is set in type rather than drawn. The
              plan itself is unaffected.
            </p>
            <p className="mt-2 max-w-[46ch] font-ticket text-[0.72rem] leading-relaxed text-fade">
              A browser key restricted to another domain does this, and so does a blocked
              script.
            </p>
          </>
        )}
      </div>

      {stops.length > 0 ? (
        <ol className="flex flex-col gap-3">
          {stops.map((stop, index) => {
            const previous = index > 0 ? stops[index - 1] : undefined
            const gap = previous ? straightLineMeters(previous, stop) : null
            const arrival = formatArrival(stop.arrival_time)
            return (
              <li key={stop.place_id + stop.slot}>
                {gap !== null ? (
                  <p className="mb-2 ml-2.5 border-l-2 border-dashed border-ink-600 pb-1 pl-4 font-ticket text-[0.68rem] uppercase tracking-[0.1em] text-fade">
                    {Math.round(gap)} m as the crow flies
                  </p>
                ) : null}
                <div className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5">
                  <span className="flex h-5 w-5 shrink-0 items-center justify-center bg-hot font-ticket text-[0.7rem] font-bold text-stock">
                    {index + 1}
                  </span>
                  <span className="min-w-0 font-sans text-[0.95rem] font-extrabold tracking-tight break-words text-stock">
                    {stop.name}
                  </span>
                  {arrival ? (
                    <span className="shrink-0 font-ticket text-[0.7rem] uppercase tracking-[0.1em] text-stock-shade">
                      {arrival}
                    </span>
                  ) : null}
                </div>
                {typeof stop.latitude === 'number' && typeof stop.longitude === 'number' ? (
                  <p className="ml-8 font-ticket text-[0.68rem] text-fade">
                    {stop.latitude.toFixed(5)}, {stop.longitude.toFixed(5)}
                  </p>
                ) : null}
              </li>
            )
          })}
        </ol>
      ) : (
        <p className="font-ticket text-[0.72rem] uppercase tracking-[0.14em] text-fade">
          Nothing plotted yet
        </p>
      )}
    </section>
  )
}
