/**
 * Two small readings of the browser itself, rather than of the server.
 *
 * Both exist because a failure notice that cannot see the world it is
 * apologising for gives bad advice: "try again" to someone whose wifi is off,
 * or a stale "reopens in 4 min" that stopped counting while the tab was
 * backgrounded.
 */

import { useEffect, useState, useSyncExternalStore } from 'react'

function subscribeToConnectivity(onChange: () => void): () => void {
  window.addEventListener('online', onChange)
  window.addEventListener('offline', onChange)
  return () => {
    window.removeEventListener('online', onChange)
    window.removeEventListener('offline', onChange)
  }
}

/**
 * Whether this browser believes it has a network.
 *
 * Trustworthy in one direction only. `false` means there is no interface and
 * nothing will get out; `true` means nothing in particular about whether the
 * server is reachable, which is why the UI never promises more than "the
 * connection is back".
 *
 * Read through `useSyncExternalStore` rather than an effect that syncs state,
 * so a transition that happens between the first render and the subscription
 * cannot be missed.
 */
export function useOnline(): boolean {
  return useSyncExternalStore(
    subscribeToConnectivity,
    () => navigator.onLine !== false,
    () => true,
  )
}

/**
 * Milliseconds left until `deadline` (epoch ms), ticking once a second.
 *
 * The clock is the source of truth, not the tick count: a tab suspended for
 * two minutes comes back showing two minutes less rather than resuming where
 * it left off. Returns 0 once the deadline passes, and null when there is no
 * deadline to count towards.
 */
export function useCountdown(deadline: number | undefined): number | null {
  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    if (deadline === undefined || deadline <= Date.now()) return

    const sync = (): void => {
      const current = Date.now()
      setNow(current)
      if (current >= deadline) clearInterval(timer)
    }

    const timer = setInterval(sync, 1000)
    // `now` can be a minute stale from whenever this component last ticked, so
    // a new deadline resyncs at once instead of showing the old drift for a
    // full second. Deferred rather than called here: a synchronous setState in
    // an effect body is a cascading render.
    const resync = setTimeout(sync, 0)

    return () => {
      clearInterval(timer)
      clearTimeout(resync)
    }
  }, [deadline])

  if (deadline === undefined) return null
  return Math.max(0, deadline - now)
}
