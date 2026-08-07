/**
 * The streamed prose, plus the correction slip when it stops being true.
 *
 * `narrative_replaced` is the rare, load-bearing event: the server sends it
 * when the text the user has been reading no longer describes the itinerary
 * being shipped, because a compose retry won or a stop was dropped. The
 * replacement is not silent -- a slip is pasted over the copy, saying what
 * happened, because a paragraph that quietly changes under someone mid-sentence
 * is its own kind of dishonesty.
 */

import type { ArchivedTurn } from '../state/useChatTurn'

interface NarrativeProps {
  request: string
  narrative: string
  replaced: boolean
  streaming: boolean
  past: ArchivedTurn[]
}

export function Narrative({ request, narrative, replaced, streaming, past }: NarrativeProps) {
  return (
    <div className="flex flex-col gap-6 px-5 py-5 sm:px-7">
      {past.map((turn, index) => (
        <article key={`${turn.request}-${index}`} className="opacity-45">
          <RequestLine text={turn.request} clamp />
          <p className="mt-1.5 max-w-[62ch] text-[0.9rem] leading-relaxed break-words text-stock-shade">
            {turn.narrative}
          </p>
        </article>
      ))}

      {request ? (
        <article>
          <RequestLine text={request} />

          {replaced ? (
            <div className="paste-on mt-3 border-2 border-soot bg-warm px-3 py-2 shadow-[4px_5px_0_rgba(0,0,0,0.45)]">
              <p className="font-ticket text-[0.66rem] font-bold uppercase tracking-[0.16em] text-soot">
                Corrected mid-plan
              </p>
              <p className="mt-1 text-[0.82rem] leading-snug text-soot">
                The write-up below replaces what was being printed. A stop changed after
                it was checked, so the earlier text described an evening that is not on
                the bill.
              </p>
            </div>
          ) : null}

          {narrative ? (
            // Not aria-live: the narrative arrives token by token and a live
            // region here would read it out one fragment at a time. The
            // settled text is announced once, from App, when the turn ends.
            <p className="mt-3 max-w-[62ch] text-[0.98rem] leading-relaxed break-words text-stock">
              {narrative}
              {streaming ? (
                <span
                  aria-hidden="true"
                  className="ml-0.5 inline-block h-[1.05em] w-[0.5ch] translate-y-[0.15em] bg-hot align-baseline"
                />
              ) : null}
            </p>
          ) : null}
        </article>
      ) : null}
    </div>
  )
}

/**
 * The echo of what was typed. It is the one string on the page the product did
 * not write, so it is also the one that can be a thousand characters of pasted
 * text: it breaks rather than overflows, and an archived turn is clamped to
 * three lines with the full text on its title, because a dimmed record of an
 * earlier question should not push the current answer off the screen.
 */
function RequestLine({ text, clamp = false }: { text: string; clamp?: boolean }) {
  return (
    <p
      title={clamp ? text : undefined}
      className={
        'font-ticket text-[0.68rem] font-bold uppercase tracking-[0.18em] break-words text-cool ' +
        (clamp ? 'line-clamp-3' : '')
      }
    >
      <span className="text-fade">Asked for </span>
      {text}
    </p>
  )
}
