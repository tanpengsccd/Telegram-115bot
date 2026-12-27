import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Clock, RefreshCw } from 'lucide-react'
import { SegmentedControl } from '@shared/components/SegmentedControl'

const PRESET_SECONDS = [0, 180, 300, 900]
const REFRESH_STRATEGY_OPTIONS = [
  { value: '0', label: '手动' },
  { value: '180', label: '3分' },
  { value: '300', label: '5分' },
  { value: '900', label: '15分' },
  { value: 'custom', label: '自定义' },
]
const MIN_CUSTOM_SECONDS = 60
const MANUAL_COOLDOWN_SEC = 5

interface Props {
  storageKey: string
  defaultIntervalSec?: number
  updatedText?: string
  cached?: boolean
  loading: boolean
  onForceRefresh: () => void | Promise<void>
}

function readStoredInterval(key: string, fallback: number): number {
  try {
    const raw = window.localStorage.getItem(key)
    if (raw !== null) {
      const n = Number(raw)
      if (!Number.isNaN(n)) {
        if (n === 0) return 0
        if (n >= MIN_CUSTOM_SECONDS) return Math.min(86400, Math.floor(n))
        // Legacy sub-60s values (15s/30s) safely clamp up to 60s to protect 115 rate limits
        if (n > 0) return MIN_CUSTOM_SECONDS
      }
    }
  } catch {}
  return fallback
}

function readStoredDeadline(deadlineKey: string): number | null {
  try {
    const raw = window.localStorage.getItem(deadlineKey)
    if (!raw) return null
    const ts = Number(raw)
    if (!Number.isNaN(ts) && ts > 0) return ts
  } catch {}
  return null
}

function writeStoredDeadline(deadlineKey: string, ts: number | null) {
  try {
    if (ts === null) {
      window.localStorage.removeItem(deadlineKey)
    } else {
      window.localStorage.setItem(deadlineKey, String(ts))
    }
  } catch {}
}

function readRemainingFromDeadline(deadlineKey: string, intervalSec: number): number {
  if (intervalSec <= 0) return 0
  const now = Date.now()
  const stored = readStoredDeadline(deadlineKey)
  if (stored && stored > now) {
    return Math.min(intervalSec, Math.max(1, Math.ceil((stored - now) / 1000)))
  }
  const nextTs = now + intervalSec * 1000
  writeStoredDeadline(deadlineKey, nextTs)
  return intervalSec
}

export function RefreshControlBar({
  storageKey,
  defaultIntervalSec = 0,
  updatedText,
  cached,
  loading,
  onForceRefresh,
}: Props) {
  const deadlineKey = `${storageKey}:next_at`
  const cooldownKey = `${storageKey}:cooldown_until`

  const [intervalSec, setIntervalSec] = useState<number>(() =>
    readStoredInterval(storageKey, defaultIntervalSec),
  )
  const [customMode, setCustomMode] = useState<boolean>(() => {
    const init = readStoredInterval(storageKey, defaultIntervalSec)
    return !PRESET_SECONDS.includes(init)
  })
  const [customInput, setCustomInput] = useState<string>(() => {
    const init = readStoredInterval(storageKey, defaultIntervalSec)
    return String(Math.max(MIN_CUSTOM_SECONDS, init || 180))
  })
  const [remaining, setRemaining] = useState<number>(() => {
    const init = readStoredInterval(storageKey, defaultIntervalSec)
    return readRemainingFromDeadline(deadlineKey, init)
  })
  const [cooldownLeft, setCooldownLeft] = useState<number>(() => {
    const stored = readStoredDeadline(cooldownKey)
    if (!stored) return 0
    return Math.max(0, Math.ceil((stored - Date.now()) / 1000))
  })
  const [isVisible, setIsVisible] = useState<boolean>(
    () => typeof document === 'undefined' || document.visibilityState === 'visible',
  )

  const refreshRef = useRef(onForceRefresh)
  refreshRef.current = onForceRefresh
  const loadingRef = useRef(loading)
  loadingRef.current = loading

  useEffect(() => {
    const handleVis = () => {
      const visible = document.visibilityState === 'visible'
      setIsVisible(visible)
      if (visible && intervalSec > 0) {
        const stored = readStoredDeadline(deadlineKey)
        if (stored) {
          const left = Math.ceil((stored - Date.now()) / 1000)
          setRemaining(left > 0 ? Math.min(intervalSec, left) : 1)
        }
      }
    }
    document.addEventListener('visibilitychange', handleVis)
    return () => document.removeEventListener('visibilitychange', handleVis)
  }, [deadlineKey, intervalSec])

  const resetNextDeadline = useCallback(
    (sec: number) => {
      if (sec <= 0) {
        writeStoredDeadline(deadlineKey, null)
        setRemaining(0)
        return
      }
      const nextTs = Date.now() + sec * 1000
      writeStoredDeadline(deadlineKey, nextTs)
      setRemaining(sec)
    },
    [deadlineKey],
  )

  const commitInterval = useCallback(
    (nextSec: number) => {
      setIntervalSec(nextSec)
      try {
        window.localStorage.setItem(storageKey, String(nextSec))
      } catch {}
      resetNextDeadline(nextSec)
    },
    [storageKey, resetNextDeadline],
  )

  // Countdown tick driven by persisted absolute deadline (survives tab switches)
  useEffect(() => {
    if (intervalSec <= 0 || !isVisible) return

    const syncTick = () => {
      if (loadingRef.current) return
      const stored = readStoredDeadline(deadlineKey)
      const now = Date.now()
      if (!stored) {
        resetNextDeadline(intervalSec)
        return
      }
      const left = Math.ceil((stored - now) / 1000)
      if (left <= 0) {
        resetNextDeadline(intervalSec)
        Promise.resolve(refreshRef.current()).catch(() => {})
      } else {
        setRemaining(Math.min(intervalSec, left))
      }
    }

    const timer = window.setInterval(syncTick, 1000)
    return () => window.clearInterval(timer)
  }, [intervalSec, isVisible, deadlineKey, resetNextDeadline])

  // Manual 5s cooldown tick
  useEffect(() => {
    if (cooldownLeft <= 0) return
    const timer = window.setInterval(() => {
      const stored = readStoredDeadline(cooldownKey)
      if (!stored) {
        setCooldownLeft(0)
        return
      }
      const left = Math.max(0, Math.ceil((stored - Date.now()) / 1000))
      setCooldownLeft(left)
      if (left <= 0) writeStoredDeadline(cooldownKey, null)
    }, 300)
    return () => window.clearInterval(timer)
  }, [cooldownLeft, cooldownKey])

  const handleSelectChange = (val: string) => {
    if (val === 'custom') {
      setCustomMode(true)
      const parsed = Math.max(MIN_CUSTOM_SECONDS, Math.min(86400, Math.floor(Number(customInput) || 180)))
      setCustomInput(String(parsed))
      commitInterval(parsed)
      return
    }
    setCustomMode(false)
    const sec = Number(val)
    if (!Number.isNaN(sec)) commitInterval(sec)
  }

  const applyCustomSeconds = () => {
    const parsed = Math.max(MIN_CUSTOM_SECONDS, Math.min(86400, Math.floor(Number(customInput) || 180)))
    setCustomInput(String(parsed))
    commitInterval(parsed)
  }

  const triggerManualRefresh = () => {
    if (loading || cooldownLeft > 0) return
    const until = Date.now() + MANUAL_COOLDOWN_SEC * 1000
    writeStoredDeadline(cooldownKey, until)
    setCooldownLeft(MANUAL_COOLDOWN_SEC)
    if (intervalSec > 0) {
      resetNextDeadline(intervalSec)
    }
    void onForceRefresh()
  }

  const selectValue = customMode ? 'custom' : String(intervalSec)
  const shortTime = updatedText ? updatedText.slice(11) || updatedText : '--:--:--'
  const formatCountdown = (sec: number) => {
    if (sec >= 60) {
      const m = Math.floor(sec / 60)
      const s = sec % 60
      return `${m}分${String(s).padStart(2, '0')}秒`
    }
    return `${sec}秒`
  }

  return (
    <div
      className="relative overflow-hidden rounded-2xl px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2.5 text-xs"
      style={{
        backgroundColor: 'var(--bg-surface)',
        border: '1px solid var(--border-subtle)',
      }}
    >
      {loading && <div className="prism-thin-progress" aria-hidden="true" />}

      <div className="flex flex-wrap items-center gap-2" style={{ color: 'var(--text-secondary)' }}>
        <span className="inline-flex items-center gap-1.5 font-medium" style={{ color: 'var(--text-primary)' }}>
          <Clock className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
          更新于 <code className="tabular-nums">{shortTime}</code>
        </span>
        {updatedText && (
          <span
            className="px-2 py-0.5 rounded-full text-xs font-medium"
            style={{
              backgroundColor: cached ? 'var(--bg-subtle)' : 'var(--success-soft)',
              color: cached ? 'var(--text-secondary)' : 'var(--success)',
              border: `1px solid ${cached ? 'var(--border-control)' : 'var(--success-border)'}`,
            }}
          >
            {cached ? '缓存' : '实时'}
          </span>
        )}
        <span
          className="text-xs tabular-nums inline-block min-w-[104px]"
          style={{ color: 'var(--text-muted)' }}
        >
          {intervalSec === 0
            ? '手动更新'
            : !isVisible
            ? '后台已暂停'
            : `${formatCountdown(remaining)}后更新`}
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-2 min-w-0 max-w-full">
        <div className="max-w-full overflow-x-auto no-scrollbar pb-0.5">
          <SegmentedControl<string>
            ariaLabel="自动刷新策略"
            size="sm"
            value={selectValue}
            onChange={handleSelectChange}
            options={REFRESH_STRATEGY_OPTIONS}
          />
        </div>

        {customMode && (
          <div className="inline-flex items-center gap-1">
            <input
              type="number"
              min={MIN_CUSTOM_SECONDS}
              max={86400}
              aria-label="自定义刷新间隔秒数"
              value={customInput}
              onChange={(e) => setCustomInput(e.target.value)}
              onBlur={applyCustomSeconds}
              onKeyDown={(e) => {
                if (e.key === 'Enter') applyCustomSeconds()
              }}
              className="prism-input !w-16 h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] px-2 text-base sm:text-xs text-center tabular-nums"
            />
            <span style={{ color: 'var(--text-muted)' }}>秒</span>
          </div>
        )}

        <button
          type="button"
          data-touch-target="true"
          onClick={triggerManualRefresh}
          disabled={loading || cooldownLeft > 0}
          className="prism-btn-secondary h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] min-w-[100px] px-3 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50 tabular-nums"
        >
          <RefreshCw
            data-loading-spinner={loading ? 'true' : undefined}
            className={`w-3.5 h-3.5 shrink-0 ${loading ? 'animate-spin' : ''}`}
            style={{ color: 'var(--accent)' }}
          />
          <span>
            {loading ? '刷新中…' : cooldownLeft > 0 ? `冷却 ${cooldownLeft}s` : '立即刷新'}
          </span>
        </button>
      </div>
    </div>
  )
}
