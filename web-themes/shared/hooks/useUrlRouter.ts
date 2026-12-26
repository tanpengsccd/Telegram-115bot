import { useCallback, useEffect, useState } from 'react'

export type RouteTab = 'dashboard' | 'download' | 'tasks' | 'cloud' | 'themes' | 'settings'
export type SettingsSection = 'general' | 'core' | 'media' | 'backup'
export type TaskFilter = 'all' | 'run' | 'retry' | 'done' | 'fail'

export const REVEAL_SETTING_EVENT = 'tg115:reveal-setting'

let pendingReveal: { settingId: string; expiresAt: number } | null = null

export function getPendingRevealSettingId(): string | null {
  if (!pendingReveal) return null
  if (Date.now() > pendingReveal.expiresAt) {
    pendingReveal = null
    return null
  }
  return pendingReveal.settingId
}

export function consumePendingRevealSettingId(settingId: string): void {
  if (pendingReveal && pendingReveal.settingId === settingId) {
    pendingReveal = null
  }
}

const VALID_TABS = new Set<RouteTab>([
  'dashboard',
  'download',
  'tasks',
  'cloud',
  'themes',
  'settings',
])

const VALID_SECTIONS = new Set<SettingsSection>([
  'general',
  'core',
  'media',
  'backup',
])

const VALID_FILTERS = new Set<TaskFilter>(['all', 'run', 'retry', 'done', 'fail'])

export interface RouterState {
  tab: RouteTab
  section: SettingsSection
  taskFilter?: TaskFilter
}

export function readRouteFromLocation(): RouterState {
  if (typeof window === 'undefined') {
    return { tab: 'dashboard', section: 'general' }
  }
  const params = new URLSearchParams(window.location.search)
  const rawTab = (params.get('tab') || 'dashboard') as RouteTab
  const rawSection = (params.get('section') || 'general') as SettingsSection
  const rawFilter = (params.get('filter') || '') as TaskFilter

  // Backward-compatible mapping if someone visits ?tab=settings&section=themes
  if (rawTab === 'settings' && (rawSection as string) === 'themes') {
    return { tab: 'themes', section: 'general' }
  }

  return {
    tab: VALID_TABS.has(rawTab) ? rawTab : 'dashboard',
    section: VALID_SECTIONS.has(rawSection) ? rawSection : 'general',
    taskFilter: VALID_FILTERS.has(rawFilter) ? rawFilter : undefined,
  }
}

export function useUrlRouter() {
  const [route, setRoute] = useState<RouterState>(() => readRouteFromLocation())

  const navigate = useCallback(
    (
      nextTab: RouteTab,
      nextSection?: SettingsSection,
      replace = false,
      nextTaskFilter?: TaskFilter,
    ) => {
      const safeTab: RouteTab = VALID_TABS.has(nextTab) ? nextTab : 'dashboard'
      const safeSection: SettingsSection =
        nextSection && VALID_SECTIONS.has(nextSection) ? nextSection : 'general'
      const safeFilter: TaskFilter | undefined =
        nextTaskFilter && VALID_FILTERS.has(nextTaskFilter) ? nextTaskFilter : undefined

      setRoute((prev) => {
        const resolvedSection =
          safeTab === 'settings'
            ? (nextSection ? safeSection : prev.section)
            : 'general'
        const resolvedFilter =
          safeTab === 'tasks'
            ? (safeFilter ?? (prev.tab === 'tasks' ? prev.taskFilter : undefined))
            : undefined

        try {
          const url = new URL(window.location.href)
          url.searchParams.set('tab', safeTab)
          if (safeTab === 'settings') {
            url.searchParams.set('section', resolvedSection)
          } else {
            url.searchParams.delete('section')
          }
          if (safeTab === 'tasks' && resolvedFilter && resolvedFilter !== 'all') {
            url.searchParams.set('filter', resolvedFilter)
          } else {
            url.searchParams.delete('filter')
          }
          const nextHref = url.toString()
          if (nextHref !== window.location.href) {
            if (replace) {
              window.history.replaceState(
                { tab: safeTab, section: resolvedSection, taskFilter: resolvedFilter },
                '',
                nextHref,
              )
            } else {
              window.history.pushState(
                { tab: safeTab, section: resolvedSection, taskFilter: resolvedFilter },
                '',
                nextHref,
              )
            }
          }
        } catch {}

        return { tab: safeTab, section: resolvedSection, taskFilter: resolvedFilter }
      })
    },
    [],
  )

  useEffect(() => {
    const onPopState = () => {
      setRoute(readRouteFromLocation())
    }
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  return {
    tab: route.tab,
    section: route.section,
    taskFilter: route.taskFilter,
    navigate,
  }
}

/**
 * Scrolls to an element matching [data-setting-id="..."], auto-expanding any enclosing
 * CollapsiblePanel and respecting prefers-reduced-motion.
 */
export function scrollToSettingAnchor(settingId: string) {
  if (typeof document === 'undefined' || !settingId) return

  pendingReveal = { settingId, expiresAt: Date.now() + 6000 }

  const dispatchReveal = () => {
    try {
      window.dispatchEvent(new CustomEvent(REVEAL_SETTING_EVENT, { detail: { settingId } }))
    } catch {}
  }

  dispatchReveal()

  const reduceMotion =
    document.documentElement.dataset.reduceMotion === 'true' ||
    (typeof window !== 'undefined' &&
      Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches))

  let tries = 0
  const maxTries = 60

  const locate = () => {
    const el = document.querySelector(`[data-setting-id="${CSS.escape(settingId)}"]`) as HTMLElement | null
    if (el) {
      // Re-dispatch once element is mounted (covers lazy-loaded routes & CollapsiblePanel mount)
      dispatchReveal()
      el.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'start' })
      el.classList.remove('setting-anchor-flash')
      void el.offsetWidth
      el.classList.add('setting-anchor-flash')
      window.setTimeout(() => {
        el.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'nearest' })
      }, 250)
      window.setTimeout(() => {
        el.classList.remove('setting-anchor-flash')
      }, 2200)
      return
    }
    tries += 1
    if (tries < maxTries) {
      window.requestAnimationFrame(locate)
    }
  }

  window.requestAnimationFrame(locate)
}
