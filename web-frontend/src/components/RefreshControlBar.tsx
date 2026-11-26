import React, { useEffect, useRef, useState } from 'react'
import { Clock, RefreshCw } from 'lucide-react'

const PRESET_SECONDS = [0, 15, 30, 60, 180, 300]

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
      if (!Number.isNaN(n) && (n === 0 || n >= 10)) return Math.floor(n)
    }
  } catch {}
  return fallback
}

export default function RefreshControlBar({
  storageKey,
  defaultIntervalSec = 60,
  updatedText,
  cached,
  loading,
  onForceRefresh,
}: Props) {
  const [intervalSec, setIntervalSec] = useState<number>(() =>
    readStoredInterval(storageKey, defaultIntervalSec),
  )
  const [customMode, setCustomMode] = useState<boolean>(
    () => !PRESET_SECONDS.includes(readStoredInterval(storageKey, defaultIntervalSec)),
  )
  const [customInput, setCustomInput] = useState<string>(() =>
    String(Math.max(10, readStoredInterval(storageKey, defaultIntervalSec) || 60)),
  )
  const [remaining, setRemaining] = useState<number>(() =>
    readStoredInterval(storageKey, defaultIntervalSec),
  )
  const [isVisible, setIsVisible] = useState<boolean>(
    () => typeof document === 'undefined' || document.visibilityState === 'visible',
  )

  const refreshRef = useRef(onForceRefresh)
  refreshRef.current = onForceRefresh
  const loadingRef = useRef(loading)
  loadingRef.current = loading

  useEffect(() => {
    const handleVis = () => {
      setIsVisible(document.visibilityState === 'visible')
    }
    document.addEventListener('visibilitychange', handleVis)
    return () => document.removeEventListener('visibilitychange', handleVis)
  }, [])

  useEffect(() => {
    try {
      window.localStorage.setItem(storageKey, String(intervalSec))
    } catch {}
    setRemaining(intervalSec)
  }, [intervalSec, storageKey])

  // Strict foreground-only countdown: ticks ONLY while mounted (active tab) & browser visible
  useEffect(() => {
    if (intervalSec <= 0 || !isVisible) return
    const timer = window.setInterval(() => {
      setRemaining((prev) => {
        if (loadingRef.current) return prev
        if (prev <= 1) {
          Promise.resolve(refreshRef.current()).catch(() => {})
          return intervalSec
        }
        return prev - 1
      })
    }, 1000)
    return () => window.clearInterval(timer)
  }, [intervalSec, isVisible])

  const handleSelectChange = (val: string) => {
    if (val === 'custom') {
      setCustomMode(true)
      const parsed = Math.max(10, Math.floor(Number(customInput) || 60))
      setCustomInput(String(parsed))
      setIntervalSec(parsed)
      return
    }
    setCustomMode(false)
    const sec = Number(val)
    if (!Number.isNaN(sec)) {
      setIntervalSec(sec)
    }
  }

  const applyCustomSeconds = () => {
    const parsed = Math.max(10, Math.min(86400, Math.floor(Number(customInput) || 60)))
    setCustomInput(String(parsed))
    setIntervalSec(parsed)
  }

  const triggerManualRefresh = () => {
    setRemaining(intervalSec)
    onForceRefresh()
  }

  const selectValue = customMode ? 'custom' : String(intervalSec)
  const shortTime = updatedText ? updatedText.slice(11) || updatedText : '--:--:--'

  return (
    <div className="bg-white rounded-2xl border border-slate-200/80 px-3.5 py-2.5 shadow-xs flex flex-wrap items-center justify-between gap-2.5 text-xs">
      <div className="flex flex-wrap items-center gap-2 text-slate-600">
        <span className="inline-flex items-center gap-1 font-medium text-slate-700">
          <Clock className="w-3.5 h-3.5 text-indigo-500" />
          更新于 <code className="text-slate-900">{shortTime}</code>
        </span>
        {updatedText && (
          <span
            className={`px-2 py-0.5 rounded-full text-[11px] font-medium ${
              cached
                ? 'bg-slate-100 text-slate-600'
                : 'bg-emerald-50 text-emerald-700'
            }`}
          >
            {cached ? '缓存' : '实时'}
          </span>
        )}
        <span className="text-[11px] text-slate-400">
          {intervalSec === 0
            ? '不自动更新'
            : !isVisible
            ? '后台已暂停'
            : `前台 ${remaining}s 后更新`}
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <select
          aria-label="自动刷新策略"
          value={selectValue}
          onChange={(e) => handleSelectChange(e.target.value)}
          className="px-2.5 py-1.5 rounded-xl border border-slate-200 bg-slate-50 text-slate-700 text-xs focus:outline-none focus:ring-2 focus:ring-indigo-500/20"
        >
          <option value="0">不更新</option>
          <option value="15">每 15 秒（前台）</option>
          <option value="30">每 30 秒（前台）</option>
          <option value="60">每 60 秒（默认）</option>
          <option value="180">每 3 分钟（前台）</option>
          <option value="300">每 5 分钟（前台）</option>
          <option value="custom">自定义秒数...</option>
        </select>

        {customMode && (
          <div className="inline-flex items-center gap-1">
            <input
              type="number"
              min={10}
              max={86400}
              value={customInput}
              onChange={(e) => setCustomInput(e.target.value)}
              onBlur={applyCustomSeconds}
              onKeyDown={(e) => {
                if (e.key === 'Enter') applyCustomSeconds()
              }}
              className="w-16 px-2 py-1.5 rounded-lg border border-slate-200 bg-white text-xs text-center"
            />
            <span className="text-slate-500">秒</span>
          </div>
        )}

        <button
          type="button"
          onClick={triggerManualRefresh}
          disabled={loading}
          className="px-3 py-1.5 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white font-medium inline-flex items-center gap-1.5 transition disabled:opacity-60"
        >
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
          马上更新
        </button>
      </div>
    </div>
  )
}
