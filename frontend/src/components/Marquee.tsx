/**
 * The stage indicator. Not a spinner.
 *
 * The first frame lands in about a fifth of a second and the whole answer
 * takes four to six, so the intermediate events are most of what the user
 * actually experiences. A spinner would throw that away and make a fast
 * pipeline feel like a slow one.
 *
 * The per-slot tally underneath is the same argument in miniature: those
 * counts exist before the composer has written a word, and showing them is the
 * difference between "it is thinking" and "it has found eleven places and is
 * now choosing between them".
 */

import { phaseLabel } from '../lib/format'
import type { CandidateSlot } from '../state/streamReducer'
import type { PipelinePhase } from '../api/types'

const STAGES: PipelinePhase[] = ['parsing', 'retrieving', 'composing', 'validating', 'routing']

interface MarqueeProps {
  phase: PipelinePhase | null
  candidates: CandidateSlot[]
  streaming: boolean
}

export function Marquee({ phase, candidates, streaming }: MarqueeProps) {
  if (!streaming && !phase) return null

  // `composing` and `validating` can recur across compose attempts, so this is
  // "how far it has been", not "how far it is". A bar that walked backwards
  // would read as a fault.
  const reached = phase ? STAGES.indexOf(phase) : -1

  return (
    <section
      aria-label="Progress"
      className="border-b-2 border-ink-700 bg-ink-800 px-5 py-3 sm:px-7"
    >
      <div className="flex items-center gap-3">
        <span className="flex gap-1" aria-hidden="true">
          {STAGES.map((stage, index) => (
            <span
              key={stage}
              className={
                'h-1.5 w-6 rounded-none transition-colors duration-200 ' +
                (index <= reached ? 'bg-cool' : 'bg-ink-700')
              }
            />
          ))}
        </span>
        {/* One polite announcement per stage change. Announcing every `delta`
            instead would read the narrative to a screen reader token by token. */}
        <p
          aria-live="polite"
          className="font-ticket text-[0.72rem] font-bold uppercase tracking-[0.18em] text-cool"
        >
          {phase ? phaseLabel(phase) : 'Sending'}
          {streaming ? <span className="ml-1 animate-pulse">…</span> : null}
        </p>
      </div>

      {candidates.length > 0 ? (
        <ul className="mt-2.5 flex flex-wrap gap-x-5 gap-y-1">
          {candidates.map((slot) => (
            <li
              key={slot.slot}
              className="font-ticket text-[0.68rem] uppercase tracking-[0.12em] text-stock-shade"
            >
              <span className="text-ink-600">Stop {slot.slot + 1}</span>{' '}
              {slot.places.length > 0 ? (
                <>
                  <span className="text-cool" aria-hidden="true">
                    {'●'.repeat(Math.min(slot.places.length, 8))}
                  </span>{' '}
                  <span>{slot.places.length} found</span>
                </>
              ) : (
                // A slot the search came back empty on. Saying so here is the
                // first warning the user gets that the plan may come up short.
                <span className="text-warm">nothing found</span>
              )}
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  )
}
