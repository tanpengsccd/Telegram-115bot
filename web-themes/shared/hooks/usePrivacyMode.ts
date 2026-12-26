import { useCallback, useEffect, useState } from 'react'

export const PRIVACY_MODE_STORAGE_KEY = 'app_privacy_mask'

// In-tab reactive subscribers so header toggle instantly updates every mounted view & shared widget
const listeners = new Set<(next: boolean) => void>()

export function readStoredPrivacyMode(): boolean {
  if (typeof window === 'undefined') return false
  try {
    const raw = window.localStorage.getItem(PRIVACY_MODE_STORAGE_KEY)
    return raw === '1' || raw === 'true'
  } catch {
    return false
  }
}

function broadcastPrivacyMode(next: boolean) {
  listeners.forEach((fn) => {
    try {
      fn(next)
    } catch {}
  })
}

export function setGlobalPrivacyMode(next: boolean) {
  if (typeof window !== 'undefined') {
    try {
      window.localStorage.setItem(PRIVACY_MODE_STORAGE_KEY, next ? '1' : '0')
    } catch {}
  }
  broadcastPrivacyMode(next)
}

/**
 * Mask account nicknames / usernames while keeping minimal visual shape.
 */
export function maskAccount(value?: string | null, enabled = true): string {
  const raw = String(value ?? '').trim()
  if (!raw || !enabled) return raw
  const chars = Array.from(raw)
  if (chars.length <= 1) return '•••'
  if (chars.length <= 3) return `${chars[0]}•••`
  return `${chars[0]}•••${chars[chars.length - 1]}`
}

/**
 * Mask numeric UIDs, AppIDs, or TG user IDs (e.g. 12345678 -> 12••••78).
 */
export function maskUid(value?: string | number | null, enabled = true): string {
  const raw = String(value ?? '').trim()
  if (!raw || !enabled) return raw
  const chars = Array.from(raw)
  if (chars.length <= 4) return '••••'
  return `${chars.slice(0, 2).join('')}••••${chars.slice(-2).join('')}`
}

/**
 * Mask directory paths or URLs without breaking protocol/root orientation.
 */
export function maskPath(value?: string | null, enabled = true): string {
  const raw = String(value ?? '').trim()
  if (!raw || !enabled) return raw

  const urlMatch = raw.match(/^(https?:\/\/)([^/]+)(.*)$/i)
  if (urlMatch) {
    const [, scheme, , rest] = urlMatch
    const suffix = rest && rest !== '/' ? '/•••' : ''
    return `${scheme}••••••${suffix}`
  }

  const leadingSlash = raw.startsWith('/')
  const segments = raw.split('/').filter(Boolean)
  if (segments.length === 0) return raw

  const maskSeg = (seg: string) => {
    const chars = Array.from(seg)
    if (chars.length <= 1) return '••'
    return `${chars[0]}•••`
  }

  if (segments.length === 1) {
    return `${leadingSlash ? '/' : ''}${maskSeg(segments[0])}`
  }
  const first = maskSeg(segments[0])
  const last = maskSeg(segments[segments.length - 1])
  const middle = segments.length > 2 ? '/•••/' : '/'
  return `${leadingSlash ? '/' : ''}${first}${middle}${last}`
}

/**
 * Mask resource titles, task group names, and filenames while preserving safe file extension.
 */
export function maskResourceName(value?: string | null, enabled = true): string {
  const raw = String(value ?? '').trim()
  if (!raw || !enabled) return raw

  const extMatch = raw.match(/(\.[a-zA-Z0-9]{2,6})$/)
  const ext = extMatch ? extMatch[1] : ''
  const stem = ext ? raw.slice(0, raw.length - ext.length) : raw
  const chars = Array.from(stem)
  if (chars.length <= 2) return `••••••${ext}`
  return `${chars.slice(0, 2).join('')}••••••${ext}`
}

/**
 * Mask magnet / ed2k / thunder / http URLs and 115 info_hash digests.
 */
export function maskLink(value?: string | null, enabled = true): string {
  const raw = String(value ?? '').trim()
  if (!raw || !enabled) return raw

  if (/^magnet:\?/i.test(raw)) {
    return 'magnet:?xt=urn:btih:••••••••••••'
  }
  if (/^ed2k:\/\//i.test(raw)) {
    return 'ed2k://|file|••••••••|/'
  }
  if (/^thunder:\/\//i.test(raw)) {
    return 'thunder://••••••••••••'
  }
  if (/^https?:\/\//i.test(raw)) {
    return maskPath(raw, true)
  }
  if (/^[a-fA-F0-9]{16,64}$/.test(raw)) {
    return `${raw.slice(0, 4)}••••••••${raw.slice(-4)}`
  }
  const chars = Array.from(raw)
  if (chars.length <= 6) return '••••••••'
  return `${chars.slice(0, 4).join('')}••••••••`
}

/**
 * Mask free-form audit summaries and live log lines (preserving timestamps and log levels).
 */
export function maskText(value?: string | null, enabled = true): string {
  const raw = String(value ?? '').trim()
  if (!raw || !enabled) return raw

  const logPrefix = raw.match(
    /^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:\s+\[?[A-Z]+\]?)?)/,
  )
  if (logPrefix) {
    return `${logPrefix[1]} ••••••••（隐私模式已脱敏）`
  }

  return '••••••••（隐私模式已隐藏敏感详情）'
}

export function usePrivacyMode() {
  const [privacyMode, setPrivacyModeState] = useState<boolean>(() => readStoredPrivacyMode())

  useEffect(() => {
    const sync = (next: boolean) => setPrivacyModeState(next)
    listeners.add(sync)

    const onStorage = (ev: StorageEvent) => {
      if (ev.key !== PRIVACY_MODE_STORAGE_KEY) return
      const next = ev.newValue === '1' || ev.newValue === 'true'
      setPrivacyModeState(next)
    }

    window.addEventListener('storage', onStorage)
    return () => {
      listeners.delete(sync)
      window.removeEventListener('storage', onStorage)
    }
  }, [])

  const setPrivacyMode = useCallback((next: boolean) => {
    setGlobalPrivacyMode(next)
  }, [])

  const togglePrivacyMode = useCallback(() => {
    setGlobalPrivacyMode(!readStoredPrivacyMode())
  }, [])

  return {
    privacyMode,
    setPrivacyMode,
    togglePrivacyMode,
    maskAccount,
    maskUid,
    maskPath,
    maskResourceName,
    maskLink,
    maskText,
  }
}
