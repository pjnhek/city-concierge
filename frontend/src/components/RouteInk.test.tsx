/**
 * The route drawn on the map, against a controllable fake Directions service.
 *
 * The point of holding the callback rather than resolving it immediately is
 * that the defect this file exists for lives entirely in the gap between a new
 * itinerary arriving and its route coming back.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render } from '@testing-library/react'
import { RouteInk } from './RouteInk'
import { KIN_KHAO, TRICK_DOG } from '../test/fixtures'
import type { PlaceCard } from '../api/types'

const THIRD: PlaceCard = { ...KIN_KHAO, slot: 5, place_id: 'ChIJZZZZZZZZZZZZZZZZZZZZZZ', name: 'Bi-Rite' }

let map: object
let pendingCallbacks: ((result: unknown, status: string) => void)[]
let renderer: {
  setMap: ReturnType<typeof vi.fn>
  getMap: ReturnType<typeof vi.fn>
  setDirections: ReturnType<typeof vi.fn>
  map: unknown
}
let polylines: { setMap: ReturnType<typeof vi.fn> }[]

vi.mock('@vis.gl/react-google-maps', () => ({
  useMap: () => map,
}))

function directionsResult(minutes: number) {
  return { routes: [{ legs: [{ duration: { value: minutes * 60 } }] }] }
}

beforeEach(() => {
  map = { id: 'map' }
  pendingCallbacks = []
  polylines = []
  renderer = {
    map: null,
    setMap: vi.fn(function (this: typeof renderer, value: unknown) {
      renderer.map = value
    }),
    getMap: vi.fn(() => renderer.map),
    setDirections: vi.fn(),
  }

  ;(window as unknown as { google: unknown }).google = {
    maps: {
      TravelMode: { WALKING: 'WALKING' },
      DirectionsService: class {
        route(_request: unknown, callback: (result: unknown, status: string) => void) {
          pendingCallbacks.push(callback)
        }
      },
      DirectionsRenderer: class {
        constructor() {
          return renderer as unknown as google.maps.DirectionsRenderer
        }
      },
      Polyline: class {
        setMap = vi.fn()
        constructor() {
          polylines.push(this as unknown as { setMap: ReturnType<typeof vi.fn> })
        }
      },
    },
  }
})

afterEach(() => {
  cleanup()
  delete (window as unknown as { google?: unknown }).google
})

describe('RouteInk', () => {
  it('draws the walking route once Directions answers', () => {
    const onSummary = vi.fn()
    render(<RouteInk stops={[KIN_KHAO, TRICK_DOG]} onSummary={onSummary} />)

    expect(pendingCallbacks).toHaveLength(1)
    pendingCallbacks[0]!(directionsResult(11), 'OK')

    expect(renderer.setDirections).toHaveBeenCalledTimes(1)
    expect(onSummary).toHaveBeenLastCalledWith({ minutes: 11, legs: 1, approximate: false })
  })

  // The defect, found by a cross-AI review. Between a new itinerary landing and
  // its route coming back, the map showed the NEW numbered stops joined by the
  // OLD plan's line -- and if the second request never called back, that line
  // stayed there forever.
  it('takes the previous route off the map before the next one is answered', () => {
    const onSummary = vi.fn()
    const { rerender } = render(<RouteInk stops={[KIN_KHAO, TRICK_DOG]} onSummary={onSummary} />)
    pendingCallbacks[0]!(directionsResult(11), 'OK')
    expect(renderer.map).toBe(map)

    onSummary.mockClear()
    rerender(<RouteInk stops={[TRICK_DOG, THIRD]} onSummary={onSummary} />)

    // Detached, and the badge no longer claims the old plan's walking time,
    // while the new request is still in flight.
    expect(renderer.map).toBeNull()
    expect(onSummary).toHaveBeenLastCalledWith(null)

    pendingCallbacks.at(-1)!(directionsResult(4), 'OK')
    expect(renderer.map).toBe(map)
    expect(onSummary).toHaveBeenLastCalledWith({ minutes: 4, legs: 1, approximate: false })
  })

  it('does not leave a straight-line stand-in behind when the plan changes', () => {
    const onSummary = vi.fn()
    const { rerender } = render(<RouteInk stops={[KIN_KHAO, TRICK_DOG]} onSummary={onSummary} />)
    // Directions declines -- the browser key may not have the API enabled.
    pendingCallbacks[0]!(null, 'REQUEST_DENIED')
    expect(polylines).toHaveLength(1)
    expect(onSummary).toHaveBeenLastCalledWith({ minutes: 0, legs: 1, approximate: true })

    rerender(<RouteInk stops={[TRICK_DOG, THIRD]} onSummary={onSummary} />)
    expect(polylines[0]!.setMap).toHaveBeenCalledWith(null)
  })

  it('clears everything when the plan drops below two routable stops', () => {
    const onSummary = vi.fn()
    const { rerender } = render(<RouteInk stops={[KIN_KHAO, TRICK_DOG]} onSummary={onSummary} />)
    pendingCallbacks[0]!(directionsResult(11), 'OK')

    rerender(<RouteInk stops={[KIN_KHAO]} onSummary={onSummary} />)
    expect(renderer.map).toBeNull()
    expect(onSummary).toHaveBeenLastCalledWith(null)
  })

  it('ignores a stale answer that arrives after the plan moved on', () => {
    const onSummary = vi.fn()
    const { rerender } = render(<RouteInk stops={[KIN_KHAO, TRICK_DOG]} onSummary={onSummary} />)
    const stale = pendingCallbacks[0]!

    rerender(<RouteInk stops={[TRICK_DOG, THIRD]} onSummary={onSummary} />)
    renderer.setDirections.mockClear()

    stale(directionsResult(99), 'OK')
    expect(renderer.setDirections).not.toHaveBeenCalled()
  })

  it('takes the route off the map on unmount', () => {
    const { unmount } = render(<RouteInk stops={[KIN_KHAO, TRICK_DOG]} onSummary={vi.fn()} />)
    pendingCallbacks[0]!(directionsResult(11), 'OK')
    unmount()
    expect(renderer.map).toBeNull()
  })
})
