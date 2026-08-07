/**
 * Display formatting. Pure, and tested directly, because two of these are
 * quietly load-bearing: an arrival time rendered in the wrong zone tells the
 * user to show up at the wrong hour, and a booking label that collapses two
 * providers mislabels what the button will actually do.
 */

import type { BookingProvider, PipelinePhase, RelaxationStep } from '../api/types'

/**
 * The corpus is San Francisco and only San Francisco, so the venue's zone is
 * known rather than guessed. Naming it here means an offset-stamped instant
 * renders as the hour the venue expects whatever the reader's own clock says
 * -- and the server has stamped `arrival_time` in UTC before now, so trusting
 * the string's own HH:MM would have been wrong the moment it did.
 */
const VENUE_ZONE = 'America/Los_Angeles'

const TIME_FORMAT = new Intl.DateTimeFormat('en-US', {
  hour: 'numeric',
  minute: '2-digit',
  timeZone: VENUE_ZONE,
})

const DAY_FORMAT = new Intl.DateTimeFormat('en-US', {
  weekday: 'short',
  month: 'short',
  day: 'numeric',
  timeZone: VENUE_ZONE,
})

// For a naive timestamp, where the calendar date written in the string IS the
// date and there is no instant to convert. Pinned to UTC so the anchor built
// from those Y-M-D numbers is read back unshifted.
const DAY_FORMAT_LITERAL = new Intl.DateTimeFormat('en-US', {
  weekday: 'short',
  month: 'short',
  day: 'numeric',
  timeZone: 'UTC',
})

/**
 * ICU emits a narrow no-break space (U+202F) before AM/PM in recent versions and
 * a plain space in older ones. Normalising means the layout and the tests do not
 * depend on which ICU the machine happens to ship. Written as escapes so the
 * characters are visible in source rather than invisible.
 */
const normalizeSpaces = (value: string): string => value.replace(/[\u202f\u00a0]/g, ' ')

const HAS_ZONE = /(?:Z|[+-]\d{2}:?\d{2})$/
const WALL_CLOCK = /^\d{4}-\d{2}-\d{2}[T ](\d{2}):(\d{2})/

/**
 * "7:00 PM", in the venue's local time.
 *
 * A timestamp with no zone is read as wall time rather than assumed to be UTC.
 * There is no instant in a naive string to convert, only a stated hour, and
 * guessing a zone for it is how "arrive at 7" becomes "arrive at midnight".
 */
export function formatArrival(iso: string | null | undefined): string | null {
  if (!iso) return null
  const trimmed = iso.trim()

  if (!HAS_ZONE.test(trimmed)) {
    const match = WALL_CLOCK.exec(trimmed)
    if (!match) return null
    return to12Hour(Number(match[1]), Number(match[2]))
  }

  const date = new Date(trimmed)
  if (Number.isNaN(date.getTime())) return null
  return normalizeSpaces(TIME_FORMAT.format(date))
}

/**
 * "Wed Aug 12".
 *
 * A naive timestamp is read the same way `formatArrival` reads it -- as the
 * date written in the string. Appending Z and converting to Pacific walked an
 * early-morning wall time back a day, so the masthead printed "Tue Aug 11"
 * above door times that said Wednesday. The two are rendered a few centimetres
 * apart, and a dateline that disagrees with the times under it is worse than
 * no dateline at all. Found by a cross-AI review.
 */
export function formatDay(iso: string | null | undefined): string | null {
  if (!iso) return null
  const trimmed = iso.trim()

  // ICU punctuates this as "Wed, Aug 12". A dateline on a bill is not
  // punctuated, and the comma reads as sloppy at display size.
  const render = (date: Date, format: Intl.DateTimeFormat): string =>
    normalizeSpaces(format.format(date)).replace(',', '')

  if (HAS_ZONE.test(trimmed)) {
    const date = new Date(trimmed)
    if (Number.isNaN(date.getTime())) return null
    return render(date, DAY_FORMAT)
  }

  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(trimmed)
  if (!match) return null
  const anchor = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])))
  if (Number.isNaN(anchor.getTime())) return null
  return render(anchor, DAY_FORMAT_LITERAL)
}

function to12Hour(hour: number, minute: number): string | null {
  if (!Number.isInteger(hour) || hour < 0 || hour > 23) return null
  if (!Number.isInteger(minute) || minute < 0 || minute > 59) return null
  const suffix = hour < 12 ? 'AM' : 'PM'
  const display = hour % 12 === 0 ? 12 : hour % 12
  return `${display}:${String(minute).padStart(2, '0')} ${suffix}`
}

/**
 * "3:41", or "1:04:00" once there is an hour on the clock.
 *
 * Ceiling rather than floor: a wait of 400ms is "1", not "0", because a
 * countdown that sits on zero while the button is still disabled reads as a
 * stuck interface.
 */
export function formatCountdown(msRemaining: number): string {
  const total = Math.max(0, Math.ceil(msRemaining / 1000))
  const seconds = String(total % 60).padStart(2, '0')
  const minutes = Math.floor(total / 60) % 60
  const hours = Math.floor(total / 3600)
  if (hours > 0) return `${hours}:${String(minutes).padStart(2, '0')}:${seconds}`
  return `${minutes}:${seconds}`
}

const PRICE_LABELS = ['Free', '$', '$$', '$$$', '$$$$'] as const

/**
 * Google's 0..4 rank, already ranked server-side. Never a dollar amount, and
 * never a default: Google leaves this unset often, and an unpriced venue is
 * not a cheap one.
 */
export function formatPrice(level: number | null | undefined): string | null {
  if (typeof level !== 'number' || !Number.isInteger(level)) return null
  return PRICE_LABELS[level] ?? null
}

export function formatRating(rating: number | null | undefined): string | null {
  if (typeof rating !== 'number' || Number.isNaN(rating)) return null
  return rating.toFixed(1)
}

/** "thai_restaurant" -> "Thai Restaurant". */
export function formatType(primaryType: string | null | undefined): string | null {
  if (!primaryType) return null
  return primaryType
    .split('_')
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(' ')
}

/**
 * The booking service has a three-tier fallback and the tiers are three
 * different promises: a real reservation, the venue's own site, and a map
 * search that is only a way to find the place. Each keeps its own words.
 */
const BOOKING_LABELS: Record<BookingProvider, string> = {
  resy: 'Reserve on Resy',
  tock: 'Book on Tock',
  opentable: 'Book on OpenTable',
  google_maps: 'Open in Google Maps',
  unknown: 'Open venue website',
}

export function bookingLabel(provider: BookingProvider | null | undefined): string {
  return provider ? (BOOKING_LABELS[provider] ?? BOOKING_LABELS.unknown) : BOOKING_LABELS.unknown
}

/**
 * The stage names, in the product's language rather than the pipeline's. These
 * are the only thing on screen for the first second of a request, so they say
 * what is happening, not which function is running.
 */
const PHASE_LABELS: Record<PipelinePhase, string> = {
  parsing: 'Reading your request',
  retrieving: 'Searching the city',
  composing: 'Building the bill',
  validating: 'Checking it over',
  routing: 'Timing the walk',
}

export function phaseLabel(phase: PipelinePhase): string {
  return PHASE_LABELS[phase]
}

/**
 * The relaxation ladder's four rungs as short stamps. Rendered from
 * `relaxations[].step`, never by matching words in the caveat prose.
 */
const RELAXATION_BADGES: Record<RelaxationStep, string> = {
  radius: 'SEARCHED WIDER',
  specificity: 'LOOSER MATCH',
  price: 'OVER BUDGET',
  slot_dropped: 'NOT FILLED',
}

export function relaxationBadge(step: RelaxationStep): string {
  return RELAXATION_BADGES[step]
}
