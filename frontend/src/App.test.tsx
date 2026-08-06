/**
 * The whole page against a real stream.
 *
 * These drive the app through `streamChat` with a stubbed `fetch` rather than
 * mocking the client, so the same parser, the same reducer and the same
 * components run as in the browser. What is being checked is the set of
 * behaviours the phase brief calls out as easy to get wrong and invisible in a
 * casual manual test: the intermediate events being rendered at all, the
 * superseded narrative being replaced rather than appended, an itinerary that
 * is short or empty being an answer, and the caveats never being optional.
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import App from './App'
import { streamOf } from './test/streams'
import { EMPTY_ITINERARY_STREAM, FULL_STREAM, MID_STREAM_ERROR } from './test/fixtures'

function stubStream(wire: string) {
  vi.stubGlobal(
    'fetch',
    vi.fn(() => Promise.resolve(new Response(streamOf([wire]), { status: 200 }))),
  )
}

async function ask(message = 'dinner in the Mission then a drink'): Promise<void> {
  const user = userEvent.setup()
  await user.type(screen.getByLabelText(/what are you in the mood for/i), message)
  await user.click(screen.getByRole('button', { name: /make me a bill/i }))
}

/**
 * Queries are scoped to a region on purpose. A stop name appears on the bill
 * AND on the printed plate, and "small print" appears in the settled-turn
 * screen-reader announcement -- so an unscoped `getByText` here would either
 * fail on a duplicate or pass by matching the wrong one.
 */
const bill = (): HTMLElement => screen.getByRole('region', { name: /itinerary/i })
const smallPrint = (): HTMLElement => screen.getByRole('region', { name: /small print/i })

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('App', () => {
  it('offers the plan panel as an empty state before anything is asked', () => {
    render(<App />)
    expect(screen.getByText(/no bill yet/i)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /make me a bill/i })).toBeDisabled()
  })

  it('renders the settled bill in billing order with door times', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()

    const itinerary = await screen.findByRole('region', { name: /itinerary/i })
    expect(await within(itinerary).findByText('Kin Khao')).toBeInTheDocument()
    expect(within(itinerary).getByText('Trick Dog')).toBeInTheDocument()
    expect(within(itinerary).getByText(/headlining/i)).toBeInTheDocument()
    expect(within(itinerary).getByText(/doors 7:00 pm/i)).toBeInTheDocument()
  })

  // The stage names are the product for the first second of a request. A
  // spinner here would throw away the reason the first frame lands in ~0.2s.
  it('shows the pipeline stages and the per-slot candidate counts', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()

    const progress = await screen.findByRole('region', { name: /progress/i })
    await waitFor(() => expect(within(progress).getByText(/timing the walk/i)).toBeInTheDocument())
    expect(within(progress).getByText(/2 found/i)).toBeInTheDocument()
    // Slot 2 came back with nothing, which is the first warning that the plan
    // will come up short.
    expect(within(progress).getByText(/nothing found/i)).toBeInTheDocument()
  })

  // The single most consequential behaviour on the page.
  it('replaces the superseded narrative instead of appending to it', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()

    await screen.findByText(/corrected mid-plan/i)
    expect(screen.getByText(/walk south to Trick Dog/i)).toBeInTheDocument()
    // Bi-Rite was streamed and then dropped. If it is still on screen, the
    // user is reading a recommendation for a venue that is not on the bill.
    expect(screen.queryByText(/Bi-Rite/i)).not.toBeInTheDocument()
  })

  it('prints every caveat, in full', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()

    await screen.findByRole('region', { name: /small print/i })
    expect(within(smallPrint()).getByText(/widened past the Mission/i)).toBeInTheDocument()
    expect(within(smallPrint()).getByText(/nothing open for dessert/i)).toBeInTheDocument()
    expect(within(smallPrint()).getByText(/only fill 2 of the 3 stops/i)).toBeInTheDocument()
  })

  it('badges the relaxed stop from the structured relaxation, not the prose', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()

    // slot 1 was widened, and Trick Dog fills slot 1. Joining on position
    // instead would put the badge on Kin Khao.
    const trickDog = (await within(bill()).findByText('Trick Dog')).closest('article')
    expect(within(trickDog!).getByText('SEARCHED WIDER')).toBeInTheDocument()

    const kinKhao = within(bill()).getByText('Kin Khao').closest('article')
    expect(within(kinKhao!).queryByText('SEARCHED WIDER')).not.toBeInTheDocument()
  })

  it('puts a dropped slot in the small print, where it has no stop to sit beside', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()

    await screen.findByRole('region', { name: /small print/i })
    expect(within(smallPrint()).getByText(/stop 3 · NOT FILLED/i)).toBeInTheDocument()
  })

  // Diagnostics. Rendering these raw would put "temporal_coherence" in front
  // of someone deciding where to have dinner.
  it('never renders the internal check names', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()
    await within(bill()).findByText('Kin Khao')
    expect(screen.queryByText(/temporal_coherence/)).not.toBeInTheDocument()
  })

  it('renders an empty itinerary as an answer rather than a failure', async () => {
    stubStream(EMPTY_ITINERARY_STREAM)
    render(<App />)
    await ask('a vegan dessert place in Bayview open at 3am')

    expect(await screen.findByText(/nothing fit/i)).toBeInTheDocument()
    expect(screen.getByText(/open in Bayview at 3am/i)).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('reports a mid-stream failure in the server own words', async () => {
    stubStream(MID_STREAM_ERROR)
    render(<App />)
    await ask()

    const alert = await screen.findByRole('alert')
    // Paraphrasing this to "something went wrong" removes the one detail that
    // makes it fixable.
    expect(within(alert).getByText(/port 5435/)).toBeInTheDocument()
  })

  it('posts the previous conversation_state back verbatim on a refinement turn', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()
    await within(bill()).findByText('Kin Khao')

    await ask('make the second stop cheaper')
    await waitFor(() => expect(vi.mocked(fetch)).toHaveBeenCalledTimes(2))

    const second = vi.mocked(fetch).mock.calls[1]![1] as RequestInit
    const body = JSON.parse(second.body as string)
    expect(body.message).toBe('make the second stop cheaper')
    // Whole itinerary, unmodified. The server reads stops[].arrival_time off
    // it to hold the plan's start time across the turn.
    expect(body.conversation_state.stops[0].arrival_time).toBe('2026-08-12T19:00:00-07:00')
    expect(body.conversation_state.constraints.neighborhood).toBe('Mission')
  })

  it('keeps the previous plan on screen while the next turn streams', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()
    await within(bill()).findByText('Kin Khao')

    // A stream that never finishes, so the intermediate state is observable.
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise<Response>(() => {}),
      ),
    )
    await ask('make it cheaper')

    expect(within(bill()).getByText('Kin Khao')).toBeInTheDocument()
    expect(within(bill()).getByText(/previous plan/i)).toBeInTheDocument()
  })

  it('falls back to the printed plate when no maps key is configured', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()
    await within(bill()).findByText('Kin Khao')

    const route = screen.getByRole('region', { name: /route/i })
    expect(within(route).getByText(/VITE_GOOGLE_MAPS_API_KEY/)).toBeInTheDocument()
    // The plate carries what the map would have: order, names, coordinates.
    expect(within(route).getByText(/37\.78566/)).toBeInTheDocument()
    expect(within(route).getByText(/as the crow flies/i)).toBeInTheDocument()
  })
})
