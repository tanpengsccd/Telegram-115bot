import React, { useEffect, useRef, useState } from 'react'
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
const MIN_CUSTOM_SEC = 60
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
        if (n >= MIN_CUSTOM_SEC) return Math.floor(n)
        // Migrate legacy short intervals (<60s) safely to manual to protect 115 API quota
        return 0
      }
    }
  } catch {}
  return fallback
}

function readTimestamp(key: string): number {
  try {
    const raw = window.localStorage.getItem(key)
    const n = raw ? Number(raw) : 0
    return Number.isFinite(n) && n > 0 ? n : 0
  } catch {
    return 0
  }
}

function writeTimestamp(key: string, ts: number) {
  try {
    if (ts <= 0) window.localStorage.removeItem(key)
    else window.localStorage.setItem(key, String(ts))
  } catch {}
}

function formatCountdown(sec: number): string {
  const s = Math.max(0, Math.floor(sec))
  if (s >= 60) {
    const m = Math.floor(s / 60)
    const rem = s % 60
    return rem > 0 ? `${m}分${rem}秒后` : `${m}分后`
  }
  return `${s}秒后`
}

export function RefreshControlBar({
  storageKey,
  defaultIntervalSec = 0,
  updatedText,
  cached,
  loading,
  onForceRefresh,
}: Props) {
  const nextAtKey = `${storageKey}_next_at`
  const cooldownKey = `${storageKey}_cooldown_until`

  const [intervalSec, setIntervalSec] = useState<number>(() =>
    readStoredInterval(storageKey, defaultIntervalSec),
  )
  const [customMode, setCustomMode] = useState<boolean>(
    () => !PRESET_SECONDS.includes(readStoredInterval(storageKey, defaultIntervalSec)),
  )
  const [customInput, setCustomInput] = useState<string>(() =>
    String(Math.max(MIN_CUSTOM_SEC, readStoredInterval(storageKey, defaultIntervalSec) || 180)),
  )
  const [remaining, setRemaining] = useState<number>(() => {
    const sec = readStoredInterval(storageKey, defaultIntervalSec)
    if (sec <= 0) return 0
    const storedNextAt = readTimestamp(nextAtKey)
    if (storedNextAt > Date.now()) {
      return Math.min(sec, Math.max(1, Math.ceil((storedNextAt - Date.now()) / 1000)))
    }
    const freshNext = Date.now() + sec * 1000
    writeTimestamp(nextAtKey, freshNext)
    return sec
  })
  const [cooldownLeft, setCooldownLeft] = useState<number>(() => {
    const until = readTimestamp(cooldownKey)
    return until > Date.now() ? Math.ceil((until - Date.now()) / 1000) : 0
  })
  const [isVisible, setIsVisible] = useState<boolean>(
    () => typeof document === 'undefined' || document.visibilityState === 'visible',
  )

  const refreshRef = useRef(onForceRefresh)
  refreshRef.current = onForceRefresh
  const loadingRef = useRef(loading)
  loadingRef.current = loading

  useEffect(() => {
    const handleVis = () => setIsVisible(document.visibilityState === 'visible')
    document.addEventListener('visibilitychange', handleVis)
    return () => document.removeEventListener('visibilitychange', handleVis)
  }, [])

  // Persist interval preference without resetting an existing valid absolute deadline on mount
  const initializedRef = useRef(false)
  useEffect(() => {
    try {
      window.localStorage.setItem(storageKey, String(intervalSec))
    } catch {}
    if (!initializedRef.current) {
      initializedRef.current = true
      return
    }
    if (intervalSec <= 0) {
      writeTimestamp(nextAtKey, 0)
      setRemaining(0)
    } else {
      const next = Date.now() + intervalSec * 1000
      writeTimestamp(nextAtKey, next)
      setRemaining(intervalSec)
    }
  }, [intervalSec, storageKey, nextAtKey])

  // Absolute-timestamp auto-refresh ticker (survives route switches without reset)
  useEffect(() => {
    if (intervalSec <= 0 || !isVisible) return

    const syncTick = () => {
      const now = Date.now()
      let nextAt = readTimestamp(nextAtKey)
      if (!nextAt) {
        nextAt = now + intervalSec * 1000
        writeTimestamp(nextAtKey, nextAt)
      }
      const left = Math.ceil((nextAt - now) / 1000)
      if (left <= 0) {
        if (!loadingRef.current) {
          const bumped = now + intervalSec * 1000
          writeTimestamp(nextAtKey, bumped)
          setRemaining(intervalSec)
          Promise.resolve(refreshRef.current()).catch(() => {})
        }
        return
      }
      setRemaining(left)
    }

    syncTick()
    const timer = window.setInterval(syncTick, 1000)
    return () => window.clearInterval(timer)
  }, [intervalSec, isVisible, nextAtKey])

  // 5-second manual refresh cooldown ticker
  useEffect(() => {
    if (cooldownLeft <= 0) return
    const timer = window.setInterval(() => {
      const until = readTimestamp(cooldownKey)
      const left = until > Date.now() ? Math.ceil((until - Date.now()) / 1000) : 0
      setCooldownLeft(left)
    }, 300)
    return () => window.clearInterval(timer)
  }, [cooldownLeft, cooldownKey])

  const handleSelectChange = (val: string) => {
    if (val === 'custom') {
      setCustomMode(true)
      const parsed = Math.max(MIN_CUSTOM_SEC, Math.floor(Number(customInput) || 180))
      setCustomInput(String(parsed))
      setIntervalSec(parsed)
      return
    }
    setCustomMode(false)
    const sec = Number(val)
    if (!Number.isNaN(sec)) setIntervalSec(sec)
  }

  const applyCustomSeconds = () => {
    const parsed = Math.max(MIN_CUSTOM_SEC, Math.min(86400, Math.floor(Number(customInput) || 180)))
    setCustomInput(String(parsed))
    setIntervalSec(parsed)
  }

  const triggerManualRefresh = () => {
    if (loading || cooldownLeft > 0) return
    const cooldownUntil = Date.now() + MANUAL_COOLDOWN_SEC * 1000
    writeTimestamp(cooldownKey, cooldownUntil)
    setCooldownLeft(MANUAL_COOLDOWN_SEC)
    if (intervalSec > 0) {
      const bumped = Date.now() + intervalSec * 1000
      writeTimestamp(nextAtKey, bumped)
      setRemaining(intervalSec)
    }
    void onForceRefresh()
  }

  const selectValue = customMode ? 'custom' : String(intervalSec)
  const shortTime = updatedText ? updatedText.slice(11) || updatedText : '--:--:--'

  return (
    <div
      className="rounded-xl px-3.5 py-2 flex flex-wrap items-center justify-between gap-2.5 text-xs"
      style={{
        backgroundColor: 'var(--bg-surface)',
        border: '1px solid var(--border-strong)',
        boxShadow: 'var(--card-shadow)',
      }}
    >
      <div className="flex flex-wrap items-center gap-2" style={{ color: 'var(--text-secondary)' }}>
        <span className="inline-flex items-center gap-1.5 font-medium" style={{ color: 'var(--text-primary)' }}>
          <Clock className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
          更新于 <code className="tabular-nums">{shortTime}</code>
        </span>
        {updatedText && (
          <span
            className="px-2 py-0.5 rounded-full text-xs font-medium"
            style={{
              backgroundColor: cached ? 'var(--bg-subtle)' : 'var(--success-soft)',
              color: cached ? 'var(--text-secondary)' : 'var(--success)',
              border: `1px solid ${cached ? 'var(--border-subtle)' : 'var(--success-border)'}`,
            }}
          >
            {cached ? '缓存' : '实时'}
          </span>
        )}
        <span className="min-w-[104px] text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
          {intervalSec === 0
            ? '手动更新'
            : !isVisible
            ? '后台已暂停'
            : `前台 ${formatCountdown(remaining)}`}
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
              aria-label="自定义刷新秒数"
              min={MIN_CUSTOM_SEC}
              max={86400}
              value={customInput}
              onChange={(e) => setCustomInput(e.target.value)}
              onBlur={applyCustomSeconds}
              onKeyDown={(e) => {
                if (e.key === 'Enter') applyCustomSeconds()
              }}
              className="em-input em-coarse-target !w-20 h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] px-2 text-base sm:text-xs text-center tabular-nums"
            />
            <span style={{ color: 'var(--text-muted)' }}>秒</span>
          </div>
        )}

        <button
          type="button"
          onClick={triggerManualRefresh}
          disabled={loading || cooldownLeft > 0}
          className="em-btn-secondary em-coarse-target h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] min-w-[100px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 tabular-nums disabled:opacity-50"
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
