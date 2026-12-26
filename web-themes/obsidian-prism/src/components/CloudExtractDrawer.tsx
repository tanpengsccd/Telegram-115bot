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
  type CloudArchiveEntry,
  type CloudExtractConfigPayload,
  type CloudExtractTaskState,
  type CloudFileItem,
} from '@shared/api/client'
import { ThemedCheckbox } from '@shared/components/ThemedCheckbox'
import { OVERLAY_PRIORITY, useOverlayLayer } from '@shared/hooks/useOverlayLayer'
import {
  maskLink,
  maskPath,
  maskResourceName,
  maskText,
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
  const [startError, setStartError] = useState<{
    message: string
    conflict?: boolean
    cooldown?: boolean
    needsCookieSetup?: boolean
  } | null>(null)

  // Step 3: Live extraction progress
  const [taskState, setTaskState] = useState<CloudExtractTaskState | null>(null)
  const [extractedCount, setExtractedCount] = useState(0)
  const [totalCount, setTotalCount] = useState(0)
  const [progressError, setProgressError] = useState<string | null>(null)

  // Recursive setTimeout generation guards (prevent overlapping polls across reopen/close)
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

  const handleClose = useCallback(() => {
    stopPushPolling()
    stopProgressPolling()
    onClose()
  }, [onClose, stopPushPolling, stopProgressPolling])

  useOverlayLayer(open, handleClose, {
    priority: OVERLAY_PRIORITY.DRAWER,
    containerRef: drawerRef,
  })

  // Step 2 helper: load archive directory entries
  const loadEntries = useCallback(
    async (pickCode: string, targetSubPath: string, marker = '', append = false) => {
      const seq = ++entriesReqSeqRef.current
      if (append) setLoadingMoreEntries(true)
      else setEntriesLoading(true)
      setEntriesError(null)

      try {
        const res = await api.listCloudArchiveEntries({
          pick_code: pickCode,
          path: targetSubPath,
          next_marker: marker,
          page_count: 200,
        })
        if (seq !== entriesReqSeqRef.current) return
        setArchivePath(res.path || '')
        setNextMarker(res.next_marker || '')
        setHasMoreEntries(Boolean(res.has_more && res.next_marker))
        setEntries((prev) => {
          const nextList = append ? [...prev, ...res.entries] : res.entries
          if (!append) {
            // Default pre-select all items at this level for one-click extraction, while allowing fine-grained unchecking
            setSelectedNames(new Set(nextList.map((e) => e.name)))
          }
          return nextList
        })
      } catch (err: any) {
        if (seq !== entriesReqSeqRef.current) return
        setEntriesError(err?.message || '读取压缩包内目录失败')
      } finally {
        if (seq === entriesReqSeqRef.current) {
          setEntriesLoading(false)
          setLoadingMoreEntries(false)
        }
      }
    },
    [],
  )

  // Step 3 helper: recursive setTimeout progress poller (zero mutable deps so editing targetPath/parent state never resets drawer)
  const scheduleProgressPoll = useCallback((extractId: string, gen: number) => {
    progPollTimerRef.current = window.setTimeout(async () => {
      if (gen !== progPollGenRef.current) return
      try {
        const prog = await api.getCloudExtractProgress(extractId)
        if (gen !== progPollGenRef.current) return

        setExtractedCount(prog.extracted_count || 0)
        setTotalCount(prog.total_count || 0)
        setProgressError(null)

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
          scheduleProgressPoll(extractId, gen)
        } else if (prog.status === 'completed') {
          toast.success('115 云端在线解压已完成')
        } else if (prog.status === 'failed') {
          toast.error(prog.message || '云端在线解压失败')
        }
      } catch (err: any) {
        if (gen !== progPollGenRef.current) return
        const msg = err?.message || '查询云端解压进度失败'
        setProgressError(msg)
        // Retry gently after a longer backoff for transient network issues
        if (!(err instanceof ApiError && (err.status === 401 || err.status === 403 || err.status === 400))) {
          progPollTimerRef.current = window.setTimeout(() => {
            if (gen === progPollGenRef.current) {
              scheduleProgressPoll(extractId, gen)
            }
          }, 3000)
        }
      }
    }, 1800)
  }, [])

  // Cascade atomic reset ONLY when drawer opens/closes or switches to a different archive/task
  useEffect(() => {
    stopPushPolling()
    stopProgressPolling()
    entriesReqSeqRef.current += 1

    if (!open) return

    const curFile = fileRef.current
    const curActiveTask = initialActiveTaskRef.current
    const curDir = currentDirPathRef.current

    setSecret('')
    setShowSecret(false)
    setPushBusy(false)
    setPushPercent(0)
    setPushMessage('')
    setPushError(null)
    setArchivePath('')
    setEntries([])
    setEntriesLoading(false)
    setEntriesError(null)
    setNextMarker('')
    setHasMoreEntries(false)
    setLoadingMoreEntries(false)
    setSelectedNames(new Set())
    setStartingExtract(false)
    setStartError(null)
    setExtractedCount(0)
    setTotalCount(0)
    setProgressError(null)

    if (curActiveTask && !curFile) {
      setStep(3)
      taskStateRef.current = curActiveTask
      setTaskState(curActiveTask)
      setTargetPath(curActiveTask.target_path || '')
      if (curActiveTask.status === 'pending' || curActiveTask.status === 'running') {
        const gen = ++progPollGenRef.current
        scheduleProgressPoll(curActiveTask.extract_id, gen)
      }
      return
    }

    setStep(1)
    taskStateRef.current = null
    setTaskState(null)
    if (curFile) {
      setTargetPath(buildSameDirFolderPath(curDir, curFile.name))
    } else {
      setTargetPath('/下载/解压暂存')
    }
  }, [open, openSessionKey, stopPushPolling, stopProgressPolling, scheduleProgressPoll])

  useEffect(() => {
    return () => {
      stopPushPolling()
      stopProgressPolling()
    }
  }, [stopPushPolling, stopProgressPolling])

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

  // Step 1: Push archive to 115 cloud server & poll until ready
  const schedulePushPoll = useCallback(
    (pickCode: string, gen: number) => {
      pushPollTimerRef.current = window.setTimeout(async () => {
        if (gen !== pushPollGenRef.current) return
        try {
          const st = await api.getCloudExtractPushStatus(pickCode)
          if (gen !== pushPollGenRef.current) return

          setPushPercent(st.percent || 0)
          setPushMessage(st.message || '')

          if (st.ready || st.status === 'ready') {
            setPushBusy(false)
            setPushError(null)
            setStep(2)
            void loadEntries(pickCode, '', '', false)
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
          schedulePushPoll(pickCode, gen)
        } catch (err: any) {
          if (gen !== pushPollGenRef.current) return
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
      }, 1500)
    },
    [loadEntries],
  )

  const handlePushParse = async () => {
    if (!file || pushBusy) return
    stopPushPolling()
    setPushBusy(true)
    setPushError(null)
    setPushPercent(5)
    setPushMessage('正在向 115 云端发起压缩包目录解析…')

    try {
      const res = await api.pushCloudExtract({
        pick_code: file.pick_code,
        secret: secret.trim() || undefined,
        archive_name: file.name,
        size: file.size,
      })

      setPushPercent(res.percent || 0)
      setPushMessage(res.message || '')

      if (res.ready || res.status === 'ready') {
        setPushBusy(false)
        setStep(2)
        void loadEntries(file.pick_code, '', '', false)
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
      schedulePushPoll(file.pick_code, gen)
    } catch (err: any) {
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
  }

  // Step 2 selection helpers
  const toggleEntrySelect = (name: string) => {
    setSelectedNames((prev) => {
      const next = new Set(prev)
      if (next.has(name)) next.delete(name)
      else next.add(name)
      return next
    })
  }

  const allCurrentSelected = entries.length > 0 && entries.every((e) => selectedNames.has(e.name))

  const handleSelectAllCurrent = () => {
    setSelectedNames(new Set(entries.map((e) => e.name)))
  }

  const handleClearSelection = () => {
    setSelectedNames(new Set())
  }

  const selectedSummary = useMemo(() => {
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
  }, [entries, selectedNames])

  const handleDrillIntoDir = (entry: CloudArchiveEntry) => {
    if (!file || !entry.is_dir || entriesLoading) return
    void loadEntries(file.pick_code, entry.path, '', false)
  }

  const handleGoParentDir = () => {
    if (!file || !archivePath || entriesLoading) return
    const parts = archivePath.split('/').filter(Boolean)
    parts.pop()
    void loadEntries(file.pick_code, parts.join('/'), '', false)
  }

  // Step 2 -> Step 3: Execute Cloud Extract
  const handleStartExtract = async () => {
    if (!file || startingExtract) return
    if (selectedSummary.count === 0) {
      toast.error('请至少勾选 1 个需要解压的文件或目录')
      return
    }
    const cleanTarget = targetPath.trim()
    if (!cleanTarget || !cleanTarget.startsWith('/')) {
      setStartError({ message: '请输入以 / 开头的有效 115 网盘目标目录路径' })
      return
    }

    setStartingExtract(true)
    setStartError(null)

    try {
      const isFullArchiveRoot = !archivePath && allCurrentSelected && !hasMoreEntries
      const res = await api.startCloudExtract({
        pick_code: file.pick_code,
        to_path: cleanTarget,
        files: isFullArchiveRoot ? undefined : selectedSummary.filesList,
        dirs: isFullArchiveRoot ? undefined : selectedSummary.dirsList,
        dirname: archivePath || undefined,
        archive_name: file.name,
      })

      taskStateRef.current = res
      setTaskState(res)
      onTaskStateChangeRef.current?.(res)
      setStep(3)
      toast.success('已提交 115 云端在线解压任务')

      if (res.status === 'pending' || res.status === 'running') {
        const gen = ++progPollGenRef.current
        scheduleProgressPoll(res.extract_id, gen)
      }
    } catch (err: any) {
      const parsed = classifyApiError(err)
      if (parsed.status === 409 || parsed.code === 'extract_in_progress') {
        setStartError({
          message: parsed.message || '已有云端解压任务正在运行，115 云端不支持并发解压，请等待其完成后再试。',
          conflict: true,
        })
      } else if (parsed.status === 429 || parsed.code === 'extract_cooldown') {
        setStartError({
          message: parsed.message || '操作过于频繁，已触发最小请求冷却保护，请稍候再试。',
          cooldown: true,
        })
      } else {
        setStartError({
          message: parsed.message,
          needsCookieSetup: parsed.needsCookieSetup,
        })
      }
    } finally {
      setStartingExtract(false)
    }
  }

  const handleJumpToActiveConflictTask = async () => {
    try {
      const active = await api.getActiveCloudExtract(true)
      if (active.has_active && active.task) {
        taskStateRef.current = active.task
        setTaskState(active.task)
        onTaskStateChangeRef.current?.(active.task)
        setStartError(null)
        setStep(3)
        const gen = ++progPollGenRef.current
        scheduleProgressPoll(active.task.extract_id, gen)
      } else {
        setStartError(null)
        toast.info('前一个云端解压任务已完成，现在可以重新提交')
      }
    } catch (err: any) {
      toast.error(err?.message || '获取当前活跃任务失败')
    }
  }

  if (!open || typeof document === 'undefined') return null

  const activeArchiveName = file?.name || taskState?.archive_name || '压缩包'
  const activePickCode = file?.pick_code || taskState?.pick_code || ''
  const activeSizeText = file?.size_text || ''
  const cookieChannelNotReady =
    extractConfig !== null && (!extractConfig.enabled || !extractConfig.cookie?.configured)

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
                      : '尚未配置 115 Cookie 凭据'}
                  </div>
                  <p style={{ color: 'var(--text-primary)' }}>
                    请先前往「核心凭证」开启通道并粘贴或扫码获取 Cookie 后，再发起云端目录解析。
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
                    type={showSecret ? 'text' : 'password'}
                    autoComplete="new-password"
                    disabled={pushBusy}
                    value={secret}
                    onChange={(e) => setSecret(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !pushBusy) {
                        e.preventDefault()
                        void handlePushParse()
                      }
                    }}
                    placeholder="无密码请留空；加密压缩包请输入密码"
                    className="prism-input h-11 sm:h-10 pl-3.5 pr-12 sm:pr-11 text-base sm:text-sm"
                  />
                  <button
                    type="button"
                    onClick={() => setShowSecret((v) => !v)}
                    aria-label={showSecret ? '隐藏解压密码' : '显示解压密码'}
                    className="absolute right-0.5 sm:right-1.5 top-1/2 -translate-y-1/2 min-w-[44px] min-h-[44px] sm:min-w-[32px] sm:min-h-[32px] rounded-lg inline-flex items-center justify-center cursor-pointer"
                    style={{ color: 'var(--text-secondary)' }}
                  >
                    {showSecret ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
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
                      <span>{pushMessage || '正在云端解析压缩包结构…'}</span>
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
                        {privacyMode ? maskText(pushError.message) : pushError.message}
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
                  onClick={() => {
                    setStartError(null)
                    setStep(1)
                  }}
                  className="min-h-[44px] sm:min-h-[28px] px-2.5 rounded-lg text-xs font-medium inline-flex items-center justify-center underline-offset-2 hover:underline cursor-pointer shrink-0 transition-transform active:scale-[0.97]"
                  style={{
                    color: 'var(--accent)',
                    backgroundColor: 'var(--bg-surface)',
                    border: '1px solid var(--border-control)',
                  }}
                >
                  重新输入密码
                </button>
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
                      disabled={!archivePath || entriesLoading}
                      onClick={handleGoParentDir}
                      className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 sm:px-2.5 rounded-lg text-xs inline-flex items-center gap-1 disabled:opacity-40"
                    >
                      <ArrowUp className="w-3.5 h-3.5" />
                      <span>返回上级</span>
                    </button>
                    <button
                      type="button"
                      disabled={entries.length === 0 || allCurrentSelected || entriesLoading}
                      onClick={handleSelectAllCurrent}
                      className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 sm:px-2.5 rounded-lg text-xs disabled:opacity-40"
                    >
                      全选当前层
                    </button>
                    <button
                      type="button"
                      disabled={selectedNames.size === 0 || entriesLoading}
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
                        {privacyMode ? maskText(entriesError) : entriesError}
                      </p>
                      {file && (
                        <button
                          type="button"
                          onClick={() => void loadEntries(file.pick_code, archivePath, '', false)}
                          className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                        >
                          <RefreshCw className="w-3.5 h-3.5" />
                          重试加载目录
                        </button>
                      )}
                    </div>
                  ) : entries.length === 0 ? (
                    <div className="p-6 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
                      当前目录层暂无文件条目
                    </div>
                  ) : (
                    entries.map((entry) => {
                      const checked = selectedNames.has(entry.name)
                      const labelText = privacyMode ? maskResourceName(entry.name) : entry.name
                      return (
                        <div
                          key={entry.path}
                          className="min-h-[48px] px-3.5 py-2 flex items-center justify-between gap-3 prism-row-hover"
                          style={{
                            backgroundColor: checked ? 'var(--accent-soft)' : undefined,
                            borderColor: 'var(--border-subtle)',
                          }}
                        >
                          <div className="flex items-center gap-3 min-w-0 flex-1">
                            <ThemedCheckbox
                              checked={checked}
                              onChange={() => toggleEntrySelect(entry.name)}
                              ariaLabel={`选择 ${labelText}`}
                            />
                            {entry.is_dir ? (
                              <button
                                type="button"
                                onClick={() => handleDrillIntoDir(entry)}
                                className="flex items-center gap-2 min-w-0 flex-1 min-h-[44px] sm:min-h-[36px] text-left cursor-pointer group py-1"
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
                      disabled={loadingMoreEntries}
                      onClick={() => void loadEntries(file.pick_code, archivePath, nextMarker, true)}
                      className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] min-w-[120px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                    >
                      {loadingMoreEntries && (
                        <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin" />
                      )}
                      <span>{loadingMoreEntries ? '加载中…' : '加载更多条目'}</span>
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
                      disabled={privacyMode}
                      onClick={() => setTargetPath(sameDirPresetPath)}
                      className="min-h-[44px] sm:min-h-[32px] px-3 sm:px-2.5 rounded-lg text-xs font-medium cursor-pointer transition-[background-color,border-color,transform] duration-150 active:scale-[0.97] disabled:opacity-45"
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
                      disabled={privacyMode}
                      onClick={() => setTargetPath(tempPresetPath)}
                      className="min-h-[44px] sm:min-h-[32px] px-3 sm:px-2.5 rounded-lg text-xs font-mono cursor-pointer transition-[background-color,border-color,transform] duration-150 active:scale-[0.97] disabled:opacity-45"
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
                  disabled={privacyMode || startingExtract}
                  value={privacyMode ? maskPath(targetPath) : targetPath}
                  onChange={(e) => setTargetPath(e.target.value)}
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
                        {privacyMode ? maskText(startError.message) : startError.message}
                      </p>
                    </div>
                  </div>
                  <div className="pl-6 flex flex-wrap items-center gap-2">
                    {startError.conflict && (
                      <button
                        type="button"
                        onClick={() => void handleJumpToActiveConflictTask()}
                        className="prism-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs"
                      >
                        查看当前运行中任务进度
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
                      {privacyMode ? maskText(taskState.message) : taskState.message}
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
                  className="rounded-xl p-3.5 flex items-start gap-2.5 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    border: '1px solid var(--danger-border)',
                  }}
                >
                  <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
                  <div className="space-y-1 min-w-0">
                    <div className="font-semibold" style={{ color: 'var(--danger)' }}>
                      {taskState.status === 'failed' ? '云端解压未能完成' : '进度轮询暂遇异常'}
                    </div>
                    <p style={{ color: 'var(--text-primary)' }}>
                      {privacyMode
                        ? maskText(progressError || taskState.message)
                        : progressError || taskState.message}
                    </p>
                  </div>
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
                仅云端解析目录，不会写入文件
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
                  disabled={!file || pushBusy}
                  onClick={() => void handlePushParse()}
                  className="prism-btn-primary min-h-[44px] sm:min-h-[38px] min-w-[144px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                >
                  {pushBusy ? (
                    <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                  ) : (
                    <FolderArchive className="w-3.5 h-3.5 shrink-0" />
                  )}
                  <span>{pushBusy ? '云端解析中…' : '解析压缩包目录'}</span>
                </button>
              </div>
            </>
          )}

          {step === 2 && (
            <>
              <div className="text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                已勾选{' '}
                <strong style={{ color: 'var(--text-primary)' }}>
                  {selectedSummary.count} / {entries.length}
                </strong>{' '}
                项
                {selectedSummary.bytes > 0 ? ` · 约 ${formatBytesReadable(selectedSummary.bytes)}` : ''}
              </div>
              <div className="flex items-center gap-2.5 ml-auto">
                <button
                  type="button"
                  disabled={startingExtract}
                  onClick={() => {
                    setStartError(null)
                    setStep(1)
                  }}
                  className="prism-btn-secondary min-h-[44px] sm:min-h-[38px] px-3.5 rounded-xl text-xs disabled:opacity-45"
                >
                  返回重选
                </button>
                <button
                  type="button"
                  disabled={startingExtract || selectedSummary.count === 0 || entriesLoading}
                  onClick={() => void handleStartExtract()}
                  className="prism-btn-primary min-h-[44px] sm:min-h-[38px] min-w-[148px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                >
                  {startingExtract ? (
                    <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                  ) : (
                    <CloudDownload className="w-3.5 h-3.5 shrink-0" />
                  )}
                  <span>
                    {startingExtract ? '提交解压中…' : '开始云端解压所选项'}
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
                {taskState?.status === 'failed' && file && (
                  <button
                    type="button"
                    onClick={() => setStep(2)}
                    className="prism-btn-secondary min-h-[44px] sm:min-h-[38px] px-3.5 rounded-xl text-xs"
                  >
                    返回目录预览
                  </button>
                )}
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
