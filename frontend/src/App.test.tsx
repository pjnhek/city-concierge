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
import { neverEndingStream, streamOf } from './test/streams'
import {
  EMPTY_ITINERARY_STREAM,
  FULL_STREAM,
  MID_STREAM_ERROR,
  MID_STREAM_ERROR_WITH_PROSE,
} from './test/fixtures'

function stubStream(wire: string) {
  vi.stubGlobal(
    'fetch',
    vi.fn(() => Promise.resolve(new Response(streamOf([wire]), { status: 200 }))),
  )
}

/** One wire per call, then the last one forever. A body is only readable once. */
function stubStreams(...wires: string[]) {
  let call = 0
  vi.stubGlobal(
    'fetch',
    vi.fn(() => {
      const wire = wires[Math.min(call, wires.length - 1)]!
      call += 1
      return Promise.resolve(new Response(streamOf([wire]), { status: 200 }))
    }),
  )
}

function stubStatus(status: number, body: unknown, headers: Record<string, string> = {}) {
  vi.stubGlobal(
    'fetch',
    vi.fn(() =>
      Promise.resolve(
        new Response(JSON.stringify(body), {
          status,
          headers: { 'Content-Type': 'application/json', ...headers },
        }),
      ),
    ),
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
  // Driven by a stream that parks on a stage, because a single-chunk fixture
  // runs to completion faster than an assertion can catch it mid-flight.
  it('names the stage the pipeline is in while the turn runs', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve(
          new Response(neverEndingStream(['event: phase\ndata: {"phase":"retrieving"}\n\n']), {
            status: 200,
          }),
        ),
      ),
    )
    render(<App />)
    await ask()

    const progress = await screen.findByRole('region', { name: /progress/i })
    expect(await within(progress).findByText(/searching the city/i)).toBeInTheDocument()
  })

  // Sitting on the last stage it ran was true and read as still working.
  it('closes the stage line when the turn finishes, and keeps the candidate counts', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()

    const progress = await screen.findByRole('region', { name: /progress/i })
    await waitFor(() => expect(within(progress).getByText(/bill printed/i)).toBeInTheDocument())
    expect(within(progress).queryByText(/timing the walk/i)).not.toBeInTheDocument()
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
    // A settled turn with no stops is an answer, but it is not a bill. The
    // stage line must not claim one over an empty panel.
    const progress = screen.getByRole('region', { name: /progress/i })
    expect(within(progress).getByText(/nothing to print/i)).toBeInTheDocument()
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

  it('caps what can be typed, and says what the cap is', () => {
    render(<App />)
    const box = screen.getByLabelText(/what are you in the mood for/i)
    // Enforced by the field rather than trimmed silently on submit: truncating
    // someone's request without telling them is worse than refusing the keystroke.
    expect(box).toHaveAttribute('maxlength', '1000')
    expect(box).toHaveAccessibleDescription(/up to 1000 characters/i)
  })

  // The map/bill connection existed only for a mouse before this: hovering a
  // stop lit its pin, and tabbing to it did nothing.
  it('lights the same stop from the keyboard as from the pointer', async () => {
    stubStream(FULL_STREAM)
    render(<App />)
    await ask()

    const name = await within(bill()).findByRole('button', { name: 'Kin Khao' })
    expect(name.closest('article')).not.toHaveAttribute('data-active')
    name.focus()
    await waitFor(() => expect(name.closest('article')).toHaveAttribute('data-active', 'true'))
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

/**
 * What the page does when there is no bill to print.
 *
 * These are the states a demo is judged on and the states a happy-path manual
 * test never reaches. Each one has to name what happened AND what to do next,
 * because the two differ: a house that is full wants you to wait, a refused
 * request wants you to rewrite it, and a dropped connection just wants you to
 * ask again.
 */
describe('App when a turn does not produce a bill', () => {
  const MESSAGE = 'dinner in the Mission then a drink'

  it('prints the rate limit as a house notice with a time to come back', async () => {
    stubStatus(429, { detail: 'Rate limit reached. 20 requests an hour.' }, { 'Retry-After': '120' })
    render(<App />)
    await ask(MESSAGE)

    const alert = await screen.findByRole('alert')
    expect(within(alert).getByText(/house full/i)).toBeInTheDocument()
    // The server's own words survive as evidence under the product's sentence.
    expect(within(alert).getByText(/20 requests an hour/i)).toBeInTheDocument()

    // Asking again before the doors open just burns another refusal, so the
    // control is held shut and the reason is printed beside it.
    expect(screen.getByRole('button', { name: /ask again/i })).toBeDisabled()
    expect(screen.getByText(/doors reopen in \d+:\d\d/i)).toBeInTheDocument()
  })

  it('offers no retry for a request the server refused, because retrying cannot help', async () => {
    stubStatus(413, { detail: 'message too long' })
    render(<App />)
    await ask(MESSAGE)

    const alert = await screen.findByRole('alert')
    expect(within(alert).getByText(/refused/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /ask again/i })).not.toBeInTheDocument()
  })

  it('asks the same question again on retry, without filing the failed attempt as a turn', async () => {
    stubStreams(MID_STREAM_ERROR, FULL_STREAM)
    render(<App />)
    await ask(MESSAGE)

    await screen.findByRole('alert')
    await userEvent.setup().click(screen.getByRole('button', { name: /ask again/i }))

    await waitFor(() => expect(vi.mocked(fetch)).toHaveBeenCalledTimes(2))
    const second = vi.mocked(fetch).mock.calls[1]![1] as RequestInit
    const body = JSON.parse(second.body as string)
    expect(body.message).toBe(MESSAGE)
    // A retry is the same question asked again, not a follow-up to itself. The
    // half-streamed prose of the attempt being replaced is not a prior turn.
    expect(body.history.filter((turn: { content: string }) => turn.content === MESSAGE)).toHaveLength(1)
    expect(await within(bill()).findByText('Kin Khao')).toBeInTheDocument()
  })

  // The cardinal sin of this product, in its quietest form: a refinement that
  // failed leaves the OLD evening on the panel, and at full strength it reads
  // as the answer to the question that just failed.
  it('keeps marking the plan as the previous one when a refinement fails', async () => {
    stubStreams(FULL_STREAM, MID_STREAM_ERROR)
    render(<App />)
    await ask(MESSAGE)
    await within(bill()).findByText('Kin Khao')

    await ask('make the second stop cheaper')
    await screen.findByRole('alert')

    expect(within(bill()).getByText('Kin Khao')).toBeInTheDocument()
    expect(within(bill()).getByText(/previous plan/i)).toBeInTheDocument()
  })

  // A turn that has started and gone quiet is the one case with no way out
  // other than typing over it, which is why the stage line carries a stop.
  it('stops a turn on request and says so, without calling it a failure', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve(
          new Response(neverEndingStream(['event: phase\ndata: {"phase":"retrieving"}\n\n']), {
            status: 200,
          }),
        ),
      ),
    )
    render(<App />)
    await ask(MESSAGE)

    const progress = await screen.findByRole('region', { name: /progress/i })
    await within(progress).findByText(/searching the city/i)
    await userEvent.setup().click(within(progress).getByRole('button', { name: /^stop$/i }))

    expect(within(progress).getByText(/stopped by you/i)).toBeInTheDocument()
    expect(within(bill()).getByText(/^stopped$/i)).toBeInTheDocument()
    // Nothing went wrong, so nothing apologises.
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  // The archive presents its entries as what the system said. Half a sentence
  // from a turn that died is not that.
  it('does not file a failed turn into the archive of answered ones', async () => {
    stubStreams(MID_STREAM_ERROR_WITH_PROSE, FULL_STREAM)
    render(<App />)
    await ask('somewhere for dinner')
    await screen.findByRole('alert')
    expect(screen.getByText(/Opening at Zuni Cafe, then heading north/)).toBeInTheDocument()

    await ask('try the Mission instead')
    await within(bill()).findByText('Kin Khao')

    // The fragment goes with the turn that failed. What is on screen is this
    // turn's answer, not a dimmed record of a sentence that was never finished.
    expect(screen.queryByText(/Opening at Zuni Cafe, then heading north/)).not.toBeInTheDocument()
    // One request line in the rail, this turn's. Matched on the label alone and
    // scoped to the rail, because caveat prose says "you asked for" too.
    const rail = screen.getByRole('region', { name: /conversation/i })
    expect(within(rail).getAllByText(/^asked for$/i)).toHaveLength(1)
  })

  // A rate limit or an offline browser fails before the first stage event. An
  // empty five-bar strip stamped "stopped" over that is furniture that claims
  // a pipeline ran.
  it('shows no stage strip for a turn that never reached a stage', async () => {
    stubStatus(429, { detail: 'slow down' })
    render(<App />)
    await ask(MESSAGE)

    await screen.findByRole('alert')
    expect(screen.queryByRole('region', { name: /progress/i })).not.toBeInTheDocument()
  })

  // A stage strip left lit in the in-flight ink after the turn died claims the
  // pipeline is still working on it.
  it('stops the stage strip claiming progress after a failure', async () => {
    stubStream(MID_STREAM_ERROR)
    render(<App />)
    await ask(MESSAGE)

    const progress = await screen.findByRole('region', { name: /progress/i })
    await waitFor(() =>
      expect(within(progress).getByText(/stopped · searching the city/i)).toBeInTheDocument(),
    )
  })
})
