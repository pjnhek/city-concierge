/**
 * The wire contract, mirroring `app/main.py` and `app/pipeline/models.py`.
 *
 * These types are transcribed from the server, not inferred from a sample
 * response. Where a field is optional on the server it is optional here, and
 * where the server can legitimately send an empty list this file says so,
 * because the three states this UI most often gets wrong -- fewer stops than
 * asked for, no stops at all, and a superseded narrative -- all look like
 * "missing data" to a type written from one happy-path payload.
 */

/** `app.pipeline.models.BookingProvider`. Four different affordances, not four labels. */
export type BookingProvider = 'resy' | 'tock' | 'opentable' | 'google_maps' | 'unknown'

/** The stage names emitted by `run_pipeline`. `composing` and `validating` can repeat. */
export type PipelinePhase = 'parsing' | 'retrieving' | 'composing' | 'validating' | 'routing'

/** `app.pipeline.models.RelaxationStep`. The relaxation ladder's four rungs, in order. */
export type RelaxationStep = 'radius' | 'specificity' | 'price' | 'slot_dropped'

/**
 * `app.pipeline.models.Relaxation`. Added in phase 05 specifically so a client
 * does not have to string-match English to know what was loosened. `detail` is
 * user-facing prose; `slot` and `step` are what the UI branches on.
 */
export interface Relaxation {
  slot: number
  step: RelaxationStep
  detail: string
}

/** `app.pipeline.models.PlaceCard` -- one committed stop, as the itinerary event carries it. */
export interface PlaceCard {
  /**
   * Which slot this stop fills. NOT its position: the relaxation ladder can
   * drop a slot, after which index and slot diverge. Join `Relaxation.slot` on
   * this and never on the array index.
   */
  slot: number
  place_id: string
  name: string
  address?: string | null
  rating?: number | null
  /** 0..4 on Google's scale, already ranked server-side. Not a dollar amount. */
  price_level?: number | null
  primary_type?: string | null
  latitude?: number | null
  longitude?: number | null
  /** ISO 8601 with a UTC offset. Rendered in the venue's local wall time. */
  arrival_time?: string | null
  rationale: string
  booking_url?: string | null
  booking_provider?: BookingProvider | null
}

/** One retrieved place, as the `candidates` event carries it: pins only, no detail yet. */
export interface CandidatePlace {
  place_id: string
  name: string
  lat?: number | null
  lng?: number | null
}

export interface PhaseEvent {
  phase: PipelinePhase
}

export interface CandidatesEvent {
  slot: number
  places: CandidatePlace[]
}

export interface DeltaEvent {
  text: string
}

/**
 * Fires when the prose the client already streamed no longer describes the
 * itinerary being shipped -- a compose retry won, or a stop was dropped. The
 * rendered narrative must be REPLACED with this text. Appending it leaves the
 * user reading a recommendation for a venue that is not in their plan.
 */
export interface NarrativeReplacedEvent {
  text: string
}

export interface ItineraryEvent {
  /** Can be shorter than requested, and can legitimately be empty. */
  stops: PlaceCard[]
  narrative: string
}

export interface DoneEvent {
  /**
   * The serialized prior itinerary. Opaque: post it back VERBATIM on the next
   * turn, including fields this UI never renders. The server reads
   * `stops[].arrival_time` off it to hold the plan's start time across a
   * refinement, so re-serialising it here would change the answer.
   */
  conversation_state: unknown
  /** User-facing prose. Sometimes four items long. Never optional decoration. */
  caveats: string[]
  /** Internal check NAMES. Diagnostic only -- never rendered to a user. */
  unresolved_checks: string[]
  /** The machine-readable half of the relaxation caveats. */
  relaxations: Relaxation[]
}

/**
 * How a turn ended badly, as the CLIENT reads it.
 *
 * Only `pipeline` comes from the server: it arrives as an in-band `error`
 * frame, because by the time one can happen the response is already 200 and
 * the status line is long gone. Every other kind is synthesized here from the
 * transport.
 *
 * This is an enum rather than a string because the RECOVERY differs. Retrying
 * an over-capacity request immediately is wrong, retrying a dropped connection
 * immediately is right, and retrying while the browser is offline cannot work
 * at all. A single "something went wrong" collapses three different next
 * actions into one shrug.
 */
export type FailureKind =
  /** The pipeline raised. The server's own words are in `detail`. */
  | 'pipeline'
  /** 429. A house policy the deployment chose, not a fault. */
  | 'rate_limited'
  /** This browser has no network at all. */
  | 'offline'
  /** The request never reached the server, or the connection dropped mid-stream. */
  | 'unreachable'
  /** The stream went silent for longer than the client is willing to wait. */
  | 'timeout'
  /** 4xx. The server understood the request and refused it. */
  | 'rejected'
  /** 5xx, or a 200 with nothing in it. */
  | 'server'
  /** The stream ended without `done` or `error`. Half a plan is not a plan. */
  | 'truncated'

export interface ErrorEvent {
  /**
   * The raw cause, never paraphrased: the server's message, the exception's
   * text, or the status line. The UI writes its own sentence from `kind` and
   * shows this underneath as evidence, because "something went wrong" removes
   * the one detail that makes a failure fixable.
   */
  detail: string
  /**
   * Absent on an in-band server frame -- the server sends only `detail` -- and
   * read as `pipeline` when missing.
   */
  kind?: FailureKind
  /** Epoch ms, from `Retry-After` on a 429. Absent when the server did not say. */
  retryAt?: number
}

/**
 * A parsed SSE frame, discriminated on the event name.
 *
 * `unknown` is a real member rather than an escape hatch: the server may grow
 * an event this build has never heard of, and a client that throws on one
 * would turn an additive server change into a blank page.
 */
export type ChatEvent =
  | { type: 'phase'; data: PhaseEvent }
  | { type: 'candidates'; data: CandidatesEvent }
  | { type: 'delta'; data: DeltaEvent }
  | { type: 'narrative_replaced'; data: NarrativeReplacedEvent }
  | { type: 'itinerary'; data: ItineraryEvent }
  | { type: 'done'; data: DoneEvent }
  | { type: 'error'; data: ErrorEvent }
  | { type: 'unknown'; event: string; data: unknown }

/** `app.main.ChatRequest`. */
export interface ChatRequest {
  message: string
  /**
   * Accepted by the server and currently READ BY NOTHING: `run_pipeline` takes
   * the message and the prior itinerary, not a transcript. Multi-turn
   * refinement rides entirely on `conversation_state`. Sent because it is part
   * of the request model, not because it carries memory.
   */
  history: { role: string; content: string }[]
  conversation_state: unknown | null
}
