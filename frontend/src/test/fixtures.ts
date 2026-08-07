/**
 * A recorded-shape event sequence for `/chat`.
 *
 * Hand-built rather than captured, and deliberately not the happy path: this
 * turn drops a stop, so it carries a `narrative_replaced` and a
 * `slot_dropped` relaxation. Those two are the events most likely to be
 * mishandled and least likely to appear in a casual manual test, so the
 * default fixture is the one that exercises them.
 */
import type { PlaceCard, Relaxation } from '../api/types'

export const KIN_KHAO: PlaceCard = {
  slot: 0,
  place_id: 'ChIJk1Ll3xGAhYARC8CG9K6JHlA',
  name: 'Kin Khao',
  address: '55 Cyril Magnin St, San Francisco, CA 94102',
  rating: 4.4,
  price_level: 2,
  primary_type: 'thai_restaurant',
  latitude: 37.785_66,
  longitude: -122.409_18,
  arrival_time: '2026-08-12T19:00:00-07:00',
  rationale: 'Northern Thai cooking that holds its own without turning the evening formal.',
  booking_url: 'https://resy.com/cities/sf/kin-khao',
  booking_provider: 'resy',
}

export const TRICK_DOG: PlaceCard = {
  slot: 1,
  place_id: 'ChIJ3zGpF5R_j4ARoJ8mS0Kh2vQ',
  name: 'Trick Dog',
  address: '3010 20th St, San Francisco, CA 94110',
  rating: 4.5,
  price_level: 2,
  primary_type: 'cocktail_bar',
  latitude: 37.759_02,
  longitude: -122.411_46,
  arrival_time: '2026-08-12T21:00:00-07:00',
  rationale: 'A ten minute walk south and the room stays loud enough to talk over.',
  booking_url: 'https://maps.google.com/?q=Trick+Dog',
  booking_provider: 'google_maps',
}

export const DROPPED_SLOT_RELAXATION: Relaxation = {
  slot: 2,
  step: 'slot_dropped',
  detail: 'Nothing open for dessert near the bar at that hour.',
}

export const RADIUS_RELAXATION: Relaxation = {
  slot: 1,
  step: 'radius',
  detail: 'Widened past the Mission to about 1.2 km to find a bar.',
}

function frame(event: string, data: unknown): string {
  return `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`
}

/** The full sequence, as one string. Callers re-slice it to choose chunk boundaries. */
export const FULL_STREAM: string = [
  frame('phase', { phase: 'parsing' }),
  frame('phase', { phase: 'retrieving' }),
  frame('candidates', {
    slot: 0,
    places: [
      { place_id: KIN_KHAO.place_id, name: 'Kin Khao', lat: 37.785_66, lng: -122.409_18 },
      { place_id: 'ChIJAAAAAAAAAAARaaaaaaaaaaa', name: 'Lolinda', lat: 37.758_9, lng: -122.419_1 },
    ],
  }),
  frame('candidates', {
    slot: 1,
    places: [{ place_id: TRICK_DOG.place_id, name: 'Trick Dog', lat: 37.759_02, lng: -122.411_46 }],
  }),
  frame('candidates', { slot: 2, places: [] }),
  frame('phase', { phase: 'composing' }),
  frame('delta', { text: 'Start at ' }),
  frame('delta', { text: 'Kin Khao for ' }),
  frame('delta', { text: 'dinner, then Trick Dog, then dessert at Bi-Rite.' }),
  frame('phase', { phase: 'validating' }),
  frame('phase', { phase: 'routing' }),
  frame('narrative_replaced', {
    text: 'Start at Kin Khao for dinner, then walk south to Trick Dog for a drink.',
  }),
  frame('itinerary', {
    stops: [KIN_KHAO, TRICK_DOG],
    narrative: 'Start at Kin Khao for dinner, then walk south to Trick Dog for a drink.',
  }),
  frame('done', {
    conversation_state: {
      constraints: { neighborhood: 'Mission', num_stops: 3, walking_budget_m: 2400 },
      stops: [
        { slot: 0, place_id: KIN_KHAO.place_id, arrival_time: '2026-08-12T19:00:00-07:00' },
        { slot: 1, place_id: TRICK_DOG.place_id, arrival_time: '2026-08-12T21:00:00-07:00' },
      ],
      narrative: 'Start at Kin Khao for dinner, then walk south to Trick Dog for a drink.',
    },
    caveats: [
      'Widened past the Mission to about 1.2 km to find a bar.',
      'Nothing open for dessert near the bar at that hour.',
      'I could only fill 2 of the 3 stops you asked for.',
    ],
    unresolved_checks: ['temporal_coherence'],
    relaxations: [RADIUS_RELAXATION, DROPPED_SLOT_RELAXATION],
  }),
].join('')

/** A turn that legitimately finds nothing. Correct answer, not an error. */
export const EMPTY_ITINERARY_STREAM: string = [
  frame('phase', { phase: 'parsing' }),
  frame('phase', { phase: 'retrieving' }),
  frame('phase', { phase: 'composing' }),
  frame('itinerary', { stops: [], narrative: '' }),
  frame('done', {
    conversation_state: { constraints: {}, stops: [], narrative: '' },
    caveats: ['Nothing in the corpus is open in Bayview at 3am and serves vegan dessert.'],
    unresolved_checks: [],
    relaxations: [],
  }),
].join('')

/** The pipeline blew up mid-stream. Arrives in-band, because the response is already 200. */
export const MID_STREAM_ERROR: string = [
  frame('phase', { phase: 'parsing' }),
  frame('phase', { phase: 'retrieving' }),
  frame('error', { detail: 'connection to server at "127.0.0.1", port 5435 failed' }),
].join('')

/**
 * The same failure, but after the composer had already written half a sentence.
 * The worst shape a failed turn takes: there is real prose on screen describing
 * an evening that will never be finished, and it must not outlive its turn.
 */
export const MID_STREAM_ERROR_WITH_PROSE: string = [
  frame('phase', { phase: 'parsing' }),
  frame('phase', { phase: 'composing' }),
  // Deliberately not a prefix of any other fixture's prose: this exact string is
  // asserted absent later, and a shared opening would match the wrong turn.
  frame('delta', { text: 'Opening at Zuni Cafe, then heading north for' }),
  frame('error', { detail: 'connection to server at "127.0.0.1", port 5435 failed' }),
].join('')
