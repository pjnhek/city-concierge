import { describe, expect, it } from 'vitest'
import { parseSseFrames, type SseFrame } from './sse'
import { streamOf } from '../test/streams'

async function collect(chunks: string[]): Promise<SseFrame[]> {
  const out: SseFrame[] = []
  for await (const frame of parseSseFrames(streamOf(chunks))) out.push(frame)
  return out
}

describe('parseSseFrames', () => {
  it('parses a single well-formed frame', async () => {
    expect(await collect(['event: phase\ndata: {"phase":"parsing"}\n\n'])).toEqual([
      { event: 'phase', data: '{"phase":"parsing"}' },
    ])
  })

  it('parses several frames in one chunk', async () => {
    const frames = await collect([
      'event: phase\ndata: {"phase":"parsing"}\n\n' + 'event: delta\ndata: {"text":"Start"}\n\n',
    ])
    expect(frames.map((f) => f.event)).toEqual(['phase', 'delta'])
  })

  // The failure this module exists to prevent. A 4-6s response arrives in
  // whatever slices the network chose, and the boundary lands mid-frame
  // constantly; a parser that assumes one chunk is one frame works perfectly
  // on localhost and drops events behind a proxy.
  it('reassembles a frame split across chunk boundaries', async () => {
    expect(await collect(['event: del', 'ta\ndata: {"te', 'xt":"hello"}', '\n\n'])).toEqual([
      { event: 'delta', data: '{"text":"hello"}' },
    ])
  })

  it('reassembles when the blank-line separator itself is split', async () => {
    const frames = await collect(['event: delta\ndata: {"text":"a"}\n', '\nevent: delta\ndata: {"text":"b"}\n\n'])
    expect(frames.map((f) => f.data)).toEqual(['{"text":"a"}', '{"text":"b"}'])
  })

  it('accepts CRLF line endings', async () => {
    expect(await collect(['event: done\r\ndata: {}\r\n\r\n'])).toEqual([{ event: 'done', data: '{}' }])
  })

  // Found by a cross-AI review, and the CRLF test above passes straight over
  // it: normalising a trailing CR before the matching LF has arrived turns one
  // line terminator into two, which reads as a blank line, which ends the
  // frame. The `event:` line is emitted with no data and dropped, and its
  // payload becomes a separate anonymous event -- so the phase is lost.
  it('does not split a frame when a CRLF pair straddles a chunk boundary', async () => {
    expect(await collect(['event: phase\r', '\ndata: {"phase":"parsing"}\r\n\r\n'])).toEqual([
      { event: 'phase', data: '{"phase":"parsing"}' },
    ])
  })

  it('still treats a lone CR as a terminator when no LF follows it', async () => {
    // Legal per the spec, and the reason the fix cannot simply drop trailing CRs.
    expect(await collect(['event: phase\r', 'data: {}\r\r'])).toEqual([{ event: 'phase', data: '{}' }])
  })

  it('survives every chunk boundary in a CRLF stream', async () => {
    const wire = 'event: phase\r\ndata: {"a":1}\r\n\r\nevent: done\r\ndata: {"b":2}\r\n\r\n'
    for (let size = 1; size <= wire.length; size += 1) {
      const chunks: string[] = []
      for (let i = 0; i < wire.length; i += size) chunks.push(wire.slice(i, i + size))
      expect(await collect(chunks), `chunk size ${size}`).toEqual([
        { event: 'phase', data: '{"a":1}' },
        { event: 'done', data: '{"b":2}' },
      ])
    }
  })

  it('strips exactly one leading space after the colon, per the SSE spec', async () => {
    // Two spaces means the payload genuinely starts with one. JSON tolerates
    // it, but a parser that trims freely would also silently eat significant
    // leading whitespace inside a `delta` text field.
    expect(await collect(['event: delta\ndata:  {"text":"x"}\n\n'])).toEqual([
      { event: 'delta', data: ' {"text":"x"}' },
    ])
  })

  it('joins multi-line data fields with newlines', async () => {
    expect(await collect(['event: delta\ndata: line one\ndata: line two\n\n'])).toEqual([
      { event: 'delta', data: 'line one\nline two' },
    ])
  })

  it('ignores comment lines and unknown fields', async () => {
    const frames = await collect([': keep-alive\n\nevent: phase\nid: 7\nretry: 100\ndata: {}\n\n'])
    expect(frames).toEqual([{ event: 'phase', data: '{}' }])
  })

  it('defaults the event name to "message" when the frame omits it', async () => {
    expect(await collect(['data: {"a":1}\n\n'])).toEqual([{ event: 'message', data: '{"a":1}' }])
  })

  it('drops a frame carrying no data field at all', async () => {
    expect(await collect([': ping\n\nevent: phase\n\n'])).toEqual([])
  })

  // Spec behaviour, and the right behaviour here: a truncated tail is not a
  // half-valid event. The chat client turns "the stream ended without done"
  // into an explicit error rather than rendering a partial payload.
  it('discards an incomplete trailing frame', async () => {
    expect(await collect(['event: done\ndata: {"caveats":['])).toEqual([])
  })

  it('yields nothing for an empty stream', async () => {
    expect(await collect([])).toEqual([])
  })
})
