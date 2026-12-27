import React, { useCallback, useEffect, useRef, useState } from 'react'
import {
  Upload,
  Link2,
  CheckSquare,
  Square,
  Folder,
  Send,
  Loader2,
  FileText,
  Trash2,
  SlidersHorizontal,
  Check,
  AlertTriangle,
  QrCode,
  KeyRound,
  Info,
  FileArchive,
  ShieldCheck,
  RefreshCw,
  Eye,
  EyeOff,
  X,
} from 'lucide-react'
import { toast } from 'sonner'
import { motion } from 'motion/react'
import {
  api,
  getAuthSessionGen,
  getCachedStatus,
  getClientCacheEpoch,
  getCurrentAccountScope,
  isKnownAccountScope,
  resolveAccountScope,
  setCachedStatus,
  subscribeClientCacheEpoch,
  type ArchiveParseReport,
  type CategoryFolder,
  type ParsedLink,
} from '@shared/api/client'
import {
  scrollToSettingAnchor,
  type RouteTab,
  type SettingsSection,
  type TaskFilter,
} from '@shared/hooks/useUrlRouter'
import {
  getPrivacySafeErrorMessage,
  getPrivacySafeMessage,
  maskAccount,
  maskLink,
  maskPath,
  maskResourceName,
  maskText,
  readStoredPrivacyMode,
  toastPrivacyError,
  toastPrivacyMessage,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { CollapsiblePanel } from '@shared/components/CollapsiblePanel'
import { ThemedCheckbox } from '@shared/components/ThemedCheckbox'

interface Props {
  onNavigate: (
    tab: RouteTab,
    section?: SettingsSection,
    replace?: boolean,
    taskFilter?: TaskFilter,
  ) => void
  onRequestQrAuth?: () => void
}

const ARCHIVE_FILE_RE = /\.(?:tar\.gz|tar\.bz2|tar\.xz|zip|rar|7z|tar|tgz|tbz2|txz)$/i
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024
const ACCEPTED_LINK_FILE_EXTENSIONS =
  '.txt,.csv,.html,.htm,.xlsx,.xlsm,.xls,.torrent,.zip,.rar,.7z,.tar,.gz,.tgz,.bz2,.tbz2,.xz,.txz'

function isArchiveFilename(filename: string): boolean {
  return ARCHIVE_FILE_RE.test(filename.trim())
}

function formatFileSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

export default function DownloadPage({ onNavigate, onRequestQrAuth }: Props) {
  const { privacyMode } = usePrivacyMode()
  const cachedStatus = getCachedStatus()

  const [authorized, setAuthorized] = useState<boolean | null>(
    cachedStatus ? Boolean(cachedStatus.authorized) : null,
  )
  // P1-03C: Never trust stale cached account identity on mount; require this mount's live api.status()
  // to verify current UID and populate default_save_path before enabling submission!
  const [identityVerified, setIdentityVerified] = useState<boolean>(false)
  const [statusConfirmed, setStatusConfirmed] = useState<boolean>(false)
  const [canQrAuth, setCanQrAuth] = useState<boolean>(
    cachedStatus?.can_qr_auth !== false,
  )
  const [rawText, setRawText] = useState('')
  const [parsedLinks, setParsedLinks] = useState<ParsedLink[]>([])
  const [selectedIndexes, setSelectedIndexes] = useState<Set<number>>(new Set())
  const [sourceLabel, setSourceLabel] = useState('')
  const [folderName, setFolderName] = useState('')
  const [suggestedFolderDetected, setSuggestedFolderDetected] = useState(false)
  const [quotaWarning, setQuotaWarning] = useState<string | null>(null)
  const [quotaSnapshot, setQuotaSnapshot] = useState<{
    total: number
    used: number
    surplus: number
  } | null>(null)
  const [selectedArchiveFile, setSelectedArchiveFile] = useState<File | null>(null)
  const [archivePassword, setArchivePassword] = useState('')
  const [showArchivePassword, setShowArchivePassword] = useState(false)
  const [archiveParseError, setArchiveParseError] = useState<string | null>(null)
  const [archiveReport, setArchiveReport] = useState<ArchiveParseReport | null>(null)

  const [savePath, setSavePath] = useState('')
  const [categories, setCategories] = useState<CategoryFolder[]>([])
  const [notifyTg, setNotifyTg] = useState(
    cachedStatus ? Boolean(cachedStatus.notify_tg_on_web_download) : true,
  )
  const [rememberPath, setRememberPath] = useState(true)

  // Separated parsing states & explicit input source (P1-05: prevents stale file/text fallback submission)
  const [inputSource, setInputSource] = useState<'text' | 'file'>('text')
  const [fileParseReady, setFileParseReady] = useState(false)
  const [parsingFile, setParsingFile] = useState(false)
  const [parsingText, setParsingText] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [dragOver, setDragOver] = useState(false)

  const mountedRef = useRef(true)
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const archivePanelRef = useRef<HTMLDivElement | null>(null)
  const userEditedPathRef = useRef(false)
  const savePathSourceRef = useRef<'default' | 'manual' | 'parsed'>('default')
  const defaultSavePathRef = useRef('')
  const lastVerifiedScopeRef = useRef<string>('')
  const statusSeqRef = useRef(0)
  const draftVersionRef = useRef(0)
  const parseReqSeqRef = useRef(0)

  const invalidateParsedPreview = useCallback((keepArchiveSelection = false) => {
    parseReqSeqRef.current += 1
    setFileParseReady(false)
    setParsingFile(false)
    setParsingText(false)
    setParsedLinks([])
    setSelectedIndexes(new Set())
    setSourceLabel('')
    setFolderName('')
    setSuggestedFolderDetected(false)
    setQuotaWarning(null)
    setQuotaSnapshot(null)
    setArchiveReport(null)
    setArchiveParseError(null)
    // P1-05: Clear auto-derived savePath from previous file parse so File B never inherits File A's directory
    if (!userEditedPathRef.current && savePathSourceRef.current === 'parsed') {
      savePathSourceRef.current = 'default'
      setSavePath(defaultSavePathRef.current)
    }
    if (!keepArchiveSelection) {
      setSelectedArchiveFile(null)
      setArchivePassword('')
      setShowArchivePassword(false)
    }
  }, [])

  const resetForAccountTransition = useCallback(
    (nextDefaultPath = '') => {
      userEditedPathRef.current = false
      savePathSourceRef.current = 'default'
      defaultSavePathRef.current = nextDefaultPath
      draftVersionRef.current += 1
      setSavePath(nextDefaultPath)
      setRawText('')
      invalidateParsedPreview(false)
      setInputSource('text')
    },
    [invalidateParsedPreview],
  )

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      statusSeqRef.current += 1
      parseReqSeqRef.current += 1
    }
  }, [])

  useEffect(() => {
    if (privacyMode) {
      setShowArchivePassword(false)
    }
  }, [privacyMode])

  useEffect(() => {
    const el = archivePanelRef.current as (HTMLDivElement & { inert?: boolean }) | null
    if (!el) return
    el.inert = !selectedArchiveFile
  }, [selectedArchiveFile])

  const loadAccountStatus = useCallback(
    async (force = false, retryDepth = 0) => {
      const seq = ++statusSeqRef.current
      const startEpoch = getClientCacheEpoch()
      try {
        const st = await api.status(force)
        if (!mountedRef.current || seq !== statusSeqRef.current) return
        if (startEpoch !== getClientCacheEpoch()) {
          // P1-03C: Epoch changed mid-flight (e.g. account switch or identity loss from another page):
          // NEVER silently keep stale A form; wipe immediately and re-fetch latest status once!
          const curScope = getCurrentAccountScope()
          const curVerified = isKnownAccountScope(curScope)
          setIdentityVerified(curVerified)
          lastVerifiedScopeRef.current = curVerified ? curScope : ''
          resetForAccountTransition('')
          if (retryDepth < 2) {
            void loadAccountStatus(false, retryDepth + 1)
          }
          return
        }
        const incomingScope = resolveAccountScope(st)
        const hasVerifiedScope = isKnownAccountScope(incomingScope)
        const prevVerified = lastVerifiedScopeRef.current
        // Update ref before setCachedStatus so our own epoch broadcast does not trigger a duplicate status fetch
        lastVerifiedScopeRef.current = hasVerifiedScope ? incomingScope : ''
        setCachedStatus(st, startEpoch)
        setAuthorized(Boolean(st.authorized))
        setCanQrAuth(st.can_qr_auth !== false)

        // P1-03C: Wipe form on identity loss, A -> B switch, OR unknown -> first confirmed B!
        const accountChangedOrLost = !hasVerifiedScope || prevVerified !== incomingScope
        const nextDefaultPath = hasVerifiedScope ? st.default_save_path || '' : ''

        setIdentityVerified(hasVerifiedScope)
        setStatusConfirmed(true)
        if (accountChangedOrLost) {
          resetForAccountTransition(nextDefaultPath)
        } else {
          defaultSavePathRef.current = nextDefaultPath
          if (!userEditedPathRef.current && savePathSourceRef.current === 'default') {
            setSavePath(nextDefaultPath)
          }
        }

        setCategories(hasVerifiedScope ? st.categories || [] : [])
        setNotifyTg(Boolean(st.notify_tg_on_web_download))
      } catch {
        if (mountedRef.current && seq === statusSeqRef.current) {
          setIdentityVerified(false)
          setStatusConfirmed(true)
        }
      }
    },
    [resetForAccountTransition],
  )

  useEffect(() => {
    void loadAccountStatus(false)
  }, [loadAccountStatus])

  // P1-03C: Subscribe to global cacheEpoch/accountScope changes so cross-page transitions wipe stale A form immediately
  useEffect(() => {
    return subscribeClientCacheEpoch(({ accountScope }) => {
      if (!mountedRef.current) return
      const nextVerified = isKnownAccountScope(accountScope)
      const prevVerified = lastVerifiedScopeRef.current
      if (!nextVerified || accountScope !== prevVerified) {
        setIdentityVerified(false)
        setStatusConfirmed(true)
        lastVerifiedScopeRef.current = ''
        resetForAccountTransition('')
        setCategories([])
        if (nextVerified) {
          void loadAccountStatus(false)
        }
      }
    })
  }, [loadAccountStatus, resetForAccountTransition])

  const applyParsedResult = (
    links: ParsedLink[],
    suggestedFolder: string,
    label: string,
    warning?: string | null,
    quota?: { total: number; used: number; surplus: number } | null,
    report?: ArchiveParseReport | null,
  ) => {
    setParsedLinks(links)
    setSelectedIndexes(new Set(links.map((l) => l.index)))
    setSourceLabel(label)
    setQuotaWarning(warning || null)
    setQuotaSnapshot(quota || null)
    setArchiveReport(report ?? null)
    setFolderName(suggestedFolder)
    setSuggestedFolderDetected(Boolean(suggestedFolder))
  }

  const clearParsed = () => {
    invalidateParsedPreview(false)
    setInputSource('text')
  }

  const runFileParse = async (file: File, password?: string) => {
    if (parsingFile) return
    const seq = ++parseReqSeqRef.current
    const startAuthGen = getAuthSessionGen()
    const startEpoch = getClientCacheEpoch()
    const startScope = getCurrentAccountScope()
    const isArchive = isArchiveFilename(file.name)
    setInputSource('file')
    setFileParseReady(false)
    setParsingFile(true)
    setParsingText(false)
    setParsedLinks([])
    setSelectedIndexes(new Set())
    setSourceLabel('')
    setFolderName('')
    setSuggestedFolderDetected(false)
    setQuotaWarning(null)
    setQuotaSnapshot(null)
    setArchiveReport(null)
    setArchiveParseError(null)
    try {
      const res = await api.parseFile(
        file,
        isArchive && password ? { archivePassword: password } : undefined,
      )
      if (
        !mountedRef.current ||
        seq !== parseReqSeqRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      const report = res.archive_report ?? null
      if (!res.links || res.links.length === 0) {
        setFileParseReady(false)
        setParsedLinks([])
        setSelectedIndexes(new Set())
        setSourceLabel('')
        setFolderName('')
        setSuggestedFolderDetected(false)
        setQuotaWarning(res.quota_warning || null)
        setQuotaSnapshot(res.quota || null)
        setArchiveReport(report)
        const safeEmptyFallback = isArchive
          ? '压缩包中未检测到有效下载链接（请核对提示信息或输入解压密码后重试）'
          : '所选文件中未检测到有效下载链接'
        const rawEmptyMsg = isArchive
          ? safeEmptyFallback
          : `${res.doc_kind || '文件'} 中未检测到有效下载链接`
        if (isArchive) {
          setArchiveParseError(safeEmptyFallback)
        }
        toastPrivacyMessage('error', safeEmptyFallback, rawEmptyMsg)
        return
      }
      if (!userEditedPathRef.current && res.resolved_save_path) {
        // P1-05: Always apply new file's derived path instead of keeping previous file's auto-derived path
        savePathSourceRef.current = 'parsed'
        setSavePath(res.resolved_save_path)
      }
      const nextFolder =
        res.resolved_folder_name !== undefined
          ? res.resolved_folder_name
          : res.suggested_folder_name || ''
      setFileParseReady(true)
      applyParsedResult(
        res.links,
        nextFolder,
        `${res.doc_kind || '文件'} · ${res.file_name || file.name}`,
        res.quota_warning,
        res.quota,
        report,
      )
      toast.success(`已识别 ${res.link_count} 个有效链接，确认勾选后即可投递`)
    } catch (err: any) {
      if (
        !mountedRef.current ||
        seq !== parseReqSeqRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      setFileParseReady(false)
      const errMsg = err?.message || '文件解析失败'
      if (isArchive) {
        setArchiveParseError(errMsg)
      }
      toastPrivacyError(err, '文件解析失败')
    } finally {
      if (
        mountedRef.current &&
        seq === parseReqSeqRef.current &&
        startAuthGen === getAuthSessionGen() &&
        startEpoch === getClientCacheEpoch() &&
        startScope === getCurrentAccountScope()
      ) {
        setParsingFile(false)
      }
    }
  }

  const handleFileSelected = async (file: File) => {
    if (parsingFile || submitting) return
    // P1-05: Invalidate old preview & clear old rawText BEFORE size check so oversized files never leave stale links active
    draftVersionRef.current += 1
    invalidateParsedPreview(false)
    setRawText('')
    setInputSource('file')
    if (file.size > MAX_UPLOAD_BYTES) {
      toast.error('文件大小超过 10MB 上限（压缩包仅支持 ≤10MB 白名单提取内部文本链接）')
      return
    }
    const isArchive = isArchiveFilename(file.name)
    setSelectedArchiveFile(isArchive ? file : null)

    await runFileParse(file)
  }

  const handleReparseArchive = async () => {
    if (!selectedArchiveFile || parsingFile || submitting || privacyMode) return
    await runFileParse(selectedArchiveFile, archivePassword)
  }

  const handleClearArchiveSelection = () => {
    if (parsingFile || submitting) return
    draftVersionRef.current += 1
    invalidateParsedPreview(false)
    setInputSource('text')
  }

  const handleParseText = async () => {
    if (parsingText || submitting) return
    const textToParse = rawText
    if (!textToParse.trim()) {
      toast.error('请先粘贴包含链接的文本')
      return
    }
    // Discard any previous parsed links/archive results & stale in-flight requests
    draftVersionRef.current += 1
    setInputSource('text')
    invalidateParsedPreview(false)
    const seq = ++parseReqSeqRef.current
    const startAuthGen = getAuthSessionGen()
    const startEpoch = getClientCacheEpoch()
    const startScope = getCurrentAccountScope()
    setParsingText(true)
    try {
      const res = await api.parseText(textToParse)
      if (
        !mountedRef.current ||
        seq !== parseReqSeqRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      if (!res.links || res.links.length === 0) {
        toast.error('未从文本中识别到 magnet / ed2k / thunder / torrent 链接')
        return
      }
      applyParsedResult(
        res.links,
        res.suggested_folder_name || '',
        '文本解析',
        res.quota_warning,
        res.quota,
        null,
      )
      // P1-05: Clear one-time paste input area immediately after populating structured preview links
      setRawText('')
      toast.success(`已识别 ${res.link_count} 个链接`)
    } catch (err: any) {
      if (
        !mountedRef.current ||
        seq !== parseReqSeqRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      toastPrivacyError(err, '文本解析失败')
    } finally {
      if (
        mountedRef.current &&
        seq === parseReqSeqRef.current &&
        startAuthGen === getAuthSessionGen() &&
        startEpoch === getClientCacheEpoch() &&
        startScope === getCurrentAccountScope()
      ) {
        setParsingText(false)
      }
    }
  }

  const toggleIndex = (idx: number) => {
    if (submitting) return
    draftVersionRef.current += 1
    setSelectedIndexes((prev) => {
      const next = new Set(prev)
      if (next.has(idx)) next.delete(idx)
      else next.add(idx)
      return next
    })
  }

  const toggleAll = () => {
    if (submitting) return
    draftVersionRef.current += 1
    if (selectedIndexes.size === parsedLinks.length) {
      setSelectedIndexes(new Set())
    } else {
      setSelectedIndexes(new Set(parsedLinks.map((l) => l.index)))
    }
  }

  const submitBlockedByFileMode =
    inputSource === 'file' &&
    (!fileParseReady || parsedLinks.length === 0 || selectedIndexes.size === 0)

  const handleSubmit = async () => {
    if (submitting || parsingFile || parsingText) return
    if (authorized === false) {
      toast.error('115 开放平台尚未授权，请先完成扫码绑定')
      return
    }
    // P1-03C: Block submission whenever 115 account UID identity is not verified
    if (!identityVerified || !isKnownAccountScope(getCurrentAccountScope())) {
      toast.error('当前 115 账号身份尚未确认，请先刷新获取最新账号状态后再提交')
      return
    }
    if (inputSource === 'file') {
      // P1-05: In file mode, NEVER fall back to stale raw_text
      if (!fileParseReady || parsedLinks.length === 0) {
        toast.error('当前文件尚未解析出有效链接，请先完成解析（或重新输入密码解析）后再提交')
        return
      }
      const chosenLinks = parsedLinks
        .filter((l) => selectedIndexes.has(l.index))
        .map((l) => l.link)
      if (chosenLinks.length === 0) {
        toast.error('请至少勾选 1 个有效链接')
        return
      }
      const startDraftVer = draftVersionRef.current
      const startAuthGen = getAuthSessionGen()
      const startEpoch = getClientCacheEpoch()
      const startScope = getCurrentAccountScope()
      setSubmitting(true)
      try {
        const res = await api.submitDownload({
          links: chosenLinks,
          save_path: savePath.trim() || undefined,
          custom_folder_name: folderName.trim() || undefined,
          notify_tg: notifyTg,
          remember_path: rememberPath,
        })
        // P1-03B: Discard late submit toast, draft clear & navigation after unmount/logout/relogin/account switch
        if (
          !mountedRef.current ||
          startAuthGen !== getAuthSessionGen() ||
          startEpoch !== getClientCacheEpoch() ||
          startScope !== getCurrentAccountScope()
        ) {
          return
        }
        const livePrivacy = readStoredPrivacyMode()
        toast.success(
          `已添加 ${res.accepted_count} 个任务至 ${maskPath(res.target_display_path, livePrivacy)}`,
        )
        // P2-R03: Only wipe draft & navigate if no newer draft edits happened mid-flight
        if (draftVersionRef.current === startDraftVer) {
          setRawText('')
          clearParsed()
          onNavigate('tasks')
        }
      } catch (err: any) {
        if (
          !mountedRef.current ||
          startAuthGen !== getAuthSessionGen() ||
          startEpoch !== getClientCacheEpoch() ||
          startScope !== getCurrentAccountScope()
        ) {
          return
        }
        toastPrivacyError(err, '提交下载失败')
      } finally {
        if (mountedRef.current) {
          setSubmitting(false)
        }
      }
      return
    }

    const chosenLinks =
      parsedLinks.length > 0
        ? parsedLinks.filter((l) => selectedIndexes.has(l.index)).map((l) => l.link)
        : undefined

    if (parsedLinks.length > 0 && (!chosenLinks || chosenLinks.length === 0)) {
      toast.error('请至少勾选 1 个有效链接')
      return
    }
    if (parsedLinks.length === 0 && !rawText.trim()) {
      toast.error('请粘贴链接或拖拽上传链接文件')
      return
    }

    const startDraftVer = draftVersionRef.current
    const startAuthGen = getAuthSessionGen()
    const startEpoch = getClientCacheEpoch()
    const startScope = getCurrentAccountScope()
    setSubmitting(true)
    try {
      const res = await api.submitDownload({
        links: chosenLinks,
        raw_text: parsedLinks.length === 0 ? rawText : undefined,
        save_path: savePath.trim() || undefined,
        custom_folder_name: folderName.trim() || undefined,
        notify_tg: notifyTg,
        remember_path: rememberPath,
      })
      // P1-03B: Discard late submit toast, draft clear & navigation after unmount/logout/relogin/account switch
      if (
        !mountedRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      const livePrivacy = readStoredPrivacyMode()
      toast.success(`已添加 ${res.accepted_count} 个任务至 ${maskPath(res.target_display_path, livePrivacy)}`)
      // P2-R03: Only wipe draft & navigate if no newer draft edits happened mid-flight
      if (draftVersionRef.current === startDraftVer) {
        setRawText('')
        clearParsed()
        onNavigate('tasks')
      }
    } catch (err: any) {
      if (
        !mountedRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      toastPrivacyError(err, '提交下载失败')
    } finally {
      if (mountedRef.current) {
        setSubmitting(false)
      }
    }
  }

  const flatFolders = categories.flatMap((cat) =>
    (cat.path_map || []).map((pm) => {
      const catLabel = privacyMode ? maskAccount(cat.display_name) : cat.display_name
      const subLabel = privacyMode ? maskAccount(pm.name) : pm.name
      return {
        category: catLabel,
        name: pm.name && pm.name !== cat.display_name ? subLabel : catLabel,
        label: catLabel + (pm.name && pm.name !== cat.display_name ? ` / ${subLabel}` : ''),
        path: pm.path,
      }
    }),
  )

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.2, ease: [0.23, 1, 0.32, 1] }}
      className="space-y-6 max-w-[920px]"
    >
      <div>
        <h1 className="text-xl sm:text-2xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
          添加离线下载
        </h1>
        <p className="text-xs mt-1 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
          拖拽链接文件或粘贴磁力 / ed2k / 迅雷 / 种子文本，自动识别分类目录并投递至 115 云端
        </p>
      </div>

      {/* Prominent 115 Unauthorized Guard Banner */}
      {authorized === false && (
        <div
          role="alert"
          className="rounded-2xl p-4 flex flex-wrap items-center justify-between gap-3 text-xs leading-relaxed"
          style={{
            backgroundColor: 'var(--danger-soft)',
            border: '1px solid var(--danger-border)',
            color: 'var(--danger)',
          }}
        >
          <div className="flex items-start gap-2.5 min-w-0">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <div className="space-y-0.5">
              <div className="font-semibold" style={{ color: 'var(--text-primary)' }}>
                115 账号尚未授权，暂时无法提交云端离线下载
              </div>
              <div style={{ color: 'var(--text-secondary)' }}>
                {canQrAuth
                  ? '请先完成手机 115 App 扫码授权，授权成功后即可立即投递下载任务。'
                  : '当前尚未配置 115 开放平台 AppID，请先前往「核心凭证」填写 AppID 再扫码绑定。'}
              </div>
            </div>
          </div>
          {canQrAuth ? (
            <button
              type="button"
              data-touch-target="true"
              onClick={() => {
                if (onRequestQrAuth) {
                  onRequestQrAuth()
                } else {
                  onNavigate('dashboard')
                }
              }}
              className="prism-btn-secondary h-11 sm:h-8 px-3.5 rounded-xl text-xs inline-flex items-center gap-1.5 shrink-0"
            >
              <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              前往 115 扫码授权
            </button>
          ) : (
            <button
              type="button"
              data-touch-target="true"
              onClick={() => {
                onNavigate('settings', 'core')
                scrollToSettingAnchor('app-id-115')
              }}
              className="prism-btn-secondary h-11 sm:h-8 px-3.5 rounded-xl text-xs inline-flex items-center gap-1.5 shrink-0"
            >
              <KeyRound className="w-3.5 h-3.5" style={{ color: 'var(--warning)' }} />
              前往配置 115 AppID
            </button>
          )}
        </div>
      )}

      {/* P1-03C: Unknown 115 Account Identity Guard Banner */}
      {statusConfirmed && authorized !== false && !identityVerified && (
        <div
          role="alert"
          className="rounded-2xl p-4 flex flex-wrap items-center justify-between gap-3 text-xs leading-relaxed"
          style={{
            backgroundColor: 'var(--warning-soft)',
            border: '1px solid var(--warning-border)',
            color: 'var(--warning)',
          }}
        >
          <div className="flex items-start gap-2.5 min-w-0">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <div className="space-y-0.5">
              <div className="font-semibold" style={{ color: 'var(--text-primary)' }}>
                115 账号身份待确认，请先刷新状态后再提交下载
              </div>
              <div style={{ color: 'var(--text-secondary)' }}>
                为避免跨账号误投递，当前需先核实 115 账号 UID 后才允许提交任务。
              </div>
            </div>
          </div>
          <button
            type="button"
            data-touch-target="true"
            onClick={() => void loadAccountStatus(true)}
            className="prism-btn-secondary h-11 sm:h-8 px-3.5 rounded-xl text-xs inline-flex items-center gap-1.5 shrink-0"
          >
            <RefreshCw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
            刷新账号状态
          </button>
        </div>
      )}

      {/* File Dropzone + Smooth Archive Password Bar (zero phantom gap when collapsed) */}
      <div>
        <div
          onDragOver={(e) => {
            e.preventDefault()
            if (!parsingFile && !submitting) setDragOver(true)
          }}
          onDragLeave={() => setDragOver(false)}
          onDrop={(e) => {
            e.preventDefault()
            setDragOver(false)
            if (parsingFile || submitting) return
            const f = e.dataTransfer.files?.[0]
            if (f) void handleFileSelected(f)
          }}
          onClick={() => {
            if (!parsingFile && !submitting) fileInputRef.current?.click()
          }}
          role="button"
          tabIndex={parsingFile || submitting ? -1 : 0}
          aria-disabled={parsingFile || submitting}
          onKeyDown={(e) => {
            if (parsingFile || submitting) return
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault()
              fileInputRef.current?.click()
            }
          }}
          className={`rounded-2xl border-2 border-dashed p-6 sm:p-8 text-center transition-colors ${
            parsingFile || submitting ? 'opacity-70 cursor-not-allowed' : 'cursor-pointer'
          }`}
          style={{
            backgroundColor: dragOver ? 'var(--accent-soft)' : 'var(--bg-surface)',
            borderColor: dragOver ? 'var(--accent)' : 'var(--border-control)',
          }}
        >
          <input
            ref={fileInputRef}
            type="file"
            disabled={parsingFile || submitting}
            accept={ACCEPTED_LINK_FILE_EXTENSIONS}
            className="hidden"
            onChange={(e) => {
              const f = e.target.files?.[0]
              if (f && !submitting) void handleFileSelected(f)
              e.target.value = ''
            }}
          />
          <div className="flex flex-col items-center gap-2.5 min-w-0 overflow-hidden">
            <div
              className="w-12 h-12 rounded-2xl flex items-center justify-center"
              style={{
                backgroundColor: 'var(--accent-soft)',
                color: 'var(--accent)',
                border: '1px solid var(--accent-border)',
              }}
            >
              {parsingFile ? (
                <Loader2 data-loading-spinner="true" className="w-6 h-6 animate-spin" />
              ) : (
                <Upload className="w-5 h-5" />
              )}
            </div>
            <div className="text-sm font-semibold break-words" style={{ color: 'var(--text-primary)' }}>
              {parsingFile ? '正在解析上传的链接文件…' : '点击选择或将链接文档 / 压缩包拖拽至此处'}
            </div>
            <div className="text-xs leading-relaxed max-w-[640px] w-full break-words" style={{ color: 'var(--text-secondary)' }}>
              支持 .txt · .csv · .html · .htm · .xlsx · .xlsm · .xls · .torrent 及压缩包（.zip · .rar · .7z · .tar · .tar.gz · .tgz · .tar.bz2 · .tar.xz）
            </div>
            <div
              className="inline-flex items-center gap-1.5 text-xs leading-relaxed"
              style={{ color: 'var(--text-muted)' }}
            >
              <ShieldCheck className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
              <span>压缩包仅白名单提取内部文本链接（≤10MB），自动过滤视频、可执行文件及嵌套压缩包</span>
            </div>
          </div>
        </div>

        {/* Smooth 0fr -> 1fr Archive Password Panel */}
        <div
          ref={archivePanelRef}
          aria-hidden={!selectedArchiveFile}
          className="grid transition-[grid-template-rows,opacity] duration-[220ms]"
          style={{
            gridTemplateRows: selectedArchiveFile ? '1fr' : '0fr',
            opacity: selectedArchiveFile ? 1 : 0,
            transitionTimingFunction: 'cubic-bezier(0.23, 1, 0.32, 1)',
          }}
        >
          <div className="overflow-hidden">
            <div className="pt-3">
              <section
                className="prism-card rounded-2xl space-y-3"
                style={{
                  borderColor: archiveParseError ? 'var(--danger-border)' : 'var(--border-control)',
                }}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2 min-w-0">
                    <FileArchive className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                    <span
                      className="text-xs font-semibold truncate"
                      style={{ color: 'var(--text-primary)' }}
                    >
                      {selectedArchiveFile
                        ? privacyMode
                          ? maskResourceName(selectedArchiveFile.name)
                          : selectedArchiveFile.name
                        : ''}
                    </span>
                    {selectedArchiveFile && (
                      <span
                        className="text-xs font-mono px-2 py-0.5 rounded-full tabular-nums shrink-0"
                        style={{
                          backgroundColor: 'var(--bg-subtle)',
                          color: 'var(--text-secondary)',
                          border: '1px solid var(--border-subtle)',
                        }}
                      >
                        {formatFileSize(selectedArchiveFile.size)}
                      </span>
                    )}
                  </div>
                  <button
                    type="button"
                    data-touch-target="true"
                    disabled={parsingFile || submitting}
                    onClick={handleClearArchiveSelection}
                    className="h-11 w-11 sm:h-8 sm:w-8 rounded-lg inline-flex items-center justify-center shrink-0 cursor-pointer transition-transform active:scale-[0.95] disabled:opacity-45 disabled:cursor-not-allowed"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      color: 'var(--text-secondary)',
                      border: '1px solid var(--border-control)',
                    }}
                    title="移除已选压缩包"
                    aria-label="移除已选压缩包"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>

                {archiveParseError && (
                  <div
                    role="alert"
                    className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed flex items-start gap-2"
                    style={{
                      backgroundColor: 'var(--danger-soft)',
                      border: '1px solid var(--danger-border)',
                      color: 'var(--danger)',
                    }}
                  >
                    <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span style={{ color: 'var(--text-primary)' }}>
                      {getPrivacySafeErrorMessage(
                        archiveParseError,
                        '压缩包解析失败，请核对密码或文件格式',
                        privacyMode,
                      )}
                    </span>
                  </div>
                )}

                {parsedLinks.length === 0 && archiveReport && (
                  <div className="space-y-2">
                    <div
                      className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed flex flex-wrap items-center gap-2"
                      style={{
                        backgroundColor: 'var(--info-soft)',
                        border: '1px solid var(--info-border)',
                        color: 'var(--text-primary)',
                      }}
                    >
                      <ShieldCheck className="w-4 h-4 shrink-0" style={{ color: 'var(--info)' }} />
                      <span className="tabular-nums">
                        已提取 {archiveReport.parsed_file_count} 个文本文件 · 已安全跳过{' '}
                        {archiveReport.skipped_non_text_count} 个非文本文件
                        {archiveReport.skipped_nested_archive_count > 0
                          ? ` · 已跳过 ${archiveReport.skipped_nested_archive_count} 个嵌套压缩包`
                          : ''}
                      </span>
                    </div>
                    {archiveReport.warnings && archiveReport.warnings.length > 0 && (
                      <div
                        role="alert"
                        className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed flex items-start gap-2"
                        style={{
                          backgroundColor: 'var(--warning-soft)',
                          border: '1px solid var(--warning-border)',
                          color: 'var(--warning)',
                        }}
                      >
                        <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                        <ul className="space-y-1 min-w-0" style={{ color: 'var(--text-primary)' }}>
                          {archiveReport.warnings.map((w, idx) => (
                            <li key={idx}>
                              {getPrivacySafeMessage(
                                '压缩包中部分条目已被安全跳过或受密码保护',
                                w,
                                privacyMode,
                              )}
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}
                  </div>
                )}

                <div className="space-y-1.5">
                  <label
                    htmlFor="prism-archive-password"
                    className="block text-xs font-medium"
                    style={{ color: 'var(--text-primary)' }}
                  >
                    压缩包密码（可选，留空自动尝试常见/文件名密码）
                  </label>
                  <div className="flex flex-col sm:flex-row sm:items-center gap-2">
                    <div className="flex items-center gap-2 flex-1 min-w-0">
                      <input
                        id="prism-archive-password"
                        type={showArchivePassword && !privacyMode ? 'text' : 'password'}
                        autoComplete="new-password"
                        data-1p-ignore="true"
                        data-lpignore="true"
                        data-bwignore="true"
                        data-form-type="other"
                        value={privacyMode ? (archivePassword ? '••••••••' : '') : archivePassword}
                        readOnly={privacyMode || submitting}
                        disabled={parsingFile || submitting}
                        onChange={(e) => {
                          if (!privacyMode && !submitting) {
                            draftVersionRef.current += 1
                            setArchivePassword(e.target.value)
                            invalidateParsedPreview(true)
                          }
                        }}
                        onKeyDown={(e) => {
                          if (
                            e.key === 'Enter' &&
                            !e.nativeEvent.isComposing &&
                            !parsingFile &&
                            !submitting &&
                            !privacyMode &&
                            selectedArchiveFile
                          ) {
                            e.preventDefault()
                            void handleReparseArchive()
                          }
                        }}
                        placeholder={
                          privacyMode
                            ? '••••••••（隐私脱敏模式已锁定）'
                            : '留空自动尝试常见/文件名密码，加密包请在此输入'
                        }
                        className="prism-input h-11 sm:h-10 px-3.5 text-base sm:text-sm"
                      />
                      <button
                        type="button"
                        data-touch-target="true"
                        disabled={privacyMode || parsingFile || submitting}
                        onClick={() => setShowArchivePassword((v) => !v)}
                        className="prism-btn-secondary h-11 w-11 sm:h-10 sm:w-10 rounded-xl inline-flex items-center justify-center shrink-0 disabled:opacity-45"
                        title={
                          privacyMode
                            ? '隐私脱敏模式已开启，禁止显示明文密码'
                            : showArchivePassword
                            ? '隐藏密码'
                            : '显示密码'
                        }
                        aria-label={
                          privacyMode
                            ? '隐私脱敏模式下禁止显示压缩包密码'
                            : showArchivePassword
                            ? '隐藏压缩包密码'
                            : '显示压缩包密码'
                        }
                      >
                        {showArchivePassword && !privacyMode ? (
                          <EyeOff className="w-4 h-4" />
                        ) : (
                          <Eye className="w-4 h-4" />
                        )}
                      </button>
                    </div>
                    <button
                      type="button"
                      data-touch-target="true"
                      disabled={parsingFile || submitting || privacyMode || !selectedArchiveFile}
                      onClick={() => void handleReparseArchive()}
                      className="prism-btn-secondary h-11 sm:h-10 min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 shrink-0 disabled:opacity-45"
                    >
                      {parsingFile ? (
                        <Loader2
                          data-loading-spinner="true"
                          className="w-3.5 h-3.5 animate-spin shrink-0"
                          style={{ color: 'var(--accent)' }}
                        />
                      ) : (
                        <RefreshCw
                          className="w-3.5 h-3.5 shrink-0"
                          style={{ color: 'var(--accent)' }}
                        />
                      )}
                      <span>{parsingFile ? '解析中…' : '重新解析'}</span>
                    </button>
                  </div>
                  <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                    密码仅用于本次内存提取白名单文本链接，不落盘、不写入配置或日志；遇到加密或部分跳过条目时可填写密码重新解析。
                  </p>
                </div>
              </section>
            </div>
          </div>
        </div>
      </div>

      {/* Multi-line Link Input */}
      <section className="prism-card prism-card-accent rounded-2xl space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <label
            htmlFor="download-raw-links"
            className="text-sm font-semibold flex items-center gap-2"
            style={{ color: 'var(--text-primary)' }}
          >
            <Link2 className="w-4 h-4" style={{ color: 'var(--accent)' }} />
            粘贴磁力 / 批量链接文本
          </label>
          <button
            type="button"
            data-touch-target="true"
            onClick={() => void handleParseText()}
            disabled={parsingText || submitting || !rawText.trim() || privacyMode}
            className="prism-btn-secondary h-11 sm:h-8 min-w-[116px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
          >
            {parsingText && (
              <Loader2
                data-loading-spinner="true"
                className="w-3.5 h-3.5 animate-spin shrink-0"
                style={{ color: 'var(--accent)' }}
              />
            )}
            <span>{parsingText ? '解析中…' : '智能识别预览'}</span>
          </button>
        </div>
        <textarea
          id="download-raw-links"
          rows={5}
          value={privacyMode ? (rawText.trim() ? maskText(rawText) : '') : rawText}
          readOnly={privacyMode || submitting}
          disabled={submitting}
          onChange={(e) => {
            if (!privacyMode && !submitting) {
              draftVersionRef.current += 1
              setInputSource('text')
              setRawText(e.target.value)
              invalidateParsedPreview(false)
            }
          }}
          placeholder={
            privacyMode
              ? '隐私脱敏模式已开启：链接文本已隐藏并锁定编辑（关闭顶栏隐私开关后可输入）'
              : '粘贴 magnet:? / ed2k:// / thunder:// / .torrent 链接\n支持多行混合粘贴，首尾非链接标题行会自动提取为子目录名'
          }
          className="prism-input p-3.5 text-base sm:text-xs font-mono leading-relaxed resize-y disabled:opacity-65"
        />
        <p className="text-xs leading-relaxed flex items-start gap-1.5" style={{ color: 'var(--text-secondary)' }}>
          <Info className="w-3.5 h-3.5 shrink-0 mt-0.5" style={{ color: 'var(--accent)' }} />
          <span>
            <strong>直投 vs. 预览：</strong>
            粘贴后可直接点底部「提交离线下载」一键全量投递；若需挑拣特定链接或核对自动提取的子目录名，请先点右上角「智能识别预览」。
          </span>
        </p>
      </section>

      {/* Parsed Preview Selection */}
      {parsedLinks.length > 0 && (
        <section
          className="prism-card rounded-2xl space-y-3.5"
          style={{ borderColor: 'var(--accent-border)' }}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2 text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
              <FileText className="w-4 h-4" style={{ color: 'var(--accent)' }} />
              <span className="tabular-nums">已识别 {parsedLinks.length} 条链接</span>
              <span className="text-xs font-normal" style={{ color: 'var(--text-secondary)' }}>
                {privacyMode ? maskResourceName(sourceLabel) : sourceLabel}
              </span>
              {quotaSnapshot && (
                <span
                  className="text-xs font-normal px-2 py-0.5 rounded-full tabular-nums"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    color: 'var(--text-secondary)',
                    border: '1px solid var(--border-control)',
                  }}
                >
                  剩余离线配额 {quotaSnapshot.surplus} / {quotaSnapshot.total}
                </span>
              )}
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                data-touch-target="true"
                disabled={submitting}
                onClick={toggleAll}
                className="prism-btn-secondary h-11 sm:h-8 px-3 sm:px-2.5 rounded-lg text-xs tabular-nums disabled:opacity-45"
              >
                {selectedIndexes.size === parsedLinks.length ? '取消全选' : '全选'} ({selectedIndexes.size}/{parsedLinks.length})
              </button>
              <button
                type="button"
                data-touch-target="true"
                disabled={submitting}
                onClick={() => {
                  if (submitting) return
                  draftVersionRef.current += 1
                  clearParsed()
                }}
                className="h-11 w-11 sm:h-8 sm:w-8 rounded-lg inline-flex items-center justify-center cursor-pointer transition-transform active:scale-[0.95] disabled:opacity-45"
                style={{ color: 'var(--danger)' }}
                title="清空预览"
                aria-label="清空解析预览"
              >
                <Trash2 className="w-4 h-4" />
              </button>
            </div>
          </div>

          {/* Archive whitelist extraction report & warnings */}
          {archiveReport && (
            <div className="space-y-2">
              <div
                className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed flex flex-wrap items-center gap-2"
                style={{
                  backgroundColor: 'var(--info-soft)',
                  border: '1px solid var(--info-border)',
                  color: 'var(--text-primary)',
                }}
              >
                <ShieldCheck className="w-4 h-4 shrink-0" style={{ color: 'var(--info)' }} />
                {archiveReport.archive_format && (
                  <span
                    className="text-xs font-mono font-semibold uppercase px-1.5 py-0.5 rounded-md shrink-0"
                    style={{
                      backgroundColor: 'var(--bg-surface)',
                      color: 'var(--info)',
                      border: '1px solid var(--info-border)',
                    }}
                  >
                    {archiveReport.archive_format}
                  </span>
                )}
                <span className="font-medium tabular-nums">
                  已提取 {archiveReport.parsed_file_count} 个文本文件 · 已安全跳过{' '}
                  {archiveReport.skipped_non_text_count} 个非文本文件
                  {archiveReport.skipped_nested_archive_count > 0
                    ? ` · 已跳过 ${archiveReport.skipped_nested_archive_count} 个嵌套压缩包`
                    : ''}
                </span>
                {archiveReport.password_used && (
                  <span
                    className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full shrink-0"
                    style={{
                      backgroundColor: 'var(--bg-surface)',
                      color: 'var(--text-primary)',
                      border: '1px solid var(--info-border)',
                    }}
                  >
                    <KeyRound className="w-3 h-3 shrink-0" style={{ color: 'var(--info)' }} />
                    已使用密码解压
                  </span>
                )}
              </div>

              {archiveReport.warnings && archiveReport.warnings.length > 0 && (
                <div
                  role="alert"
                  className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed flex items-start gap-2"
                  style={{
                    backgroundColor: 'var(--warning-soft)',
                    border: '1px solid var(--warning-border)',
                    color: 'var(--warning)',
                  }}
                >
                  <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                  <ul className="space-y-1 min-w-0" style={{ color: 'var(--text-primary)' }}>
                    {archiveReport.warnings.map((w, idx) => (
                      <li key={idx}>
                        {getPrivacySafeMessage(
                          '压缩包中部分条目已被安全跳过或受密码保护',
                          w,
                          privacyMode,
                        )}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}

          {/* Quota / Rate-limit warning from ParseResult */}
          {quotaWarning && (
            <div
              role="alert"
              className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed flex items-start gap-2"
              style={{
                backgroundColor: 'var(--warning-soft)',
                border: '1px solid var(--warning-border)',
                color: 'var(--warning)',
              }}
            >
              <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
              <span style={{ color: 'var(--text-primary)' }}>
                {getPrivacySafeMessage('当前离线配额或接口存在告警，请稍后核对后再提交', quotaWarning, privacyMode)}
              </span>
            </div>
          )}

          {/* Direct Main-Area Subfolder Editor when suggested_folder_name is detected */}
          {(suggestedFolderDetected || folderName.trim()) && (
            <div
              className="rounded-xl p-3 space-y-1.5"
              style={{
                backgroundColor: 'var(--bg-subtle)',
                border: '1px solid var(--border-subtle)',
              }}
            >
              <label
                htmlFor="download-inline-subfolder"
                className="block text-xs font-medium"
                style={{ color: 'var(--text-primary)' }}
              >
                本次批量下载子目录名{suggestedFolderDetected ? '（已从文本/文件名自动识别，可直接编辑）' : ''}
              </label>
              <input
                id="download-inline-subfolder"
                type="text"
                value={privacyMode ? maskResourceName(folderName) : folderName}
                readOnly={privacyMode || submitting}
                disabled={submitting}
                onChange={(e) => {
                  if (!privacyMode && !submitting) {
                    draftVersionRef.current += 1
                    setFolderName(e.target.value)
                  }
                }}
                placeholder={privacyMode ? '••••••（隐私脱敏模式已锁定）' : '留空则直接放入目标目录'}
                className="prism-input h-9 px-3 text-base sm:text-xs disabled:opacity-65"
              />
            </div>
          )}

          <div
            className="max-h-64 overflow-y-auto rounded-xl divide-y"
            style={{
              backgroundColor: 'var(--bg-subtle)',
              border: '1px solid var(--border-subtle)',
              borderColor: 'var(--border-subtle)',
            }}
          >
            {parsedLinks.map((item) => {
              const checked = selectedIndexes.has(item.index)
              return (
                <div
                  key={item.index}
                  role="checkbox"
                  aria-checked={checked}
                  tabIndex={0}
                  onClick={() => toggleIndex(item.index)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault()
                      toggleIndex(item.index)
                    }
                  }}
                  className="flex items-start gap-3 p-3 min-h-[44px] cursor-pointer transition-colors prism-row-hover"
                  style={{
                    backgroundColor: checked ? 'var(--accent-soft)' : 'transparent',
                    opacity: checked ? 1 : 0.62,
                    borderColor: 'var(--border-subtle)',
                  }}
                >
                  {checked ? (
                    <CheckSquare className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--accent)' }} />
                  ) : (
                    <Square className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--text-muted)' }} />
                  )}
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span
                        className="text-xs font-medium uppercase px-1.5 py-0.2 rounded shrink-0"
                        style={{
                          backgroundColor: 'var(--bg-surface)',
                          color: 'var(--text-secondary)',
                          border: '1px solid var(--border-control)',
                        }}
                      >
                        {item.kind}
                      </span>
                      <span className="text-xs font-medium truncate" style={{ color: 'var(--text-primary)' }}>
                        {privacyMode ? maskResourceName(item.display_name) : item.display_name}
                      </span>
                    </div>
                    <div className="text-xs font-mono truncate mt-0.5" style={{ color: 'var(--text-muted)' }}>
                      {privacyMode ? maskLink(item.link) : item.link}
                    </div>
                  </div>
                </div>
              )
            })}
          </div>
        </section>
      )}

      {/* Target Directory Radio Cards */}
      <section className="prism-card rounded-2xl space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
            <Folder className="w-4 h-4" style={{ color: 'var(--accent)' }} />
            目标保存目录
          </h2>
          {folderName.trim() && (
            <span
              className="text-xs font-mono px-2.5 py-0.5 rounded-full truncate max-w-[280px]"
              style={{
                backgroundColor: 'var(--accent-soft)',
                color: 'var(--accent)',
                border: '1px solid var(--accent-border)',
              }}
            >
              子目录：{privacyMode ? maskResourceName(folderName.trim()) : folderName.trim()}
            </span>
          )}
        </div>

        {flatFolders.length > 0 && (
          <div
            role="radiogroup"
            aria-label="选择分类目录"
            className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5"
          >
            {flatFolders.map((f) => {
              const active = savePath === f.path
              return (
                <button
                  key={f.path}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  disabled={submitting}
                  onClick={() => {
                    if (submitting) return
                    draftVersionRef.current += 1
                    userEditedPathRef.current = true
                    savePathSourceRef.current = 'manual'
                    setSavePath(f.path)
                  }}
                  className="text-left rounded-xl px-3.5 py-3 cursor-pointer transition-[background-color,border-color,transform] duration-150 active:scale-[0.98] flex items-start justify-between gap-2 disabled:opacity-55 disabled:cursor-not-allowed"
                  style={{
                    backgroundColor: active ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                    border: `1px solid ${active ? 'var(--accent-border)' : 'var(--border-control)'}`,
                  }}
                >
                  <div className="min-w-0">
                    <div className="text-xs font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                      {f.label}
                    </div>
                    <div className="text-xs font-mono truncate mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                      {privacyMode ? maskPath(f.path) : f.path}
                    </div>
                  </div>
                  {active && <Check className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--accent)' }} />}
                </button>
              )
            })}
          </div>
        )}

        <div className="space-y-1.5">
          <label htmlFor="download-save-path" className="block text-xs" style={{ color: 'var(--text-secondary)' }}>
            自定义 115 保存路径（默认带入上次记忆路径{privacyMode ? ' · 隐私模式下已脱敏并锁定编辑' : ''}）
          </label>
          <input
            id="download-save-path"
            type="text"
            value={privacyMode ? maskPath(savePath) : savePath}
            readOnly={privacyMode || submitting}
            disabled={submitting}
            onChange={(e) => {
              if (!privacyMode && !submitting) {
                draftVersionRef.current += 1
                userEditedPathRef.current = true
                savePathSourceRef.current = 'manual'
                setSavePath(e.target.value)
              }
            }}
            placeholder={privacyMode ? '/•••/•••（隐私脱敏模式已锁定）' : '/影视/电影/外语电影'}
            className="prism-input h-10 px-3.5 text-base sm:text-sm font-mono disabled:opacity-65"
          />
          <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
            目录命名规则：以 <code>/</code> 开头填写 115 网盘路径（不存在时自动创建）；若批量文本首尾包含非链接标题行，系统会自动提取为子目录名。
          </p>
        </div>
      </section>

      {/* Collapsible Advanced Options (Progressive Disclosure defaultOpen=false) */}
      <CollapsiblePanel
        title="高级投递选项"
        summary={`子目录名：${
          folderName.trim()
            ? privacyMode
              ? maskResourceName(folderName.trim())
              : folderName.trim()
            : '自动'
        } · 记住路径：${rememberPath ? '是' : '否'} · TG 通知：${notifyTg ? '开' : '关'}`}
        icon={<SlidersHorizontal className="w-4 h-4" />}
        defaultOpen={false}
      >
        <div className="space-y-4">
          <div className="space-y-1.5">
            <label htmlFor="download-subfolder" className="block text-xs" style={{ color: 'var(--text-secondary)' }}>
              批量下载子文件夹名（留空则自动生成或沿用标题行）
            </label>
            <input
              id="download-subfolder"
              type="text"
              value={privacyMode ? maskResourceName(folderName) : folderName}
              readOnly={privacyMode || submitting}
              disabled={submitting}
              onChange={(e) => {
                if (!privacyMode && !submitting) {
                  draftVersionRef.current += 1
                  setFolderName(e.target.value)
                }
              }}
              placeholder={privacyMode ? '••••••（隐私脱敏模式已锁定）' : '例如：2026-4K合集'}
              className="prism-input h-10 px-3.5 text-base sm:text-sm disabled:opacity-65"
            />
          </div>

          <div className="flex flex-col sm:flex-row sm:items-center gap-4 sm:gap-6">
            <ThemedCheckbox
              checked={rememberPath}
              onChange={(v) => {
                if (!submitting) {
                  draftVersionRef.current += 1
                  setRememberPath(v)
                }
              }}
              label="将本次保存目录记住为默认目录"
            />
            <ThemedCheckbox
              checked={notifyTg}
              onChange={(v) => {
                if (!submitting) {
                  draftVersionRef.current += 1
                  setNotifyTg(v)
                }
              }}
              label="下载完成后同步推送汇总到 Telegram"
            />
          </div>
        </div>
      </CollapsiblePanel>

      {/* Primary Submit Bar */}
      <div className="flex justify-end">
        <button
          type="button"
          data-touch-target="true"
          onClick={() => void handleSubmit()}
          disabled={
            submitting ||
            parsingFile ||
            parsingText ||
            authorized === false ||
            !identityVerified ||
            submitBlockedByFileMode
          }
          className="prism-btn-primary w-full sm:w-auto min-w-[176px] h-11 px-7 rounded-xl text-sm inline-flex items-center justify-center gap-2 disabled:opacity-55"
        >
          {submitting ? (
            <>
              <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin shrink-0" />
              <span>投递中…</span>
            </>
          ) : (
            <>
              <Send className="w-4 h-4 shrink-0" />
              <span>
                {parsedLinks.length > 0 ? `开始下载已选 (${selectedIndexes.size})` : '提交离线下载'}
              </span>
            </>
          )}
        </button>
      </div>
    </motion.div>
  )
}
