import { describe, expect, it } from 'vitest'
import {
  bookingLabel,
  formatArrival,
  formatDay,
  formatPrice,
  formatRating,
  formatType,
  phaseLabel,
  relaxationBadge,
} from './format'

describe('formatArrival', () => {
  // The plan is in San Francisco. A reviewer opening this in New York must
  // still read the hour the venue expects them, not the hour on their own
  // clock -- and this test would pass by accident on a machine set to PT, so
  // it deliberately feeds a UTC-stamped instant as well as a PT-stamped one.
  it('renders the venue local time from an offset-stamped instant', () => {
    expect(formatArrival('2026-08-12T19:00:00-07:00')).toBe('7:00 PM')
  })

  it('renders the same wall time from the same instant expressed in UTC', () => {
    expect(formatArrival('2026-08-13T02:00:00Z')).toBe('7:00 PM')
  })

  it('reads a naive timestamp as wall time rather than guessing a zone', () => {
    // A client that dropped the offset is the bug that used to 500 the server.
    // Rendering it as written is the honest reading: there is no instant here
    // to convert, only a stated hour.
    expect(formatArrival('2026-08-12T19:00:00')).toBe('7:00 PM')
  })

  it('handles midnight and noon without an off-by-twelve', () => {
    expect(formatArrival('2026-08-12T00:15:00')).toBe('12:15 AM')
    expect(formatArrival('2026-08-12T12:05:00')).toBe('12:05 PM')
  })

  it('returns null for nothing, rather than a placeholder time', () => {
    expect(formatArrival(null)).toBeNull()
    expect(formatArrival(undefined)).toBeNull()
    expect(formatArrival('')).toBeNull()
    expect(formatArrival('not a date')).toBeNull()
  })
})

describe('formatDay', () => {
  it('names the day of the plan', () => {
    expect(formatDay('2026-08-12T19:00:00-07:00')).toBe('Wed Aug 12')
  })

  it('returns null when there is no date to name', () => {
    expect(formatDay(null)).toBeNull()
  })
})

describe('formatPrice', () => {
  it('maps the 0..4 rank to dollar signs', () => {
    expect(formatPrice(0)).toBe('Free')
    expect(formatPrice(1)).toBe('$')
    expect(formatPrice(4)).toBe('$$$$')
  })

  it('says nothing when the level is unknown', () => {
    // Google leaves this unset often. An unpriced venue is not a cheap one.
    expect(formatPrice(null)).toBeNull()
    expect(formatPrice(undefined)).toBeNull()
    expect(formatPrice(9)).toBeNull()
  })
})

describe('formatRating', () => {
  it('shows one decimal place', () => {
    expect(formatRating(4.4)).toBe('4.4')
    expect(formatRating(5)).toBe('5.0')
  })

  it('says nothing for an unrated place', () => {
    expect(formatRating(null)).toBeNull()
  })
})

describe('formatType', () => {
  it('turns a Google primary_type into a readable label', () => {
    expect(formatType('thai_restaurant')).toBe('Thai Restaurant')
    expect(formatType('bar')).toBe('Bar')
  })

  it('returns null when the place has no type', () => {
    expect(formatType(null)).toBeNull()
    expect(formatType('')).toBeNull()
  })
})

describe('bookingLabel', () => {
  // google_maps and unknown are two different affordances, not two spellings
  // of one. Collapsing them mislabels the button.
  it('names each provider distinctly', () => {
    expect(bookingLabel('resy')).toBe('Reserve on Resy')
    expect(bookingLabel('tock')).toBe('Book on Tock')
    expect(bookingLabel('opentable')).toBe('Book on OpenTable')
    expect(bookingLabel('google_maps')).toBe('Open in Google Maps')
    expect(bookingLabel('unknown')).toBe('Open venue website')
  })

  it('falls back to the vaguest honest label for no provider', () => {
    expect(bookingLabel(null)).toBe('Open venue website')
  })
})

describe('phaseLabel', () => {
  it('names each stage in the product own words', () => {
    expect(phaseLabel('parsing')).toBe('Reading your request')
    expect(phaseLabel('retrieving')).toBe('Searching the city')
    expect(phaseLabel('composing')).toBe('Building the bill')
    expect(phaseLabel('validating')).toBe('Checking it over')
    expect(phaseLabel('routing')).toBe('Timing the walk')
  })
})

describe('relaxationBadge', () => {
  it('labels each rung of the ladder', () => {
    expect(relaxationBadge('radius')).toBe('SEARCHED WIDER')
    expect(relaxationBadge('specificity')).toBe('LOOSER MATCH')
    expect(relaxationBadge('price')).toBe('OVER BUDGET')
    expect(relaxationBadge('slot_dropped')).toBe('NOT FILLED')
  })
})
