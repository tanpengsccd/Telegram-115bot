import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  AlertTriangle,
  ArrowUp,
  CheckCircle2,
  ChevronRight,
  CloudDownload,
  Eye,
  EyeOff,
  File,
  Folder,
  FolderArchive,
  Info,
  KeyRound,
  Loader2,
  Lock,
  RefreshCw,
  X,
} from 'lucide-react'
import { toast } from 'sonner'
import {
  ApiError,
  api,
  getClientCacheEpoch,
  getCurrentAccountScope,
  getExtractCooldownRemaining,
  getExtractCooldownUntil,
  setExtractCooldown,
  type CloudArchiveEntry,
  type CloudExtractConfigPayload,
  type CloudExtractTaskState,
  type CloudFileItem,
} from '@shared/api/client'
import { ThemedCheckbox } from '@shared/components/ThemedCheckbox'
import { OVERLAY_PRIORITY, useOverlayLayer } from '@shared/hooks/useOverlayLayer'
import {
  getPrivacySafeErrorMessage,
  getPrivacySafeMessage,
  maskLink,
  maskPath,
  maskResourceName,
  toastPrivacyError,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'

type DrawerStep = 1 | 2 | 3

export interface CloudExtractDrawerProps {
  open: boolean
  /** Target archive selected from CloudFilesBrowser (null when reopening an active task directly). */
  file: CloudFileItem | null
  /** Current browsed cloud folder absolute path (e.g. "/" or "/下载/合集"). */
  currentDirPath: string
  /** Optional active task state when reopening Step 3 progress directly. */
  initialActiveTask?: CloudExtractTaskState | null
  /** Cookie channel config snapshot (optional; used for proactive readiness hint). */
  extractConfig?: CloudExtractConfigPayload | null
  onClose: () => void
  onNavigateToCookieSettings: () => void
  onTaskStateChange?: (task: CloudExtractTaskState | null) => void
  onRefreshConfig?: () => Promise<void> | void
}

function stripArchiveExtension(filename: string): string {
  const clean = filename.trim()
  const idx = clean.lastIndexOf('.')
  if (idx > 0) {
    return clean.slice(0, idx)
  }
  return clean || 'extracted'
}

function formatBytesReadable(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let val = bytes
  let idx = 0
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024
    idx += 1
  }
  return idx === 0 ? `${Math.round(val)} B` : `${val.toFixed(2)} ${units[idx]}`
}

function buildSameDirFolderPath(currentDirPath: string, archiveName: string): string {
  const folder = stripArchiveExtension(archiveName)
  const base = (currentDirPath || '/').trim()
  if (!base || base === '/') return `/${folder}`
  return `${base.replace(/\/+$/, '')}/${folder}`
}

export function CloudExtractDrawer({
  open,
  file,
  currentDirPath,
  initialActiveTask = null,
  extractConfig = null,
  onClose,
  onNavigateToCookieSettings,
  onTaskStateChange,
  onRefreshConfig,
}: CloudExtractDrawerProps) {
  const { privacyMode } = usePrivacyMode()

  const drawerRef = useRef<HTMLDivElement | null>(null)
  const passwordInputRef = useRef<HTMLInputElement | null>(null)

  const [step, setStep] = useState<DrawerStep>(1)

  // Step 1: Password & Push Parse state
  const [secret, setSecret] = useState('')
  const [showSecret, setShowSecret] = useState(false)
  const [pushBusy, setPushBusy] = useState(false)
  const [pushPercent, setPushPercent] = useState(0)
  const [pushMessage, setPushMessage] = useState('')
  const [pushError, setPushError] = useState<{
    message: string
    needsCookieSetup?: boolean
    needsPassword?: boolean
  } | null>(null)

  // Step 2: Inner archive tree & target path
  const [archivePath, setArchivePath] = useState('')
  const [selectionPath, setSelectionPath] = useState('')
  const [entriesLoadedOk, setEntriesLoadedOk] = useState(false)
  const [extractAllMode, setExtractAllMode] = useState(false)
  const [entries, setEntries] = useState<CloudArchiveEntry[]>([])
  const [entriesLoading, setEntriesLoading] = useState(false)
  const [entriesError, setEntriesError] = useState<string | null>(null)
  const [nextMarker, setNextMarker] = useState('')
  const [hasMoreEntries, setHasMoreEntries] = useState(false)
  const [loadingMoreEntries, setLoadingMoreEntries] = useState(false)
  const [selectedNames, setSelectedNames] = useState<Set<string>>(new Set())
  const [targetPath, setTargetPath] = useState('')

  // Step 2 -> 3 submission & conflict / cooldown error handling
  const [startingExtract, setStartingExtract] = useState(false)
  const [inspectingConflict, setInspectingConflict] = useState(false)
  const [cooldownSecondsLeft, setCooldownSecondsLeft] = useState(() =>
    getExtractCooldownRemaining(),
  )
  const [startError, setStartError] = useState<{
    message: string
    conflict?: boolean
    cooldown?: boolean
    needsCookieSetup?: boolean
  } | null>(null)

  // Step 3: Live extraction progress
  const [taskState, setTaskState] = useState<CloudExtractTaskState | null>(null)
  const [adoptedTaskMode, setAdoptedTaskMode] = useState(false)
  const [extractedCount, setExtractedCount] = useState(0)
  const [totalCount, setTotalCount] = useState(0)
  const [progressError, setProgressError] = useState<string | null>(null)
  const [progressCookieIssue, setProgressCookieIssue] = useState(false)

  // Session, operation & recursive setTimeout generation guards (prevent stale async pollution across reopen/switch/close)
  const sessionSeqRef = useRef(0)
  const opSeqRef = useRef(0)
  const openRef = useRef(open)
  openRef.current = open
  const activePickCodeRef = useRef('')
  const lastEntriesPathRef = useRef('')
  const pushPollGenRef = useRef(0)
  const pushPollTimerRef = useRef<number | null>(null)
  const progPollGenRef = useRef(0)
  const progPollTimerRef = useRef<number | null>(null)
  const entriesReqSeqRef = useRef(0)

  // Stable refs keep polling and open-session reset immune to prop/state churn (e.g. editing targetPath or parent setActiveTask)
  const fileRef = useRef(file)
  fileRef.current = file
  const initialActiveTaskRef = useRef(initialActiveTask)
  initialActiveTaskRef.current = initialActiveTask
  const currentDirPathRef = useRef(currentDirPath)
  currentDirPathRef.current = currentDirPath
  const targetPathRef = useRef(targetPath)
  targetPathRef.current = targetPath
  const taskStateRef = useRef(taskState)
  taskStateRef.current = taskState
  const onTaskStateChangeRef = useRef(onTaskStateChange)
  onTaskStateChangeRef.current = onTaskStateChange

  const openSessionKey = !open
    ? ''
    : file
    ? `file:${file.pick_code || file.file_id || file.name}`
    : initialActiveTask
    ? `task:${initialActiveTask.extract_id}`
    : 'empty'

  const isSessionValid = useCallback((sessionSeq: number, expectedPickCode?: string) => {
    if (!openRef.current || sessionSeq !== sessionSeqRef.current) return false
    if (expectedPickCode !== undefined && activePickCodeRef.current !== expectedPickCode) {
      return false
    }
    return true
  }, [])

  const applyCooldownFromError = useCallback(
    (
      err: unknown,
      endpoint: 'push' | 'entries' | 'start' | 'progress' = 'entries',
      reqScope?: string,
      reqEpoch?: number,
      updateUi = true,
    ): number => {
      if (err instanceof ApiError && (err.status === 429 || err.code === 'extract_cooldown')) {
        const secs = Math.max(1, Math.ceil(err.retryAfter ?? 3))
        setExtractCooldown(endpoint, secs, reqScope, reqEpoch)
        if (updateUi) {
          setCooldownSecondsLeft(Math.max(secs, getExtractCooldownRemaining()))
        }
        return secs
      }
      return 0
    },
    [],
  )

  const stopPushPolling = useCallback(() => {
    pushPollGenRef.current += 1
    if (pushPollTimerRef.current !== null) {
      window.clearTimeout(pushPollTimerRef.current)
      pushPollTimerRef.current = null
    }
  }, [])

  const stopProgressPolling = useCallback(() => {
    progPollGenRef.current += 1
    if (progPollTimerRef.current !== null) {
      window.clearTimeout(progPollTimerRef.current)
      progPollTimerRef.current = null
    }
  }, [])

  // P1-07A: Shared full session state resetter used by open/reopen, conflict adoption, and returning to original archive
  const resetTransientSessionState = useCallback((nextTargetPath?: string) => {
    lastEntriesPathRef.current = ''
    setAdoptedTaskMode(false)
    setSecret('')
    setShowSecret(false)
    setPushBusy(false)
    setPushPercent(0)
    setPushMessage('')
    setPushError(null)
    setArchivePath('')
    setSelectionPath('')
    setEntriesLoadedOk(false)
    setExtractAllMode(false)
    setEntries([])
    setEntriesLoading(false)
    setEntriesError(null)
    setNextMarker('')
    setHasMoreEntries(false)
    setLoadingMoreEntries(false)
    setSelectedNames(new Set())
    setStartingExtract(false)
    setInspectingConflict(false)
    setStartError(null)
    setExtractedCount(0)
    setTotalCount(0)
    setProgressError(null)
    setProgressCookieIssue(false)
    setCooldownSecondsLeft(getExtractCooldownRemaining())
    if (nextTargetPath !== undefined) {
      setTargetPath(nextTargetPath)
    }
  }, [])

  const handleClose = useCallback(() => {
    sessionSeqRef.current += 1
    opSeqRef.current += 1
    activePickCodeRef.current = ''
    entriesReqSeqRef.current += 1
    stopPushPolling()
    stopProgressPolling()
    // P2-01: Do NOT clear persistent account/endpoint cooldown deadlines when closing the drawer
    setAdoptedTaskMode(false)
    setSecret('')
    setShowSecret(false)
    setPushBusy(false)
    setStartingExtract(false)
    setInspectingConflict(false)
    onClose()
  }, [onClose, stopPushPolling, stopProgressPolling])

  useOverlayLayer(open, handleClose, {
    priority: OVERLAY_PRIORITY.DRAWER,
    containerRef: drawerRef,
  })

  // P1-10: Immediately clear secret and conceal toggle when entering privacy mode
  useEffect(() => {
    if (privacyMode) {
      setSecret('')
      setShowSecret(false)
    }
  }, [privacyMode])

  // P2-01 & P2-08: Live 1s countdown backed by persistent per-account endpoint cooldown deadlines
  useEffect(() => {
    if (cooldownSecondsLeft <= 0) return
    const timer = window.setInterval(() => {
      setCooldownSecondsLeft(getExtractCooldownRemaining())
    }, 300)
    return () => window.clearInterval(timer)
  }, [cooldownSecondsLeft > 0])

  // Step 2 helper: load archive directory entries (P1-07 session guarded + P1-08 safe selection + P2-01 persistent cooldown check)
  const loadEntries = useCallback(
    async (
      pickCode: string,
      targetSubPath: string,
      marker = '',
      append = false,
      expectedSessionSeq?: number,
    ) => {
      const sessionSeq = expectedSessionSeq ?? sessionSeqRef.current
      if (!isSessionValid(sessionSeq, pickCode)) return
      const entriesCooldownUntil = getExtractCooldownUntil('entries')
      if (entriesCooldownUntil > Date.now()) {
        const left = Math.max(1, Math.ceil((entriesCooldownUntil - Date.now()) / 1000))
        setCooldownSecondsLeft((prev) => Math.max(prev, left))
        toast.warning(`请求冷却保护中，请等待 ${left}s 后再重试`)
        return
      }
      const seq = ++entriesReqSeqRef.current
      if (append) {
        setLoadingMoreEntries(true)
      } else {
        lastEntriesPathRef.current = targetSubPath
        setEntriesLoading(true)
        setEntriesLoadedOk(false)
        setSelectionPath('')
        setEntries([])
        setSelectedNames(new Set())
        setNextMarker('')
        setHasMoreEntries(false)
        setStartError(null)
      }
      setEntriesError(null)

      const reqScope = getCurrentAccountScope()
      const reqEpoch = getClientCacheEpoch()
      try {
        const res = await api.listCloudArchiveEntries({
          pick_code: pickCode,
          path: targetSubPath,
          next_marker: marker,
          page_count: 200,
        })
        if (!isSessionValid(sessionSeq, pickCode) || seq !== entriesReqSeqRef.current) return
        const resolvedPath = res.path || ''
        setNextMarker(res.next_marker || '')
        setHasMoreEntries(Boolean(res.has_more && res.next_marker))
        if (append) {
          setEntries((prev) => {
            const seen = new Set(prev.map((e) => e.name))
            const merged = [...prev]
            for (const item of res.entries) {
              if (!seen.has(item.name)) merged.push(item)
            }
            return merged
          })
        } else {
          setArchivePath(resolvedPath)
          setSelectionPath(resolvedPath)
          setEntriesLoadedOk(true)
          setEntries(res.entries)
          // Default pre-select all items at this level for one-click extraction, while allowing fine-grained unchecking
          setSelectedNames(new Set(res.entries.map((e) => e.name)))
        }
      } catch (err: any) {
        const stillValid = isSessionValid(sessionSeq, pickCode) && seq === entriesReqSeqRef.current
        // P2-01: Record persistent 429 cooldown under original request scope/epoch BEFORE discarding closed/stale UI updates
        applyCooldownFromError(err, 'entries', reqScope, reqEpoch, stillValid)
        if (!stillValid) return
        if (append) {
          toastPrivacyError(err, '加载更多条目失败')
        } else {
          setEntriesLoadedOk(false)
          setSelectionPath('')
          setEntries([])
          setSelectedNames(new Set())
          setEntriesError(err?.message || '读取压缩包内目录失败')
        }
      } finally {
        if (isSessionValid(sessionSeq, pickCode) && seq === entriesReqSeqRef.current) {
          setEntriesLoading(false)
          setLoadingMoreEntries(false)
        }
      }
    },
    [applyCooldownFromError, isSessionValid],
  )

  // Step 3 helper: recursive setTimeout progress poller (P1-07 session guarded + P2-08 422 stop / 429 retryAfter)
  const scheduleProgressPoll = useCallback(
    (extractId: string, gen: number, sessionSeq: number, targetPickCode: string, delayMs = 1800) => {
      if (!isSessionValid(sessionSeq, targetPickCode) || gen !== progPollGenRef.current) return
      progPollTimerRef.current = window.setTimeout(async () => {
        if (!isSessionValid(sessionSeq, targetPickCode) || gen !== progPollGenRef.current) return
        const reqScope = getCurrentAccountScope()
        const reqEpoch = getClientCacheEpoch()
        try {
          const prog = await api.getCloudExtractProgress(extractId)
          if (!isSessionValid(sessionSeq, targetPickCode) || gen !== progPollGenRef.current) return

          setExtractedCount(prog.extracted_count || 0)
          setTotalCount(prog.total_count || 0)
          setProgressError(null)
          setProgressCookieIssue(false)

          const prev = taskStateRef.current
          const curFile = fileRef.current
          const nextTask: CloudExtractTaskState = {
            extract_id: prog.extract_id,
            pick_code: prog.active?.pick_code || prev?.pick_code || curFile?.pick_code || '',
            archive_name: prog.active?.archive_name || prev?.archive_name || curFile?.name || '',
            to_pid: prog.active?.to_pid || prev?.to_pid || '',
            target_path: prog.active?.target_path || prev?.target_path || targetPathRef.current,
            status: prog.status,
            percent: prog.percent,
            message: prog.message,
            started_text: prog.active?.started_text || prev?.started_text,
            updated_text: prog.active?.updated_text || prev?.updated_text,
          }
          taskStateRef.current = nextTask
          setTaskState(nextTask)
          onTaskStateChangeRef.current?.(nextTask)

          if (prog.status === 'pending' || prog.status === 'running') {
            scheduleProgressPoll(extractId, gen, sessionSeq, targetPickCode, 1800)
          } else if (prog.status === 'completed') {
            toast.success('115 云端在线解压已完成')
          } else if (prog.status === 'failed') {
            toastPrivacyError(
              prog.message ? new Error(prog.message) : null,
              '云端在线解压失败',
            )
          }
        } catch (err: any) {
          const stillValid =
            isSessionValid(sessionSeq, targetPickCode) && gen === progPollGenRef.current
          const waitSec = applyCooldownFromError(err, 'progress', reqScope, reqEpoch, stillValid)
          if (!stillValid) return
          const status = err instanceof ApiError ? err.status : 0
          const code = err instanceof ApiError ? err.code || '' : ''
          const isCookieErr =
            status === 401 ||
            status === 403 ||
            status === 422 ||
            code === 'cookie_expired' ||
            code === 'cookie_not_configured' ||
            code === 'cloud_extract_disabled'
          const isFatalPollErr = isCookieErr || status === 400

          if (isFatalPollErr) {
            setProgressCookieIssue(isCookieErr)
            setProgressError(err?.message || '查询云端解压进度失败，请检查 115 Cookie 凭据状态')
            stopProgressPolling()
            return
          }

          if (status === 429 || code === 'extract_cooldown') {
            const retrySec = waitSec || 3
            setProgressCookieIssue(false)
            setProgressError(
              `${err?.message || '触发接口限速保护'}（将在 ${retrySec}s 后自动重试查询进度）`,
            )
            scheduleProgressPoll(extractId, gen, sessionSeq, targetPickCode, retrySec * 1000)
            return
          }

          const msg = err?.message || '查询云端解压进度失败'
          setProgressCookieIssue(false)
          setProgressError(msg)
          scheduleProgressPoll(extractId, gen, sessionSeq, targetPickCode, 3000)
        }
      }, delayMs)
    },
    [applyCooldownFromError, isSessionValid, stopProgressPolling],
  )

  // Cascade atomic reset ONLY when drawer opens/closes or switches to a different archive/task
  useEffect(() => {
    sessionSeqRef.current += 1
    opSeqRef.current += 1
    const curSessionSeq = sessionSeqRef.current
    stopPushPolling()
    stopProgressPolling()
    entriesReqSeqRef.current += 1

    if (!open) {
      activePickCodeRef.current = ''
      setAdoptedTaskMode(false)
      setSecret('')
      setShowSecret(false)
      setPushBusy(false)
      setStartingExtract(false)
      setInspectingConflict(false)
      return
    }

    const curFile = fileRef.current
    const curActiveTask = initialActiveTaskRef.current
    const curDir = currentDirPathRef.current
    const nextPickCode = curFile?.pick_code || curActiveTask?.pick_code || ''
    activePickCodeRef.current = nextPickCode

    const nextTargetPath =
      curActiveTask && !curFile
        ? curActiveTask.target_path || ''
        : curFile
        ? buildSameDirFolderPath(curDir, curFile.name)
        : '/下载/解压暂存'

    resetTransientSessionState(nextTargetPath)

    if (curActiveTask && !curFile) {
      setStep(3)
      taskStateRef.current = curActiveTask
      setTaskState(curActiveTask)
      if (curActiveTask.status === 'pending' || curActiveTask.status === 'running') {
        const gen = ++progPollGenRef.current
        scheduleProgressPoll(curActiveTask.extract_id, gen, curSessionSeq, nextPickCode)
      }
      return
    }

    setStep(1)
    taskStateRef.current = null
    setTaskState(null)
  }, [
    open,
    openSessionKey,
    stopPushPolling,
    stopProgressPolling,
    scheduleProgressPoll,
    resetTransientSessionState,
  ])

  useEffect(() => {
    return () => {
      sessionSeqRef.current += 1
      activePickCodeRef.current = ''
      stopPushPolling()
      stopProgressPolling()
    }
  }, [stopPushPolling, stopProgressPolling])

  const cookieChannelNotReady =
    extractConfig !== null &&
    (!extractConfig.enabled ||
      !extractConfig.cookie?.configured ||
      extractConfig.cookie?.last_verified_ok === false)

  const classifyApiError = (err: any) => {
    const status = err instanceof ApiError ? err.status : 0
    const code = err instanceof ApiError ? err.code || '' : ''
    const message = err?.message || '操作失败，请稍后重试'
    const needsCookieSetup =
      status === 401 ||
      status === 403 ||
      code === 'cookie_expired' ||
      code === 'cookie_not_configured' ||
      code === 'cloud_extract_disabled'
    const needsPassword =
      status === 422 && (code === 'wrong_password' || code === 'password_required' || message.includes('密码'))
    return { status, code, message, needsCookieSetup, needsPassword }
  }

  // Step 1: Push archive to 115 cloud server & poll until ready (P1-07 session + operation guarded)
  const schedulePushPoll = useCallback(
    (pickCode: string, gen: number, sessionSeq: number, opSeq: number, delayMs = 1500) => {
      if (
        !isSessionValid(sessionSeq, pickCode) ||
        opSeq !== opSeqRef.current ||
        gen !== pushPollGenRef.current
      ) {
        return
      }
      pushPollTimerRef.current = window.setTimeout(async () => {
        if (
          !isSessionValid(sessionSeq, pickCode) ||
          opSeq !== opSeqRef.current ||
          gen !== pushPollGenRef.current
        ) {
          return
        }
        const reqScope = getCurrentAccountScope()
        const reqEpoch = getClientCacheEpoch()
        try {
          const st = await api.getCloudExtractPushStatus(pickCode)
          if (
            !isSessionValid(sessionSeq, pickCode) ||
            opSeq !== opSeqRef.current ||
            gen !== pushPollGenRef.current
          ) {
            return
          }

          setPushPercent(st.percent || 0)
          setPushMessage(st.message || '')

          if (st.ready || st.status === 'ready') {
            setPushBusy(false)
            setPushError(null)
            setStep(2)
            void loadEntries(pickCode, '', '', false, sessionSeq)
            return
          }

          if (st.need_secret || st.status === 'need_password') {
            setPushBusy(false)
            setPushError({
              message: st.message || '压缩包已加密或密码错误，请输入正确的解压密码后重试',
              needsPassword: true,
            })
            window.requestAnimationFrame(() => passwordInputRef.current?.focus())
            return
          }

          if (st.status === 'failed' || !st.ok) {
            setPushBusy(false)
            setPushError({
              message: st.message || '云端解析压缩包失败，请检查压缩包是否损坏',
            })
            return
          }

          // Still parsing -> continue recursive setTimeout
          schedulePushPoll(pickCode, gen, sessionSeq, opSeq, 1500)
        } catch (err: any) {
          const stillValid =
            isSessionValid(sessionSeq, pickCode) &&
            opSeq === opSeqRef.current &&
            gen === pushPollGenRef.current
          // P2-01: Always persist 429 cooldown for original request scope/epoch even if drawer closed
          const waitSec = applyCooldownFromError(err, 'push', reqScope, reqEpoch, stillValid)
          if (!stillValid) return
          if (waitSec > 0) {
            setPushMessage(`触发接口限速保护，${waitSec}s 后继续查询解析进度…`)
            schedulePushPoll(pickCode, gen, sessionSeq, opSeq, waitSec * 1000)
            return
          }
          setPushBusy(false)
          const parsed = classifyApiError(err)
          setPushError({
            message: parsed.message,
            needsCookieSetup: parsed.needsCookieSetup,
            needsPassword: parsed.needsPassword,
          })
          if (parsed.needsPassword) {
            window.requestAnimationFrame(() => passwordInputRef.current?.focus())
          }
        }
      }, delayMs)
    },
    [applyCooldownFromError, isSessionValid, loadEntries],
  )

  const handlePushParse = async () => {
    if (
      !file ||
      pushBusy ||
      startingExtract ||
      inspectingConflict ||
      cookieChannelNotReady ||
      cooldownSecondsLeft > 0
    ) {
      return
    }
    const pushCooldownUntil = getExtractCooldownUntil('push')
    if (pushCooldownUntil > Date.now()) {
      const left = Math.max(1, Math.ceil((pushCooldownUntil - Date.now()) / 1000))
      setCooldownSecondsLeft((prev) => Math.max(prev, left))
      toast.warning(`请求冷却保护中，请等待 ${left}s 后再重试`)
      return
    }
    const sessionSeq = sessionSeqRef.current
    const targetPickCode = file.pick_code
    if (!isSessionValid(sessionSeq, targetPickCode)) return
    const opSeq = ++opSeqRef.current
    const reqScope = getCurrentAccountScope()
    const reqEpoch = getClientCacheEpoch()

    stopPushPolling()
    setPushBusy(true)
    setPushError(null)
    setPushPercent(5)
    setPushMessage('正在向 115 云端发起压缩包目录解析…')

    try {
      const res = await api.pushCloudExtract({
        pick_code: targetPickCode,
        secret: secret.trim() || undefined,
        archive_name: file.name,
        size: file.size,
      })
      if (!isSessionValid(sessionSeq, targetPickCode) || opSeq !== opSeqRef.current) return

      setPushPercent(res.percent || 0)
      setPushMessage(res.message || '')

      if (res.ready || res.status === 'ready') {
        setPushBusy(false)
        setStep(2)
        void loadEntries(targetPickCode, '', '', false, sessionSeq)
        return
      }

      if (res.need_secret || res.status === 'need_password') {
        setPushBusy(false)
        setPushError({
          message: res.message || '压缩包已加密或密码错误，请输入正确的解压密码',
          needsPassword: true,
        })
        window.requestAnimationFrame(() => passwordInputRef.current?.focus())
        return
      }

      if (res.status === 'failed' || !res.ok) {
        setPushBusy(false)
        setPushError({
          message: res.message || '云端解析失败，压缩包可能损坏或格式不受支持',
        })
        return
      }

      const gen = ++pushPollGenRef.current
      schedulePushPoll(targetPickCode, gen, sessionSeq, opSeq)
    } catch (err: any) {
      const stillValid = isSessionValid(sessionSeq, targetPickCode) && opSeq === opSeqRef.current
      const waitSec = applyCooldownFromError(err, 'push', reqScope, reqEpoch, stillValid)
      if (!stillValid) return
      setPushBusy(false)
      const parsed = classifyApiError(err)
      setPushError({
        message: waitSec > 0 ? `${parsed.message}（请等待 ${waitSec}s 后重试）` : parsed.message,
        needsCookieSetup: parsed.needsCookieSetup,
        needsPassword: parsed.needsPassword,
      })
      if (parsed.needsPassword) {
        window.requestAnimationFrame(() => passwordInputRef.current?.focus())
      }
    }
  }

  // P1-07C: Unified editing lock disables ALL Step 2 modification controls & handlers while submitting/parsing/inspecting
  const isEditingLocked = startingExtract || pushBusy || inspectingConflict

  // Step 2 selection helpers
  const toggleEntrySelect = (name: string) => {
    if (extractAllMode || isEditingLocked) return
    setSelectedNames((prev) => {
      const next = new Set(prev)
      if (next.has(name)) next.delete(name)
      else next.add(name)
      return next
    })
  }

  const allCurrentSelected = entries.length > 0 && entries.every((e) => selectedNames.has(e.name))

  const handleSelectAllCurrent = () => {
    if (extractAllMode || isEditingLocked || !entriesLoadedOk || selectionPath !== archivePath) return
    setSelectedNames(new Set(entries.map((e) => e.name)))
  }

  const handleClearSelection = () => {
    if (extractAllMode || isEditingLocked) return
    setSelectedNames(new Set())
  }

  const selectedSummary = useMemo(() => {
    if (!entriesLoadedOk || selectionPath !== archivePath) {
      return { count: 0, bytes: 0, filesList: [] as string[], dirsList: [] as string[] }
    }
    let count = 0
    let bytes = 0
    const filesList: string[] = []
    const dirsList: string[] = []
    for (const entry of entries) {
      if (selectedNames.has(entry.name)) {
        count += 1
        if (entry.is_dir) {
          dirsList.push(entry.name)
        } else {
          filesList.push(entry.name)
          bytes += entry.size || 0
        }
      }
    }
    return { count, bytes, filesList, dirsList }
  }, [archivePath, entries, entriesLoadedOk, selectedNames, selectionPath])

  const canSubmitExtract =
    !isEditingLocked &&
    cooldownSecondsLeft === 0 &&
    Boolean(targetPath.trim()) &&
    (extractAllMode ||
      (!entriesLoading &&
        entriesLoadedOk &&
        selectionPath === archivePath &&
        selectedSummary.count > 0))

  const handleDrillIntoDir = (entry: CloudArchiveEntry) => {
    if (!file || !entry.is_dir || entriesLoading || isEditingLocked || cooldownSecondsLeft > 0) return
    void loadEntries(file.pick_code, entry.path, '', false, sessionSeqRef.current)
  }

  const handleGoParentDir = () => {
    if (!file || !archivePath || entriesLoading || isEditingLocked || cooldownSecondsLeft > 0) return
    const parts = archivePath.split('/').filter(Boolean)
    parts.pop()
    void loadEntries(file.pick_code, parts.join('/'), '', false, sessionSeqRef.current)
  }

  const handleBackToStep1 = () => {
    if (isEditingLocked) return
    opSeqRef.current += 1
    setStartError(null)
    setStep(1)
  }

  // Step 2 -> Step 3: Execute Cloud Extract (P1-07 session + op guarded + P1-08 explicit full/partial extract)
  const handleStartExtract = async () => {
    if (!file || isEditingLocked || cooldownSecondsLeft > 0) return
    const startCooldownUntil = getExtractCooldownUntil('start')
    if (startCooldownUntil > Date.now()) {
      const left = Math.max(1, Math.ceil((startCooldownUntil - Date.now()) / 1000))
      setCooldownSecondsLeft((prev) => Math.max(prev, left))
      toast.warning(`请求冷却保护中，请等待 ${left}s 后再重试`)
      return
    }
    const sessionSeq = sessionSeqRef.current
    const targetPickCode = file.pick_code
    if (!isSessionValid(sessionSeq, targetPickCode)) return

    if (!extractAllMode) {
      if (!entriesLoadedOk || selectionPath !== archivePath) {
        setStartError({
          message: '当前包内目录尚未加载完成，请先重新加载目录，或勾选上方「解压整个压缩包全部内容」。',
        })
        return
      }
      if (selectedSummary.filesList.length + selectedSummary.dirsList.length === 0) {
        toast.error('请至少勾选 1 个需要解压的文件或目录，或启用全量解压')
        return
      }
    }

    const cleanTarget = targetPath.trim()
    if (!cleanTarget || !cleanTarget.startsWith('/')) {
      setStartError({ message: '请输入以 / 开头的有效 115 网盘目标目录路径' })
      return
    }

    const opSeq = ++opSeqRef.current
    const reqScope = getCurrentAccountScope()
    const reqEpoch = getClientCacheEpoch()
    setStartingExtract(true)
    setStartError(null)

    try {
      const payload = extractAllMode
        ? {
            pick_code: targetPickCode,
            to_path: cleanTarget,
            extract_all: true,
            archive_name: file.name,
          }
        : {
            pick_code: targetPickCode,
            to_path: cleanTarget,
            files: selectedSummary.filesList,
            dirs: selectedSummary.dirsList,
            dirname: archivePath || undefined,
            extract_all: false,
            archive_name: file.name,
          }

      const res = await api.startCloudExtract(payload)
      if (!isSessionValid(sessionSeq, targetPickCode) || opSeq !== opSeqRef.current) return

      taskStateRef.current = res
      setTaskState(res)
      onTaskStateChangeRef.current?.(res)
      setProgressError(null)
      setProgressCookieIssue(false)
      setStep(3)
      toast.success('已提交 115 云端在线解压任务')

      if (res.status === 'pending' || res.status === 'running') {
        const gen = ++progPollGenRef.current
        scheduleProgressPoll(res.extract_id, gen, sessionSeq, targetPickCode)
      }
    } catch (err: any) {
      const stillValid = isSessionValid(sessionSeq, targetPickCode) && opSeq === opSeqRef.current
      // P2-01: Always persist 429 cooldown for original request scope/epoch even if drawer closed
      const waitSec = applyCooldownFromError(err, 'start', reqScope, reqEpoch, stillValid)
      if (!stillValid) return
      const parsed = classifyApiError(err)
      if (parsed.status === 409 || parsed.code === 'extract_in_progress') {
        setStartError({
          message: parsed.message || '已有云端解压任务正在运行，115 云端不支持并发解压，请等待其完成后再试。',
          conflict: true,
        })
      } else if (parsed.status === 429 || parsed.code === 'extract_cooldown') {
        setStartError({
          message:
            parsed.message ||
            `操作过于频繁，已触发最小请求冷却保护，请等待 ${waitSec || 3}s 后再试。`,
          cooldown: true,
        })
      } else {
        setStartError({
          message: parsed.message,
          needsCookieSetup: parsed.needsCookieSetup,
        })
      }
    } finally {
      if (isSessionValid(sessionSeq, targetPickCode) && opSeq === opSeqRef.current) {
        setStartingExtract(false)
      }
    }
  }

  const handleJumpToActiveConflictTask = async () => {
    if (isEditingLocked) return
    const sessionSeq = sessionSeqRef.current
    const origPickCode = file?.pick_code
    if (!isSessionValid(sessionSeq, origPickCode)) return
    // P1-07A: Bind conflict inspection to opSeqRef and hold inspectingConflict lock so concurrent submit/parse cannot race or deadlock
    const opSeq = ++opSeqRef.current
    setInspectingConflict(true)
    try {
      const active = await api.getActiveCloudExtract(true)
      if (!isSessionValid(sessionSeq, origPickCode) || opSeq !== opSeqRef.current) return
      if (active.has_active && active.task) {
        // P1-07A: Isolate adopted conflict task into its own session & reset ALL transient flags (startingExtract/pushBusy/extractAllMode/secret/pagination)
        const adoptedSessionSeq = ++sessionSeqRef.current
        opSeqRef.current += 1
        entriesReqSeqRef.current += 1
        stopPushPolling()
        stopProgressPolling()

        const activePick = active.task.pick_code || ''
        activePickCodeRef.current = activePick
        const isOtherArchive = Boolean(file && activePick !== file.pick_code)
        resetTransientSessionState(active.task.target_path || targetPathRef.current)
        setAdoptedTaskMode(isOtherArchive)
        taskStateRef.current = active.task
        setTaskState(active.task)
        onTaskStateChangeRef.current?.(active.task)
        setStep(3)
        if (active.task.status === 'pending' || active.task.status === 'running') {
          const gen = ++progPollGenRef.current
          scheduleProgressPoll(active.task.extract_id, gen, adoptedSessionSeq, activePick)
        }
      } else {
        setStartError(null)
        toast.info('前一个云端解压任务已完成，现在可以重新提交')
      }
    } catch (err: any) {
      if (!isSessionValid(sessionSeq, origPickCode) || opSeq !== opSeqRef.current) return
      toastPrivacyError(err, '获取当前活跃任务失败')
    } finally {
      if (isSessionValid(sessionSeq, origPickCode) && opSeq === opSeqRef.current) {
        setInspectingConflict(false)
      }
    }
  }

  // P1-07A: Explicitly re-initialize original archive A session via shared full reset helper (clears startingExtract, pushBusy, extractAllMode, secret, pagination)
  const handleReturnToOriginalFile = () => {
    if (!file) return
    sessionSeqRef.current += 1
    opSeqRef.current += 1
    entriesReqSeqRef.current += 1
    stopPushPolling()
    stopProgressPolling()
    activePickCodeRef.current = file.pick_code
    resetTransientSessionState(buildSameDirFolderPath(currentDirPath, file.name))
    taskStateRef.current = null
    setTaskState(null)
    setStep(1)
  }

  if (!open || typeof document === 'undefined') return null

  const effectiveFile = adoptedTaskMode ? null : file
  const activeArchiveName = effectiveFile?.name || taskState?.archive_name || '压缩包'
  const activePickCode = effectiveFile?.pick_code || taskState?.pick_code || ''
  const activeSizeText = effectiveFile?.size_text || ''

  const sameDirPresetPath = file ? buildSameDirFolderPath(currentDirPath, file.name) : '/下载/解压暂存'
  const tempPresetPath = '/下载/解压暂存'

  const displayArchiveName = privacyMode ? maskResourceName(activeArchiveName) : activeArchiveName
  const displayPickCode = privacyMode ? maskLink(activePickCode) : activePickCode

  const steps: Array<{ id: DrawerStep; label: string; shortLabel: string }> = [
    { id: 1, label: '1. 密码与云解析', shortLabel: '1. 解析' },
    { id: 2, label: '2. 预览与勾选', shortLabel: '2. 预览' },
    { id: 3, label: '3. 云端解压进度', shortLabel: '3. 解压' },
  ]

  return createPortal(
    <div
      ref={drawerRef}
      tabIndex={-1}
      role="dialog"
      aria-modal="true"
      aria-labelledby="cloud-extract-drawer-title"
      className="fixed inset-0 z-[65] flex items-end sm:items-stretch sm:justify-end focus:outline-none"
      style={{
        backgroundColor: 'rgba(6, 8, 12, 0.64)',
        backdropFilter: 'blur(4px)',
        WebkitBackdropFilter: 'blur(4px)',
      }}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) handleClose()
      }}
    >
      <div
        className="w-full sm:w-[580px] sm:max-w-[92vw] prism-mobile-sheet rounded-t-[20px] sm:rounded-t-none sm:rounded-l-2xl flex flex-col overflow-hidden"
        style={{
          backgroundColor: 'var(--bg-surface)',
          borderTop: '1px solid var(--border-control)',
          borderLeft: '1px solid var(--border-control)',
          boxShadow: '0 -12px 48px -12px rgba(0, 0, 0, 0.55)',
        }}
      >
        {/* Mobile Centered Drag Handle */}
        <div className="sm:hidden flex justify-center pt-2.5 pb-1 shrink-0" aria-hidden="true">
          <span
            className="w-10 h-1 rounded-full"
            style={{ backgroundColor: 'var(--border-control)' }}
          />
        </div>

        {/* Sticky Drawer Header */}
        <div
          className="px-4 sm:px-5 pt-2.5 sm:pt-4 pb-3.5 space-y-3.5 shrink-0"
          style={{ borderBottom: '1px solid var(--border-subtle)' }}
        >
          <div className="flex items-start justify-between gap-3">
            <div className="flex items-start gap-2.5 min-w-0">
              <div
                className="w-9 h-9 rounded-xl flex items-center justify-center shrink-0 mt-0.5"
                style={{
                  backgroundColor: 'var(--accent-soft)',
                  color: 'var(--accent)',
                  border: '1px solid var(--accent-border)',
                }}
              >
                <FolderArchive className="w-4 h-4" />
              </div>
              <div className="min-w-0">
                <h2
                  id="cloud-extract-drawer-title"
                  className="text-sm sm:text-base font-semibold leading-snug break-all"
                  style={{ color: 'var(--text-primary)' }}
                >
                  在线解压预览：{displayArchiveName}
                </h2>
                <div
                  className="mt-0.5 text-xs font-mono tabular-nums flex flex-wrap items-center gap-x-2 gap-y-0.5"
                  style={{ color: 'var(--text-secondary)' }}
                >
                  {activePickCode && <span>提取码: {displayPickCode}</span>}
                  {activeSizeText && <span>· {activeSizeText}</span>}
                </div>
              </div>
            </div>

            <button
              type="button"
              onClick={handleClose}
              aria-label="关闭在线解压抽屉"
              className="min-w-[44px] min-h-[44px] sm:min-w-[36px] sm:min-h-[36px] -mr-1.5 -mt-1 rounded-xl inline-flex items-center justify-center shrink-0 cursor-pointer transition-colors hover:bg-[var(--bg-subtle)] active:scale-95"
              style={{ color: 'var(--text-secondary)' }}
            >
              <X className="w-4 h-4" />
            </button>
          </div>

          {/* 3-Step Horizontal Stepper */}
          <ol aria-label="在线解压步骤" className="grid grid-cols-3 gap-2">
            {steps.map((s) => {
              const isDone = step > s.id || (s.id === 3 && taskState?.status === 'completed')
              const isCurrent = step === s.id && !(s.id === 3 && taskState?.status === 'completed')
              return (
                <li
                  key={s.id}
                  aria-current={isCurrent ? 'step' : undefined}
                  className="rounded-xl px-2.5 py-2 text-xs font-medium flex items-center justify-center gap-1.5 text-center whitespace-nowrap"
                  style={
                    isDone
                      ? {
                          backgroundColor: 'var(--success-soft)',
                          color: 'var(--success)',
                          border: '1px solid var(--success-border)',
                        }
                      : isCurrent
                      ? {
                          backgroundColor: 'var(--accent-soft)',
                          color: 'var(--accent)',
                          border: '1px solid var(--accent-border)',
                        }
                      : {
                          backgroundColor: 'var(--bg-subtle)',
                          color: 'var(--text-muted)',
                          border: '1px solid var(--border-subtle)',
                        }
                  }
                >
                  {isDone ? (
                    <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                  ) : isCurrent ? (
                    <span
                      className="w-1.5 h-1.5 rounded-full shrink-0"
                      style={{ backgroundColor: 'var(--accent)' }}
                    />
                  ) : null}
                  <span className="hidden sm:inline">{s.label}</span>
                  <span className="sm:hidden">{s.shortLabel}</span>
                </li>
              )
            })}
          </ol>
        </div>

        {/* Single Scrollable Drawer Body */}
        <div className="flex-1 overflow-y-auto px-4 sm:px-5 py-4 space-y-4">
          {/* Proactive Cookie Channel Missing Banner */}
          {cookieChannelNotReady && step !== 3 && (
            <div
              role="alert"
              className="rounded-xl p-3.5 flex flex-wrap items-center justify-between gap-2.5 text-xs leading-relaxed"
              style={{
                backgroundColor: 'var(--warning-soft)',
                border: '1px solid var(--warning-border)',
              }}
            >
              <div className="flex items-start gap-2 min-w-0 flex-1">
                <KeyRound className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--warning)' }} />
                <div className="space-y-0.5">
                  <div className="font-semibold" style={{ color: 'var(--warning)' }}>
                    {!extractConfig?.enabled
                      ? '「115 云端在线解压」通道尚未开启'
                      : !extractConfig.cookie?.configured
                      ? '尚未配置 115 Cookie 凭据'
                      : '115 Cookie 校验已失效'}
                  </div>
                  <p style={{ color: 'var(--text-primary)' }}>
                    {!extractConfig?.enabled || !extractConfig.cookie?.configured
                      ? '请先前往「核心凭证」开启通道并粘贴或扫码获取 Cookie 后，再发起云端目录解析。'
                      : '上次检测到 Cookie 已失效或被顶号，请先前往「核心凭证」重新验证或更新 Cookie 后再试。'}
                  </p>
                </div>
              </div>
              <div className="flex items-center gap-2 shrink-0">
                {onRefreshConfig && (
                  <button
                    type="button"
                    onClick={() => void onRefreshConfig()}
                    className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 sm:px-2.5 rounded-lg text-xs"
                  >
                    重新检测
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => {
                    handleClose()
                    onNavigateToCookieSettings()
                  }}
                  className="prism-btn-primary min-h-[44px] sm:min-h-[32px] px-3.5 sm:px-3 rounded-lg text-xs"
                >
                  前往核心凭证
                </button>
              </div>
            </div>
          )}

          {/* STEP 1: Password & Cloud Parse */}
          {step === 1 && (
            <div className="space-y-4">
              <div
                className="rounded-xl px-3.5 py-3 flex items-start gap-2.5 text-xs leading-relaxed"
                style={{
                  backgroundColor: 'var(--info-soft)',
                  border: '1px solid var(--info-border)',
                }}
              >
                <Info className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--info)' }} />
                <div className="space-y-0.5">
                  <div className="font-semibold" style={{ color: 'var(--info)' }}>
                    预览优先 · 仅解析目录结构，尚未写入任何文件
                  </div>
                  <p style={{ color: 'var(--text-primary)' }}>
                    系统将先请求 115 云端解析压缩包内目录树（支持可选解压密码）；确认包内文件并指定目标目录后，才会真正执行云端解压。
                  </p>
                </div>
              </div>

              <div className="space-y-1.5">
                <label
                  htmlFor="cloud-extract-secret"
                  className="block text-xs font-semibold"
                  style={{ color: 'var(--text-primary)' }}
                >
                  解压密码（可选）
                </label>
                <div className="relative">
                  <input
                    ref={passwordInputRef}
                    id="cloud-extract-secret"
                    type={!privacyMode && showSecret ? 'text' : 'password'}
                    autoComplete="new-password"
                    disabled={pushBusy || cookieChannelNotReady}
                    value={secret}
                    onChange={(e) => setSecret(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.nativeEvent.isComposing || e.keyCode === 229) return
                      if (
                        e.key === 'Enter' &&
                        !pushBusy &&
                        !cookieChannelNotReady &&
                        cooldownSecondsLeft === 0
                      ) {
                        e.preventDefault()
                        void handlePushParse()
                      }
                    }}
                    placeholder="无密码请留空；加密压缩包请输入密码"
                    className="prism-input h-11 sm:h-10 pl-3.5 pr-12 sm:pr-11 text-base sm:text-sm disabled:opacity-50"
                  />
                  <button
                    type="button"
                    disabled={privacyMode || pushBusy || cookieChannelNotReady}
                    onClick={() => {
                      if (!privacyMode) setShowSecret((v) => !v)
                    }}
                    aria-label={
                      privacyMode
                        ? '隐私模式下禁止显示明文密码'
                        : showSecret
                        ? '隐藏解压密码'
                        : '显示解压密码'
                    }
                    title={
                      privacyMode
                        ? '隐私模式下禁止明文显示密码'
                        : showSecret
                        ? '隐藏解压密码'
                        : '显示解压密码'
                    }
                    className="absolute right-0.5 sm:right-1.5 top-1/2 -translate-y-1/2 min-w-[44px] min-h-[44px] sm:min-w-[32px] sm:min-h-[32px] rounded-lg inline-flex items-center justify-center cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                    style={{ color: 'var(--text-secondary)' }}
                  >
                    {!privacyMode && showSecret ? (
                      <EyeOff className="w-4 h-4" />
                    ) : (
                      <Eye className="w-4 h-4" />
                    )}
                  </button>
                </div>
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  密码仅用于本次云端解析，不会被写入日志或持久保存。
                </p>
              </div>

              {/* Parsing Progress Strip */}
              {pushBusy && (
                <div
                  className="rounded-xl p-3.5 space-y-2.5"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-subtle)',
                  }}
                >
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="inline-flex items-center gap-2 font-medium" style={{ color: 'var(--text-primary)' }}>
                      <Loader2
                        data-loading-spinner="true"
                        className="w-3.5 h-3.5 animate-spin shrink-0"
                        style={{ color: 'var(--accent)' }}
                      />
                      <span>
                        {getPrivacySafeMessage('正在云端解析压缩包结构…', pushMessage, privacyMode)}
                      </span>
                    </span>
                    <span className="font-mono font-semibold tabular-nums" style={{ color: 'var(--accent)' }}>
                      {pushPercent}%
                    </span>
                  </div>
                  <div
                    className="h-2 rounded-full overflow-hidden"
                    style={{ backgroundColor: 'var(--bg-surface)' }}
                  >
                    <div
                      className="h-full rounded-full transition-[width] duration-300"
                      style={{
                        width: `${Math.max(8, pushPercent)}%`,
                        backgroundColor: 'var(--accent-solid)',
                      }}
                    />
                  </div>
                </div>
              )}

              {/* High-Contrast Error Alert (Wrong Password / Expired Cookie / Corrupted) */}
              {pushError && (
                <div
                  role="alert"
                  className="rounded-xl p-3.5 space-y-2.5 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    border: '1px solid var(--danger-border)',
                  }}
                >
                  <div className="flex items-start gap-2.5">
                    <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
                    <div className="space-y-1 min-w-0">
                      <div className="font-semibold" style={{ color: 'var(--danger)' }}>
                        {pushError.needsPassword
                          ? '压缩包需要密码或密码不正确'
                          : pushError.needsCookieSetup
                          ? '115 Cookie 通道不可用或已过期'
                          : '云端解析失败'}
                      </div>
                      <p style={{ color: 'var(--text-primary)' }}>
                        {getPrivacySafeMessage(
                          pushError.needsPassword
                            ? '压缩包受密码保护或密码不正确，请核对后重试'
                            : pushError.needsCookieSetup
                            ? '115 Cookie 凭据已失效或未配置，请前往核心凭证修复'
                            : '云端解析压缩包失败，请稍后重试',
                          pushError.message,
                          privacyMode,
                        )}
                      </p>
                    </div>
                  </div>
                  {pushError.needsCookieSetup && (
                    <div className="pl-6">
                      <button
                        type="button"
                        onClick={() => {
                          handleClose()
                          onNavigateToCookieSettings()
                        }}
                        className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                      >
                        <KeyRound className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                        前往核心凭证修复 Cookie
                      </button>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {/* STEP 2: Inner Archive Tree Preview & Destination Directory */}
          {step === 2 && (
            <div className="space-y-4">
              {/* Parse Completed Strip */}
              <div
                className="rounded-xl px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs"
                style={{
                  backgroundColor: 'var(--success-soft)',
                  border: '1px solid var(--success-border)',
                }}
              >
                <span className="inline-flex items-center gap-1.5 font-medium" style={{ color: 'var(--success)' }}>
                  <CheckCircle2 className="w-4 h-4 shrink-0" />
                  云端目录结构解析完成（尚未写入任何文件）
                </span>
                <button
                  type="button"
                  disabled={isEditingLocked}
                  onClick={handleBackToStep1}
                  className="min-h-[44px] sm:min-h-[28px] px-2.5 rounded-lg text-xs font-medium inline-flex items-center justify-center underline-offset-2 hover:underline cursor-pointer shrink-0 transition-transform active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
                  style={{
                    color: 'var(--accent)',
                    backgroundColor: 'var(--bg-surface)',
                    border: '1px solid var(--border-control)',
                  }}
                >
                  重新输入密码
                </button>
              </div>

              {/* P1-08: Explicit Full-Archive Extraction Toggle */}
              <div
                className="rounded-xl px-3.5 py-3 flex items-start gap-2.5 text-xs leading-relaxed"
                style={{
                  backgroundColor: extractAllMode ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                  border: `1px solid ${extractAllMode ? 'var(--accent-border)' : 'var(--border-subtle)'}`,
                }}
              >
                <div className="pt-0.5 shrink-0">
                  <ThemedCheckbox
                    checked={extractAllMode}
                    disabled={isEditingLocked}
                    onChange={(next) => {
                      if (isEditingLocked) return
                      setExtractAllMode(next)
                      setStartError(null)
                    }}
                    ariaLabel="解压整个压缩包全部内容"
                  />
                </div>
                <div className="min-w-0 space-y-0.5">
                  <button
                    type="button"
                    disabled={isEditingLocked}
                    onClick={() => {
                      if (isEditingLocked) return
                      setExtractAllMode((prev) => !prev)
                      setStartError(null)
                    }}
                    className="font-semibold text-left cursor-pointer disabled:opacity-50"
                    style={{ color: extractAllMode ? 'var(--accent)' : 'var(--text-primary)' }}
                  >
                    解压整个压缩包全部内容（忽略下方逐项勾选）
                  </button>
                  <p style={{ color: 'var(--text-secondary)' }}>
                    {extractAllMode
                      ? '已启用显式全量解压：将直接解压压缩包内全部文件与子目录（含未分页加载的条目）。'
                      : '默认按当前目录已成功加载且勾选的条目精确解压；如需完整解压整个压缩包，请勾选此项。'}
                  </p>
                </div>
              </div>

              {/* Inner Directory Tree Panel */}
              <div
                className="rounded-xl overflow-hidden"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  border: '1px solid var(--border-subtle)',
                }}
              >
                {/* Tree Toolbar */}
                <div
                  className="px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs"
                  style={{
                    backgroundColor: 'var(--bg-elevated)',
                    borderBottom: '1px solid var(--border-subtle)',
                  }}
                >
                  <div className="min-w-0 flex-1 font-mono truncate" style={{ color: 'var(--text-primary)' }}>
                    包内目录：
                    <span style={{ color: 'var(--accent)' }}>
                      {archivePath
                        ? privacyMode
                          ? maskPath(`/${archivePath}`)
                          : `/${archivePath}`
                        : '/'}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      disabled={!archivePath || entriesLoading || isEditingLocked || cooldownSecondsLeft > 0}
                      onClick={handleGoParentDir}
                      className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 sm:px-2.5 rounded-lg text-xs inline-flex items-center gap-1 disabled:opacity-40"
                    >
                      <ArrowUp className="w-3.5 h-3.5" />
                      <span>返回上级</span>
                    </button>
                    <button
                      type="button"
                      disabled={
                        extractAllMode ||
                        isEditingLocked ||
                        !entriesLoadedOk ||
                        entries.length === 0 ||
                        allCurrentSelected ||
                        entriesLoading
                      }
                      onClick={handleSelectAllCurrent}
                      className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 sm:px-2.5 rounded-lg text-xs disabled:opacity-40"
                    >
                      全选当前层
                    </button>
                    <button
                      type="button"
                      disabled={extractAllMode || isEditingLocked || selectedNames.size === 0 || entriesLoading}
                      onClick={handleClearSelection}
                      className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 sm:px-2.5 rounded-lg text-xs disabled:opacity-40"
                    >
                      取消全选
                    </button>
                  </div>
                </div>

                {/* Entries List */}
                <div className="max-h-[280px] overflow-y-auto divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
                  {entriesLoading ? (
                    <div className="p-3.5 space-y-2.5" aria-busy="true" aria-label="正在读取包内目录">
                      {[1, 2, 3, 4].map((n) => (
                        <div key={n} className="flex items-center justify-between gap-3">
                          <div className="prism-skeleton h-5 w-2/3" />
                          <div className="prism-skeleton h-4 w-16" />
                        </div>
                      ))}
                    </div>
                  ) : entriesError ? (
                    <div className="p-5 text-center space-y-2.5">
                      <p className="text-xs" style={{ color: 'var(--danger)' }}>
                        {getPrivacySafeErrorMessage(entriesError, '加载压缩包内目录失败，请稍后重试', privacyMode)}
                      </p>
                      <p className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                        目录未加载成功时已清空旧选择；请重试加载，或勾选上方「解压整个压缩包全部内容」。
                      </p>
                      {file && (
                        <div className="flex flex-wrap items-center justify-center gap-2">
                          <button
                            type="button"
                            disabled={cooldownSecondsLeft > 0 || isEditingLocked}
                            onClick={() =>
                              void loadEntries(
                                file.pick_code,
                                lastEntriesPathRef.current,
                                '',
                                false,
                                sessionSeqRef.current,
                              )
                            }
                            className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-45"
                          >
                            <RefreshCw className="w-3.5 h-3.5" />
                            <span>
                              {cooldownSecondsLeft > 0
                                ? `冷却中 (${cooldownSecondsLeft}s)`
                                : '重试加载目录'}
                            </span>
                          </button>
                          {lastEntriesPathRef.current && (
                            <button
                              type="button"
                              disabled={cooldownSecondsLeft > 0 || isEditingLocked}
                              onClick={() =>
                                void loadEntries(
                                  file.pick_code,
                                  '',
                                  '',
                                  false,
                                  sessionSeqRef.current,
                                )
                              }
                              className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs disabled:opacity-45"
                            >
                              返回压缩包根目录
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                  ) : entries.length === 0 ? (
                    <div className="p-6 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
                      当前目录层暂无文件条目
                    </div>
                  ) : (
                    entries.map((entry) => {
                      const checked = !extractAllMode && selectedNames.has(entry.name)
                      const labelText = privacyMode ? maskResourceName(entry.name) : entry.name
                      return (
                        <div
                          key={entry.path}
                          className="min-h-[48px] px-3.5 py-2 flex items-center justify-between gap-3 prism-row-hover"
                          style={{
                            backgroundColor: checked ? 'var(--accent-soft)' : undefined,
                            borderColor: 'var(--border-subtle)',
                            opacity: extractAllMode ? 0.65 : 1,
                          }}
                        >
                          <div className="flex items-center gap-3 min-w-0 flex-1">
                            <ThemedCheckbox
                              checked={extractAllMode ? true : checked}
                              disabled={extractAllMode || isEditingLocked}
                              onChange={() => toggleEntrySelect(entry.name)}
                              ariaLabel={`选择 ${labelText}`}
                            />
                            {entry.is_dir ? (
                              <button
                                type="button"
                                disabled={entriesLoading || isEditingLocked || cooldownSecondsLeft > 0}
                                onClick={() => handleDrillIntoDir(entry)}
                                className="flex items-center gap-2 min-w-0 flex-1 min-h-[44px] sm:min-h-[36px] text-left cursor-pointer group py-1 disabled:opacity-45 disabled:cursor-not-allowed"
                              >
                                <Folder className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                                <span
                                  className="text-xs sm:text-sm font-medium truncate group-hover:underline"
                                  style={{ color: 'var(--text-primary)' }}
                                >
                                  {labelText}/
                                </span>
                                <ChevronRight className="w-3.5 h-3.5 shrink-0 ml-auto" style={{ color: 'var(--text-muted)' }} />
                              </button>
                            ) : (
                              <div className="flex items-center gap-2 min-w-0 flex-1">
                                <File className="w-4 h-4 shrink-0" style={{ color: 'var(--text-secondary)' }} />
                                <span
                                  className="text-xs sm:text-sm truncate"
                                  style={{ color: 'var(--text-primary)' }}
                                  title={labelText}
                                >
                                  {labelText}
                                </span>
                              </div>
                            )}
                          </div>

                          <span
                            className="text-xs font-mono tabular-nums text-right shrink-0 min-w-[68px]"
                            style={{ color: 'var(--text-secondary)' }}
                          >
                            {entry.is_dir ? '目录' : entry.size_text}
                          </span>
                        </div>
                      )
                    })
                  )}
                </div>

                {/* Pagination Load More */}
                {hasMoreEntries && nextMarker && file && (
                  <div
                    className="px-3.5 py-2.5 flex justify-center"
                    style={{ borderTop: '1px solid var(--border-subtle)' }}
                  >
                    <button
                      type="button"
                      disabled={
                        loadingMoreEntries ||
                        entriesLoading ||
                        isEditingLocked ||
                        cooldownSecondsLeft > 0
                      }
                      onClick={() =>
                        void loadEntries(
                          file.pick_code,
                          archivePath,
                          nextMarker,
                          true,
                          sessionSeqRef.current,
                        )
                      }
                      className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] min-w-[120px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                    >
                      {loadingMoreEntries && (
                        <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin" />
                      )}
                      <span>
                        {loadingMoreEntries
                          ? '加载中…'
                          : cooldownSecondsLeft > 0
                          ? `冷却中 (${cooldownSecondsLeft}s)`
                          : '加载更多条目'}
                      </span>
                    </button>
                  </div>
                )}
              </div>

              {/* Destination Directory Selector */}
              <div className="space-y-2.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label
                    htmlFor="cloud-extract-target-path"
                    className="text-xs font-semibold"
                    style={{ color: 'var(--text-primary)' }}
                  >
                    解压目标目录（115 网盘内）
                  </label>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <button
                      type="button"
                      disabled={privacyMode || isEditingLocked}
                      onClick={() => {
                        if (!privacyMode && !isEditingLocked) setTargetPath(sameDirPresetPath)
                      }}
                      className="min-h-[44px] sm:min-h-[32px] px-3 sm:px-2.5 rounded-lg text-xs font-medium cursor-pointer transition-[background-color,border-color,transform] duration-150 active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
                      style={{
                        backgroundColor: targetPath === sameDirPresetPath ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                        color: targetPath === sameDirPresetPath ? 'var(--accent)' : 'var(--text-secondary)',
                        border: `1px solid ${targetPath === sameDirPresetPath ? 'var(--accent-border)' : 'var(--border-control)'}`,
                      }}
                    >
                      同目录建同名文件夹
                    </button>
                    <button
                      type="button"
                      disabled={privacyMode || isEditingLocked}
                      onClick={() => {
                        if (!privacyMode && !isEditingLocked) setTargetPath(tempPresetPath)
                      }}
                      className="min-h-[44px] sm:min-h-[32px] px-3 sm:px-2.5 rounded-lg text-xs font-mono cursor-pointer transition-[background-color,border-color,transform] duration-150 active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
                      style={{
                        backgroundColor: targetPath === tempPresetPath ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                        color: targetPath === tempPresetPath ? 'var(--accent)' : 'var(--text-secondary)',
                        border: `1px solid ${targetPath === tempPresetPath ? 'var(--accent-border)' : 'var(--border-control)'}`,
                      }}
                    >
                      /下载/解压暂存
                    </button>
                  </div>
                </div>

                <input
                  id="cloud-extract-target-path"
                  type="text"
                  disabled={privacyMode || isEditingLocked}
                  value={privacyMode ? maskPath(targetPath) : targetPath}
                  onChange={(e) => {
                    if (!privacyMode && !isEditingLocked) setTargetPath(e.target.value)
                  }}
                  placeholder="/下载/解压暂存"
                  className="prism-input h-11 sm:h-10 px-3.5 text-base sm:text-xs font-mono disabled:opacity-60"
                />
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  {privacyMode
                    ? '隐私脱敏模式下已隐藏真实目标路径；仍可按预设目标发起解压，关闭隐私模式后可自定义编辑。'
                    : '若目标目录尚不存在，系统将自动通过官方 OpenAPI 递归创建后再解压。'}
                </p>
              </div>

              {/* Persistent Amber 115 Cloud Extract Guardrail Notice (>=12px) */}
              <div
                role="note"
                className="rounded-xl px-3.5 py-2.5 flex items-start gap-2.5 text-xs leading-relaxed"
                style={{
                  backgroundColor: 'var(--warning-soft)',
                  border: '1px solid var(--warning-border)',
                }}
              >
                <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--warning)' }} />
                <span style={{ color: 'var(--text-primary)' }}>
                  <strong style={{ color: 'var(--warning)' }}>115 云解压限制：</strong>
                  同时仅允许 1 个任务且提交后不可中止；自动忽略空目录，目录层级上限 25 级，不支持分卷压缩包，单次建议 ≤10,000 文件。
                </span>
              </div>

              {/* 409 Conflict / 429 Cooldown / Auth Error Alert */}
              {startError && (
                <div
                  role="alert"
                  className="rounded-xl p-3.5 space-y-2.5 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    border: '1px solid var(--danger-border)',
                  }}
                >
                  <div className="flex items-start gap-2.5">
                    <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
                    <div className="space-y-1 min-w-0">
                      <div className="font-semibold" style={{ color: 'var(--danger)' }}>
                        {startError.conflict
                          ? '全局单任务互斥锁拦截（HTTP 409）'
                          : startError.cooldown
                          ? '触发最小请求冷却保护（HTTP 429）'
                          : '发起云端解压失败'}
                      </div>
                      <p style={{ color: 'var(--text-primary)' }}>
                        {getPrivacySafeMessage(
                          startError.conflict
                            ? '当前已有云端解压任务正在运行，请等待其完成后再发起'
                            : startError.cooldown
                            ? '触发最小请求冷却保护，请等待倒计时结束后重试'
                            : '发起云端解压失败，请稍后重试',
                          startError.message,
                          privacyMode,
                        )}
                      </p>
                    </div>
                  </div>
                  <div className="pl-6 flex flex-wrap items-center gap-2">
                    {startError.conflict && (
                      <button
                        type="button"
                        disabled={isEditingLocked}
                        onClick={() => void handleJumpToActiveConflictTask()}
                        className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-45 disabled:cursor-not-allowed"
                      >
                        {inspectingConflict && (
                          <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                        )}
                        <span>{inspectingConflict ? '查询中…' : '查看当前运行中任务进度'}</span>
                      </button>
                    )}
                    {startError.needsCookieSetup && (
                      <button
                        type="button"
                        onClick={() => {
                          handleClose()
                          onNavigateToCookieSettings()
                        }}
                        className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                      >
                        <KeyRound className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                        前往核心凭证修复 Cookie
                      </button>
                    )}
                  </div>
                </div>
              )}
            </div>
          )}

          {/* STEP 3: Real-Time Extraction Progress */}
          {step === 3 && taskState && (
            <div className="space-y-4">
              {/* Main Progress Card */}
              <div
                className="rounded-xl p-4 space-y-3.5"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  border: '1px solid var(--border-subtle)',
                }}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span
                    className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-xs font-medium"
                    style={
                      taskState.status === 'completed'
                        ? {
                            backgroundColor: 'var(--success-soft)',
                            color: 'var(--success)',
                            border: '1px solid var(--success-border)',
                          }
                        : taskState.status === 'failed'
                        ? {
                            backgroundColor: 'var(--danger-soft)',
                            color: 'var(--danger)',
                            border: '1px solid var(--danger-border)',
                          }
                        : {
                            backgroundColor: 'var(--info-soft)',
                            color: 'var(--info)',
                            border: '1px solid var(--info-border)',
                          }
                    }
                  >
                    {taskState.status === 'completed' ? (
                      <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                    ) : taskState.status === 'failed' ? (
                      <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                    ) : (
                      <Lock className="w-3.5 h-3.5 shrink-0" />
                    )}
                    <span>
                      {taskState.status === 'completed'
                        ? '云端解压已完成'
                        : taskState.status === 'failed'
                        ? '云端解压失败'
                        : '全局单任务互斥锁运行中'}
                    </span>
                  </span>

                  <span className="font-mono text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                    任务号 {taskState.extract_id}
                  </span>
                </div>

                {/* Progress Bar & Percentage */}
                <div className="space-y-2">
                  <div className="flex items-baseline justify-between gap-2">
                    <span className="text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                      {getPrivacySafeMessage(
                        taskState.status === 'completed'
                          ? '云端解压已完成'
                          : taskState.status === 'failed'
                          ? '云端解压执行失败'
                          : '正在 115 云端执行在线解压…',
                        taskState.message,
                        privacyMode,
                      )}
                    </span>
                    <span
                      className="text-lg font-mono font-semibold tabular-nums"
                      style={{
                        color:
                          taskState.status === 'completed'
                            ? 'var(--success)'
                            : taskState.status === 'failed'
                            ? 'var(--danger)'
                            : 'var(--accent)',
                      }}
                    >
                      {taskState.percent}%
                    </span>
                  </div>
                  <div
                    className="h-2.5 rounded-full overflow-hidden"
                    style={{ backgroundColor: 'var(--bg-surface)' }}
                  >
                    <div
                      className="h-full rounded-full transition-[width] duration-300"
                      style={{
                        width: `${Math.max(taskState.status === 'completed' ? 100 : 4, taskState.percent)}%`,
                        backgroundColor:
                          taskState.status === 'completed'
                            ? 'var(--success)'
                            : taskState.status === 'failed'
                            ? 'var(--danger)'
                            : 'var(--accent-solid)',
                      }}
                    />
                  </div>
                </div>

                {/* Metadata Grid */}
                <div
                  className="pt-3 grid grid-cols-1 sm:grid-cols-2 gap-2.5 text-xs"
                  style={{ borderTop: '1px solid var(--border-subtle)' }}
                >
                  <div className="min-w-0">
                    <span className="block" style={{ color: 'var(--text-muted)' }}>
                      目标目录
                    </span>
                    <span className="font-mono break-all" style={{ color: 'var(--text-primary)' }}>
                      {privacyMode ? maskPath(taskState.target_path) : taskState.target_path}
                    </span>
                  </div>
                  <div className="min-w-0">
                    <span className="block" style={{ color: 'var(--text-muted)' }}>
                      文件进度
                    </span>
                    <span className="font-mono tabular-nums" style={{ color: 'var(--text-primary)' }}>
                      {totalCount > 0 ? `${extractedCount} / ${totalCount} 项` : '115 云端处理中'}
                    </span>
                  </div>
                </div>
              </div>

              {/* Running Mutex Hint */}
              {(taskState.status === 'pending' || taskState.status === 'running') && (
                <div
                  className="rounded-xl px-3.5 py-2.5 flex items-start gap-2.5 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--warning-soft)',
                    border: '1px solid var(--warning-border)',
                  }}
                >
                  <Info className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--warning)' }} />
                  <span style={{ color: 'var(--text-primary)' }}>
                    115 云端解压提交后不可中途终止，当前已持有全局单任务锁（完成前禁止并发发起其他解压）。关闭本抽屉不会中断云端任务，可随时从网盘列表顶部进度条重新打开查看。
                  </span>
                </div>
              )}

              {/* Completion Success Banner (explicitly confirms source archive untouched) */}
              {taskState.status === 'completed' && (
                <div
                  role="status"
                  className="rounded-xl p-4 flex items-start gap-3 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--success-soft)',
                    border: '1px solid var(--success-border)',
                  }}
                >
                  <CheckCircle2 className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--success)' }} />
                  <div className="space-y-1">
                    <div className="text-sm font-semibold" style={{ color: 'var(--success)' }}>
                      云端在线解压全部完成
                    </div>
                    <p style={{ color: 'var(--text-primary)' }}>
                      所选内容已解压至目标目录，<strong>原始压缩包保持原样未被移动或删除</strong>；全局单任务锁已自动释放。
                    </p>
                  </div>
                </div>
              )}

              {/* Failure Banner */}
              {(taskState.status === 'failed' || progressError) && (
                <div
                  role="alert"
                  className="rounded-xl p-3.5 space-y-2.5 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    border: '1px solid var(--danger-border)',
                  }}
                >
                  <div className="flex items-start gap-2.5">
                    <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
                    <div className="space-y-1 min-w-0">
                      <div className="font-semibold" style={{ color: 'var(--danger)' }}>
                        {taskState.status === 'failed'
                          ? '云端解压未能完成'
                          : progressCookieIssue
                          ? '115 Cookie 通道已失效（已停止轮询）'
                          : '进度轮询暂遇异常'}
                      </div>
                      <p style={{ color: 'var(--text-primary)' }}>
                        {getPrivacySafeMessage(
                          taskState.status === 'failed'
                            ? '云端解压未能完成，请关闭隐私模式或前往设置检查后重试'
                            : progressCookieIssue
                            ? '115 Cookie 通道已失效，请前往核心凭证修复 Cookie'
                            : '进度轮询暂遇异常，请稍后重试',
                          progressError || taskState.message,
                          privacyMode,
                        )}
                      </p>
                    </div>
                  </div>
                  {progressCookieIssue && (
                    <div className="pl-6">
                      <button
                        type="button"
                        onClick={() => {
                          handleClose()
                          onNavigateToCookieSettings()
                        }}
                        className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                      >
                        <KeyRound className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                        前往核心凭证修复 Cookie
                      </button>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>

        {/* Sticky Safe-Area Footer Bar */}
        <div
          className="px-4 sm:px-5 pt-3 shrink-0 flex flex-wrap items-center justify-between gap-3"
          style={{
            backgroundColor: 'var(--bg-elevated)',
            borderTop: '1px solid var(--border-subtle)',
            paddingBottom: 'max(0.875rem, env(safe-area-inset-bottom))',
          }}
        >
          {step === 1 && (
            <>
              <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                {cooldownSecondsLeft > 0
                  ? `冷却保护中，还需等待 ${cooldownSecondsLeft}s`
                  : '仅云端解析目录，不会写入文件'}
              </span>
              <div className="flex items-center gap-2.5 ml-auto">
                <button
                  type="button"
                  onClick={handleClose}
                  className="prism-btn-secondary min-h-[44px] sm:min-h-[38px] px-4 rounded-xl text-xs"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={!file || pushBusy || cookieChannelNotReady || cooldownSecondsLeft > 0}
                  onClick={() => void handlePushParse()}
                  className="prism-btn-primary min-h-[44px] sm:min-h-[38px] min-w-[144px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                >
                  {pushBusy ? (
                    <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                  ) : (
                    <FolderArchive className="w-3.5 h-3.5 shrink-0" />
                  )}
                  <span>
                    {pushBusy
                      ? '云端解析中…'
                      : cooldownSecondsLeft > 0
                      ? `冷却中 (${cooldownSecondsLeft}s)`
                      : '解析压缩包目录'}
                  </span>
                </button>
              </div>
            </>
          )}

          {step === 2 && (
            <>
              <div className="text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                {extractAllMode ? (
                  <strong style={{ color: 'var(--accent)' }}>模式：解压整个压缩包全部内容</strong>
                ) : entriesLoadedOk && selectionPath === archivePath ? (
                  <>
                    已勾选{' '}
                    <strong style={{ color: 'var(--text-primary)' }}>
                      {selectedSummary.count} / {entries.length}
                    </strong>{' '}
                    项
                    {selectedSummary.bytes > 0
                      ? ` · 约 ${formatBytesReadable(selectedSummary.bytes)}`
                      : ''}
                  </>
                ) : (
                  <span>请等待目录加载完成，或启用全量解压</span>
                )}
              </div>
              <div className="flex items-center gap-2.5 ml-auto">
                <button
                  type="button"
                  disabled={startingExtract}
                  onClick={handleBackToStep1}
                  className="prism-btn-secondary min-h-[44px] sm:min-h-[38px] px-3.5 rounded-xl text-xs disabled:opacity-45"
                >
                  返回重选
                </button>
                <button
                  type="button"
                  disabled={!canSubmitExtract}
                  onClick={() => void handleStartExtract()}
                  className="prism-btn-primary min-h-[44px] sm:min-h-[38px] min-w-[148px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                >
                  {startingExtract ? (
                    <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                  ) : (
                    <CloudDownload className="w-3.5 h-3.5 shrink-0" />
                  )}
                  <span>
                    {startingExtract
                      ? '提交解压中…'
                      : cooldownSecondsLeft > 0
                      ? `冷却中 (${cooldownSecondsLeft}s)`
                      : extractAllMode
                      ? '开始云端全量解压'
                      : '开始云端解压所选项'}
                  </span>
                </button>
              </div>
            </>
          )}

          {step === 3 && (
            <>
              <span className="text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                {taskState?.status === 'completed'
                  ? '原压缩包未受影响'
                  : taskState?.status === 'failed'
                  ? '可返回核对参数后重试'
                  : '关闭后仍在云端后台继续'}
              </span>
              <div className="flex items-center gap-2.5 ml-auto">
                {file && adoptedTaskMode && (taskState?.status === 'completed' || taskState?.status === 'failed') ? (
                  <button
                    type="button"
                    onClick={handleReturnToOriginalFile}
                    className="prism-btn-secondary min-h-[44px] sm:min-h-[38px] px-3.5 rounded-xl text-xs"
                  >
                    返回原压缩包重新解析
                  </button>
                ) : taskState?.status === 'failed' && file && !adoptedTaskMode ? (
                  <button
                    type="button"
                    onClick={() => setStep(2)}
                    className="prism-btn-secondary min-h-[44px] sm:min-h-[38px] px-3.5 rounded-xl text-xs"
                  >
                    返回目录预览
                  </button>
                ) : null}
                <button
                  type="button"
                  onClick={handleClose}
                  className="prism-btn-primary min-h-[44px] sm:min-h-[38px] min-w-[116px] px-4 rounded-xl text-xs"
                >
                  {taskState?.status === 'completed' ? '完成并关闭' : '后台运行并关闭'}
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </div>,
    document.body,
  )
}
