/**
 * The notice pasted on when a turn does not produce a bill.
 *
 * A poster has a vocabulary for this and the product needs all of it: a show
 * that stopped is not a house that is full, and neither is a request the box
 * refused. So the notice is written from the failure's KIND, and the kind
 * decides three things that a single "something went wrong" collapses into
 * one: what happened, whether asking again can help, and when.
 *
 * Two registers, and the difference is load-bearing:
 *
 *  - A HOUSE POLICY -- the rate limit -- prints on the notice field, the same
 *    marigold the small print owns, because it is the deployment stating a
 *    limit it chose. Nothing broke. PRODUCT.md requires this state to read as
 *    an answer in the product's own voice, not as a fault.
 *  - A FAULT prints on the ink ground behind a committed keyline. Something
 *    went wrong and the page says so.
 *
 * The raw cause is always printed underneath, in the box-office face. The
 * server's own words are the one detail that makes a failure fixable, and
 * paraphrasing them into "an error occurred" is how a support thread starts.
 */

import { formatCountdown } from '../lib/format'
import { useCountdown, useOnline } from '../lib/hooks'
import type { FailureKind } from '../api/types'
import type { Failure } from '../state/streamReducer'

interface NoticeCopy {
  /** The stamped word. Short enough to read at a glance from across the rail. */
  stamp: string
  line: string
  /** Null where asking again cannot help, so no button promises that it can. */
  action: string | null
}

const COPY: Record<FailureKind, NoticeCopy> = {
  pipeline: {
    stamp: 'Stopped early',
    line: 'The plan stopped partway through. Nothing was booked and nothing was lost.',
    action: 'Ask again',
  },
  rate_limited: {
    stamp: 'House full',
    line: 'This demo accepts a limited number of requests and has reached it for now. It runs on one small box and pays for its own model calls, so the doors close rather than the bill getting quietly worse.',
    action: 'Ask again',
  },
  offline: {
    stamp: 'No line',
    line: 'This browser has no network connection, so the request never left.',
    action: 'Ask again',
  },
  unreachable: {
    stamp: 'No answer',
    line: 'The server did not answer. It may be restarting, or the connection dropped on the way.',
    action: 'Ask again',
  },
  timeout: {
    stamp: 'Went quiet',
    line: 'The server stopped sending partway through, so the turn was abandoned rather than left hanging.',
    action: 'Ask again',
  },
  rejected: {
    stamp: 'Refused',
    line: 'The server understood the request and would not take it. Asking again unchanged will not help; changing the wording will.',
    action: null,
  },
  server: {
    stamp: 'Box is down',
    line: 'The server failed before it could answer. That is the box, not the request.',
    action: 'Ask again',
  },
  truncated: {
    stamp: 'Cut short',
    line: 'The connection ended before the plan was finished, so whatever arrived is incomplete.',
    action: 'Ask again',
  },
}

interface NoticeProps {
  failure: Failure
  onRetry: () => void
}

export function Notice({ failure, onRetry }: NoticeProps) {
  const copy = COPY[failure.kind]
  const online = useOnline()
  const remaining = useCountdown(failure.retryAt)

  const house = failure.kind === 'rate_limited'
  const waiting = remaining !== null && remaining > 0
  // Only the rate limit knows when to come back. Every other kind is available
  // to retry immediately, and a button that sat disabled without a countdown
  // beside it would just look broken.
  const held = house && waiting

  return (
    <div
      className={
        'paste-on mx-5 mb-5 border-2 px-3.5 py-3 shadow-[4px_5px_0_rgba(0,0,0,0.45)] sm:mx-7 ' +
        (house ? 'border-soot bg-warm' : 'border-hot bg-ink-800')
      }
    >
      {/* The alert covers what happened and why, and nothing that ticks. A
          countdown inside an assertive region is re-announced on every change,
          which is a screen reader reading the clock aloud once a second. */}
      <div role="alert">
        <span
          className={
            'inline-block font-ticket text-[0.68rem] font-bold uppercase tracking-[0.16em] px-1.5 py-0.5 ' +
            (house ? 'bg-soot text-warm' : 'bg-hot text-stock')
          }
        >
          {copy.stamp}
        </span>

        <p
          className={
            'mt-2 max-w-[58ch] text-[0.86rem] leading-snug break-words ' +
            (house ? 'text-soot' : 'text-stock-shade')
          }
        >
          {copy.line}
        </p>

        {failure.detail ? (
          // The measurement face, because this is the reading off the wire
          // rather than a sentence the product wrote.
          <p
            className={
              'mt-2 max-w-[58ch] font-ticket text-[0.7rem] leading-snug break-words ' +
              (house ? 'text-soot/75' : 'text-fade')
            }
          >
            {failure.detail}
          </p>
        ) : null}
      </div>

      {copy.action ? (
        <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-2">
          <button
            type="button"
            onClick={onRetry}
            disabled={held}
            className="border-2 border-soot bg-stock px-3 py-1 font-ticket text-[0.7rem] font-bold uppercase tracking-[0.16em] text-soot transition-transform duration-150 not-disabled:hover:-translate-y-px disabled:cursor-not-allowed disabled:border-soot/40 disabled:bg-stock/45 disabled:text-soot/60"
          >
            {copy.action}
          </button>

          {house && remaining !== null ? (
            <span
              aria-hidden="true"
              className="font-ticket text-[0.7rem] font-bold uppercase tracking-[0.12em] text-soot"
            >
              {waiting ? `Doors reopen in ${formatCountdown(remaining)}` : 'Doors are open'}
            </span>
          ) : null}

          {/* One announcement, at the transition, instead of sixty. */}
          <span className="sr-only" aria-live="polite">
            {house && remaining !== null && !waiting ? 'The doors are open. You can ask again.' : ''}
          </span>

          {failure.kind === 'offline' && online ? (
            <span className="font-ticket text-[0.68rem] uppercase tracking-[0.12em] text-cool">
              The connection is back
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}
