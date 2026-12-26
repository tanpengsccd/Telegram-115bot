import { useCallback, useEffect, useState } from 'react'
import type { ThemeMode } from '../api/client'

export const THEME_MODE_STORAGE_KEY = 'app_theme_mode'

const VALID_MODES = new Set<ThemeMode>(['light', 'dark', 'system'])

export interface ColorModeColors {
  darkThemeColor?: string
  lightThemeColor?: string
}

function getSystemResolved(): 'light' | 'dark' {
  if (typeof window === 'undefined' || !window.matchMedia) return 'dark'
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

export function readStoredColorMode(fallback: ThemeMode = 'dark'): ThemeMode {
  try {
    const raw = window.localStorage.getItem(THEME_MODE_STORAGE_KEY) as ThemeMode | null
    if (raw && VALID_MODES.has(raw)) return raw
  } catch {}
  return fallback
}

export function resolveColorMode(mode: ThemeMode): 'light' | 'dark' {
  return mode === 'system' ? getSystemResolved() : mode
}

/**
 * Permanently excludes this site from Dark Reader across ALL modes (light, dark, system)
 * so the built-in 3-state color mode toggle owns all styling without double-inversion.
 * Ensures exactly 1 <meta name="darkreader-lock"> exists in <head>, and keeps
 * <meta name="color-scheme"> and <meta name="theme-color"> synchronized.
 */
export function applyColorModeToDocument(
  resolved: 'light' | 'dark',
  colors: ColorModeColors = {},
) {
  if (typeof document === 'undefined') return
  const root = document.documentElement
  const head = document.head

  root.dataset.theme = resolved
  root.classList.toggle('dark', resolved === 'dark')
  root.style.colorScheme = resolved

  if (head) {
    let csMeta = head.querySelector('meta[name="color-scheme"]') as HTMLMetaElement | null
    if (!csMeta) {
      csMeta = document.createElement('meta')
      csMeta.name = 'color-scheme'
      head.appendChild(csMeta)
    }
    csMeta.content = resolved

    // Always maintain exactly 1 <meta name="darkreader-lock"> in both light and dark modes
    const lockMetas = head.querySelectorAll('meta[name="darkreader-lock"]')
    if (lockMetas.length === 0) {
      const lock = document.createElement('meta')
      lock.name = 'darkreader-lock'
      head.appendChild(lock)
    } else if (lockMetas.length > 1) {
      for (let i = 1; i < lockMetas.length; i += 1) {
        lockMetas[i].remove()
      }
    }

    const themeColor = resolved === 'dark'
      ? (colors.darkThemeColor || '#09090B')
      : (colors.lightThemeColor || '#F4F6F8')
    let tcMeta = head.querySelector('meta[name="theme-color"]') as HTMLMetaElement | null
    if (!tcMeta) {
      tcMeta = document.createElement('meta')
      tcMeta.name = 'theme-color'
      head.appendChild(tcMeta)
    }
    tcMeta.content = themeColor
  }
}

export function useColorMode(
  defaultMode: ThemeMode = 'dark',
  colors: ColorModeColors = {},
) {
  const [mode, setModeState] = useState<ThemeMode>(() => readStoredColorMode(defaultMode))
  const [resolved, setResolved] = useState<'light' | 'dark'>(() =>
    resolveColorMode(readStoredColorMode(defaultMode)),
  )

  const syncDom = useCallback(
    (nextMode: ThemeMode) => {
      const nextResolved = resolveColorMode(nextMode)
      setResolved(nextResolved)
      applyColorModeToDocument(nextResolved, colors)
    },
    [colors.darkThemeColor, colors.lightThemeColor],
  )

  const setMode = useCallback(
    (next: ThemeMode) => {
      const safe: ThemeMode = VALID_MODES.has(next) ? next : defaultMode
      setModeState(safe)
      try {
        window.localStorage.setItem(THEME_MODE_STORAGE_KEY, safe)
      } catch {}
      syncDom(safe)
    },
    [defaultMode, syncDom],
  )

  // Apply on mount and whenever mode changes
  useEffect(() => {
    syncDom(mode)
  }, [mode, syncDom])

  // Watch OS prefers-color-scheme changes when in system mode
  useEffect(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return
    const mq = window.matchMedia('(prefers-color-scheme: dark)')
    const onChange = () => {
      if (mode === 'system') {
        syncDom('system')
      }
    }
    if (typeof mq.addEventListener === 'function') {
      mq.addEventListener('change', onChange)
      return () => mq.removeEventListener('change', onChange)
    }
    mq.addListener(onChange)
    return () => mq.removeListener(onChange)
  }, [mode, syncDom])

  // Cross-tab storage synchronization
  useEffect(() => {
    const onStorage = (ev: StorageEvent) => {
      if (ev.key !== THEME_MODE_STORAGE_KEY) return
      const next = (ev.newValue as ThemeMode | null) || defaultMode
      if (VALID_MODES.has(next)) {
        setModeState(next)
        syncDom(next)
      }
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [defaultMode, syncDom])

  return {
    mode,
    resolved,
    setMode,
  }
}
