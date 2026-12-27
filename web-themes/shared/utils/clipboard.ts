/**
 * Reliable clipboard copy with non-HTTPS LAN fallback (execCommand).
 * Always awaits write result so callers never report false success.
 */
export async function copyToClipboard(text: string): Promise<boolean> {
  if (!text) return false
  if (typeof navigator !== 'undefined' && navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // Fall through to legacy textarea fallback
    }
  }
  if (typeof document === 'undefined') return false
  const prevActive = document.activeElement as HTMLElement | null
  let ta: HTMLTextAreaElement | null = null
  try {
    ta = document.createElement('textarea')
    ta.value = text
    ta.setAttribute('readonly', '')
    ta.style.position = 'fixed'
    ta.style.top = '-9999px'
    ta.style.left = '-9999px'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.focus()
    ta.select()
    const ok = document.execCommand('copy')
    return Boolean(ok)
  } catch {
    return false
  } finally {
    if (ta) {
      ta.value = ''
      if (ta.parentNode) {
        ta.parentNode.removeChild(ta)
      }
    }
    try {
      prevActive?.focus?.()
    } catch {}
  }
}
