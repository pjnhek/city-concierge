/**
 * The `/chat` client.
 *
 * SSE over POST: the request body carries the message and the serialized prior
 * itinerary, so `EventSource` (GET-only) cannot be used. fetch +
 * `ReadableStream`, with framing in `sse.ts`.
 *
 * Every failure -- a 500 before the stream starts, a dropped socket halfway
 * through, a pipeline exception arriving in-band as an `error` frame, a stream
 * that just stops -- is delivered to the caller as an `error` EVENT, and this
 * function resolves rather than rejecting. One channel, deliberately: a caller
 * that has to both catch a rejection and watch for an error event will handle
 * one of the two and quietly not the other, and the half it misses is the half
 * where the user is left staring at a permanently half-drawn plan.
 */

import { parseSseFrames } from './sse'
import type { ChatEvent, ChatRequest } from './types'

export interface StreamChatOptions {
  /** Cancels the request. Aborting is a user action, not a failure: no error event follows. */
  signal?: AbortSignal
  /** Injection seam for tests. Defaults to the global `fetch`. */
  fetchImpl?: typeof fetch
  /**
   * API origin. Defaults to `VITE_API_URL`, and to same-origin when that is
   * unset -- which is what keeps the dev stream behind Vite's proxy instead of
   * dragging CORS into the one path whose failure mode is silence.
   */
  baseUrl?: string
}

/** Names this client understands. Anything else is surfaced as `unknown`, not dropped. */
const KNOWN_EVENTS = new Set([
  'phase',
  'candidates',
  'delta',
  'narrative_replaced',
  'itinerary',
  'done',
  'error',
])

export function defaultBaseUrl(): string {
  return import.meta.env.VITE_API_URL ?? ''
}

export async function streamChat(
  request: ChatRequest,
  onEvent: (event: ChatEvent) => void,
  options: StreamChatOptions = {},
): Promise<void> {
  const { signal, fetchImpl = globalThis.fetch, baseUrl = defaultBaseUrl() } = options

  // Tracks whether the stream reached a terminal event. A stream that simply
  // stops -- a proxy timeout, a killed server -- is indistinguishable from a
  // finished one at the parser, so the absence of this flag is the only signal
  // that something went wrong.
  let terminated = false

  const fail = (detail: string): void => {
    if (terminated || signal?.aborted) return
    terminated = true
    onEvent({ type: 'error', data: { detail } })
  }

  let response: Response
  try {
    const init: RequestInit = {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      body: JSON.stringify(request),
    }
    if (signal) init.signal = signal
    response = await fetchImpl(`${baseUrl}/chat`, init)
  } catch (error) {
    if (signal?.aborted) return
    fail(describe(error))
    return
  }

  if (!response.ok) {
    fail(await httpErrorDetail(response))
    return
  }
  if (!response.body) {
    fail('The server returned no response body.')
    return
  }

  try {
    for await (const frame of parseSseFrames(response.body, signal)) {
      if (signal?.aborted) return

      let payload: unknown
      try {
        payload = JSON.parse(frame.data)
      } catch {
        // A frame we cannot read is a frame we cannot act on, but it says
        // nothing about the frames after it. Skipping keeps a single corrupt
        // delta from costing the whole itinerary.
        continue
      }

      if (!KNOWN_EVENTS.has(frame.event)) {
        onEvent({ type: 'unknown', event: frame.event, data: payload })
        continue
      }

      onEvent({ type: frame.event, data: payload } as ChatEvent)

      // `done` and `error` are both terminal. Stopping here rather than
      // reading to EOF means an `error` frame is never followed by whatever
      // the server managed to flush behind it.
      if (frame.event === 'done' || frame.event === 'error') {
        terminated = true
        return
      }
    }
  } catch (error) {
    if (signal?.aborted) return
    fail(describe(error))
    return
  }

  fail('The connection ended before the plan was finished.')
}

/** FastAPI puts its message in `detail`; anything else is reported as its status. */
async function httpErrorDetail(response: Response): Promise<string> {
  try {
    const body: unknown = await response.json()
    if (body && typeof body === 'object' && 'detail' in body) {
      const detail = (body as { detail: unknown }).detail
      if (typeof detail === 'string') return detail
      return JSON.stringify(detail)
    }
  } catch {
    // Not JSON -- a proxy error page, or an empty body.
  }
  return `The server returned ${response.status} ${response.statusText}`.trim()
}

function describe(error: unknown): string {
  if (error instanceof Error) return error.message
  return String(error)
}
