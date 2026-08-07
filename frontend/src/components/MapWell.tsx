/**
 * The map region.
 *
 * Two ink colours doing semantic work, per DESIGN.md: cool pins are places the
 * pipeline is still considering, hot numbered plates are the stops it
 * committed to. A pin changing colour is reporting a state change, which is
 * why the candidates event is worth rendering at all -- it lands seconds
 * before the composer has written a word.
 *
 * The Google key is read at RENDER time rather than at module scope. v1 learned
 * this: at module scope the value is frozen before a test or a late injection
 * can set it, and the fallback then renders with a perfectly good key sitting
 * in the environment.
 */

import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  APILoadingStatus,
  APIProvider,
  AdvancedMarker,
  Map,
  useApiLoadingStatus,
  useMap,
} from '@vis.gl/react-google-maps'
import { MapPlate } from './MapPlate'
import { RouteInk, type RouteSummary } from './RouteInk'
import { selectCandidatePins, selectRoutableStops, type StreamState } from '../state/streamReducer'
import type { CandidatePlace, PlaceCard } from '../api/types'

const SF_CENTER = { lat: 37.7749, lng: -122.4194 }

const mapsApiKey = (): string => import.meta.env.VITE_GOOGLE_MAPS_API_KEY ?? ''
const mapsMapId = (): string => import.meta.env.VITE_GOOGLE_MAPS_MAP_ID || 'DEMO_MAP_ID'

interface MapWellProps {
  state: StreamState
  activeId: string | null
  onSelect: (placeId: string) => void
}

export function MapWell({ state, activeId, onSelect }: MapWellProps) {
  const apiKey = mapsApiKey()
  if (!apiKey) return <MapPlate stops={state.stops} reason="missing-key" />

  return (
    <APIProvider apiKey={apiKey}>
      <MapOrPlate state={state} activeId={activeId} onSelect={onSelect} />
    </APIProvider>
  )
}

/**
 * A configured key is not a working one.
 *
 * A browser key is restricted by referrer, so the script loads and then
 * refuses the moment the app answers on a hostname the key has never heard of
 * -- which is exactly what a first deploy is. Left unhandled that is a silent
 * empty well where the route should be. The printed plate already carries
 * everything the map would have, so the failure degrades to it rather than to
 * a blank rectangle.
 */
function MapOrPlate({ state, activeId, onSelect }: MapWellProps) {
  const status = useApiLoadingStatus()

  const stops = useMemo(() => selectRoutableStops(state), [state])
  const candidates = useMemo(
    () =>
      selectCandidatePins(state).filter(
        (place): place is CandidatePlace & { lat: number; lng: number } =>
          typeof place.lat === 'number' && typeof place.lng === 'number',
      ),
    [state],
  )

  if (status === APILoadingStatus.FAILED || status === APILoadingStatus.AUTH_FAILURE) {
    return <MapPlate stops={state.stops} reason="load-failed" />
  }

  return (
    <section aria-label="Map" className="relative min-h-[20rem] bg-ink-800">
      <Plotted stops={stops} candidates={candidates} activeId={activeId} onSelect={onSelect} />
    </section>
  )
}

interface PlottedProps {
  stops: PlaceCard[]
  candidates: (CandidatePlace & { lat: number; lng: number })[]
  activeId: string | null
  onSelect: (placeId: string) => void
}

function Plotted({ stops, candidates, activeId, onSelect }: PlottedProps) {
  const [summary, setSummary] = useState<RouteSummary | null>(null)
  const handleSummary = useCallback((next: RouteSummary | null) => setSummary(next), [])

  return (
    <>
      <Map
        mapId={mapsMapId()}
        // LIGHT, not DARK, and this was decided by looking at it. Google's dark
        // scheme against the ink ground gave a map you could not read: the
        // labels sit a few percent off the page background and the whole well
        // reads as a void. A light map is also the more honest object here --
        // the poster world puts paper wherever there is something to read, and
        // a map is something to read. It sits in the ink sheet as an inset
        // plate, which is what the no-key fallback is literally called.
        colorScheme="LIGHT"
        defaultCenter={SF_CENTER}
        defaultZoom={13}
        gestureHandling="greedy"
        disableDefaultUI={false}
        className="h-full min-h-[20rem] w-full"
      >
        {candidates.map((place) => (
          <AdvancedMarker
            key={`candidate-${place.place_id}`}
            position={{ lat: place.lat, lng: place.lng }}
            title={`${place.name} (under consideration)`}
            zIndex={1}
          >
            {/* Second ink: found, not chosen. */}
            <span className="ink-drop block h-2.5 w-2.5 rounded-full border border-ink-900 bg-cool" />
          </AdvancedMarker>
        ))}

        {stops.map((stop, index) => (
          <AdvancedMarker
            key={`stop-${stop.place_id}-${stop.slot}`}
            position={{ lat: stop.latitude!, lng: stop.longitude! }}
            title={stop.name}
            onClick={() => onSelect(stop.place_id)}
            zIndex={10 + index}
          >
            <span
              className={
                'flex items-center justify-center border-2 border-soot font-ticket text-[0.78rem] font-bold text-stock transition-transform duration-150 ' +
                (activeId === stop.place_id
                  ? 'h-8 w-8 scale-110 bg-hot shadow-[3px_4px_0_rgba(0,0,0,0.5)]'
                  : 'h-7 w-7 bg-hot')
              }
            >
              {index + 1}
            </span>
          </AdvancedMarker>
        ))}

        <FitToPlan stops={stops} candidates={candidates} />
        <RouteInk stops={stops} onSummary={handleSummary} />
      </Map>

      {summary ? (
        <p className="pointer-events-none absolute bottom-3 left-3 border-2 border-soot bg-stock px-2.5 py-1 font-ticket text-[0.68rem] font-bold uppercase tracking-[0.12em] text-soot">
          {summary.approximate
            ? `${summary.legs} leg${summary.legs === 1 ? '' : 's'} · straight line, no route available`
            : `${summary.minutes} min walk · ${summary.legs} leg${summary.legs === 1 ? '' : 's'}`}
        </p>
      ) : null}
    </>
  )
}

/**
 * Keep everything plotted in view.
 *
 * Fits to the committed stops once there are any, and to the candidates before
 * that -- so the viewport moves to the right part of the city while the search
 * is still running, which is the whole point of drawing candidates early.
 */
function FitToPlan({ stops, candidates }: Pick<PlottedProps, 'stops' | 'candidates'>) {
  const map = useMap()

  const targets = useMemo(() => {
    if (stops.length > 0) {
      return stops.map((stop) => ({ lat: stop.latitude!, lng: stop.longitude! }))
    }
    return candidates.map((place) => ({ lat: place.lat, lng: place.lng }))
  }, [stops, candidates])

  const signature = useMemo(
    () => targets.map((point) => `${point.lat},${point.lng}`).join('|'),
    [targets],
  )

  useEffect(() => {
    if (!map || targets.length === 0 || !window.google?.maps) return
    if (targets.length === 1) {
      map.setCenter(targets[0]!)
      map.setZoom(15)
      return
    }
    const bounds = new window.google.maps.LatLngBounds()
    for (const point of targets) bounds.extend(point)
    map.fitBounds(bounds, 72)
    // `targets` is rebuilt on every render; the signature is what actually
    // changes when the plotted set does.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [map, signature])

  return null
}
