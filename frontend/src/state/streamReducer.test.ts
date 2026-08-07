import { describe, expect, it } from 'vitest'
import {
  emptyStreamState,
  selectCandidatePins,
  selectRelaxationsForSlot,
  selectRoutableStops,
  streamReducer,
  type StreamState,
} from './streamReducer'
import { streamChat } from '../api/chat'
import type { ChatEvent } from '../api/types'
import { streamOf } from '../test/streams'
import {
  EMPTY_ITINERARY_STREAM,
  FULL_STREAM,
  KIN_KHAO,
  MID_STREAM_ERROR,
  TRICK_DOG,
} from '../test/fixtures'

const on = (state: StreamState, event: ChatEvent): StreamState =>
  streamReducer(state, { kind: 'event', event })

const submitted = (state = emptyStreamState): StreamState => streamReducer(state, { kind: 'submit' })

/** Replay a wire fixture through the real client into the reducer. */
async function replay(wire: string, from: StreamState = emptyStreamState): Promise<StreamState> {
  let state = submitted(from)
  await streamChat({ message: 'x', history: [], conversation_state: null }, (event) => {
    state = on(state, event)
  }, {
    fetchImpl: (() =>
      Promise.resolve(
        new Response(streamOf([wire]), { status: 200 }),
      )) as unknown as typeof fetch,
  })
  return state
}

describe('streamReducer', () => {
  it('starts idle with nothing rendered', () => {
    expect(emptyStreamState.status).toBe('idle')
    expect(emptyStreamState.stops).toEqual([])
    expect(emptyStreamState.caveats).toEqual([])
  })

  it('marks the turn streaming and clears the previous turn transients on submit', () => {
    const previous: StreamState = {
      ...emptyStreamState,
      narrative: 'old prose',
      candidates: [{ slot: 0, places: [{ place_id: 'x'.repeat(24), name: 'Old' }] }],
      failure: { kind: 'pipeline', detail: 'a previous failure' },
      phase: 'routing',
    }
    const next = submitted(previous)
    expect(next.status).toBe('streaming')
    expect(next.narrative).toBe('')
    expect(next.candidates).toEqual([])
    expect(next.failure).toBeNull()
    expect(next.phase).toBeNull()
  })

  // The map must not blank between turns. A refinement changes one stop; the
  // other pins have no business disappearing and redrawing in the meantime.
  it('keeps the previous itinerary on screen while the next turn streams', () => {
    const settled: StreamState = { ...emptyStreamState, stops: [KIN_KHAO, TRICK_DOG], caveats: ['one'] }
    const next = submitted(settled)
    expect(next.stops).toEqual([KIN_KHAO, TRICK_DOG])
    expect(next.caveats).toEqual(['one'])
    expect(next.itineraryReceived).toBe(false)
  })

  it('tracks the current phase', () => {
    const state = on(submitted(), { type: 'phase', data: { phase: 'retrieving' } })
    expect(state.phase).toBe('retrieving')
  })

  it('collects candidates per slot, in slot order', () => {
    let state = submitted()
    state = on(state, { type: 'candidates', data: { slot: 1, places: [{ place_id: 'b'.repeat(24), name: 'B' }] } })
    state = on(state, { type: 'candidates', data: { slot: 0, places: [{ place_id: 'a'.repeat(24), name: 'A' }] } })
    expect(state.candidates.map((c) => c.slot)).toEqual([0, 1])
  })

  it('replaces a slot rather than appending when its candidates arrive twice', () => {
    let state = submitted()
    state = on(state, { type: 'candidates', data: { slot: 0, places: [{ place_id: 'a'.repeat(24), name: 'A' }] } })
    state = on(state, { type: 'candidates', data: { slot: 0, places: [{ place_id: 'c'.repeat(24), name: 'C' }] } })
    expect(state.candidates).toHaveLength(1)
    expect(state.candidates[0]?.places.map((p) => p.name)).toEqual(['C'])
  })

  it('keeps a slot that found nothing, because an empty slot is information', () => {
    const state = on(submitted(), { type: 'candidates', data: { slot: 2, places: [] } })
    expect(state.candidates).toEqual([{ slot: 2, places: [] }])
  })

  it('appends delta text in arrival order', () => {
    let state = submitted()
    for (const text of ['Start ', 'at ', 'Kin Khao.']) {
      state = on(state, { type: 'delta', data: { text } })
    }
    expect(state.narrative).toBe('Start at Kin Khao.')
  })

  // The single most consequential branch in this file. Appending here leaves
  // the user reading a recommendation for a venue that is not in their plan.
  it('REPLACES the narrative on narrative_replaced, never appends', () => {
    let state = submitted()
    state = on(state, { type: 'delta', data: { text: 'Dinner at Kin Khao, then dessert at Bi-Rite.' } })
    state = on(state, { type: 'narrative_replaced', data: { text: 'Dinner at Kin Khao.' } })
    expect(state.narrative).toBe('Dinner at Kin Khao.')
    expect(state.narrative).not.toContain('Bi-Rite')
    expect(state.narrativeReplaced).toBe(true)
  })

  it('takes the itinerary narrative as authoritative over the streamed text', () => {
    let state = submitted()
    state = on(state, { type: 'delta', data: { text: 'partial pro' } })
    state = on(state, { type: 'itinerary', data: { stops: [KIN_KHAO], narrative: 'Complete prose.' } })
    expect(state.narrative).toBe('Complete prose.')
    expect(state.stops).toEqual([KIN_KHAO])
    expect(state.itineraryReceived).toBe(true)
  })

  // Caveats belong to an itinerary. Carrying the previous turn's caveats
  // beside a new plan, even for the milliseconds between `itinerary` and
  // `done`, states something false about the plan on screen.
  it('drops the previous turn caveats the moment a new itinerary lands', () => {
    const settled: StreamState = {
      ...emptyStreamState,
      stops: [KIN_KHAO],
      caveats: ['stale caveat'],
      relaxations: [{ slot: 0, step: 'price', detail: 'stale' }],
      unresolvedChecks: ['stale_check'],
    }
    const state = on(submitted(settled), {
      type: 'itinerary',
      data: { stops: [TRICK_DOG], narrative: 'New plan.' },
    })
    expect(state.caveats).toEqual([])
    expect(state.relaxations).toEqual([])
    expect(state.unresolvedChecks).toEqual([])
  })

  it('settles on done with caveats, relaxations and the opaque state', () => {
    const conversationState = { constraints: {}, stops: [], narrative: '' }
    const state = on(submitted(), {
      type: 'done',
      data: {
        conversation_state: conversationState,
        caveats: ['one', 'two'],
        unresolved_checks: ['temporal_coherence'],
        relaxations: [{ slot: 0, step: 'radius', detail: 'widened' }],
      },
    })
    expect(state.status).toBe('settled')
    expect(state.caveats).toEqual(['one', 'two'])
    expect(state.relaxations).toHaveLength(1)
    expect(state.unresolvedChecks).toEqual(['temporal_coherence'])
    // Identity, not a copy: this goes back to the server verbatim.
    expect(state.conversationState).toBe(conversationState)
  })

  it('fails on error without erasing what was already drawn', () => {
    let state = submitted({ ...emptyStreamState, stops: [KIN_KHAO] })
    state = on(state, { type: 'error', data: { detail: 'database is down' } })
    expect(state.status).toBe('failed')
    expect(state.failure?.detail).toBe('database is down')
    expect(state.stops).toEqual([KIN_KHAO])
  })

  // The server frame carries only `detail`. Reading a missing kind as anything
  // other than the pipeline would put the wrong sentence and the wrong next
  // move in front of a real backend failure.
  it('reads a server error frame with no kind as a pipeline failure', () => {
    const state = on(submitted(), { type: 'error', data: { detail: 'boom' } })
    expect(state.failure?.kind).toBe('pipeline')
  })

  it('keeps the client classification and the retry instant when there is one', () => {
    const retryAt = 1_760_000_000_000
    const state = on(submitted(), {
      type: 'error',
      data: { detail: '429 Too Many Requests', kind: 'rate_limited', retryAt },
    })
    expect(state.failure).toEqual({
      kind: 'rate_limited',
      detail: '429 Too Many Requests',
      retryAt,
    })
  })

  it('ignores an event it does not recognise', () => {
    const before = submitted()
    expect(on(before, { type: 'unknown', event: 'weather', data: {} })).toBe(before)
  })

  // A stopped turn is terminal but it is not a failure: there is nothing to
  // apologise for and nothing to retry on the user's behalf.
  it('cancels a turn in flight without recording a failure', () => {
    const state = streamReducer(submitted({ ...emptyStreamState, stops: [KIN_KHAO] }), {
      kind: 'cancel',
    })
    expect(state.status).toBe('cancelled')
    expect(state.failure).toBeNull()
    expect(state.stops).toEqual([KIN_KHAO])
  })

  it('refuses to cancel a turn that already finished', () => {
    const settled: StreamState = { ...emptyStreamState, status: 'settled', stops: [KIN_KHAO] }
    expect(streamReducer(settled, { kind: 'cancel' })).toBe(settled)
  })
})

describe('streamReducer over a real stream', () => {
  it('lands the full sequence in one coherent state', async () => {
    const state = await replay(FULL_STREAM)

    expect(state.status).toBe('settled')
    expect(state.phase).toBe('routing')
    expect(state.stops.map((s) => s.name)).toEqual(['Kin Khao', 'Trick Dog'])
    // The streamed prose mentioned Bi-Rite; the shipped plan does not.
    expect(state.narrativeReplaced).toBe(true)
    expect(state.narrative).not.toContain('Bi-Rite')
    expect(state.caveats).toHaveLength(3)
    expect(state.relaxations.map((r) => r.step)).toEqual(['radius', 'slot_dropped'])
    expect(state.failure).toBeNull()
  })

  it('renders an empty itinerary as a settled answer, not a failure', async () => {
    const state = await replay(EMPTY_ITINERARY_STREAM)
    expect(state.status).toBe('settled')
    expect(state.stops).toEqual([])
    expect(state.failure).toBeNull()
    expect(state.caveats).toHaveLength(1)
  })

  it('surfaces a mid-stream pipeline error', async () => {
    const state = await replay(MID_STREAM_ERROR)
    expect(state.status).toBe('failed')
    expect(state.failure?.kind).toBe('pipeline')
    expect(state.failure?.detail).toContain('port 5435')
  })

  it('replaces the itinerary across a refinement turn', async () => {
    const first = await replay(FULL_STREAM)
    const refinement = [
      'event: itinerary\ndata: ' +
        JSON.stringify({ stops: [TRICK_DOG], narrative: 'Just the bar, then.' }) +
        '\n\n',
      'event: done\ndata: ' +
        JSON.stringify({
          conversation_state: { stops: [] },
          caveats: [],
          unresolved_checks: [],
          relaxations: [],
        }) +
        '\n\n',
    ].join('')

    const second = await replay(refinement, first)
    expect(second.stops.map((s) => s.name)).toEqual(['Trick Dog'])
    expect(second.caveats).toEqual([])
    expect(second.narrativeReplaced).toBe(false)
  })
})

describe('selectors', () => {
  it('dedupes candidate pins across slots and drops ones already committed', async () => {
    const state = await replay(FULL_STREAM)
    // Kin Khao and Trick Dog were both candidates AND became stops; only
    // Lolinda is still an uncommitted candidate.
    expect(selectCandidatePins(state).map((p) => p.name)).toEqual(['Lolinda'])
  })

  it('keeps every candidate as a pin before the itinerary lands', () => {
    let state = submitted()
    state = on(state, {
      type: 'candidates',
      data: {
        slot: 0,
        places: [
          { place_id: 'a'.repeat(24), name: 'A' },
          { place_id: 'b'.repeat(24), name: 'B' },
        ],
      },
    })
    state = on(state, { type: 'candidates', data: { slot: 1, places: [{ place_id: 'a'.repeat(24), name: 'A' }] } })
    expect(selectCandidatePins(state).map((p) => p.name)).toEqual(['A', 'B'])
  })

  it('routes only stops that actually have coordinates', () => {
    const noCoords = { ...TRICK_DOG, latitude: null, longitude: null }
    const state: StreamState = { ...emptyStreamState, stops: [KIN_KHAO, noCoords] }
    expect(selectRoutableStops(state).map((s) => s.name)).toEqual(['Kin Khao'])
  })

  it('finds the relaxations attached to one slot', async () => {
    const state = await replay(FULL_STREAM)
    expect(selectRelaxationsForSlot(state, 1).map((r) => r.step)).toEqual(['radius'])
    expect(selectRelaxationsForSlot(state, 0)).toEqual([])
  })
})
