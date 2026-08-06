/**
 * Stream fixtures. The point of these helpers is that a test can choose where
 * the chunk boundaries fall, because that is the axis real transports vary on
 * and the axis a naive parser fails on.
 */

const encoder = new TextEncoder()

/** A byte stream that delivers exactly the chunks given, in order. */
export function streamOf(chunks: string[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
      controller.close()
    },
  })
}

/**
 * The same text, re-sliced into `size`-byte chunks. Slicing the ENCODED bytes
 * rather than the string is deliberate: it can split a multi-byte character in
 * half, which is exactly what a socket does and what a decoder without
 * `{stream: true}` corrupts.
 */
export function chunkedStream(text: string, size: number): ReadableStream<Uint8Array> {
  const bytes = encoder.encode(text)
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (let i = 0; i < bytes.length; i += size) controller.enqueue(bytes.slice(i, i + size))
      controller.close()
    },
  })
}

/**
 * A stream that delivers some chunks and then fails, as a dropped connection
 * does. The chunks go out one per `pull` rather than all in `start`, because
 * `controller.error()` discards anything still queued -- enqueueing and then
 * erroring in the same tick models a connection that failed BEFORE sending,
 * which is a different bug from the one this fixture is for.
 */
export function failingStream(chunks: string[], error: Error): ReadableStream<Uint8Array> {
  let index = 0
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      if (index < chunks.length) {
        controller.enqueue(encoder.encode(chunks[index]!))
        index += 1
        return
      }
      controller.error(error)
    },
  })
}

/**
 * A stream that emits its chunks and then stays open forever. Only a cancel or
 * an abort ends it -- which is the situation where a client that waits on the
 * transport to tear the body down waits indefinitely.
 */
export function neverEndingStream(chunks: string[]): ReadableStream<Uint8Array> {
  let sent = false
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      if (sent) return new Promise<void>(() => {})
      sent = true
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
      return undefined
    },
  })
}
