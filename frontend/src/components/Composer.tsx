/**
 * The ask box.
 *
 * Enter sends; shift-Enter breaks a line. While a turn is streaming the box
 * stays live and the action becomes "Ask instead", because the interesting
 * four seconds are exactly when a disabled control makes an app feel stuck --
 * and `useChatTurn` cancels the in-flight request rather than queueing behind
 * a question the user has moved on from.
 */

import { useState, type FormEvent, type KeyboardEvent } from 'react'
import { useOnline } from '../lib/hooks'

const OPENERS = [
  'Dinner in the Mission, then somewhere quiet for a drink',
  'An art museum this afternoon, then coffee',
  'Cheap vegan dinner near the Haight and dessert after',
]

/**
 * The ask is a sentence, and the longest reasonable one -- a neighbourhood, a
 * budget, three dietary constraints and a start time -- fits several times
 * over. The cap exists because a pasted essay costs real model tokens on a
 * deployment that pays for its own calls, and because the box is small.
 */
const MAX_MESSAGE = 1000
/** Where the count starts being worth showing. Silent until it could matter. */
const COUNTER_FROM = 800

interface ComposerProps {
  onSend: (message: string) => void
  streaming: boolean
  /** Openers only appear on a blank slate; after the first turn they are clutter. */
  showOpeners: boolean
}

export function Composer({ onSend, streaming, showOpeners }: ComposerProps) {
  const [value, setValue] = useState('')
  const online = useOnline()
  const atLimit = value.length >= MAX_MESSAGE

  const submit = (): void => {
    const message = value.trim()
    if (!message) return
    onSend(message)
    setValue('')
  }

  const handleSubmit = (event: FormEvent): void => {
    event.preventDefault()
    submit()
  }

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>): void => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault()
      submit()
    }
  }

  return (
    <div className="border-t-2 border-ink-700 bg-ink-800 px-5 py-4 sm:px-7">
      {showOpeners ? (
        <div className="mb-3">
          <p className="font-ticket text-[0.66rem] font-bold uppercase tracking-[0.18em] text-fade">
            Try
          </p>
          <ul className="mt-1.5 flex flex-col gap-1.5">
            {OPENERS.map((opener) => (
              <li key={opener}>
                <button
                  type="button"
                  onClick={() => onSend(opener)}
                  className="text-left text-[0.84rem] leading-snug text-cool underline decoration-cool/40 underline-offset-4 hover:decoration-cool"
                >
                  {opener}
                </button>
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      <form onSubmit={handleSubmit}>
        <label htmlFor="ask" className="sr-only">
          What are you in the mood for?
        </label>
        <textarea
          id="ask"
          rows={2}
          value={value}
          maxLength={MAX_MESSAGE}
          aria-describedby="ask-hint"
          onChange={(event) => setValue(event.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="Dinner in the Mission, then a drink nearby…"
          className="w-full resize-none border-2 border-ink-600 bg-ink-900 px-3 py-2 text-[0.92rem] leading-snug text-stock placeholder:text-fade focus:border-cool focus:outline-none"
        />
        <div className="mt-2 flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5">
          <p
            id="ask-hint"
            className="font-ticket text-[0.64rem] uppercase tracking-[0.14em] text-fade"
          >
            {/* The stamp says what is true right now, in one line, rather than
                stacking a hint, a counter and a status on top of each other.
                Offline outranks the count: a request that cannot leave is not
                a request that is too long. */}
            {!online ? (
              <span className="text-warm">This browser is offline</span>
            ) : atLimit ? (
              <span className="text-warm">Limit reached · {MAX_MESSAGE} characters</span>
            ) : value.length >= COUNTER_FROM ? (
              <>
                {value.length} / {MAX_MESSAGE}
              </>
            ) : (
              <>Enter to send · up to {MAX_MESSAGE} characters</>
            )}
          </p>
          <button
            type="submit"
            disabled={!value.trim()}
            className="split-fountain border-2 border-soot px-4 py-1.5 font-ticket text-[0.72rem] font-bold uppercase tracking-[0.16em] text-soot transition-transform duration-150 not-disabled:hover:-translate-y-px disabled:cursor-not-allowed disabled:border-ink-700 disabled:bg-none disabled:text-fade"
          >
            {streaming ? 'Ask instead' : 'Make me a bill'}
          </button>
        </div>
      </form>
    </div>
  )
}
