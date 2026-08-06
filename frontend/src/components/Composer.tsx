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

const OPENERS = [
  'Dinner in the Mission, then somewhere quiet for a drink',
  'An art museum this afternoon, then coffee',
  'Cheap vegan dinner near the Haight and dessert after',
]

interface ComposerProps {
  onSend: (message: string) => void
  streaming: boolean
  /** Openers only appear on a blank slate; after the first turn they are clutter. */
  showOpeners: boolean
}

export function Composer({ onSend, streaming, showOpeners }: ComposerProps) {
  const [value, setValue] = useState('')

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
          <p className="font-ticket text-[0.66rem] font-bold uppercase tracking-[0.18em] text-ink-600">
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
          onChange={(event) => setValue(event.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="Dinner in the Mission, then a drink nearby…"
          className="w-full resize-none border-2 border-ink-600 bg-ink-900 px-3 py-2 text-[0.92rem] leading-snug text-stock placeholder:text-ink-600 focus:border-cool focus:outline-none"
        />
        <div className="mt-2 flex items-center justify-between gap-3">
          <p className="font-ticket text-[0.64rem] uppercase tracking-[0.14em] text-ink-600">
            Enter to send
          </p>
          <button
            type="submit"
            disabled={!value.trim()}
            className="split-fountain border-2 border-soot px-4 py-1.5 font-ticket text-[0.72rem] font-bold uppercase tracking-[0.16em] text-soot transition-transform duration-150 not-disabled:hover:-translate-y-px disabled:cursor-not-allowed disabled:border-ink-600 disabled:bg-none disabled:text-ink-600"
          >
            {streaming ? 'Ask instead' : 'Make me a bill'}
          </button>
        </div>
      </form>
    </div>
  )
}
