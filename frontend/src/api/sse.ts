/**
 * Server-Sent Events framing, over an arbitrary byte stream.
 *
 * Split out from `chat.ts` on purpose. Framing is byte-level work with a
 * handful of nasty edges (a frame split across chunks, CRLF, multi-byte
 * characters straddling a chunk boundary) and it is testable without a fetch,
 * a server, or a JSON schema. Keeping it separate is what lets those edges be
 * covered directly instead of through a mocked transport.
 *
 * This is NOT `EventSource`. `/chat` is a POST -- the body carries the message
 * and the prior itinerary -- and `EventSource` is GET-only.
 */

export interface SseFrame {
  /** The `event:` field, or `"message"` when the frame omits one, per the spec. */
  event: string
  /** The `data:` field(s), joined with newlines. Still a string; parsing is the caller's. */
  data: string
}

/**
 * Yield one `SseFrame` per complete event in the stream.
 *
 * An incomplete trailing frame is discarded, which is what the spec requires
 * and what is wanted here: a truncated tail is not a half-valid event, and
 * `streamChat` reports a stream that ended without `done` as an error rather
 * than rendering a partial payload.
 */
export async function* parseSseFrames(
  body: ReadableStream<Uint8Array>,
  signal?: AbortSignal,
): AsyncGenerator<SseFrame, void, undefined> {
  const reader = body.getReader()

  // Without this the abort path depends entirely on the transport tearing the
  // body down for us. A real `fetch` does, but a proxy, a polyfill or a test
  // double need not, and a pending `read()` on a stream nobody is going to
  // close never settles -- so the request looks cancelled to the user while
  // this generator is still parked on it forever. Cancelling the reader
  // resolves that read with `done: true` and unwinds the loop below.
  const cancelOnAbort = (): void => {
    void reader.cancel().catch(() => {})
  }
  signal?.addEventListener('abort', cancelOnAbort, { once: true })
  // `{ stream: true }` on every decode call is load-bearing: a chunk boundary
  // can fall inside a multi-byte character, and a non-streaming decoder emits
  // a replacement character for the split halves. Narrative prose is full of
  // typographic quotes and em dashes, so this is a live case, not a theoretical
  // one.
  const decoder = new TextDecoder()
  let buffer = ''
  // A chunk that ends in CR is ambiguous: the CR is either a terminator on its
  // own or the first half of a CRLF whose LF is in the next chunk. It cannot be
  // normalized until the next read decides. Normalizing it immediately turned
  // one terminator into two, which reads as a blank line, which ends the frame
  // early -- so a `phase` frame split at exactly that byte lost its event name
  // and its payload arrived as a separate anonymous event. Found by a cross-AI
  // review; the original CRLF test passed straight over it because it delivered
  // the whole frame in one chunk.
  let pendingCr = false

  /** Yield every complete frame sitting in the buffer. */
  function* drain(): Generator<SseFrame, void, undefined> {
    let separator = buffer.indexOf('\n\n')
    while (separator !== -1) {
      const raw = buffer.slice(0, separator)
      buffer = buffer.slice(separator + 2)
      const frame = parseFrame(raw)
      if (frame) yield frame
      separator = buffer.indexOf('\n\n')
    }
  }

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) {
        // Nothing is coming to pair with a CR held back from the last chunk,
        // so it was a terminator on its own after all. Resolving it can
        // complete the final frame, which is why this drains rather than just
        // breaking.
        if (pendingCr) {
          pendingCr = false
          buffer += '\n'
          yield* drain()
        }
        break
      }

      let text = decoder.decode(value, { stream: true })

      if (pendingCr) {
        // The held-back CR terminates a line either way. It only swallows the
        // LF that follows it when the two together are one CRLF pair.
        buffer += '\n'
        if (text.startsWith('\n')) text = text.slice(1)
        pendingCr = false
      }
      if (text.endsWith('\r')) {
        pendingCr = true
        text = text.slice(0, -1)
      }

      // Everything unambiguous is normalized once, here, so the frame splitter
      // and the field splitter below only ever see "\n". The spec permits CRLF,
      // LF and a lone CR as line terminators.
      buffer += text.replace(/\r\n|\r/g, '\n')

      yield* drain()
    }
  } finally {
    signal?.removeEventListener('abort', cancelOnAbort)
    // Releasing matters on the abort path: the caller cancels the underlying
    // request, this generator's `return()` runs, and a still-locked reader
    // would keep the response body from being collected.
    reader.releaseLock()
  }
}

/**
 * One frame's field lines into an `SseFrame`.
 *
 * Returns null for a frame with no `data:` field -- a bare comment, a
 * keep-alive, or an `event:` line with nothing attached. Those are legal on
 * the wire and mean nothing to a consumer.
 */
function parseFrame(raw: string): SseFrame | null {
  let event = ''
  const data: string[] = []

  for (const line of raw.split('\n')) {
    // A line starting with ':' is a comment. Proxies and load balancers emit
    // these as keep-alives.
    if (line.startsWith(':')) continue

    const colon = line.indexOf(':')
    const field = colon === -1 ? line : line.slice(0, colon)
    let value = colon === -1 ? '' : line.slice(colon + 1)
    // Exactly one leading space, not a trim: `data:  x` really does carry a
    // leading space, and trimming freely would eat significant whitespace out
    // of a `delta` text field.
    if (value.startsWith(' ')) value = value.slice(1)

    if (field === 'event') event = value
    else if (field === 'data') data.push(value)
    // `id` and `retry` are spec fields this client has no use for: there is no
    // reconnection story for a POST stream, so replaying from a last-event-id
    // would re-run the pipeline rather than resume it.
  }

  if (data.length === 0) return null
  return { event: event || 'message', data: data.join('\n') }
}
