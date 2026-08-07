import { afterEach, describe, expect, it, vi } from 'vitest'
import { retryAtFrom, streamChat } from './chat'
import type { ChatEvent, FailureKind } from './types'
import { chunkedStream, failingStream, neverEndingStream, streamOf } from '../test/streams'
import { EMPTY_ITINERARY_STREAM, FULL_STREAM, MID_STREAM_ERROR } from '../test/fixtures'

/**
 * jsdom defines `onLine` on the prototype, so the only way to move it is to
 * shadow it with an own property and delete that again afterwards.
 */
function setOnline(value: boolean): void {
  Object.defineProperty(window.navigator, 'onLine', { configurable: true, get: () => value })
}

afterEach(() => {
  delete (window.navigator as unknown as Record<string, unknown>).onLine
})

/** The failure event, or a readable explosion if the turn did not fail. */
function failureOf(events: ChatEvent[]): { detail: string; kind?: FailureKind; retryAt?: number } {
  const last = events.at(-1)
  if (last?.type !== 'error') throw new Error(`expected a failure, got ${last?.type ?? 'nothing'}`)
  return last.data
}

function okResponse(body: ReadableStream<Uint8Array>): Response {
  return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
}

function fetchReturning(response: Response | Promise<Response>) {
  return vi.fn(() => Promise.resolve(response)) as unknown as typeof fetch
}

async function run(
  body: ReadableStream<Uint8Array>,
  options: Parameters<typeof streamChat>[2] = {},
): Promise<ChatEvent[]> {
  const events: ChatEvent[] = []
  await streamChat(
    { message: 'dinner in the Mission then a drink', history: [], conversation_state: null },
    (event) => events.push(event),
    { fetchImpl: fetchReturning(okResponse(body)), ...options },
  )
  return events
}

describe('streamChat', () => {
  it('posts the request body the server expects', async () => {
    const fetchImpl = fetchReturning(okResponse(streamOf([FULL_STREAM])))
    const priorState = { constraints: {}, stops: [{ slot: 0, arrival_time: '2026-08-12T19:00:00-07:00' }] }

    await streamChat(
      { message: 'make stop 2 cheaper', history: [{ role: 'user', content: 'hi' }], conversation_state: priorState },
      () => {},
      { fetchImpl, baseUrl: 'http://api.test' },
    )

    expect(fetchImpl).toHaveBeenCalledTimes(1)
    const [url, init] = (fetchImpl as unknown as ReturnType<typeof vi.fn>).mock.calls[0] as [string, RequestInit]
    expect(url).toBe('http://api.test/chat')
    expect(init.method).toBe('POST')
    expect(init.headers).toMatchObject({
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
    })
    // Verbatim round-trip. The server reads stops[].arrival_time off this to
    // hold the plan's start time across a refinement, so a client that
    // reconstructs it changes the answer.
    expect(JSON.parse(init.body as string).conversation_state).toEqual(priorState)
  })

  it('dispatches the whole sequence, in order, with typed payloads', async () => {
    const events = await run(streamOf([FULL_STREAM]))

    expect(events.map((e) => e.type)).toEqual([
      'phase',
      'phase',
      'candidates',
      'candidates',
      'candidates',
      'phase',
      'delta',
      'delta',
      'delta',
      'phase',
      'phase',
      'narrative_replaced',
      'itinerary',
      'done',
    ])

    const itinerary = events.find((e) => e.type === 'itinerary')
    expect(itinerary?.data.stops).toHaveLength(2)
    expect(itinerary?.data.stops[0]?.name).toBe('Kin Khao')

    const done = events.find((e) => e.type === 'done')
    expect(done?.data.caveats).toHaveLength(3)
    expect(done?.data.relaxations.map((r) => r.step)).toEqual(['radius', 'slot_dropped'])
  })

  // 4-6s of streamed prose does not arrive in one piece. A 7-byte slice puts a
  // boundary inside almost every frame and inside multi-byte characters.
  it('survives an adversarial chunking of the same stream', async () => {
    const events = await run(chunkedStream(FULL_STREAM, 7))
    const deltas = events.filter((e) => e.type === 'delta').map((e) => e.data.text)
    expect(deltas.join('')).toBe('Start at Kin Khao for dinner, then Trick Dog, then dessert at Bi-Rite.')
    expect(events.at(-1)?.type).toBe('done')
  })

  it('carries an empty itinerary through as a real answer', async () => {
    const events = await run(streamOf([EMPTY_ITINERARY_STREAM]))
    const itinerary = events.find((e) => e.type === 'itinerary')
    expect(itinerary?.data.stops).toEqual([])
    expect(events.find((e) => e.type === 'done')?.data.caveats).toHaveLength(1)
  })

  it('reports a mid-stream error event and stops reading', async () => {
    const events = await run(streamOf([MID_STREAM_ERROR, 'event: done\ndata: {}\n\n']))
    expect(events.map((e) => e.type)).toEqual(['phase', 'phase', 'error'])
    const failure = events.at(-1)
    expect(failure?.type === 'error' && failure.data.detail).toContain('port 5435')
  })

  // Everything the caller has to handle arrives on ONE channel. A component
  // that has to catch a rejection AND watch for an error event will handle one
  // of them and not the other.
  it('turns a non-2xx response into an error event rather than a rejection', async () => {
    const events: ChatEvent[] = []
    await streamChat(
      { message: '', history: [], conversation_state: null },
      (event) => events.push(event),
      {
        fetchImpl: fetchReturning(
          new Response(JSON.stringify({ detail: 'message must not be empty' }), {
            status: 422,
            headers: { 'Content-Type': 'application/json' },
          }),
        ),
      },
    )
    expect(events).toHaveLength(1)
    expect(events[0]?.type === 'error' && events[0].data.detail).toContain('message must not be empty')
  })

  it('turns a transport failure into an error event', async () => {
    const events: ChatEvent[] = []
    await streamChat({ message: 'x', history: [], conversation_state: null }, (e) => events.push(e), {
      fetchImpl: vi.fn(() => Promise.reject(new TypeError('Failed to fetch'))) as unknown as typeof fetch,
    })
    expect(events[0]?.type === 'error' && events[0].data.detail).toContain('Failed to fetch')
  })

  it('turns a dropped connection mid-stream into an error event', async () => {
    const events = await run(
      failingStream(['event: phase\ndata: {"phase":"parsing"}\n\n'], new Error('network error')),
    )
    expect(events.map((e) => e.type)).toEqual(['phase', 'error'])
  })

  // A stream that stops early looks identical to a finished one from inside
  // the parser. Silence would render as a permanently half-drawn plan.
  it('reports a stream that ends without done or error', async () => {
    const events = await run(streamOf(['event: phase\ndata: {"phase":"composing"}\n\n']))
    expect(events.map((e) => e.type)).toEqual(['phase', 'error'])
    const failure = events.at(-1)
    expect(failure?.type === 'error' && failure.data.detail).toMatch(/ended/i)
  })

  it('skips a frame with unparseable JSON without killing the stream', async () => {
    const events = await run(
      streamOf([
        'event: phase\ndata: {"phase":"parsing"}\n\n',
        'event: delta\ndata: {not json\n\n',
        'event: done\ndata: {"conversation_state":null,"caveats":[],"unresolved_checks":[],"relaxations":[]}\n\n',
      ]),
    )
    expect(events.map((e) => e.type)).toEqual(['phase', 'done'])
  })

  // An additive server change must not blank the page.
  it('passes an unrecognised event through as unknown', async () => {
    const events = await run(
      streamOf([
        'event: weather\ndata: {"fog":true}\n\n',
        'event: done\ndata: {"conversation_state":null,"caveats":[],"unresolved_checks":[],"relaxations":[]}\n\n',
      ]),
    )
    expect(events[0]).toEqual({ type: 'unknown', event: 'weather', data: { fog: true } })
  })

  it('stops silently when the caller aborts, because a cancel is not a failure', async () => {
    const controller = new AbortController()
    const events: ChatEvent[] = []

    // Deliberately a body the transport will NOT tear down on abort. A real
    // fetch aborts its own response body, so a test that leans on that proves
    // only that the fake did it; this proves the client can end the read on
    // its own.
    const body = neverEndingStream(['event: phase\ndata: {"phase":"parsing"}\n\n'])

    const pending = streamChat(
      { message: 'x', history: [], conversation_state: null },
      (event) => {
        events.push(event)
        controller.abort()
      },
      { fetchImpl: fetchReturning(okResponse(body)), signal: controller.signal },
    )

    await expect(pending).resolves.toBeUndefined()
    expect(events.map((e) => e.type)).toEqual(['phase'])
  })

  it('errors when the response carries no body at all', async () => {
    const events: ChatEvent[] = []
    await streamChat({ message: 'x', history: [], conversation_state: null }, (e) => events.push(e), {
      fetchImpl: fetchReturning(new Response(null, { status: 200 })),
    })
    expect(events[0]?.type).toBe('error')
  })
})

/**
 * The kind is what the UI writes its sentence from, so getting it wrong puts
 * the wrong recovery in front of the user: "try again" to a browser with no
 * network, or an immediate retry into a limiter that just said no.
 */
describe('streamChat failure classification', () => {
  const failing = async (
    response: Response,
    options: Parameters<typeof streamChat>[2] = {},
  ): Promise<ReturnType<typeof failureOf>> => {
    const events: ChatEvent[] = []
    await streamChat({ message: 'x', history: [], conversation_state: null }, (e) => events.push(e), {
      fetchImpl: fetchReturning(response),
      ...options,
    })
    return failureOf(events)
  }

  it('reads a 429 as a house limit and keeps the server words as evidence', async () => {
    const before = Date.now()
    const failure = await failing(
      new Response(JSON.stringify({ detail: 'Rate limit reached. 20 requests an hour.' }), {
        status: 429,
        headers: { 'Content-Type': 'application/json', 'Retry-After': '120' },
      }),
    )

    expect(failure.kind).toBe('rate_limited')
    expect(failure.detail).toContain('20 requests an hour')
    // An instant, not a duration: a countdown built from a duration keeps
    // counting from where it was when the tab was suspended.
    expect(failure.retryAt).toBeGreaterThanOrEqual(before + 120_000)
    expect(failure.retryAt).toBeLessThan(before + 125_000)
  })

  it('leaves the retry instant off a 429 that did not say when', async () => {
    const failure = await failing(new Response('slow down', { status: 429 }))
    expect(failure.kind).toBe('rate_limited')
    expect(failure.retryAt).toBeUndefined()
  })

  it('separates a server fault from a refused request', async () => {
    expect((await failing(new Response('boom', { status: 500 }))).kind).toBe('server')
    expect((await failing(new Response('nope', { status: 403 }))).kind).toBe('rejected')
  })

  // FastAPI's own 422 puts a list of validation objects in `detail`. Stringify
  // it and the page shows someone a JSON array while they are choosing dinner.
  it('lifts the messages out of a FastAPI validation body', async () => {
    const failure = await failing(
      new Response(
        JSON.stringify({
          detail: [
            { type: 'missing', loc: ['body', 'message'], msg: 'Field required' },
            { type: 'string_too_long', loc: ['body', 'message'], msg: 'String too long' },
          ],
        }),
        { status: 422, headers: { 'Content-Type': 'application/json' } },
      ),
    )
    expect(failure.detail).toBe('Field required; String too long')
    expect(failure.detail).not.toContain('{')
  })

  it('falls back to the status line when the body is not JSON at all', async () => {
    const failure = await failing(new Response('<html>502 Bad Gateway</html>', { status: 502 }))
    expect(failure.kind).toBe('server')
    expect(failure.detail).toContain('502')
  })

  it('knows the difference between an offline browser and an unreachable box', async () => {
    const offline = async (): Promise<ReturnType<typeof failureOf>> => {
      const events: ChatEvent[] = []
      await streamChat({ message: 'x', history: [], conversation_state: null }, (e) => events.push(e), {
        fetchImpl: vi.fn(() => Promise.reject(new TypeError('Failed to fetch'))) as unknown as typeof fetch,
      })
      return failureOf(events)
    }

    setOnline(false)
    expect((await offline()).kind).toBe('offline')

    setOnline(true)
    const unreachable = await offline()
    expect(unreachable.kind).toBe('unreachable')
    // Still the raw cause underneath. The kind decides the sentence; it never
    // replaces the evidence.
    expect(unreachable.detail).toContain('Failed to fetch')
  })

  it('reports a stream that ends without a terminal event as truncated', async () => {
    const events: ChatEvent[] = []
    await streamChat({ message: 'x', history: [], conversation_state: null }, (e) => events.push(e), {
      fetchImpl: fetchReturning(
        new Response(streamOf(['event: phase\ndata: {"phase":"composing"}\n\n']), { status: 200 }),
      ),
    })
    expect(failureOf(events).kind).toBe('truncated')
  })

  // A proxy holding an idle connection open, or a wedged worker, is
  // indistinguishable from a slow answer at the socket. Without this the
  // marquee pulses forever on a turn that is never coming back.
  it('gives up on a stream that goes silent, and says that is what happened', async () => {
    const events: ChatEvent[] = []
    await streamChat({ message: 'x', history: [], conversation_state: null }, (e) => events.push(e), {
      fetchImpl: fetchReturning(
        new Response(neverEndingStream(['event: phase\ndata: {"phase":"parsing"}\n\n']), {
          status: 200,
        }),
      ),
      idleTimeoutMs: 25,
    })

    expect(events.map((e) => e.type)).toEqual(['phase', 'error'])
    expect(failureOf(events).kind).toBe('timeout')
  })

  it('does not time out a stream that keeps arriving', async () => {
    const events: ChatEvent[] = []
    await streamChat({ message: 'x', history: [], conversation_state: null }, (e) => events.push(e), {
      fetchImpl: fetchReturning(new Response(chunkedStream(FULL_STREAM, 64), { status: 200 })),
      idleTimeoutMs: 60,
    })
    expect(events.at(-1)?.type).toBe('done')
  })
})

describe('retryAtFrom', () => {
  const now = 1_760_000_000_000

  it('reads delta-seconds', () => {
    expect(retryAtFrom('90', now)).toBe(now + 90_000)
  })

  it('reads an HTTP-date, because a proxy may rewrite the other form', () => {
    expect(retryAtFrom(new Date(now + 60_000).toUTCString(), now)).toBe(
      // toUTCString drops the milliseconds.
      Math.floor((now + 60_000) / 1000) * 1000,
    )
  })

  it('is absent for nothing, for nonsense, and for a wait nobody would show', () => {
    expect(retryAtFrom(null, now)).toBeUndefined()
    expect(retryAtFrom('   ', now)).toBeUndefined()
    expect(retryAtFrom('soon', now)).toBeUndefined()
    // 31 years. A bad header is worse than no header.
    expect(retryAtFrom('999999999', now)).toBeUndefined()
  })

  it('clamps a deadline that has already passed to now', () => {
    expect(retryAtFrom(new Date(now - 60_000).toUTCString(), now)).toBe(now)
  })
})
