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
import type { CandidateSlot, StreamState } from '../state/streamReducer'
import type { PipelinePhase } from '../api/types'

const STAGES: PipelinePhase[] = ['parsing', 'retrieving', 'composing', 'validating', 'routing']

interface MarqueeProps {
  phase: PipelinePhase | null
  candidates: CandidateSlot[]
  status: StreamState['status']
  /** How many stops this turn produced. Only read once the turn has settled. */
  stopCount: number
  /** Ends the turn in flight. The only way out of a request that has wedged. */
  onStop: () => void
}

export function Marquee({ phase, candidates, status, stopCount, onStop }: MarqueeProps) {
  // A turn that never reached a stage has no progress to report. A rate limit
  // or an offline browser fails before the first `phase` event, and an empty
  // strip stamped "stopped" over it is furniture: the notice already carries
  // the whole story.
  if (!phase && status !== 'streaming') return null

  const streaming = status === 'streaming'
  // A run that stopped is not a run in progress. Leaving the strip lit in the
  // in-flight ink after a failure claimed the pipeline was still working on a
  // turn that had already died, which is the same lie the small print exists
  // to prevent, told with colour instead of words.
  const halted = status === 'failed' || status === 'cancelled'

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
        <span className="flex shrink-0 gap-1" aria-hidden="true">
          {STAGES.map((stage, index) => (
            <span
              key={stage}
              className={
                'h-1.5 w-6 rounded-none transition-colors duration-200 ' +
                (index > reached ? 'bg-ink-700' : halted ? 'bg-fade' : 'bg-cool')
              }
            />
          ))}
        </span>
        {/* One polite announcement per stage change. Announcing every `delta`
            instead would read the narrative to a screen reader token by token. */}
        <p
          aria-live="polite"
          className={
            'font-ticket text-[0.72rem] font-bold uppercase tracking-[0.18em] ' +
            (halted ? 'text-fade' : 'text-cool')
          }
        >
          <StageLine status={status} phase={phase} stopCount={stopCount} />
          {streaming ? <span className="ml-1 animate-pulse">…</span> : null}
        </p>

        {streaming ? (
          <button
            type="button"
            onClick={onStop}
            className="ml-auto shrink-0 border-2 border-ink-600 px-2 py-0.5 font-ticket text-[0.66rem] font-bold uppercase tracking-[0.14em] text-fade transition-colors duration-150 hover:border-cool hover:text-cool"
          >
            Stop
          </button>
        ) : null}
      </div>

      {candidates.length > 0 ? (
        <ul className="mt-2.5 flex flex-wrap gap-x-5 gap-y-1">
          {candidates.map((slot) => (
            <li
              key={slot.slot}
              className="font-ticket text-[0.68rem] uppercase tracking-[0.12em] text-stock-shade"
            >
              <span className="text-fade">Stop {slot.slot + 1}</span>{' '}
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

/**
 * What the line says, and every terminal state gets its own words.
 *
 * A stopped turn keeps the stage it reached, because that is the most useful
 * thing anyone can know about it -- a failure during `retrieving` and a failure
 * during `routing` are different problems -- but it says "stopped" first so the
 * line is never read as progress.
 *
 * A finished turn used to sit on the last stage it ran, which was true and read
 * as still working. It now closes: "bill printed", or "nothing to print" when
 * the answer was that nothing in the city fits, because a settled turn with no
 * stops is a real answer and claiming a bill over an empty panel is not.
 */
function StageLine({
  status,
  phase,
  stopCount,
}: {
  status: StreamState['status']
  phase: PipelinePhase | null
  stopCount: number
}) {
  if (status === 'cancelled') return <>Stopped by you</>
  if (status === 'failed') {
    return <>{phase ? `Stopped · ${phaseLabel(phase).toLowerCase()}` : 'Stopped'}</>
  }
  if (status === 'settled') return <>{stopCount > 0 ? 'Bill printed' : 'Nothing to print'}</>
  return <>{phase ? phaseLabel(phase) : 'Sending'}</>
}
