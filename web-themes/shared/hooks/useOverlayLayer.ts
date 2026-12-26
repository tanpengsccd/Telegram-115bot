import { useEffect, useRef, type RefObject } from 'react'

/**
 * Visual stacking priorities aligned with CSS z-index layers.
 * Escape and Tab focus trapping always target the highest-priority active overlay.
 */
export const OVERLAY_PRIORITY = {
  DRAWER: 65,
  COMMAND_PALETTE: 70,
  MODAL: 75,
  CONFIRM: 80,
} as const

export interface OverlayLayerOptions {
  /** Numeric stacking priority (aligned with z-index: 65 drawer, 70 palette, 75 modal, 80 confirm). */
  priority?: number
  /** Container ref for Tab / Shift+Tab focus trapping inside the active overlay. */
  containerRef?: RefObject<HTMLElement | null>
  /** Move initial focus into the container on open when focus is outside (default: true). */
  autoFocus?: boolean
}

interface OverlayEntry {
  id: symbol
  priority: number
  seq: number
  onEscape: () => void
  getContainer: () => HTMLElement | null
  previousFocus: HTMLElement | null
}

const FOCUSABLE_SELECTOR = [
  'a[href]',
  'area[href]',
  'button:not([disabled])',
  'input:not([disabled]):not([type="hidden"])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  'iframe',
  'object',
  'embed',
  '[contenteditable="true"]',
  '[tabindex]:not([tabindex="-1"])',
].join(',')

const overlayStack: OverlayEntry[] = []
let nextOverlaySeq = 1
let savedBodyOverflow: string | null = null

function getTopOverlay(): OverlayEntry | null {
  if (overlayStack.length === 0) return null
  let top = overlayStack[0]
  for (let i = 1; i < overlayStack.length; i++) {
    const candidate = overlayStack[i]
    if (
      candidate.priority > top.priority ||
      (candidate.priority === top.priority && candidate.seq > top.seq)
    ) {
      top = candidate
    }
  }
  return top
}

/**
 * Returns the numeric priority of the visually topmost active overlay, or 0 if none is open.
 */
export function getTopOverlayPriority(): number {
  return getTopOverlay()?.priority ?? 0
}

/**
 * Returns true if any active overlay has a strictly higher priority than the given threshold.
 */
export function hasHigherPriorityOverlay(priority: number): boolean {
  return getTopOverlayPriority() > priority
}

function isElementVisible(el: HTMLElement): boolean {
  if (el.hidden) return false
  if (el.getAttribute('aria-hidden') === 'true') return false
  const style = window.getComputedStyle(el)
  if (style.display === 'none' || style.visibility === 'hidden') return false
  return el.getClientRects().length > 0
}

function getFocusableElements(container: HTMLElement): HTMLElement[] {
  const nodes = Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR))
  return nodes.filter((el) => el.tabIndex >= 0 && isElementVisible(el))
}

function focusSafely(el: HTMLElement | null | undefined) {
  if (!el || !el.isConnected) return
  try {
    el.focus({ preventScroll: true })
  } catch {
    try {
      el.focus()
    } catch {}
  }
}

function focusIntoContainer(container: HTMLElement | null) {
  if (!container || !container.isConnected) return
  const focusables = getFocusableElements(container)
  if (focusables.length > 0) {
    focusSafely(focusables[0])
    return
  }
  if (container.tabIndex < 0) {
    container.setAttribute('tabindex', '-1')
  }
  focusSafely(container)
}

function handleGlobalKeyDown(e: KeyboardEvent) {
  const top = getTopOverlay()
  if (!top) return

  if (e.key === 'Escape') {
    if (e.isComposing) return
    e.preventDefault()
    e.stopPropagation()
    e.stopImmediatePropagation()
    top.onEscape()
    return
  }

  if (e.key === 'Tab') {
    const container = top.getContainer()
    if (!container) return

    const focusables = getFocusableElements(container)
    if (focusables.length === 0) {
      e.preventDefault()
      if (container.tabIndex < 0) {
        container.setAttribute('tabindex', '-1')
      }
      focusSafely(container)
      return
    }

    const first = focusables[0]
    const last = focusables[focusables.length - 1]
    const active = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const inside = Boolean(active && container.contains(active))

    if (e.shiftKey) {
      if (!inside || active === first || active === container) {
        e.preventDefault()
        focusSafely(last)
      }
    } else if (!inside || active === last) {
      e.preventDefault()
      focusSafely(first)
    }
  }
}

function pushOverlay(entry: OverlayEntry) {
  if (typeof window === 'undefined' || typeof document === 'undefined') return
  if (overlayStack.length === 0) {
    savedBodyOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    window.addEventListener('keydown', handleGlobalKeyDown, true)
  }
  overlayStack.push(entry)
}

function removeOverlay(id: symbol) {
  if (typeof window === 'undefined' || typeof document === 'undefined') return
  const idx = overlayStack.findIndex((item) => item.id === id)
  if (idx === -1) return
  const [removed] = overlayStack.splice(idx, 1)

  if (overlayStack.length === 0) {
    window.removeEventListener('keydown', handleGlobalKeyDown, true)
    document.body.style.overflow = savedBodyOverflow ?? ''
    savedBodyOverflow = null
    if (removed.previousFocus && removed.previousFocus.isConnected) {
      focusSafely(removed.previousFocus)
    }
    return
  }

  // Restore focus to previous trigger if it lives inside the newly active top overlay;
  // otherwise keep focus trapped inside that top overlay.
  const nextTop = getTopOverlay()
  const nextContainer = nextTop?.getContainer() ?? null
  if (
    removed.previousFocus &&
    removed.previousFocus.isConnected &&
    (!nextContainer || nextContainer.contains(removed.previousFocus))
  ) {
    focusSafely(removed.previousFocus)
  } else if (nextContainer) {
    const active = document.activeElement instanceof HTMLElement ? document.activeElement : null
    if (!active || !nextContainer.contains(active)) {
      focusIntoContainer(nextContainer)
    }
  }
}

/**
 * Unified priority-aware overlay layer stack for modals, drawers, and command palettes.
 * - Guarantees Escape always dismisses the visually topmost (highest priority) layer.
 * - Traps Tab / Shift+Tab focus within the active topmost overlay container.
 * - Restores focus to the original trigger element when closed.
 * - Restores document.body.style.overflow only when the last layer closes or unmounts.
 */
export function useOverlayLayer(
  open: boolean,
  onEscape: () => void,
  options: OverlayLayerOptions = {},
) {
  const {
    priority = OVERLAY_PRIORITY.COMMAND_PALETTE,
    containerRef,
    autoFocus = true,
  } = options

  const onEscapeRef = useRef(onEscape)
  onEscapeRef.current = onEscape

  const containerRefHolder = useRef(containerRef)
  containerRefHolder.current = containerRef

  useEffect(() => {
    if (!open) return
    const id = Symbol('overlay-layer')
    const previousFocus =
      typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null

    pushOverlay({
      id,
      priority,
      seq: nextOverlaySeq++,
      onEscape: () => onEscapeRef.current(),
      getContainer: () => containerRefHolder.current?.current ?? null,
      previousFocus,
    })

    let rafId: number | null = null
    if (autoFocus && typeof window !== 'undefined') {
      rafId = window.requestAnimationFrame(() => {
        if (getTopOverlay()?.id !== id) return
        const container = containerRefHolder.current?.current ?? null
        if (!container) return
        const active = document.activeElement instanceof HTMLElement ? document.activeElement : null
        if (!active || !container.contains(active)) {
          focusIntoContainer(container)
        }
      })
    }

    return () => {
      if (rafId !== null && typeof window !== 'undefined') {
        window.cancelAnimationFrame(rafId)
      }
      removeOverlay(id)
    }
  }, [open, priority, autoFocus])
}
