import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  AlertTriangle,
  ArrowUp,
  CheckCircle2,
  ChevronRight,
  Eye,
  EyeOff,
  FileArchive,
  FileText,
  Folder,
  Info,
  KeyRound,
  Loader2,
  Lock,
  RefreshCw,
  Settings,
  X,
} from 'lucide-react'
import { motion } from 'motion/react'
import { toast } from 'sonner'
import {
  ApiError,
  api,
  type CloudArchiveEntry,
  type CloudExtractProgressResponse,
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
  archive: CloudFileItem | null
  parentCloudPath: string
  cookieReady: boolean
  /** When provided without an archive (or matching an active task), resumes Step 3 live progress directly. */
  initialActiveTask?: CloudExtractTaskState | null
  onClose: () => void
  onOpenSettings: () => void
  onTaskStarted?: (task: CloudExtractTaskState) => void
  onTaskFinished?: (task: CloudExtractTaskState | null, completed: boolean) => void
  onInspectActiveTask?: () => void
}

function stripArchiveExtension(filename: string): string {
  const cleaned = filename.trim()
  const replaced = cleaned.replace(/\.(zip|rar|7z)$/i, '')
  return replaced || cleaned || '解压结果'
}

function buildSameDirFolderPath(parentCloudPath: string, archiveName: string): string {
  const stem = stripArchiveExtension(archiveName)
  const normParent = (parentCloudPath || '/').trim()
  if (!normParent || normParent === '/') {
    return `/${stem}`
  }
  const trimmedParent = normParent.replace(/\/+$/, '')
  return `${trimmedParent}/${stem}`
}

function formatBytesClient(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let val = bytes
  let idx = 0
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024
    idx += 1
  }
  if (idx === 0) return `${Math.round(val)} B`
  return `${val.toFixed(2)} ${units[idx]}`
}

function isCookieAuthFailure(err: unknown): boolean {
  if (err instanceof ApiError) {
    if (err.status === 401 || err.code === 'cookie_expired' || err.code === 'cookie_not_configured' || err.code === 'cloud_extract_disabled') {
      return true
    }
  }
  const msg = err instanceof Error ? err.message : String(err || '')
  return /cookie|过期|顶号|未启用|未配置/i.test(msg)
}

export function CloudExtractDrawer({
  open,
  archive,
  parentCloudPath,
  cookieReady,
  initialActiveTask = null,
  onClose,
  onOpenSettings,
  onTaskStarted,
  onTaskFinished,
  onInspectActiveTask,
}: CloudExtractDrawerProps) {
  const { privacyMode } = usePrivacyMode()
  const drawerRef = useRef<HTMLDivElement | null>(null)
  const passwordInputRef = useRef<HTMLInputElement | null>(null)

  const [step, setStep] = useState<DrawerStep>(1)

  // Step 1: password + push parse
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [pushing, setPushing] = useState(false)
  const [pushPercent, setPushPercent] = useState(0)
  const [pushStatusText, setPushStatusText] = useState('')
  const [step1Error, setStep1Error] = useState<string | null>(null)
  const [step1CookieIssue, setStep1CookieIssue] = useState(false)

  // Step 2: inner archive tree + destination path
  const [innerPath, setInnerPath] = useState('')
  const [entries, setEntries] = useState<CloudArchiveEntry[]>([])
  const [entriesLoading, setEntriesLoading] = useState(false)
  const [entriesLoadingMore, setEntriesLoadingMore] = useState(false)
  const [entriesError, setEntriesError] = useState<string | null>(null)
  const [nextMarker, setNextMarker] = useState('')
  const [hasMoreEntries, setHasMoreEntries] = useState(false)
  const [selectedNames, setSelectedNames] = useState<Set<string>>(new Set())
  const [targetPath, setTargetPath] = useState('')
  const [startingExtract, setStartingExtract] = useState(false)
  const [step2Error, setStep2Error] = useState<string | null>(null)
  const [step2Conflict, setStep2Conflict] = useState(false)
  const [step2CookieIssue, setStep2CookieIssue] = useState(false)

  // Step 3: live extraction progress
  const [activeTask, setActiveTask] = useState<CloudExtractTaskState | null>(null)
  const [progress, setProgress] = useState<CloudExtractProgressResponse | null>(null)
  const [step3Error, setStep3Error] = useState<string | null>(null)

  // Monotonic poll generation & request sequence guards (prevents stacked timers / stale responses)
  const pollGenRef = useRef(0)
  const pollTimerRef = useRef<number | null>(null)
  const entriesSeqRef = useRef(0)

  // Stable refs for callbacks & open-context props so parent re-renders never reset active drawer state
  const onTaskFinishedRef = useRef(onTaskFinished)
  onTaskFinishedRef.current = onTaskFinished
  const archiveRef = useRef(archive)
  archiveRef.current = archive
  const initialActiveTaskRef = useRef(initialActiveTask)
  initialActiveTaskRef.current = initialActiveTask
  const parentCloudPathRef = useRef(parentCloudPath)
  parentCloudPathRef.current = parentCloudPath

  const stopPolling = useCallback(() => {
    pollGenRef.current += 1
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current)
      pollTimerRef.current = null
    }
  }, [])

  const handleClose = useCallback(() => {
    stopPolling()
    onClose()
  }, [stopPolling, onClose])

  useOverlayLayer(open, handleClose, {
    priority: OVERLAY_PRIORITY.DRAWER,
    containerRef: drawerRef,
  })

  useEffect(() => {
    return () => stopPolling()
  }, [stopPolling])

  useEffect(() => {
    if (privacyMode) {
      setShowPassword(false)
    }
  }, [privacyMode])

  const loadArchiveEntries = useCallback(
    async (pickCode: string, path: string, appendMarker = '') => {
      const seq = ++entriesSeqRef.current
      if (appendMarker) {
        setEntriesLoadingMore(true)
      } else {
        setEntriesLoading(true)
        setEntriesError(null)
        setStep2Error(null)
        setStep2Conflict(false)
        setStep2CookieIssue(false)
      }

      try {
        const res = await api.listCloudArchiveEntries({
          pick_code: pickCode,
          path,
          next_marker: appendMarker || undefined,
          page_count: 200,
        })
        if (seq !== entriesSeqRef.current) return

        const incoming = res.entries || []
        if (appendMarker) {
          setEntries((prev) => {
            const seen = new Set(prev.map((e) => e.name))
            const merged = [...prev]
            for (const item of incoming) {
              if (!seen.has(item.name)) merged.push(item)
            }
            return merged
          })
          setSelectedNames((prev) => {
            const next = new Set(prev)
            for (const item of incoming) next.add(item.name)
            return next
          })
        } else {
          setInnerPath(res.path || '')
          setEntries(incoming)
          // Pre-select all entries in current layer for 1-click full extract + easy unchecking
          setSelectedNames(new Set(incoming.map((e) => e.name)))
        }
        setNextMarker(res.next_marker || '')
        setHasMoreEntries(Boolean(res.has_more && res.next_marker))
      } catch (err: any) {
        if (seq !== entriesSeqRef.current) return
        const msg = err?.message || '获取压缩包目录清单失败'
        setEntriesError(msg)
        setStep2CookieIssue(isCookieAuthFailure(err))
      } finally {
        if (seq === entriesSeqRef.current) {
          setEntriesLoading(false)
          setEntriesLoadingMore(false)
        }
      }
    },
    [],
  )

  const startExtractProgressPolling = useCallback(
    (extractId: string) => {
      stopPolling()
      const gen = pollGenRef.current

      const tick = async () => {
        if (gen !== pollGenRef.current) return
        try {
          const res = await api.getCloudExtractProgress(extractId)
          if (gen !== pollGenRef.current) return
          setProgress(res)
          setStep3Error(null)
          if (res.active) {
            setActiveTask(res.active)
          }

          if (res.status === 'completed') {
            toast.success('115 云端在线解压已完成（原压缩包完整保留）')
            onTaskFinishedRef.current?.(res.active || null, true)
            return
          }
          if (res.status === 'failed') {
            setStep3Error(res.message || '云端解压执行失败')
            onTaskFinishedRef.current?.(res.active || null, false)
            return
          }

          pollTimerRef.current = window.setTimeout(() => {
            void tick()
          }, 2000)
        } catch (err: any) {
          if (gen !== pollGenRef.current) return
          setStep3Error(err?.message || '查询云端解压进度失败，请稍后重试')
        }
      }

      pollTimerRef.current = window.setTimeout(() => {
        void tick()
      }, 1500)
    },
    [stopPolling],
  )

  const startExtractProgressPollingRef = useRef(startExtractProgressPolling)
  startExtractProgressPollingRef.current = startExtractProgressPolling

  // Atomic Cascade State Reset whenever drawer opens or target archive/active task changes
  const openKey = open
    ? initialActiveTask && !archive
      ? `active:${initialActiveTask.extract_id}`
      : archive
      ? `archive:${archive.pick_code}`
      : ''
    : ''

  useEffect(() => {
    stopPolling()
    entriesSeqRef.current += 1
    if (!open || !openKey) return

    const curArchive = archiveRef.current
    const curInitialTask = initialActiveTaskRef.current
    const curParentPath = parentCloudPathRef.current

    setPassword('')
    setShowPassword(false)
    setPushing(false)
    setPushPercent(0)
    setPushStatusText('')
    setStep1Error(null)
    setStep1CookieIssue(false)

    setInnerPath('')
    setEntries([])
    setEntriesLoading(false)
    setEntriesLoadingMore(false)
    setEntriesError(null)
    setNextMarker('')
    setHasMoreEntries(false)
    setSelectedNames(new Set())
    setStartingExtract(false)
    setStep2Error(null)
    setStep2Conflict(false)
    setStep2CookieIssue(false)
    setStep3Error(null)

    if (curInitialTask && !curArchive) {
      setStep(3)
      setActiveTask(curInitialTask)
      setProgress({
        ok: curInitialTask.status !== 'failed',
        extract_id: curInitialTask.extract_id,
        status: curInitialTask.status,
        percent: curInitialTask.percent,
        extracted_count: 0,
        total_count: 0,
        message: curInitialTask.message,
        active: curInitialTask,
      })
      if (curInitialTask.status === 'pending' || curInitialTask.status === 'running') {
        startExtractProgressPollingRef.current(curInitialTask.extract_id)
      }
      return
    }

    if (curArchive) {
      setStep(1)
      setActiveTask(null)
      setProgress(null)
      setTargetPath(buildSameDirFolderPath(curParentPath, curArchive.name))
    }
  }, [open, openKey, stopPolling])

  const startPushStatusPolling = useCallback(
    (pickCode: string) => {
      stopPolling()
      const gen = pollGenRef.current

      const tick = async () => {
        if (gen !== pollGenRef.current) return
        try {
          const res = await api.getCloudExtractPushStatus(pickCode)
          if (gen !== pollGenRef.current) return
          setPushPercent(res.percent ?? 0)
          setPushStatusText(res.message || '正在云端解析压缩包目录结构…')

          if (res.ready || res.status === 'ready') {
            setPushing(false)
            setPushPercent(100)
            setStep(2)
            void loadArchiveEntries(pickCode, '')
            return
          }

          if (res.need_secret || res.status === 'need_password') {
            setPushing(false)
            setStep1Error(res.message || '该压缩包已加密或密码错误，请输入正确的解压密码')
            setStep1CookieIssue(false)
            window.requestAnimationFrame(() => passwordInputRef.current?.focus())
            return
          }

          if (res.status === 'failed') {
            setPushing(false)
            setStep1Error(res.message || '压缩包损坏或不受 115 云端解压支持')
            setStep1CookieIssue(false)
            return
          }

          pollTimerRef.current = window.setTimeout(() => {
            void tick()
          }, 1500)
        } catch (err: any) {
          if (gen !== pollGenRef.current) return
          setPushing(false)
          setStep1Error(err?.message || '查询云端解析进度失败')
          setStep1CookieIssue(isCookieAuthFailure(err))
        }
      }

      pollTimerRef.current = window.setTimeout(() => {
        void tick()
      }, 1500)
    },
    [stopPolling, loadArchiveEntries],
  )

  const handleStartParse = async (e?: React.FormEvent) => {
    e?.preventDefault()
    if (!archive || pushing || !cookieReady) return

    stopPolling()
    setPushing(true)
    setStep1Error(null)
    setStep1CookieIssue(false)
    setPushPercent(12)
    setPushStatusText('正在请求 115 云端解析压缩包结构…')

    try {
      const res = await api.pushCloudExtract({
        pick_code: archive.pick_code,
        secret: password.trim() || undefined,
        archive_name: archive.name,
        size: archive.size,
      })

      setPushPercent(res.percent ?? 0)
      setPushStatusText(res.message || '正在云端解析压缩包目录结构…')

      if (res.ready || res.status === 'ready') {
        setPushing(false)
        setPushPercent(100)
        setStep(2)
        void loadArchiveEntries(archive.pick_code, '')
        return
      }

      if (res.need_secret || res.status === 'need_password') {
        setPushing(false)
        setStep1Error(res.message || '该压缩包已加密或密码错误，请输入正确的解压密码')
        window.requestAnimationFrame(() => passwordInputRef.current?.focus())
        return
      }

      if (res.status === 'failed') {
        setPushing(false)
        setStep1Error(res.message || '压缩包损坏或不受 115 云端解压支持')
        return
      }

      startPushStatusPolling(archive.pick_code)
    } catch (err: any) {
      setPushing(false)
      const msg = err?.message || '发起云端解析失败'
      setStep1Error(msg)
      setStep1CookieIssue(isCookieAuthFailure(err))
      if (err instanceof ApiError && err.code === 'wrong_password') {
        window.requestAnimationFrame(() => passwordInputRef.current?.focus())
      }
    }
  }

  const toggleEntrySelection = (name: string, nextChecked: boolean) => {
    setSelectedNames((prev) => {
      const next = new Set(prev)
      if (nextChecked) next.add(name)
      else next.delete(name)
      return next
    })
  }

  const selectAllCurrentLayer = () => {
    setSelectedNames(new Set(entries.map((e) => e.name)))
  }

  const clearSelectionCurrentLayer = () => {
    setSelectedNames(new Set())
  }

  const goUpInnerDirectory = () => {
    if (!archive || !innerPath || entriesLoading) return
    const parts = innerPath.split('/').filter(Boolean)
    parts.pop()
    void loadArchiveEntries(archive.pick_code, parts.join('/'))
  }

  const selectedStats = useMemo(() => {
    let count = 0
    let bytes = 0
    for (const entry of entries) {
      if (selectedNames.has(entry.name)) {
        count += 1
        if (!entry.is_dir && entry.size > 0) {
          bytes += entry.size
        }
      }
    }
    return { count, bytes }
  }, [entries, selectedNames])

  const handleStartExtract = async () => {
    if (!archive || startingExtract) return
    const cleanTarget = targetPath.trim()
    if (!cleanTarget) {
      setStep2Error('请填写有效的 115 网盘解压目标路径（如 /下载/解压暂存）')
      return
    }
    if (entries.length > 0 && selectedStats.count === 0) {
      setStep2Error('请至少勾选 1 个文件或文件夹后再开始云端解压')
      return
    }

    const chosenFiles: string[] = []
    const chosenDirs: string[] = []
    for (const entry of entries) {
      if (!selectedNames.has(entry.name)) continue
      if (entry.is_dir) chosenDirs.push(entry.name)
      else chosenFiles.push(entry.name)
    }

    setStartingExtract(true)
    setStep2Error(null)
    setStep2Conflict(false)
    setStep2CookieIssue(false)

    try {
      const started = await api.startCloudExtract({
        pick_code: archive.pick_code,
        to_path: cleanTarget,
        files: chosenFiles,
        dirs: chosenDirs,
        dirname: innerPath || undefined,
        archive_name: archive.name,
      })

      setActiveTask(started)
      setProgress({
        ok: true,
        extract_id: started.extract_id,
        status: started.status,
        percent: started.percent ?? 0,
        extracted_count: 0,
        total_count: chosenFiles.length + chosenDirs.length,
        message: started.message || '已提交云端解压任务，正在解压…',
        active: started,
      })
      setStep(3)
      onTaskStarted?.(started)
      toast.success('已提交 115 云端在线解压任务')
      startExtractProgressPolling(started.extract_id)
    } catch (err: any) {
      if (err instanceof ApiError && err.status === 409) {
        setStep2Conflict(true)
        setStep2Error(
          err.message ||
            '已有其他云端解压任务正在运行（全局单任务互斥锁），115 不支持并发解压，请等待当前任务完成。',
        )
      } else if (err instanceof ApiError && err.status === 429) {
        setStep2Error(
          err.message || '触发最小冷却间隔保护，请等待冷却结束后再提交解压任务。',
        )
      } else {
        setStep2Error(err?.message || '提交云端解压任务失败')
        setStep2CookieIssue(isCookieAuthFailure(err))
      }
    } finally {
      setStartingExtract(false)
    }
  }

  if (!open || typeof document === 'undefined') return null

  const headerName = archive?.name || activeTask?.archive_name || '压缩包'
  const headerPickCode = archive?.pick_code || activeTask?.pick_code || ''
  const displayHeaderName = privacyMode ? maskResourceName(headerName) : headerName
  const displayPickCode = headerPickCode
    ? privacyMode
      ? maskLink(headerPickCode)
      : headerPickCode
    : '—'
  const sameDirPreset = archive ? buildSameDirFolderPath(parentCloudPath, archive.name) : ''

  const currentPercent = Math.max(
    0,
    Math.min(100, Math.round(progress?.percent ?? activeTask?.percent ?? 0)),
  )
  const currentStatus = progress?.status || activeTask?.status || 'running'
  const isExtractCompleted = currentStatus === 'completed'
  const isExtractFailed = currentStatus === 'failed'
  const isExtractRunning = !isExtractCompleted && !isExtractFailed
  const displayTargetPath = activeTask?.target_path || targetPath || '/'

  const stepsMeta: Array<{ id: DrawerStep; full: string; short: string }> = [
    { id: 1, full: '1. 密码与云解析', short: '1. 解析' },
    { id: 2, full: '2. 预览与勾选', short: '2. 预览' },
    { id: 3, full: '3. 实时解压进度', short: '3. 解压' },
  ]

  const isDesktopViewport =
    typeof window !== 'undefined' &&
    Boolean(window.matchMedia?.('(min-width: 640px)').matches)

  return createPortal(
    <div
      ref={drawerRef}
      tabIndex={-1}
      className="fixed inset-0 z-[65] flex justify-end items-end sm:items-stretch"
      style={{
        backgroundColor: 'rgba(6, 12, 10, 0.56)',
        backdropFilter: 'blur(4px)',
        WebkitBackdropFilter: 'blur(4px)',
      }}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) handleClose()
      }}
      role="dialog"
      aria-modal="true"
      aria-label={`在线解压预览：${displayHeaderName}`}
    >
      <motion.div
        initial={isDesktopViewport ? { opacity: 0, x: 24 } : { opacity: 0, y: 28 }}
        animate={{ opacity: 1, x: 0, y: 0 }}
        transition={{ duration: 0.22, ease: [0.32, 0.72, 0, 1] }}
        className="em-drawer-sheet w-full sm:w-[580px] sm:max-w-[580px] rounded-t-[20px] sm:rounded-none flex flex-col overflow-hidden"
        style={{
          backgroundColor: 'var(--bg-elevated)',
          borderLeft: '1px solid var(--border-strong)',
          borderTop: '1px solid var(--border-strong)',
          boxShadow: 'var(--elevated-shadow)',
        }}
      >
        {/* Mobile Drag Handle Bar (< 640px) */}
        <div className="sm:hidden pt-2.5 pb-1 flex justify-center shrink-0" style={{ backgroundColor: 'var(--bg-surface)' }}>
          <span
            className="w-10 h-1 rounded-full"
            style={{ backgroundColor: 'var(--border-control)' }}
            aria-hidden="true"
          />
        </div>

        {/* Sticky Drawer Header + 3-Step Stepper */}
        <div
          className="px-4 sm:px-5 pt-2.5 sm:pt-4 pb-3.5 space-y-3 shrink-0"
          style={{
            backgroundColor: 'var(--bg-surface)',
            borderBottom: '1px solid var(--border-subtle)',
          }}
        >
          <div className="flex items-start justify-between gap-3">
            <div className="flex items-start gap-2.5 min-w-0">
              <div
                className="w-9 h-9 rounded-xl flex items-center justify-center shrink-0 mt-0.5"
                style={{
                  backgroundColor: 'var(--info-soft)',
                  color: 'var(--info)',
                  border: '1px solid var(--info-border)',
                }}
              >
                <FileArchive className="w-4 h-4" />
              </div>
              <div className="min-w-0">
                <h2
                  className="text-sm sm:text-[15px] font-semibold leading-snug truncate"
                  style={{ color: 'var(--text-primary)' }}
                  title={displayHeaderName}
                >
                  在线解压预览：{displayHeaderName}
                </h2>
                <div
                  className="text-xs font-mono tabular-nums mt-0.5 truncate"
                  style={{ color: 'var(--text-muted)' }}
                >
                  提取码: {displayPickCode}
                  {archive?.size_text ? ` · ${archive.size_text}` : ''}
                </div>
              </div>
            </div>

            <button
              type="button"
              onClick={handleClose}
              aria-label="关闭在线解压抽屉"
              className="em-btn-ghost min-w-[44px] min-h-[44px] sm:min-w-[40px] sm:min-h-[40px] rounded-xl inline-flex items-center justify-center shrink-0"
            >
              <X className="w-4 h-4" />
            </button>
          </div>

          {/* 3-Step Horizontal Stepper */}
          <ol className="grid grid-cols-3 gap-2" aria-label="云端在线解压步骤">
            {stepsMeta.map((item) => {
              const done = step > item.id || (item.id === 3 && isExtractCompleted)
              const active = step === item.id && !(item.id === 3 && isExtractCompleted)
              return (
                <li
                  key={item.id}
                  aria-current={active ? 'step' : undefined}
                  className="h-8 px-2.5 rounded-lg text-xs font-medium flex items-center justify-center gap-1.5 whitespace-nowrap"
                  style={
                    done
                      ? {
                          backgroundColor: 'var(--success-soft)',
                          color: 'var(--success)',
                          border: '1px solid var(--success-border)',
                        }
                      : active
                      ? {
                          backgroundColor: 'var(--accent-soft)',
                          color: 'var(--accent-ink)',
                          border: '1px solid var(--accent-border)',
                        }
                      : {
                          backgroundColor: 'var(--bg-subtle)',
                          color: 'var(--text-muted)',
                          border: '1px solid var(--border-subtle)',
                        }
                  }
                >
                  {done && <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />}
                  <span className="sm:hidden">{item.short}</span>
                  <span className="hidden sm:inline">{item.full}</span>
                </li>
              )
            })}
          </ol>
        </div>

        {/* Scrollable Drawer Body */}
        <div className="flex-1 overflow-y-auto px-4 sm:px-5 py-4 space-y-4">
          {/* STEP 1: Password & Cloud Structure Parse */}
          {step === 1 && (
            <form id="em-cloud-extract-step1-form" onSubmit={handleStartParse} className="space-y-4">
              {!cookieReady && (
                <div
                  role="alert"
                  className="rounded-xl px-3.5 py-3 space-y-2.5 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    border: '1px solid var(--danger-border)',
                    color: 'var(--danger)',
                  }}
                >
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                    <div className="space-y-0.5">
                      <div className="font-semibold">115 Cookie 通道尚未就绪</div>
                      <div style={{ color: 'var(--text-primary)' }}>
                        请先在「系统设置 / 核心凭证」开启 115 云端在线解压并保存或扫码获取 Cookie，再发起云端解析与解压。
                      </div>
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => {
                      handleClose()
                      onOpenSettings()
                    }}
                    className="em-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                  >
                    <Settings className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                    <span>前往配置 Cookie 通道</span>
                  </button>
                </div>
              )}

              {/* Zero-write info notice */}
              <div
                className="rounded-xl px-3.5 py-3 flex items-start gap-2.5 text-xs leading-relaxed"
                style={{
                  backgroundColor: 'var(--info-soft)',
                  border: '1px solid var(--info-border)',
                  color: 'var(--info)',
                }}
              >
                <Info className="w-4 h-4 shrink-0 mt-0.5" />
                <span style={{ color: 'var(--text-primary)' }}>
                  本步骤仅调用 115 云端预检解析压缩包内目录结构，<strong>不会向网盘写入任何文件</strong>；解析完成后可逐层浏览并勾选需要解压的文件或目录。
                </span>
              </div>

              {/* Optional Password Input (16px on mobile to prevent iOS Safari zoom) */}
              <div className="space-y-1.5">
                <label
                  htmlFor="em-extract-password"
                  className="flex items-center gap-1.5 text-xs font-medium"
                  style={{ color: 'var(--text-primary)' }}
                >
                  <KeyRound className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                  解压密码（可选，无密码直接留空）
                </label>
                <div className="relative">
                  <input
                    ref={passwordInputRef}
                    id="em-extract-password"
                    type={showPassword && !privacyMode ? 'text' : 'password'}
                    value={password}
                    disabled={pushing || !cookieReady}
                    onChange={(e) => setPassword(e.target.value)}
                    placeholder="若压缩包已加密，请输入解压密码…"
                    autoComplete="new-password"
                    className="em-input min-h-[44px] sm:min-h-[40px] px-3 pr-12 sm:pr-11 text-base sm:text-sm"
                  />
                  <button
                    type="button"
                    disabled={privacyMode || pushing}
                    onClick={() => setShowPassword((v) => !v)}
                    aria-label={showPassword ? '隐藏解压密码' : '显示解压密码'}
                    title={privacyMode ? '隐私模式下禁止明文显示密码' : showPassword ? '隐藏密码' : '显示密码'}
                    className="em-btn-ghost absolute right-0 sm:right-1 top-1/2 -translate-y-1/2 min-w-[44px] min-h-[44px] sm:min-w-[36px] sm:min-h-[36px] rounded-lg inline-flex items-center justify-center disabled:opacity-45"
                  >
                    {showPassword && !privacyMode ? (
                      <EyeOff className="w-4 h-4" />
                    ) : (
                      <Eye className="w-4 h-4" />
                    )}
                  </button>
                </div>
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  密码仅随单次解析请求临时透传给 115，绝不写入本地磁盘、数据库或日志。
                </p>
              </div>

              {/* Parse Progress Strip */}
              {pushing && (
                <div
                  className="rounded-xl p-3.5 space-y-2.5"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-strong)',
                  }}
                  aria-busy="true"
                >
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="inline-flex items-center gap-2 font-medium" style={{ color: 'var(--text-primary)' }}>
                      <Loader2
                        data-loading-spinner="true"
                        className="w-4 h-4 animate-spin shrink-0"
                        style={{ color: 'var(--accent)' }}
                      />
                      <span>{pushStatusText || '正在云端解析压缩包结构…'}</span>
                    </span>
                    <span className="font-mono font-semibold tabular-nums" style={{ color: 'var(--accent-ink)' }}>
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

              {/* Step 1 Error Banner (Wrong Password / Cookie Expired / Corrupted) */}
              {step1Error && (
                <div
                  role="alert"
                  className="rounded-xl px-3.5 py-3 space-y-2 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    border: '1px solid var(--danger-border)',
                    color: 'var(--danger)',
                  }}
                >
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>{privacyMode ? maskText(step1Error) : step1Error}</span>
                  </div>
                  {step1CookieIssue && (
                    <button
                      type="button"
                      onClick={() => {
                        handleClose()
                        onOpenSettings()
                      }}
                      className="em-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                    >
                      <Settings className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                      <span>前往更新 115 Cookie</span>
                    </button>
                  )}
                </div>
              )}
            </form>
          )}

          {/* STEP 2: Archive Inner Directory Tree + Destination Path */}
          {step === 2 && (
            <div className="space-y-4">
              {/* Parse ready confirmation strip */}
              <div
                className="rounded-xl px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs"
                style={{
                  backgroundColor: 'var(--success-soft)',
                  border: '1px solid var(--success-border)',
                  color: 'var(--success)',
                }}
              >
                <span className="inline-flex items-center gap-1.5 font-medium">
                  <CheckCircle2 className="w-4 h-4 shrink-0" />
                  <span>云端目录结构解析完成（尚未写入任何文件）</span>
                </span>
                <button
                  type="button"
                  onClick={() => {
                    setStep(1)
                    setStep1Error(null)
                  }}
                  className="min-h-[44px] sm:min-h-[28px] px-2 -my-1.5 sm:my-0 inline-flex items-center font-medium underline underline-offset-2 shrink-0"
                >
                  重新输入密码
                </button>
              </div>

              {/* Inner Directory Tree Shell */}
              <div
                className="rounded-xl overflow-hidden"
                style={{
                  backgroundColor: 'var(--bg-surface)',
                  border: '1px solid var(--border-strong)',
                }}
              >
                {/* Tree Sub-toolbar */}
                <div
                  className="px-3 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    borderBottom: '1px solid var(--border-subtle)',
                  }}
                >
                  <div
                    className="font-mono truncate min-w-0 flex-1"
                    style={{ color: 'var(--text-primary)' }}
                    title={`/${innerPath}`}
                  >
                    包内目录：{privacyMode && innerPath ? maskPath(`/${innerPath}`) : `/${innerPath}`}
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      disabled={!innerPath || entriesLoading}
                      onClick={goUpInnerDirectory}
                      className="em-btn-secondary min-h-[44px] sm:min-h-[28px] px-3 sm:px-2.5 rounded-lg text-xs inline-flex items-center gap-1 disabled:opacity-45"
                    >
                      <ArrowUp className="w-3.5 h-3.5 shrink-0" />
                      <span>返回上级</span>
                    </button>
                    <button
                      type="button"
                      disabled={entries.length === 0 || entriesLoading}
                      onClick={selectAllCurrentLayer}
                      className="em-btn-secondary min-h-[44px] sm:min-h-[28px] px-3 sm:px-2.5 rounded-lg text-xs disabled:opacity-45"
                    >
                      全选当前层
                    </button>
                    <button
                      type="button"
                      disabled={selectedNames.size === 0 || entriesLoading}
                      onClick={clearSelectionCurrentLayer}
                      className="em-btn-ghost min-h-[44px] sm:min-h-[28px] px-3 sm:px-2 rounded-lg text-xs disabled:opacity-45"
                    >
                      取消全选
                    </button>
                  </div>
                </div>

                {/* Entries Body */}
                {entriesLoading ? (
                  <div className="p-3.5 space-y-2" aria-busy="true">
                    {[1, 2, 3, 4].map((n) => (
                      <div
                        key={n}
                        className="h-10 rounded-lg animate-pulse"
                        style={{ backgroundColor: 'var(--bg-subtle)' }}
                      />
                    ))}
                  </div>
                ) : entriesError ? (
                  <div role="alert" className="p-5 text-center space-y-2.5 text-xs">
                    <div className="font-medium" style={{ color: 'var(--danger)' }}>
                      {privacyMode ? maskText(entriesError) : entriesError}
                    </div>
                    <button
                      type="button"
                      onClick={() => archive && void loadArchiveEntries(archive.pick_code, innerPath)}
                      className="em-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                    >
                      <RefreshCw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                      <span>重新加载目录</span>
                    </button>
                  </div>
                ) : entries.length === 0 ? (
                  <div className="p-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
                    当前包内目录为空
                  </div>
                ) : (
                  <div className="max-h-[260px] overflow-y-auto divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
                    {entries.map((entry) => {
                      const checked = selectedNames.has(entry.name)
                      const displayEntryName = privacyMode
                        ? maskResourceName(entry.name)
                        : entry.name
                      return (
                        <div
                          key={entry.path || entry.name}
                          className={`em-row ${checked ? 'em-row-selected' : ''} px-3 py-1 sm:py-2 min-h-[48px] sm:min-h-[44px] flex items-center justify-between gap-2.5 text-xs`}
                          style={{ borderColor: 'var(--border-subtle)' }}
                        >
                          <div className="flex items-center gap-2.5 min-w-0 flex-1">
                            <ThemedCheckbox
                              checked={checked}
                              onChange={(next) => toggleEntrySelection(entry.name, next)}
                              ariaLabel={`勾选 ${displayEntryName}`}
                            />
                            {entry.is_dir ? (
                              <button
                                type="button"
                                onClick={() =>
                                  archive && void loadArchiveEntries(archive.pick_code, entry.path)
                                }
                                className="flex items-center gap-2 min-w-0 flex-1 min-h-[44px] sm:min-h-[32px] text-left rounded-md py-1 hover:underline"
                                style={{ color: 'var(--text-primary)' }}
                                title={`进入目录 ${displayEntryName}`}
                              >
                                <Folder
                                  className="w-4 h-4 shrink-0"
                                  style={{ color: 'var(--accent)' }}
                                />
                                <span className="font-medium truncate">{displayEntryName}/</span>
                              </button>
                            ) : (
                              <div className="flex items-center gap-2 min-w-0 flex-1 py-2 sm:py-0">
                                <FileText
                                  className="w-4 h-4 shrink-0"
                                  style={{ color: 'var(--text-muted)' }}
                                />
                                <span
                                  className="truncate"
                                  style={{ color: 'var(--text-primary)' }}
                                  title={displayEntryName}
                                >
                                  {displayEntryName}
                                </span>
                              </div>
                            )}
                          </div>

                          <div className="flex items-center gap-2 shrink-0">
                            {entry.is_dir ? (
                              <button
                                type="button"
                                onClick={() =>
                                  archive && void loadArchiveEntries(archive.pick_code, entry.path)
                                }
                                className="em-btn-ghost min-h-[44px] sm:min-h-[28px] px-2.5 sm:px-2 rounded-md text-xs inline-flex items-center gap-0.5"
                                aria-label={`查看目录 ${displayEntryName}`}
                              >
                                <span>进入</span>
                                <ChevronRight className="w-3.5 h-3.5" />
                              </button>
                            ) : (
                              <span
                                className="font-mono tabular-nums text-right min-w-[68px]"
                                style={{ color: 'var(--text-secondary)' }}
                              >
                                {entry.size_text}
                              </span>
                            )}
                          </div>
                        </div>
                      )
                    })}

                    {hasMoreEntries && (
                      <div className="p-2.5 text-center" style={{ backgroundColor: 'var(--bg-subtle)' }}>
                        <button
                          type="button"
                          disabled={entriesLoadingMore}
                          onClick={() =>
                            archive &&
                            void loadArchiveEntries(archive.pick_code, innerPath, nextMarker)
                          }
                          className="em-btn-secondary min-h-[44px] sm:min-h-[32px] px-3.5 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-50"
                        >
                          {entriesLoadingMore && (
                            <Loader2
                              data-loading-spinner="true"
                              className="w-3.5 h-3.5 animate-spin shrink-0"
                            />
                          )}
                          <span>{entriesLoadingMore ? '加载中…' : '加载更多条目'}</span>
                        </button>
                      </div>
                    )}
                  </div>
                )}
              </div>

              {/* Target Destination Directory */}
              <div className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label
                    htmlFor="em-extract-target-path"
                    className="text-xs font-semibold"
                    style={{ color: 'var(--text-primary)' }}
                  >
                    解压目标目录（115 网盘内）
                  </label>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {sameDirPreset && (
                      <button
                        type="button"
                        onClick={() => setTargetPath(sameDirPreset)}
                        className="min-h-[44px] sm:min-h-[28px] px-3 sm:px-2.5 rounded-lg text-xs font-medium transition-[background-color,border-color,transform] active:scale-[0.97]"
                        style={{
                          backgroundColor:
                            targetPath === sameDirPreset ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                          color:
                            targetPath === sameDirPreset ? 'var(--accent-ink)' : 'var(--text-secondary)',
                          border: `1px solid ${
                            targetPath === sameDirPreset ? 'var(--accent)' : 'var(--border-control)'
                          }`,
                        }}
                      >
                        同目录建同名文件夹
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => setTargetPath('/下载/解压暂存')}
                      className="min-h-[44px] sm:min-h-[28px] px-3 sm:px-2.5 rounded-lg text-xs font-mono transition-[background-color,border-color,transform] active:scale-[0.97]"
                      style={{
                        backgroundColor:
                          targetPath === '/下载/解压暂存' ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                        color:
                          targetPath === '/下载/解压暂存'
                            ? 'var(--accent-ink)'
                            : 'var(--text-secondary)',
                        border: `1px solid ${
                          targetPath === '/下载/解压暂存'
                            ? 'var(--accent)'
                            : 'var(--border-control)'
                        }`,
                      }}
                    >
                      /下载/解压暂存
                    </button>
                  </div>
                </div>
                <input
                  id="em-extract-target-path"
                  type="text"
                  value={privacyMode ? maskPath(targetPath) : targetPath}
                  readOnly={privacyMode}
                  onChange={(e) => {
                    if (!privacyMode) setTargetPath(e.target.value)
                  }}
                  placeholder="/下载/解压暂存"
                  className="em-input min-h-[44px] sm:min-h-[40px] px-3 text-base sm:text-sm font-mono"
                />
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  {privacyMode
                    ? '隐私脱敏模式已隐藏目标路径原文，关闭顶栏隐私开关后可修改路径。'
                    : '若目标目录尚不存在，后端将通过 115 官方 OpenAPI 自动递归创建。'}
                </p>
              </div>

              {/* Persistent Amber 115 Cloud Extract Guardrail Banner (>=12px) */}
              <div
                className="rounded-xl px-3.5 py-2.5 flex items-start gap-2 text-xs leading-relaxed"
                style={{
                  backgroundColor: 'var(--warning-soft)',
                  border: '1px solid var(--warning-border)',
                  color: 'var(--warning)',
                }}
              >
                <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                <span>
                  115 云解压限制：同时仅允许 1 个任务且提交后不可中止；自动忽略空目录，目录层级上限 25 级，不支持分卷压缩包，单次建议 ≤10,000 文件。
                </span>
              </div>

              {/* Step 2 Submit Error (409 Global Mutex / 429 Cooldown / Cookie Expired) */}
              {step2Error && (
                <div
                  role="alert"
                  className="rounded-xl px-3.5 py-3 space-y-2 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    border: '1px solid var(--danger-border)',
                    color: 'var(--danger)',
                  }}
                >
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>{privacyMode ? maskText(step2Error) : step2Error}</span>
                  </div>
                  {step2Conflict && onInspectActiveTask && (
                    <button
                      type="button"
                      onClick={() => onInspectActiveTask()}
                      className="em-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                    >
                      <RefreshCw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                      <span>查看运行中的解压任务</span>
                    </button>
                  )}
                  {step2CookieIssue && (
                    <button
                      type="button"
                      onClick={() => {
                        handleClose()
                        onOpenSettings()
                      }}
                      className="em-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                    >
                      <Settings className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                      <span>前往检查 115 Cookie</span>
                    </button>
                  )}
                </div>
              )}
            </div>
          )}

          {/* STEP 3: Real-Time Extraction Progress */}
          {step === 3 && (
            <div className="space-y-4">
              <div
                className="rounded-xl p-4 space-y-3.5"
                style={{
                  backgroundColor: 'var(--bg-surface)',
                  border: '1px solid var(--border-strong)',
                }}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2 text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                    {isExtractCompleted ? (
                      <CheckCircle2 className="w-4 h-4 shrink-0" style={{ color: 'var(--success)' }} />
                    ) : isExtractFailed ? (
                      <AlertTriangle className="w-4 h-4 shrink-0" style={{ color: 'var(--danger)' }} />
                    ) : (
                      <Loader2
                        data-loading-spinner="true"
                        className="w-4 h-4 animate-spin shrink-0"
                        style={{ color: 'var(--accent)' }}
                      />
                    )}
                    <span>
                      {isExtractCompleted
                        ? '云端解压已完成'
                        : isExtractFailed
                        ? '云端解压失败'
                        : '正在 115 云端执行在线解压…'}
                    </span>
                  </div>

                  <span
                    className="font-mono text-base font-bold tabular-nums"
                    style={{
                      color: isExtractCompleted
                        ? 'var(--success)'
                        : isExtractFailed
                        ? 'var(--danger)'
                        : 'var(--accent-ink)',
                    }}
                  >
                    {currentPercent}%
                  </span>
                </div>

                {/* Progress Bar */}
                <div
                  className="h-2.5 rounded-full overflow-hidden"
                  style={{ backgroundColor: 'var(--bg-subtle)' }}
                >
                  <div
                    className="h-full rounded-full transition-[width] duration-300"
                    style={{
                      width: `${isExtractCompleted ? 100 : Math.max(4, currentPercent)}%`,
                      backgroundColor: isExtractCompleted
                        ? 'var(--success)'
                        : isExtractFailed
                        ? 'var(--danger)'
                        : 'var(--accent-solid)',
                    }}
                  />
                </div>

                {/* Metadata Grid */}
                <div
                  className="rounded-lg px-3 py-2.5 space-y-1.5 text-xs"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-subtle)',
                  }}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span style={{ color: 'var(--text-secondary)' }}>任务号</span>
                    <code className="font-mono tabular-nums" style={{ color: 'var(--text-primary)' }}>
                      {progress?.extract_id || activeTask?.extract_id || '—'}
                    </code>
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <span className="shrink-0" style={{ color: 'var(--text-secondary)' }}>
                      目标目录
                    </span>
                    <code
                      className="font-mono truncate text-right"
                      style={{ color: 'var(--text-primary)' }}
                      title={privacyMode ? maskPath(displayTargetPath) : displayTargetPath}
                    >
                      {privacyMode ? maskPath(displayTargetPath) : displayTargetPath}
                    </code>
                  </div>
                  {progress && progress.total_count > 0 && (
                    <div className="flex items-center justify-between gap-2">
                      <span style={{ color: 'var(--text-secondary)' }}>已解压文件数</span>
                      <span className="font-mono tabular-nums" style={{ color: 'var(--text-primary)' }}>
                        {progress.extracted_count} / {progress.total_count}
                      </span>
                    </div>
                  )}
                </div>

                {/* Global Single-Task Mutex Badge while Running */}
                {isExtractRunning && (
                  <div
                    className="rounded-xl px-3 py-2 flex items-start gap-2 text-xs leading-relaxed"
                    style={{
                      backgroundColor: 'var(--warning-soft)',
                      border: '1px solid var(--warning-border)',
                      color: 'var(--warning)',
                    }}
                  >
                    <Lock className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                    <span>
                      全局单任务互斥锁生效中：115 云端不支持并发解压且提交后不可中止，请等待本次任务结束后再发起新任务。
                    </span>
                  </div>
                )}
              </div>

              {/* Completion Green Banner */}
              {isExtractCompleted && (
                <div
                  role="status"
                  className="rounded-xl px-3.5 py-3 flex items-start gap-2.5 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--success-soft)',
                    border: '1px solid var(--success-border)',
                    color: 'var(--success)',
                  }}
                >
                  <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5" />
                  <div className="space-y-0.5">
                    <div className="font-semibold">云端解压已全部完成</div>
                    <div style={{ color: 'var(--text-primary)' }}>
                      解压结果已输出至{' '}
                      <code className="font-mono">
                        {privacyMode ? maskPath(displayTargetPath) : displayTargetPath}
                      </code>
                      ，<strong>原压缩包文件完整保留，未被移动、修改或删除</strong>。
                    </div>
                  </div>
                </div>
              )}

              {/* Step 3 Error Alert */}
              {step3Error && (
                <div
                  role="alert"
                  className="rounded-xl px-3.5 py-3 space-y-2 text-xs leading-relaxed"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    border: '1px solid var(--danger-border)',
                    color: 'var(--danger)',
                  }}
                >
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>{privacyMode ? maskText(step3Error) : step3Error}</span>
                  </div>
                  {isExtractRunning && (progress?.extract_id || activeTask?.extract_id) && (
                    <button
                      type="button"
                      onClick={() => {
                        const eid = progress?.extract_id || activeTask?.extract_id
                        if (eid) {
                          setStep3Error(null)
                          startExtractProgressPolling(eid)
                        }
                      }}
                      className="em-btn-secondary min-h-[44px] sm:min-h-[32px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                    >
                      <RefreshCw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                      <span>重试查询进度</span>
                    </button>
                  )}
                </div>
              )}
            </div>
          )}
        </div>

        {/* Sticky Safe-Area Drawer Footer (Single Solid Primary CTA per step, >=44px mobile touch targets) */}
        <div
          className="px-4 sm:px-5 pt-3 pb-[max(0.875rem,env(safe-area-inset-bottom))] flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2.5 shrink-0"
          style={{
            backgroundColor: 'var(--bg-surface)',
            borderTop: '1px solid var(--border-strong)',
          }}
        >
          {step === 1 && (
            <>
              <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                预检阶段仅读取目录结构
              </span>
              <div className="flex items-center justify-end gap-2 w-full sm:w-auto">
                <button
                  type="button"
                  onClick={handleClose}
                  className="em-btn-secondary min-h-[44px] sm:min-h-[40px] px-3.5 rounded-xl text-xs shrink-0"
                >
                  关闭
                </button>
                <button
                  type="submit"
                  form="em-cloud-extract-step1-form"
                  disabled={pushing || !cookieReady}
                  className="em-btn-primary min-h-[44px] sm:min-h-[40px] flex-1 sm:flex-none sm:min-w-[144px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                >
                  {pushing && (
                    <Loader2
                      data-loading-spinner="true"
                      className="w-3.5 h-3.5 animate-spin shrink-0"
                    />
                  )}
                  <span>{pushing ? '云端解析中…' : '解析压缩包目录'}</span>
                </button>
              </div>
            </>
          )}

          {step === 2 && (
            <>
              <div className="text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                {entries.length > 0 ? (
                  <>
                    已勾选 <strong style={{ color: 'var(--text-primary)' }}>{selectedStats.count}</strong> /{' '}
                    {entries.length} 项
                    {selectedStats.bytes > 0 ? ` · 约 ${formatBytesClient(selectedStats.bytes)}` : ''}
                  </>
                ) : (
                  <span>等待加载包内条目</span>
                )}
              </div>
              <div className="flex items-center justify-end gap-2 w-full sm:w-auto">
                <button
                  type="button"
                  disabled={startingExtract}
                  onClick={() => {
                    setStep(1)
                    setStep2Error(null)
                  }}
                  className="em-btn-secondary min-h-[44px] sm:min-h-[40px] px-3.5 rounded-xl text-xs shrink-0 disabled:opacity-45"
                >
                  返回重选
                </button>
                <button
                  type="button"
                  disabled={
                    startingExtract ||
                    entriesLoading ||
                    !targetPath.trim() ||
                    (entries.length > 0 && selectedStats.count === 0)
                  }
                  onClick={() => void handleStartExtract()}
                  className="em-btn-primary min-h-[44px] sm:min-h-[40px] flex-1 sm:flex-none sm:min-w-[164px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                >
                  {startingExtract && (
                    <Loader2
                      data-loading-spinner="true"
                      className="w-3.5 h-3.5 animate-spin shrink-0"
                    />
                  )}
                  <span>{startingExtract ? '提交解压中…' : '开始云端解压所选项'}</span>
                </button>
              </div>
            </>
          )}

          {step === 3 && (
            <>
              <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                {isExtractRunning
                  ? '关闭抽屉后任务将在云端继续运行'
                  : isExtractCompleted
                  ? '原压缩包未被修改或删除'
                  : '可返回调整目标目录或密码后重试'}
              </span>
              <div className="flex items-center justify-end gap-2 w-full sm:w-auto">
                {isExtractFailed && archive && (
                  <button
                    type="button"
                    onClick={() => {
                      setStep(2)
                      setStep3Error(null)
                    }}
                    className="em-btn-secondary min-h-[44px] sm:min-h-[40px] px-3.5 rounded-xl text-xs shrink-0"
                  >
                    返回重试
                  </button>
                )}
                <button
                  type="button"
                  onClick={handleClose}
                  className={
                    isExtractCompleted
                      ? 'em-btn-primary min-h-[44px] sm:min-h-[40px] flex-1 sm:flex-none px-4 rounded-xl text-xs'
                      : 'em-btn-secondary min-h-[44px] sm:min-h-[40px] flex-1 sm:flex-none px-4 rounded-xl text-xs'
                  }
                >
                  {isExtractCompleted ? '完成并关闭' : '后台运行并关闭'}
                </button>
              </div>
            </>
          )}
        </div>
      </motion.div>
    </div>,
    document.body,
  )
}
