/**
 * One turn of `/chat`, as state.
 *
 * The pipeline emits seven kinds of event over four to six seconds and the UI
 * has to be correct at every point in between, not only at the end. Keeping
 * that as a pure reducer is what makes the awkward moments testable without a
 * browser: the streamed prose being superseded, a slot that found nothing, a
 * refinement arriving while the previous plan is still on screen.
 *
 * `status` is deliberately not `loading | loaded`. `settled` and `failed` are
 * both terminal, and an itinerary with zero stops is `settled` -- it is a
 * correct answer, not an empty one.
 */

import type {
  CandidatePlace,
  ChatEvent,
  PipelinePhase,
  PlaceCard,
  Relaxation,
} from '../api/types'

export interface CandidateSlot {
  slot: number
  /** Can legitimately be empty: the slot was searched and nothing qualified. */
  places: CandidatePlace[]
}

export interface StreamState {
  status: 'idle' | 'streaming' | 'settled' | 'failed'
  phase: PipelinePhase | null
  candidates: CandidateSlot[]
  narrative: string
  /** The streamed prose was superseded mid-turn. Drives the correction slip. */
  narrativeReplaced: boolean
  stops: PlaceCard[]
  /**
   * True once THIS turn's itinerary event has landed. The distinction matters
   * during a refinement: `stops` may still be the previous turn's, which is
   * fine to keep drawing but must not be presented as the answer in progress.
   */
  itineraryReceived: boolean
  caveats: string[]
  relaxations: Relaxation[]
  /** Internal check names. Held for diagnostics; never rendered. */
  unresolvedChecks: string[]
  /** Opaque. Posted back verbatim on the next turn. */
  conversationState: unknown
  error: string | null
}

export type StreamAction = { kind: 'submit' } | { kind: 'event'; event: ChatEvent }

export const emptyStreamState: StreamState = {
  status: 'idle',
  phase: null,
  candidates: [],
  narrative: '',
  narrativeReplaced: false,
  stops: [],
  itineraryReceived: false,
  caveats: [],
  relaxations: [],
  unresolvedChecks: [],
  conversationState: null,
  error: null,
}

export function streamReducer(state: StreamState, action: StreamAction): StreamState {
  if (action.kind === 'submit') {
    return {
      ...state,
      status: 'streaming',
      phase: null,
      candidates: [],
      narrative: '',
      narrativeReplaced: false,
      itineraryReceived: false,
      error: null,
      // stops, caveats, relaxations and conversationState survive on purpose.
      // A refinement turn should not blank the map and the plan for five
      // seconds; the previous answer stays until a new one replaces it.
    }
  }

  const { event } = action

  switch (event.type) {
    case 'phase':
      return { ...state, phase: event.data.phase }

    case 'candidates': {
      const rest = state.candidates.filter((c) => c.slot !== event.data.slot)
      const candidates = [...rest, { slot: event.data.slot, places: event.data.places }]
      candidates.sort((a, b) => a.slot - b.slot)
      return { ...state, candidates }
    }

    case 'delta':
      return { ...state, narrative: state.narrative + event.data.text }

    case 'narrative_replaced':
      // Assignment, not concatenation. The server sends this precisely because
      // what the user has been reading describes an evening we are no longer
      // recommending.
      return { ...state, narrative: event.data.text, narrativeReplaced: true }

    case 'itinerary':
      return {
        ...state,
        stops: event.data.stops,
        narrative: event.data.narrative,
        itineraryReceived: true,
        // Caveats qualify an itinerary. The previous turn's caveats beside
        // this turn's stops would be a false statement about what is on
        // screen, even for the moment before `done` arrives.
        caveats: [],
        relaxations: [],
        unresolvedChecks: [],
      }

    case 'done':
      return {
        ...state,
        status: 'settled',
        caveats: event.data.caveats,
        relaxations: event.data.relaxations,
        unresolvedChecks: event.data.unresolved_checks,
        // Held by reference. Re-serialising it is how a client drops the UTC
        // offset off an arrival_time and moves the whole evening.
        conversationState: event.data.conversation_state,
      }

    case 'error':
      // Whatever is already drawn stays drawn. A pipeline that failed during
      // routing has still shown the user a real narrative and real pins, and
      // wiping them to display a message loses more than it explains.
      return { ...state, status: 'failed', error: event.data.detail }

    case 'unknown':
      // An event this build has never heard of. Ignoring it keeps an additive
      // server change from turning into a blank page.
      return state
  }
}

/**
 * Pins for places the pipeline is still considering.
 *
 * Deduped across slots, because one venue can qualify for two of them, and
 * filtered against the committed stops so a place does not sit on the map as
 * both a candidate and a stop. Before the itinerary lands nothing is
 * committed, so every candidate is a pin.
 */
export function selectCandidatePins(state: StreamState): CandidatePlace[] {
  const committed = new Set(state.stops.map((stop) => stop.place_id))
  const seen = new Set<string>()
  const pins: CandidatePlace[] = []

  for (const slot of state.candidates) {
    for (const place of slot.places) {
      if (committed.has(place.place_id) || seen.has(place.place_id)) continue
      seen.add(place.place_id)
      pins.push(place)
    }
  }
  return pins
}

/** Stops a map or a route can actually use. A missing coordinate is never invented. */
export function selectRoutableStops(state: StreamState): PlaceCard[] {
  return state.stops.filter(
    (stop) => typeof stop.latitude === 'number' && typeof stop.longitude === 'number',
  )
}

/**
 * The relaxations attached to one slot.
 *
 * Slot is not position: the ladder can drop a slot, after which stop 2 on
 * screen may be slot 3's. Callers pass the stop's own slot, which is why the
 * itinerary keeps it.
 */
export function selectRelaxationsForSlot(state: StreamState, slot: number): Relaxation[] {
  return state.relaxations.filter((relaxation) => relaxation.slot === slot)
}
