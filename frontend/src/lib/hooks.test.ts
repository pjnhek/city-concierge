import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { useCountdown, useOnline } from './hooks'

describe('useCountdown', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(0)
  })
  afterEach(() => vi.useRealTimers())

  it('has nothing to count when there is no deadline', () => {
    const { result } = renderHook(() => useCountdown(undefined))
    expect(result.current).toBeNull()
  })

  it('reads the clock on every tick rather than decrementing', () => {
    const { result } = renderHook(() => useCountdown(10_000))
    expect(result.current).toBe(10_000)

    // A backgrounded tab: six seconds of wall clock pass while the interval
    // gets one chance to run. A counter that subtracts a second per tick comes
    // back believing it still has nine seconds to go.
    act(() => {
      vi.setSystemTime(6_000)
      vi.advanceTimersByTime(1_000)
    })
    expect(result.current).toBe(3_000)
  })

  it('lands on zero and stays there', () => {
    const { result } = renderHook(() => useCountdown(2_000))
    act(() => vi.advanceTimersByTime(5_000))
    expect(result.current).toBe(0)
  })

  it('starts at zero for a deadline that has already gone', () => {
    const { result } = renderHook(() => useCountdown(-1_000))
    expect(result.current).toBe(0)
  })
})

describe('useOnline', () => {
  afterEach(() => {
    delete (window.navigator as unknown as Record<string, unknown>).onLine
  })

  it('follows the browser going down and coming back', () => {
    const { result } = renderHook(() => useOnline())
    expect(result.current).toBe(true)

    act(() => {
      Object.defineProperty(window.navigator, 'onLine', { configurable: true, get: () => false })
      window.dispatchEvent(new Event('offline'))
    })
    expect(result.current).toBe(false)

    act(() => {
      Object.defineProperty(window.navigator, 'onLine', { configurable: true, get: () => true })
      window.dispatchEvent(new Event('online'))
    })
    expect(result.current).toBe(true)
  })
})
