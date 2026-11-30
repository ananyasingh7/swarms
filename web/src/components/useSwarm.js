'use client'
// ABOUTME: Data hooks: useResource (fetch + refetch, keeps the last good value, optional cache so
// ABOUTME: revisits render instantly) and useLiveEvents (the tab's shared socket, batched renders).

import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../lib/api.mjs'
import { BOARD_KINDS } from '../lib/format.mjs'
import { batcher, onStatus, subscribe } from '../lib/live.mjs'

// Last good response per path, for resources that opt in (switching projects shows the last
// known board at once while the fresh one loads, instead of blanking the screen).
const cache = new Map()

export function useResource(path, { refreshMs = 0, cached = false, pauseWhileLive = false } = {}) {
  const [state, setState] = useState(() => ({ data: cached && path ? cache.get(path) ?? null : null, error: null, loading: true }))
  const [socketLive, setSocketLive] = useState(false)
  const pathRef = useRef(path)
  pathRef.current = path

  const reload = useCallback(async () => {
    const requested = pathRef.current
    if (!requested) return
    try {
      const data = await api(requested)
      if (pathRef.current !== requested) return // the view moved on; drop the stale answer
      if (cached) cache.set(requested, data)
      setState({ data, error: null, loading: false })
    } catch (error) {
      if (pathRef.current !== requested) return
      setState((current) => ({ ...current, error: error.message, loading: false }))
    }
  }, [cached])

  useEffect(() => {
    setState({ data: cached && path ? cache.get(path) ?? null : null, error: null, loading: true })
    reload()
  }, [path, reload, cached])

  useEffect(() => {
    if (!pauseWhileLive) return undefined
    let seenFirstStatus = false
    // The socket's first report is its current state, which the initial load already covers. A
    // later reconnect may have missed events, so resync once it is back.
    return onStatus((isLive) => {
      setSocketLive(isLive)
      if (seenFirstStatus && isLive) reload()
      seenFirstStatus = true
    })
  }, [pauseWhileLive, reload])

  const polling = refreshMs > 0 && !(pauseWhileLive && socketLive)
  useEffect(() => {
    if (!polling) return undefined
    const timer = setInterval(() => { if (!document.hidden) reload() }, refreshMs)
    return () => clearInterval(timer)
  }, [polling, refreshMs, reload])

  return { ...state, reload }
}

/**
 * Live events for a project (or everything). Seeds with recent history, then appends what the
 * shared socket delivers, in batches. `filter` narrows what is kept; `onBoardChange` fires
 * (debounced) on events that change what the board shows.
 */
export function useLiveEvents({ projectId = null, filter = null, seedPath = null, limit = 400, onBoardChange = null, enabled = true }) {
  const [events, setEvents] = useState([])
  const [live, setLive] = useState(false)
  const filterRef = useRef(filter)
  const changeRef = useRef(onBoardChange)
  filterRef.current = filter
  changeRef.current = onBoardChange

  useEffect(() => {
    let cancelled = false
    setEvents([])
    if (seedPath && enabled) {
      api(seedPath).then((seed) => {
        if (cancelled) return
        const keep = filterRef.current ? seed.filter(filterRef.current) : seed
        setEvents((current) => {
          const seen = new Set(keep.map((event) => event.id))
          return [...keep, ...current.filter((event) => !seen.has(event.id))].slice(-limit)
        })
      }).catch(() => {})
    }
    return () => { cancelled = true }
  }, [seedPath, limit, enabled])

  useEffect(() => onStatus(setLive), [])

  useEffect(() => {
    if (!enabled) return undefined
    let debounce = null
    const batch = batcher((incoming) => {
      setEvents((current) => {
        const seen = new Set(current.map((event) => event.id))
        const fresh = incoming.filter((event) => !seen.has(event.id))
        return fresh.length ? [...current, ...fresh].slice(-limit) : current
      })
    })
    const unsubscribe = subscribe((event) => {
      if (projectId && event.project_id !== projectId) return
      if (BOARD_KINDS.has(event.kind) && changeRef.current) {
        clearTimeout(debounce)
        debounce = setTimeout(() => changeRef.current && changeRef.current(), 400)
      }
      if (filterRef.current && !filterRef.current(event)) return
      batch.push(event)
    }, projectId)
    function onVisible() { if (!document.hidden && changeRef.current) changeRef.current() }
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      clearTimeout(debounce)
      batch.cancel()
      unsubscribe()
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [projectId, limit, enabled])

  return { events, live }
}

/** Run an action, surfacing its error text; returns [run, busy, error]. */
export function useAction(after) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const run = useCallback(async (fn) => {
    setBusy(true)
    setError(null)
    try {
      await fn()
      if (after) await after()
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }, [after])
  return [run, busy, error]
}
