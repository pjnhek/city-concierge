/**
 * The walking route between the stops, drawn on the map.
 *
 * Two things carried over from v1, both learned the hard way:
 *
 *  1. `setMap` is re-asserted on every effect run. Binding only at creation
 *     left the renderer orphaned -- drawing onto no map, polyline invisible --
 *     whenever the ref outlived its map association. `setMap` is idempotent,
 *     so re-asserting costs nothing.
 *  2. Results are cached per itinerary signature, so a re-render does not
 *     re-bill a Directions call.
 *
 * The fallback is the honest part. The browser key may not have the Directions
 * API enabled -- the server's own `GOOGLE_DIRECTIONS_API_KEY` is empty in
 * local development for exactly that reason -- so when routing fails the map
 * draws a DASHED straight line and says so. A solid line implying a walked
 * route that was never computed is the same class of quiet overclaim the small
 * print exists to prevent.
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { useMap } from '@vis.gl/react-google-maps'
import type { PlaceCard } from '../api/types'

const INK_HOT = '#e2286b'

interface RouteInkProps {
  stops: PlaceCard[]
  onSummary: (summary: RouteSummary | null) => void
}

export interface RouteSummary {
  minutes: number
  legs: number
  /** True when Directions declined and this is a straight-line stand-in. */
  approximate: boolean
}

export function RouteInk({ stops, onSummary }: RouteInkProps) {
  const map = useMap()
  const rendererRef = useRef<google.maps.DirectionsRenderer | null>(null)
  const serviceRef = useRef<google.maps.DirectionsService | null>(null)
  const fallbackRef = useRef<google.maps.Polyline | null>(null)
  const cacheRef = useRef(new Map<string, google.maps.DirectionsResult>())
  const [, setRendered] = useState(0)

  const points = useMemo(
    () =>
      stops
        .filter(
          (stop): stop is PlaceCard & { latitude: number; longitude: number } =>
            typeof stop.latitude === 'number' && typeof stop.longitude === 'number',
        )
        .map((stop) => ({ lat: stop.latitude, lng: stop.longitude })),
    [stops],
  )

  const signature = useMemo(
    () => stops.map((stop) => stop.place_id).join('|'),
    [stops],
  )

  useEffect(() => {
    if (!map || !window.google?.maps) return

    const clearFallback = (): void => {
      fallbackRef.current?.setMap(null)
      fallbackRef.current = null
    }

    // Detach whatever is currently drawn BEFORE asking for the new route.
    // Without this the map spent the length of a Directions round-trip showing
    // the NEW numbered stops joined by the OLD plan's line -- and if the new
    // request never called back, that line stayed there for good. Found by a
    // cross-AI review. The cached path re-attaches synchronously below, so
    // there is nothing to see; only the in-flight case is affected.
    rendererRef.current?.setMap(null)
    clearFallback()
    onSummary(null)

    if (points.length < 2) return

    serviceRef.current ??= new window.google.maps.DirectionsService()
    rendererRef.current ??= new window.google.maps.DirectionsRenderer({
      suppressMarkers: true,
      preserveViewport: true,
      polylineOptions: { strokeColor: INK_HOT, strokeWeight: 5, strokeOpacity: 0.95 },
    })

    let cancelled = false

    const drawStraightLine = (): void => {
      clearFallback()
      fallbackRef.current = new window.google.maps.Polyline({
        path: points,
        strokeColor: INK_HOT,
        strokeOpacity: 0,
        icons: [
          {
            icon: { path: 'M 0,-1 0,1', strokeOpacity: 0.9, strokeColor: INK_HOT, scale: 3 },
            offset: '0',
            repeat: '12px',
          },
        ],
        map,
      })
      onSummary({ minutes: 0, legs: points.length - 1, approximate: true })
    }

    const render = (result: google.maps.DirectionsResult): void => {
      clearFallback()
      // Re-attaching here rather than at construction is the point of the
      // detach above, and it doubles as v1's lesson: a renderer bound only
      // once ends up orphaned -- drawing onto no map, polyline invisible --
      // the moment its ref outlives its map association. setMap is idempotent.
      if (rendererRef.current?.getMap() !== map) rendererRef.current?.setMap(map)
      rendererRef.current?.setDirections(result)
      const legs = result.routes[0]?.legs ?? []
      const seconds = legs.reduce((total, leg) => total + (leg.duration?.value ?? 0), 0)
      onSummary({ minutes: Math.round(seconds / 60), legs: legs.length, approximate: false })
      setRendered((count) => count + 1)
    }

    const cached = cacheRef.current.get(signature)
    if (cached) {
      render(cached)
      return
    }

    serviceRef.current.route(
      {
        origin: points[0]!,
        destination: points[points.length - 1]!,
        waypoints: points.slice(1, -1).map((location) => ({ location, stopover: true })),
        travelMode: window.google.maps.TravelMode.WALKING,
        optimizeWaypoints: false,
      },
      (result, status) => {
        if (cancelled) return
        if (status === 'OK' && result) {
          cacheRef.current.set(signature, result)
          render(result)
        } else {
          drawStraightLine()
        }
      },
    )

    return () => {
      cancelled = true
    }
  }, [map, points, signature, onSummary])

  // Take the route off the map when this unmounts, or it outlives the plan.
  useEffect(
    () => () => {
      rendererRef.current?.setMap(null)
      fallbackRef.current?.setMap(null)
    },
    [],
  )

  return null
}
