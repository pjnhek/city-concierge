/**
 * One conversation, as a hook.
 *
 * Owns the three things the reducer deliberately does not: the in-flight
 * request, the opaque `conversation_state` that makes a refinement turn a
 * refinement rather than a fresh question, and the archive of turns already
 * answered.
 */

import { useCallback, useEffect, useReducer, useRef, useState } from 'react'
import { streamChat, type StreamChatOptions } from '../api/chat'
import { emptyStreamState, streamReducer, type StreamState } from './streamReducer'

/** A turn the user can still read after the next one has replaced the itinerary. */
export interface ArchivedTurn {
  request: string
  narrative: string
}

export interface ChatTurn {
  state: StreamState
  /** The request currently being answered, or the last one answered. */
  request: string
  past: ArchivedTurn[]
  send: (message: string) => void
  cancel: () => void
}

export function useChatTurn(options: StreamChatOptions = {}): ChatTurn {
  const [state, dispatch] = useReducer(streamReducer, emptyStreamState)
  const [request, setRequest] = useState('')
  const [past, setPast] = useState<ArchivedTurn[]>([])

  // The reducer stays the single source of truth; these are only latest-value
  // escape hatches, so `send` can read the conversation state without being
  // rebuilt on every streamed token.
  //
  // Synced in an effect rather than assigned during render: writing a ref
  // during render is unsafe under concurrent rendering, because a render that
  // React discards would still have mutated it. `send` only ever runs from an
  // event handler, by which point the effect has flushed.
  const stateRef = useRef(state)
  const requestRef = useRef(request)
  const optionsRef = useRef(options)
  const abortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    stateRef.current = state
    requestRef.current = request
    optionsRef.current = options
  })

  const cancel = useCallback(() => {
    abortRef.current?.abort()
    abortRef.current = null
  }, [])

  // A stream left running after the component goes away holds a pooled
  // database connection and an open model request on the server, which is
  // exactly what `/chat`'s own disconnect handling exists to release.
  useEffect(() => () => abortRef.current?.abort(), [])

  const send = useCallback(
    (message: string) => {
      const trimmed = message.trim()
      if (!trimmed) return

      // A second question while the first is still streaming cancels the
      // first. Queueing would answer a question the user has moved on from,
      // and disabling the box makes the app feel stuck during the four
      // seconds it is doing its most interesting work.
      abortRef.current?.abort()
      const controller = new AbortController()
      abortRef.current = controller

      const previous = stateRef.current
      if (requestRef.current && previous.narrative) {
        setPast((archive) => [...archive, { request: requestRef.current, narrative: previous.narrative }])
      }
      setRequest(trimmed)
      dispatch({ kind: 'submit' })

      void streamChat(
        {
          message: trimmed,
          history: buildHistory(past, requestRef.current, previous.narrative, trimmed),
          // Verbatim, including fields nothing here renders. The server reads
          // stops[].arrival_time off this to hold the plan's start time across
          // the turn, so rebuilding it would move the evening.
          conversation_state: previous.conversationState,
        },
        (event) => {
          if (controller.signal.aborted) return
          dispatch({ kind: 'event', event })
        },
        { ...optionsRef.current, signal: controller.signal },
      )
    },
    [past],
  )

  return { state, request, past, send, cancel }
}

/**
 * The `history` field of the request body.
 *
 * Sent because it is part of `ChatRequest`, and READ BY NOTHING on the server:
 * `run_pipeline` takes the message and the prior itinerary, not a transcript.
 * Multi-turn refinement rides entirely on `conversation_state`. Spelled out
 * here so nobody later concludes that memory arrives through this field.
 */
function buildHistory(
  past: ArchivedTurn[],
  lastRequest: string,
  lastNarrative: string,
  message: string,
): { role: string; content: string }[] {
  const history: { role: string; content: string }[] = []
  for (const turn of past) {
    history.push({ role: 'user', content: turn.request })
    if (turn.narrative) history.push({ role: 'assistant', content: turn.narrative })
  }
  if (lastRequest) {
    history.push({ role: 'user', content: lastRequest })
    if (lastNarrative) history.push({ role: 'assistant', content: lastNarrative })
  }
  history.push({ role: 'user', content: message })
  return history
}
