import { useCallback, useEffect, useState } from 'react'
import { toast } from 'sonner'

export const PRIVACY_MODE_STORAGE_KEY = 'app_privacy_mask'

// In-tab reactive subscribers so header toggle instantly updates every mounted view & shared widget
const listeners = new Set<(next: boolean) => void>()

// In-memory authoritative state ensures privacy mode survives when localStorage is unavailable/blocked
let inMemoryPrivacyMode: boolean | null = null

const SENSITIVE_FILE_EXTENSIONS = new Set([
  '.env',
  '.key',
  '.pem',
  '.p12',
  '.pfx',
  '.crt',
  '.cer',
  '.conf',
  '.cfg',
  '.ini',
  '.yaml',
  '.yml',
  '.json',
  '.sql',
  '.db',
  '.sqlite',
  '.bak',
  '.log',
  '.cookie',
  '.secret',
  '.token',
  '.htpasswd',
  '.npmrc',
  '.netrc',
  '.pypirc',
  '.kdbx',
  '.ovpn',
])

const SAFE_FILE_EXTENSIONS = new Set([
  '.zip',
  '.rar',
  '.7z',
  '.tar',
  '.gz',
  '.tgz',
  '.bz2',
  '.xz',
  '.mp4',
  '.mkv',
  '.avi',
  '.mov',
  '.wmv',
  '.flv',
  '.webm',
  '.m4v',
  '.ts',
  '.iso',
  '.mp3',
  '.flac',
  '.wav',
  '.aac',
  '.ogg',
  '.m4a',
  '.jpg',
  '.jpeg',
  '.png',
  '.gif',
  '.webp',
  '.bmp',
  '.svg',
  '.avif',
  '.heic',
  '.pdf',
  '.txt',
  '.md',
  '.doc',
  '.docx',
  '.xls',
  '.xlsx',
  '.ppt',
  '.pptx',
  '.csv',
  '.epub',
  '.srt',
  '.ass',
  '.ssa',
  '.vtt',
  '.sub',
  '.nfo',
  '.torrent',
])

function dismissSensitiveToastsSafely() {
  try {
    toast.dismiss()
  } catch {}
}

export function readStoredPrivacyMode(): boolean {
  if (inMemoryPrivacyMode !== null) return inMemoryPrivacyMode
  if (typeof window === 'undefined') return false
  try {
    const raw = window.localStorage.getItem(PRIVACY_MODE_STORAGE_KEY)
    const parsed = raw === '1' || raw === 'true'
    inMemoryPrivacyMode = parsed
    return parsed
  } catch {
    return inMemoryPrivacyMode ?? false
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
  const wasEnabled = inMemoryPrivacyMode === true
  inMemoryPrivacyMode = next
  if (typeof window !== 'undefined') {
    try {
      window.localStorage.setItem(PRIVACY_MODE_STORAGE_KEY, next ? '1' : '0')
    } catch {}
  }
  // P1-R02: Immediately clear any visible plaintext toasts when turning privacy mode ON
  if (next && !wasEnabled) {
    dismissSensitiveToastsSafely()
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
 * P1-X01A: Dot-leading hidden files (e.g. .env, .hidden) and sensitive extensions (including >6-char ones like .htpasswd)
 * are checked BEFORE the 2-6 char whitelist and are always masked completely.
 */
export function maskResourceName(value?: string | null, enabled = true): string {
  const raw = String(value ?? '').trim()
  if (!raw || !enabled) return raw

  // Dot-leading hidden files must NEVER preserve their name as an "extension"
  if (raw.startsWith('.')) {
    return '••••••'
  }

  const lastDot = raw.lastIndexOf('.')
  let ext = ''
  let stem = raw
  if (lastDot > 0) {
    const candidateExt = raw.slice(lastDot)
    const lowerExt = candidateExt.toLowerCase()
    if (SENSITIVE_FILE_EXTENSIONS.has(lowerExt)) {
      return '••••••'
    }
    if (/^\.[a-zA-Z0-9]{2,6}$/.test(candidateExt)) {
      ext = candidateExt
      stem = raw.slice(0, lastDot)
    }
  }

  const chars = Array.from(stem)
  if (chars.length <= 2) return `••••••${ext}`
  return `${chars.slice(0, 2).join('')}••••••${ext}`
}

/**
 * P1-X01B: Unified safe extension label for desktop badges, mobile badges, and privacy-mode search.
 * Under privacy mode, dot-leading files, sensitive extensions (.pem/.env/.key/.htpasswd/etc.), and
 * non-whitelist extensions collapse to generic '文件' so badges & search never leak sensitive types.
 */
export function getSafeFileExtLabel(
  filename?: string | null,
  rawExt?: string | null,
  privacyMode = false,
): string {
  const cleanName = String(filename ?? '').trim()
  const normalizedExt = (() => {
    const e = String(rawExt ?? '').trim()
    if (e) return e.startsWith('.') ? e : `.${e}`
    const idx = cleanName.lastIndexOf('.')
    return idx > 0 ? cleanName.slice(idx) : ''
  })()

  if (!privacyMode) {
    return normalizedExt ? normalizedExt.replace(/^\./, '').toUpperCase() : '文件'
  }

  if (!cleanName || cleanName.startsWith('.')) {
    return '文件'
  }
  const lowerExt = normalizedExt.toLowerCase()
  if (!lowerExt || SENSITIVE_FILE_EXTENSIONS.has(lowerExt) || !SAFE_FILE_EXTENSIONS.has(lowerExt)) {
    return '文件'
  }
  return lowerExt.slice(1).toUpperCase()
}

/**
 * P1-R02 & P1-R04: Format error messages for both async toasts (using live readStoredPrivacyMode)
 * and reactive JSX error banners/dialogs (when passing component's privacyMode).
 * Under privacy mode, never leak raw API error detail/message strings that may echo paths or filenames;
 * emit only the fixed safe fallback plus optional safe HTTP status/code classification.
 */
export function getPrivacySafeErrorMessage(
  err: unknown,
  fallback: string,
  privacyOverride?: boolean,
): string {
  const livePrivacy = privacyOverride ?? readStoredPrivacyMode()
  if (livePrivacy) {
    const status =
      err && typeof err === 'object' && 'status' in err && typeof (err as any).status === 'number'
        ? (err as any).status
        : 0
    const code =
      err && typeof err === 'object' && 'code' in err && typeof (err as any).code === 'string'
        ? (err as any).code
        : ''
    const retryAfter =
      err &&
      typeof err === 'object' &&
      'retryAfter' in err &&
      typeof (err as any).retryAfter === 'number' &&
      Number.isFinite((err as any).retryAfter) &&
      (err as any).retryAfter > 0
        ? Math.ceil((err as any).retryAfter)
        : 0
    if (status === 429 || code === 'extract_cooldown') {
      return retryAfter > 0
        ? `${fallback}（触发频率限制，请等待 ${retryAfter}s 后重试）`
        : `${fallback}（触发频率限制，请稍后重试）`
    }
    if (status === 408 || code === 'TIMEOUT') {
      return `${fallback}（请求超时）`
    }
    if (status === 401) {
      return `${fallback}（鉴权失效，请重新登录或检查凭据）`
    }
    if (status >= 400) {
      return `${fallback}（HTTP ${status}）`
    }
    return fallback
  }
  if (err instanceof Error && err.message) {
    return err.message
  }
  if (typeof err === 'string' && err.trim()) {
    return err.trim()
  }
  if (
    err &&
    typeof err === 'object' &&
    'message' in err &&
    typeof (err as any).message === 'string' &&
    (err as any).message.trim()
  ) {
    return (err as any).message.trim()
  }
  return fallback
}

/**
 * P1-R02 & P1-R04: Format arbitrary server-returned status/business messages safely.
 * Under privacy mode, always replace raw dynamic text with fixed safeFallback.
 */
export function getPrivacySafeMessage(
  safeFallback: string,
  rawMessage?: string | null,
  privacyOverride?: boolean,
): string {
  const livePrivacy = privacyOverride ?? readStoredPrivacyMode()
  if (livePrivacy) {
    return safeFallback
  }
  const trimmed = String(rawMessage ?? '').trim()
  return trimmed || safeFallback
}

export function toastPrivacyError(err: unknown, fallback: string): void {
  toast.error(getPrivacySafeErrorMessage(err, fallback))
}

export function toastPrivacyMessage(
  kind: 'success' | 'info' | 'warning' | 'error',
  safeFallback: string,
  rawMessage?: string | null,
): void {
  toast[kind](getPrivacySafeMessage(safeFallback, rawMessage))
}

const TG_STATE_LABELS = new Map<string, string>([
  ['running', '运行中'],
  ['stopped', '已停止'],
  ['starting', '启动中'],
  ['restarting', '重启中'],
  ['error', '运行异常'],
  ['disabled', '未启用'],
  ['unconfigured', '未配置'],
])

/**
 * P1-R02 & P2-R06: Strict Map-backed enum whitelist for TgStatus.state —
 * NEVER echoes arbitrary backend strings and is immune to Object prototype keys (constructor / __proto__).
 */
export function formatSafeTgState(state?: string | null): string {
  const key = String(state ?? '').trim().toLowerCase()
  return TG_STATE_LABELS.get(key) ?? '状态未知'
}

const SAFE_ERROR_CODE_RE = /^(?:[0-9]{1,8}|[A-Z][A-Z0-9_]{1,31})$/

/**
 * P1-R04: Render error codes safely — allow only pure numeric or strict uppercase enum tokens under privacy mode.
 */
export function formatSafeErrorCode(
  code?: string | number | null,
  privacyOverride?: boolean,
): string | null {
  if (code === null || code === undefined) return null
  const trimmed = String(code).trim()
  if (!trimmed) return null
  if (SAFE_ERROR_CODE_RE.test(trimmed)) return trimmed
  const livePrivacy = privacyOverride ?? readStoredPrivacyMode()
  return livePrivacy ? null : trimmed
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
      inMemoryPrivacyMode = next
      if (next) {
        dismissSensitiveToastsSafely()
      }
      broadcastPrivacyMode(next)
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
