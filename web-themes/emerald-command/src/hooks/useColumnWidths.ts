import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type React from 'react'

export interface ColumnWidthDef<K extends string> {
  key: K
  label: string
  /** Omit for the flexible primary column so it adapts smoothly to container width */
  defaultWidth?: number
  minWidth: number
  maxWidth: number
  flex?: boolean
}

interface UseColumnWidthsOptions<K extends string> {
  storageKey: string
  columns: ReadonlyArray<ColumnWidthDef<K>>
}

function clampWidth(val: number, minWidth: number, maxWidth: number): number {
  return Math.round(Math.min(maxWidth, Math.max(minWidth, val)))
}

function readStoredOverrides<K extends string>(
  storageKey: string,
  columns: ReadonlyArray<ColumnWidthDef<K>>,
): Partial<Record<K, number>> {
  if (typeof window === 'undefined') return {}
  try {
    const raw = window.localStorage.getItem(storageKey)
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object') return {}

    const result: Partial<Record<K, number>> = {}
    for (const col of columns) {
      const candidate = (parsed as Record<string, unknown>)[col.key]
      if (typeof candidate === 'number' && Number.isFinite(candidate)) {
        const clamped = clampWidth(candidate, col.minWidth, col.maxWidth)
        if (col.defaultWidth === undefined || clamped !== col.defaultWidth) {
          result[col.key] = clamped
        }
      }
    }
    return result
  } catch {
    return {}
  }
}

function writeStoredOverrides<K extends string>(
  storageKey: string,
  overrides: Partial<Record<K, number>>,
) {
  if (typeof window === 'undefined') return
  try {
    const keys = Object.keys(overrides)
    if (keys.length === 0) {
      window.localStorage.removeItem(storageKey)
    } else {
      window.localStorage.setItem(storageKey, JSON.stringify(overrides))
    }
  } catch {}
}

export function useColumnWidths<K extends string>({
  storageKey,
  columns,
}: UseColumnWidthsOptions<K>) {
  const columnsMap = useMemo(() => {
    const map = new Map<K, ColumnWidthDef<K>>()
    for (const col of columns) {
      map.set(col.key, col)
    }
    return map
  }, [columns])

  const [overrides, setOverrides] = useState<Partial<Record<K, number>>>(() =>
    readStoredOverrides(storageKey, columns),
  )
  const [activeKey, setActiveKey] = useState<K | null>(null)

  const overridesRef = useRef(overrides)
  overridesRef.current = overrides

  const cleanupDragRef = useRef<(() => void) | null>(null)

  useEffect(() => {
    return () => {
      cleanupDragRef.current?.()
      cleanupDragRef.current = null
    }
  }, [])

  const widths = useMemo(() => {
    const resolved = {} as Record<K, number | undefined>
    for (const col of columns) {
      const custom = overrides[col.key]
      resolved[col.key] = custom !== undefined ? custom : col.defaultWidth
    }
    return resolved
  }, [columns, overrides])

  const isCustomized = useMemo(() => Object.keys(overrides).length > 0, [overrides])

  const hasFlexOverride = useMemo(
    () => columns.some((col) => Boolean(col.flex) && overrides[col.key] !== undefined),
    [columns, overrides],
  )

  const setColumnWidth = useCallback(
    (key: K, nextRaw: number, persist = true) => {
      const col = columnsMap.get(key)
      if (!col) return
      const clamped = clampWidth(nextRaw, col.minWidth, col.maxWidth)
      setOverrides((prev) => {
        const next: Partial<Record<K, number>> = { ...prev }
        if (col.defaultWidth !== undefined && clamped === col.defaultWidth) {
          delete next[key]
        } else {
          next[key] = clamped
        }
        overridesRef.current = next
        if (persist) {
          writeStoredOverrides(storageKey, next)
        }
        return next
      })
    },
    [columnsMap, storageKey],
  )

  const resetColumn = useCallback(
    (key: K) => {
      setOverrides((prev) => {
        if (prev[key] === undefined) return prev
        const next: Partial<Record<K, number>> = { ...prev }
        delete next[key]
        overridesRef.current = next
        writeStoredOverrides(storageKey, next)
        return next
      })
    },
    [storageKey],
  )

  const resetAll = useCallback(() => {
    overridesRef.current = {}
    setOverrides({})
    writeStoredOverrides(storageKey, {})
  }, [storageKey])

  const startResize = useCallback(
    (key: K, e: React.PointerEvent<HTMLElement>) => {
      if (e.pointerType === 'mouse' && e.button !== 0) return
      const col = columnsMap.get(key)
      if (!col) return

      e.preventDefault()
      e.stopPropagation()

      // Clear any lingering drag listeners
      cleanupDragRef.current?.()
      cleanupDragRef.current = null

      const handleEl = e.currentTarget
      const thEl = handleEl.closest('th')
      const measured = thEl ? Math.round(thEl.getBoundingClientRect().width) : 0
      const startWidth =
        measured > 0 ? measured : (overridesRef.current[key] ?? col.defaultWidth ?? col.minWidth)
      const startX = e.clientX
      const pointerId = e.pointerId
      let didMove = false

      const prevCursor = document.body.style.cursor
      const prevUserSelect = document.body.style.userSelect
      document.body.style.cursor = 'col-resize'
      document.body.style.userSelect = 'none'
      setActiveKey(key)

      try {
        handleEl.setPointerCapture(pointerId)
      } catch {}

      const onPointerMove = (ev: PointerEvent) => {
        const delta = ev.clientX - startX
        if (!didMove && Math.abs(delta) < 2) return
        didMove = true
        const nextWidth = clampWidth(startWidth + delta, col.minWidth, col.maxWidth)
        setColumnWidth(key, nextWidth, false)
      }

      const finish = () => {
        window.removeEventListener('pointermove', onPointerMove)
        window.removeEventListener('pointerup', finish)
        window.removeEventListener('pointercancel', finish)
        try {
          if (handleEl.hasPointerCapture(pointerId)) {
            handleEl.releasePointerCapture(pointerId)
          }
        } catch {}
        document.body.style.cursor = prevCursor
        document.body.style.userSelect = prevUserSelect
        setActiveKey(null)
        cleanupDragRef.current = null
        if (didMove) {
          writeStoredOverrides(storageKey, overridesRef.current)
        }
      }

      cleanupDragRef.current = finish
      window.addEventListener('pointermove', onPointerMove)
      window.addEventListener('pointerup', finish)
      window.addEventListener('pointercancel', finish)
    },
    [columnsMap, setColumnWidth, storageKey],
  )

  const handleKeyResize = useCallback(
    (key: K, e: React.KeyboardEvent<HTMLElement>) => {
      const col = columnsMap.get(key)
      if (!col) return

      if (e.key === 'Home' || e.key === 'Enter' || e.key === '0') {
        e.preventDefault()
        e.stopPropagation()
        resetColumn(key)
        return
      }

      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
      e.preventDefault()
      e.stopPropagation()

      const thEl = e.currentTarget.closest('th')
      const measured = thEl ? Math.round(thEl.getBoundingClientRect().width) : 0
      const base =
        overridesRef.current[key] ??
        (measured > 0 ? measured : (col.defaultWidth ?? col.minWidth))
      const step = e.shiftKey ? 40 : 16
      const delta = e.key === 'ArrowRight' ? step : -step
      setColumnWidth(key, base + delta, true)
    },
    [columnsMap, resetColumn, setColumnWidth],
  )

  const getMinTableWidth = useCallback(
    (extraFixedPx = 0) => {
      let sum = extraFixedPx
      for (const col of columns) {
        const custom = overrides[col.key]
        if (custom !== undefined) {
          sum += custom
        } else if (col.defaultWidth !== undefined) {
          sum += col.defaultWidth
        } else {
          sum += col.minWidth
        }
      }
      return sum
    },
    [columns, overrides],
  )

  return {
    widths,
    overrides,
    isCustomized,
    hasFlexOverride,
    activeKey,
    setColumnWidth,
    resetColumn,
    resetAll,
    startResize,
    handleKeyResize,
    getMinTableWidth,
  }
}
