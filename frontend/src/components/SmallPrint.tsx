/**
 * Where the bill prints what it cannot promise.
 *
 * `caveats` is not decoration. It is the pipeline stating, in its own words,
 * every search it had to widen, every budget it went over, and every stop it
 * could not fill -- and the whole backend exists to make sure a compromise is
 * never made silently. Rendering an itinerary without this block would
 * reintroduce, in the client, the exact failure the server was built to
 * prevent.
 *
 * So: never collapsed behind a disclosure, never truncated, never styled
 * quieter than the itinerary it qualifies, and sized for four items rather
 * than one. `unresolved_checks` is deliberately absent -- those are internal
 * check names, and they are diagnostics, not sentences.
 */

import { relaxationBadge } from '../lib/format'
import type { Relaxation } from '../api/types'

interface SmallPrintProps {
  caveats: string[]
  /** Only the ones with no stop to sit beside; the rest are badged on the stop. */
  orphanedRelaxations: Relaxation[]
  /** The plan these qualify is the previous turn's. They fade with it, together. */
  superseded?: boolean
}

export function SmallPrint({ caveats, orphanedRelaxations, superseded = false }: SmallPrintProps) {
  if (caveats.length === 0 && orphanedRelaxations.length === 0) return null

  return (
    // Capped and internally scrollable. A live seven-caveat turn grew this
    // block until it covered the itinerary it qualifies -- stop 2 cut off
    // mid-word, stop 3 gone entirely. Shrinking the caveats was never an
    // option, so the block scrolls and states its own count: someone who sees
    // three of seven is told there are seven.
    <section
      aria-label="Small print"
      className={
        'flex shrink-0 flex-col border-t-4 border-soot bg-warm px-4 py-4 sm:px-5 lg:max-h-[45%] ' +
        (superseded ? 'opacity-55' : '')
      }
    >
      <div className="flex shrink-0 items-baseline justify-between gap-3">
        <h2 className="font-ticket text-[0.72rem] font-bold uppercase tracking-[0.24em] text-soot">
          Small print
        </h2>
        {caveats.length > 1 ? (
          <p className="font-ticket text-[0.66rem] font-bold uppercase tracking-[0.14em] text-soot/70">
            {caveats.length} notes
          </p>
        ) : null}
      </div>

      <div className="lg:min-h-0 lg:overflow-y-auto">
        {orphanedRelaxations.length > 0 ? (
          <ul className="mt-2.5 flex flex-wrap gap-1.5">
            {orphanedRelaxations.map((relaxation) => (
              <li key={`${relaxation.slot}-${relaxation.step}`}>
                <span className="inline-block border-2 border-soot bg-stock px-1.5 py-0.5 font-ticket text-[0.62rem] font-bold uppercase tracking-[0.12em] text-soot">
                  Stop {relaxation.slot + 1} · {relaxationBadge(relaxation.step)}
                </span>
              </li>
            ))}
          </ul>
        ) : null}

        <ul className="mt-2.5 flex flex-col gap-2">
          {caveats.map((caveat, index) => (
            <li
              key={`${index}-${caveat}`}
              className="flex gap-2 text-[0.86rem] leading-snug text-soot"
            >
              <span aria-hidden="true" className="font-ticket font-bold">
                ·
              </span>
              {/* Caveat prose is written by the model around real place names
                  and addresses. It is never truncated here, so it has to be
                  able to break rather than push the panel sideways. */}
              <span className="max-w-[54ch] break-words">{caveat}</span>
            </li>
          ))}
        </ul>
      </div>
    </section>
  )
}
