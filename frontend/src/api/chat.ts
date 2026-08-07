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
import type { ChatEvent, ChatRequest, FailureKind } from './types'

/**
 * How long the client will sit in silence before calling a turn dead.
 *
 * The whole answer takes four to six seconds and the first frame lands in
 * about a fifth of one, so this is roughly eight times the slowest healthy
 * request. It is not a latency budget; it is the difference between a user
 * waiting a beat and a user watching a progress bar that will never move
 * again, which is what a wedged worker or a proxy holding an idle connection
 * open actually produces.
 */
const DEFAULT_IDLE_TIMEOUT_MS = 45_000

/**
 * `Retry-After` is server-controlled, and a bad one ("reopens in 31 years") is
 * worse than none. Six hours is far past any limiter this deployment would
 * set, so anything beyond it is treated as unusable rather than rendered.
 */
const MAX_RETRY_AFTER_MS = 6 * 60 * 60 * 1000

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
  /** Silence, in ms, before the turn is abandoned. 0 disables the watchdog. */
  idleTimeoutMs?: number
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
  const {
    signal,
    fetchImpl = globalThis.fetch,
    baseUrl = defaultBaseUrl(),
    idleTimeoutMs = DEFAULT_IDLE_TIMEOUT_MS,
  } = options

  if (signal?.aborted) return

  // Tracks whether the stream reached a terminal event. A stream that simply
  // stops -- a proxy timeout, a killed server -- is indistinguishable from a
  // finished one at the parser, so the absence of this flag is the only signal
  // that something went wrong.
  let terminated = false
  let timedOut = false

  // The watchdog needs to be able to end the read WITHOUT looking to the
  // caller like a user cancel, so it aborts a controller of its own and the
  // caller's abort is forwarded into it. Composing the two here rather than
  // with `AbortSignal.any` keeps this working on any runtime that has
  // `AbortController` at all, which includes the jsdom the tests run in.
  const internal = new AbortController()
  let idleTimer: ReturnType<typeof setTimeout> | undefined

  const stopWatchdog = (): void => {
    if (idleTimer !== undefined) {
      clearTimeout(idleTimer)
      idleTimer = undefined
    }
  }

  const armWatchdog = (): void => {
    if (idleTimeoutMs <= 0) return
    stopWatchdog()
    idleTimer = setTimeout(() => {
      timedOut = true
      internal.abort()
    }, idleTimeoutMs)
  }

  // Cancelling has to stop the timer too. A transport that ignores its signal
  // -- a test double, a polyfill -- would otherwise leave a live timer behind
  // for every abandoned turn.
  const forwardAbort = (): void => {
    stopWatchdog()
    internal.abort()
  }
  signal?.addEventListener('abort', forwardAbort, { once: true })

  const fail = (detail: string, kind: FailureKind, retryAt?: number): void => {
    if (terminated || signal?.aborted) return
    terminated = true
    onEvent({
      type: 'error',
      data: retryAt === undefined ? { detail, kind } : { detail, kind, retryAt },
    })
  }

  const failTimeout = (): void =>
    fail(`No data from the server for ${Math.round(idleTimeoutMs / 1000)}s.`, 'timeout')

  try {
    // Armed before the fetch, so it covers the connect and the wait for the
    // first frame as well as the gaps between frames.
    armWatchdog()

    let response: Response
    try {
      const init: RequestInit = {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
        body: JSON.stringify(request),
        signal: internal.signal,
      }
      response = await fetchImpl(`${baseUrl}/chat`, init)
    } catch (error) {
      if (signal?.aborted) return
      if (timedOut) return failTimeout()
      fail(describe(error), transportKind())
      return
    }

    if (!response.ok) {
      const detail = await httpErrorDetail(response)
      if (response.status === 429) {
        // Not a fault: the deployment is rate-limited to a bounded spend, and
        // this is it saying so. The header is the only thing that can tell the
        // user when to come back, so it is read rather than guessed at.
        fail(detail, 'rate_limited', retryAtFrom(response.headers.get('Retry-After')))
      } else {
        fail(detail, response.status >= 500 ? 'server' : 'rejected')
      }
      return
    }
    if (!response.body) {
      fail('The server returned no response body.', 'server')
      return
    }

    try {
      for await (const frame of parseSseFrames(response.body, internal.signal)) {
        if (signal?.aborted) return
        armWatchdog()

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
      if (timedOut) return failTimeout()
      fail(describe(error), transportKind())
      return
    }

    if (signal?.aborted) return
    // The watchdog ends the read by cancelling the reader, which unwinds the
    // loop cleanly rather than throwing. Without this check a timeout would
    // report itself as a truncated stream and offer the wrong recovery.
    if (timedOut) return failTimeout()
    fail('The connection ended before the plan was finished.', 'truncated')
  } finally {
    stopWatchdog()
    signal?.removeEventListener('abort', forwardAbort)
  }
}

/**
 * Where a transport failure came from.
 *
 * `navigator.onLine === false` is trustworthy in the one direction that
 * matters: the browser knows it has no interface. True says nothing about
 * whether the box is reachable, which is why that case is reported as
 * "unreachable" rather than as anything about the user's connection.
 */
function transportKind(): FailureKind {
  if (typeof navigator !== 'undefined' && navigator.onLine === false) return 'offline'
  return 'unreachable'
}

/**
 * `Retry-After`, as an absolute instant.
 *
 * Absolute rather than a duration because the countdown re-renders: a duration
 * captured once and decremented on a timer drifts, and a tab that was
 * backgrounded for the whole wait comes back believing it still has a minute
 * to go. Both spec forms are accepted -- delta-seconds and an HTTP-date --
 * because a proxy in front of the app may rewrite one into the other.
 */
export function retryAtFrom(header: string | null | undefined, now = Date.now()): number | undefined {
  const value = header?.trim()
  if (!value) return undefined

  const at = /^\d+$/.test(value) ? now + Number(value) * 1000 : Date.parse(value)
  if (!Number.isFinite(at)) return undefined
  if (at <= now) return now
  if (at - now > MAX_RETRY_AFTER_MS) return undefined
  return at
}

/** FastAPI puts its message in `detail`; anything else is reported as its status. */
async function httpErrorDetail(response: Response): Promise<string> {
  try {
    const body: unknown = await response.json()
    if (body && typeof body === 'object' && 'detail' in body) {
      const readable = readableDetail((body as { detail: unknown }).detail)
      if (readable) return readable
    }
  } catch {
    // Not JSON -- a proxy error page, or an empty body.
  }
  return `The server returned ${response.status} ${response.statusText}`.trim()
}

/**
 * FastAPI's own 422 puts a LIST of validation objects in `detail`. Stringifying
 * that put `[{"type":"missing","loc":["body","message"],...}]` on screen in
 * front of someone deciding where to have dinner, so the messages are lifted
 * out and anything else falls through to the status line.
 */
function readableDetail(detail: unknown): string {
  if (typeof detail === 'string') return detail

  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) =>
        item && typeof item === 'object' && typeof (item as { msg?: unknown }).msg === 'string'
          ? (item as { msg: string }).msg
          : null,
      )
      .filter((message): message is string => Boolean(message))
    if (messages.length > 0) return messages.join('; ')
  }

  return ''
}

function describe(error: unknown): string {
  if (error instanceof Error) return error.message
  return String(error)
}
