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
  Settings,
  Info,
  FileArchive,
  ShieldCheck,
  RefreshCw,
  KeyRound,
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
  onNavigate: (tab: RouteTab, section?: SettingsSection) => void
  onTriggerQr?: () => void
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

function getKindStyle(kind: string) {
  switch (kind) {
    case 'magnet':
      return { bg: 'var(--accent-soft)', fg: 'var(--accent-ink)', border: 'var(--accent-border)' }
    case 'ed2k':
      return { bg: 'var(--warning-soft)', fg: 'var(--warning)', border: 'var(--warning-border)' }
    case 'thunder':
      return { bg: 'var(--info-soft)', fg: 'var(--info)', border: 'var(--info-border)' }
    case 'torrent':
      return { bg: 'var(--success-soft)', fg: 'var(--success)', border: 'var(--success-border)' }
    default:
      return { bg: 'var(--bg-subtle)', fg: 'var(--text-secondary)', border: 'var(--border-subtle)' }
  }
}

export default function DownloadPage({ onNavigate, onTriggerQr }: Props) {
  const { privacyMode } = usePrivacyMode()
  const cachedStatus = getCachedStatus()

  const [rawText, setRawText] = useState('')
  const [parsedLinks, setParsedLinks] = useState<ParsedLink[]>([])
  const [selectedIndexes, setSelectedIndexes] = useState<Set<number>>(new Set())
  const [sourceLabel, setSourceLabel] = useState('')
  const [folderName, setFolderName] = useState('')
  const [quotaWarning, setQuotaWarning] = useState<string | null>(null)
  const [selectedArchiveFile, setSelectedArchiveFile] = useState<File | null>(null)
  const [archivePassword, setArchivePassword] = useState('')
  const [showArchivePassword, setShowArchivePassword] = useState(false)
  const [archiveParseError, setArchiveParseError] = useState<string | null>(null)
  const [archiveReport, setArchiveReport] = useState<ArchiveParseReport | null>(null)

  // P1-03C: Never trust stale cached account identity/paths on mount; require this mount's live api.status()
  // to verify current UID and populate default_save_path before enabling submission!
  const [savePath, setSavePath] = useState('')
  const [categories, setCategories] = useState<CategoryFolder[]>([])
  const [notifyTg, setNotifyTg] = useState(Boolean(cachedStatus?.notify_tg_on_web_download ?? true))
  const [rememberPath, setRememberPath] = useState(true)
  const [statusLoaded, setStatusLoaded] = useState(Boolean(cachedStatus))
  const [statusConfirmed, setStatusConfirmed] = useState(false)
  const [authorized, setAuthorized] = useState(Boolean(cachedStatus?.authorized ?? true))
  const [identityVerified, setIdentityVerified] = useState<boolean>(false)
  const [canQrAuth, setCanQrAuth] = useState(cachedStatus?.can_qr_auth !== false)

  // Split file-parsing and text-parsing loading locks + explicit input source (P1-05)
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
    setQuotaWarning(null)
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
        setStatusLoaded(true)
        setAuthorized(Boolean(st.authorized))
        setCanQrAuth(st.can_qr_auth !== false)
        setNotifyTg(Boolean(st.notify_tg_on_web_download))

        // P1-03C: Wipe form on identity loss, A -> B switch, OR unknown -> first confirmed B!
        const accountChangedOrLost = !hasVerifiedScope || prevVerified !== incomingScope
        const nextDefaultPath = hasVerifiedScope
          ? st.remembered_save_path || st.default_save_path || ''
          : ''

        setIdentityVerified(hasVerifiedScope)
        setStatusConfirmed(true)
        setCategories(hasVerifiedScope ? st.categories || [] : [])
        if (accountChangedOrLost) {
          resetForAccountTransition(nextDefaultPath)
        } else {
          defaultSavePathRef.current = nextDefaultPath
          if (!userEditedPathRef.current && savePathSourceRef.current === 'default') {
            setSavePath(nextDefaultPath)
          }
        }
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
    report?: ArchiveParseReport | null,
  ) => {
    setParsedLinks(links)
    setSelectedIndexes(new Set(links.map((l) => l.index)))
    setSourceLabel(label)
    setFolderName(suggestedFolder)
    setQuotaWarning(warning || null)
    setArchiveReport(report ?? null)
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
    setQuotaWarning(null)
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
        setQuotaWarning(res.quota_warning || null)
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
        report,
      )
      toast.success(`已识别 ${res.link_count} 个链接，确认勾选后即可投递`)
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
        '文本智能解析',
        res.quota_warning,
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
    if (statusLoaded && !authorized) {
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
          `已投递 ${res.accepted_count} 个任务至 ${maskPath(res.target_display_path, livePrivacy)}`,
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
      toast.success(`已投递 ${res.accepted_count} 个任务至 ${maskPath(res.target_display_path, livePrivacy)}`)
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
        label: catLabel + (pm.name && pm.name !== cat.display_name ? ` / ${subLabel}` : ''),
        path: pm.path,
      }
    }),
  )

  const goConfigureCategories = () => {
    onNavigate('settings', 'core')
    scrollToSettingAnchor('category-folder')
  }

  const goConfigureAppId = () => {
    onNavigate('settings', 'core')
    scrollToSettingAnchor('app-id-115')
  }

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
      className="space-y-4"
    >
      {/* Prominent 115 Unauthorized Guidance Banner */}
      {statusLoaded && !authorized && (
        <div
          role="alert"
          className="rounded-xl px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-xs"
          style={{
            backgroundColor: 'var(--warning-soft)',
            border: '1px solid var(--warning-border)',
            color: 'var(--warning)',
          }}
        >
          <div className="flex items-start gap-2.5 min-w-0 flex-1">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <div className="space-y-0.5">
              <div className="font-semibold">115 开放平台尚未授权</div>
              <div className="leading-relaxed" style={{ color: 'var(--text-primary)' }}>
                {canQrAuth
                  ? '离线下载投递前需先绑定 115 账号；可先预览解析链接，但提交投递前请先完成扫码授权。'
                  : '尚未配置 115 开放平台 AppID，请先前往核心凭证填写 AppID 后再完成扫码授权。'}
              </div>
            </div>
          </div>
          {canQrAuth ? (
            <button
              type="button"
              onClick={() => (onTriggerQr ? onTriggerQr() : onNavigate('dashboard'))}
              className="em-btn-secondary em-coarse-target h-11 sm:h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 shrink-0"
            >
              <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              立即扫码授权
            </button>
          ) : (
            <button
              type="button"
              onClick={goConfigureAppId}
              className="em-btn-secondary em-coarse-target h-11 sm:h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 shrink-0"
            >
              <Settings className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              配置 115 AppID
            </button>
          )}
        </div>
      )}

      {/* P1-03C: Unknown 115 Account Identity Guard Banner */}
      {statusConfirmed && (!statusLoaded || authorized) && !identityVerified && (
        <div
          role="alert"
          className="rounded-xl px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-xs"
          style={{
            backgroundColor: 'var(--warning-soft)',
            border: '1px solid var(--warning-border)',
            color: 'var(--warning)',
          }}
        >
          <div className="flex items-start gap-2.5 min-w-0 flex-1">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <div className="space-y-0.5">
              <div className="font-semibold">115 账号身份待确认，请先刷新状态</div>
              <div className="leading-relaxed" style={{ color: 'var(--text-primary)' }}>
                为避免跨账号误投递，需先确认当前 115 账号 UID 后才允许提交离线下载。
              </div>
            </div>
          </div>
          <button
            type="button"
            onClick={() => void loadAccountStatus(true)}
            className="em-btn-secondary em-coarse-target h-11 sm:h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 shrink-0"
          >
            <RefreshCw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
            刷新账号状态
          </button>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg sm:text-xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
            添加离线下载
          </h1>
          <p className="text-xs mt-0.5 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
            支持免预览直投（粘贴后直接点「提交离线下载」），或先点「智能识别预览」筛选条目并核查配额余量
          </p>
        </div>
      </div>

      {/* Quota Warning Banner returned by ParseResult */}
      {quotaWarning && (
        <div
          role="alert"
          className="rounded-xl px-4 py-2.5 flex items-start gap-2.5 text-xs leading-relaxed"
          style={{
            backgroundColor: 'var(--warning-soft)',
            border: '1px solid var(--warning-border)',
            color: 'var(--warning)',
          }}
        >
          <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
          <span>
            {getPrivacySafeMessage('当前离线配额或接口存在告警，请稍后核对后再提交', quotaWarning, privacyMode)}
          </span>
        </div>
      )}

      {/* Two-Column High-Efficiency Dispatch Workbench */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-start">
        {/* Left Column: Links Input + File Dropzone + Parsed Preview */}
        <div className="lg:col-span-7 space-y-4 min-w-0">
          <section className="em-panel rounded-xl space-y-3 min-w-0 overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <label
                htmlFor="em-download-links"
                className="text-sm font-semibold flex items-center gap-2"
                style={{ color: 'var(--text-primary)' }}
              >
                <Link2 className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                磁力 / ed2k / 批量链接录入
              </label>
              <button
                type="button"
                onClick={() => void handleParseText()}
                disabled={parsingText || submitting || !rawText.trim() || privacyMode}
                className="em-btn-secondary em-coarse-target h-11 sm:h-8 min-w-[106px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
              >
                {parsingText && (
                  <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                )}
                <span>{parsingText ? '识别中…' : '智能识别预览'}</span>
              </button>
            </div>
            <textarea
              id="em-download-links"
              rows={7}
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
              className="em-input p-3 text-base sm:text-xs font-mono leading-relaxed resize-y disabled:opacity-65"
            />
            <p className="text-xs leading-relaxed flex items-start gap-1.5" style={{ color: 'var(--text-secondary)' }}>
              <Info className="w-3.5 h-3.5 shrink-0 mt-0.5" style={{ color: 'var(--accent)' }} />
              <span>
                命名规则：文本首尾非链接行（或上传的文件名）会自动作为批量子目录名；多条投递时将在目标路径下自动建同名子目录归档，单条则直接保存至目标路径。
              </span>
            </p>

            {/* Compact Drag-and-Drop File Bar + Smooth Archive Password Sub-Panel (zero phantom gap) */}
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
                className={`rounded-xl border border-dashed px-4 py-3.5 flex items-start gap-3 transition-colors ${
                  parsingFile || submitting ? 'cursor-not-allowed opacity-70' : 'cursor-pointer'
                }`}
                style={{
                  backgroundColor: dragOver && !parsingFile && !submitting ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                  borderColor: dragOver && !parsingFile && !submitting ? 'var(--accent)' : 'var(--border-control)',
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
                    if (f && !parsingFile && !submitting) void handleFileSelected(f)
                    e.target.value = ''
                  }}
                />
                <div
                  className="w-9 h-9 rounded-lg flex items-center justify-center shrink-0 mt-0.5"
                  style={{
                    backgroundColor: 'var(--bg-surface)',
                    color: 'var(--accent)',
                    border: '1px solid var(--border-control)',
                  }}
                >
                  {parsingFile ? (
                    <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin" />
                  ) : (
                    <Upload className="w-4 h-4" />
                  )}
                </div>
                <div className="min-w-0 flex-1 space-y-0.5 overflow-hidden">
                  <div className="text-xs font-semibold break-words" style={{ color: 'var(--text-primary)' }}>
                    {parsingFile
                      ? '正在解析上传文件，请稍候…'
                      : '点击选择或将链接文档 / 压缩包拖拽到此处'}
                  </div>
                  <div className="text-xs leading-relaxed break-words" style={{ color: 'var(--text-secondary)' }}>
                    支持 .txt · .csv · .html · .htm · .xlsx · .xlsm · .xls · .torrent 与 ≤10MB 压缩包（.zip · .rar · .7z · .tar · .tar.gz · .tgz · .tar.bz2 · .tar.xz）；压缩包仅白名单提取内部文本链接，自动过滤视频与可执行文件
                  </div>
                </div>
              </div>

              {/* Smooth 0fr -> 1fr Archive Password Sub-Panel */}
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
                    <div
                      className="rounded-xl p-3.5 space-y-2.5"
                      style={{
                        backgroundColor: 'var(--bg-subtle)',
                        border: `1px solid ${
                          archiveParseError ? 'var(--danger-border)' : 'var(--border-subtle)'
                        }`,
                      }}
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-2 min-w-0">
                          <FileArchive
                            className="w-4 h-4 shrink-0"
                            style={{ color: 'var(--accent)' }}
                          />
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
                                backgroundColor: 'var(--bg-surface)',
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
                          disabled={parsingFile || submitting}
                          onClick={handleClearArchiveSelection}
                          className="em-btn-secondary em-coarse-target h-11 w-11 sm:h-7 sm:w-7 rounded-lg inline-flex items-center justify-center shrink-0 disabled:opacity-45"
                          title="移除已选压缩包"
                          aria-label="移除已选压缩包"
                        >
                          <X className="w-3.5 h-3.5" />
                        </button>
                      </div>

                      {archiveParseError && (
                        <div
                          role="alert"
                          className="rounded-lg px-3 py-2 text-xs leading-relaxed flex items-start gap-2"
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
                            className="rounded-lg px-3 py-2 text-xs leading-relaxed flex flex-wrap items-center gap-2"
                            style={{
                              backgroundColor: 'var(--info-soft)',
                              border: '1px solid var(--info-border)',
                              color: 'var(--text-primary)',
                            }}
                          >
                            <ShieldCheck
                              className="w-4 h-4 shrink-0"
                              style={{ color: 'var(--info)' }}
                            />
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
                              className="rounded-lg px-3 py-2 text-xs leading-relaxed flex items-start gap-2"
                              style={{
                                backgroundColor: 'var(--warning-soft)',
                                border: '1px solid var(--warning-border)',
                                color: 'var(--warning)',
                              }}
                            >
                              <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                              <ul
                                className="space-y-1 min-w-0"
                                style={{ color: 'var(--text-primary)' }}
                              >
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
                          htmlFor="em-archive-password"
                          className="block text-xs font-medium"
                          style={{ color: 'var(--text-primary)' }}
                        >
                          压缩包密码（可选，留空自动尝试常见/文件名密码）
                        </label>
                        <div className="flex flex-col sm:flex-row sm:items-center gap-2">
                          <div className="flex items-center gap-2 flex-1 min-w-0">
                            <input
                              id="em-archive-password"
                              type={showArchivePassword && !privacyMode ? 'text' : 'password'}
                              autoComplete="new-password"
                              data-1p-ignore="true"
                              data-lpignore="true"
                              data-bwignore="true"
                              data-form-type="other"
                              value={
                                privacyMode ? (archivePassword ? '••••••••' : '') : archivePassword
                              }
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
                              className="em-input h-11 sm:h-9 px-3 text-base sm:text-sm"
                              style={{ backgroundColor: 'var(--bg-surface)' }}
                            />
                            <button
                              type="button"
                              disabled={privacyMode || parsingFile || submitting}
                              onClick={() => setShowArchivePassword((v) => !v)}
                              className="em-btn-secondary em-coarse-target h-11 w-11 sm:h-9 sm:w-9 rounded-lg inline-flex items-center justify-center shrink-0 disabled:opacity-45"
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
                            disabled={parsingFile || submitting || privacyMode || !selectedArchiveFile}
                            onClick={() => void handleReparseArchive()}
                            className="em-btn-secondary em-coarse-target h-11 sm:h-9 min-w-[110px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 shrink-0 disabled:opacity-45"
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
                          密码仅用于本次内存提取白名单文本，不会写入配置或日志；遇到加密文件或提取不全时可填写密码重新解析。
                        </p>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </section>

          {/* Parsed Links Selection Table */}
          {parsedLinks.length > 0 && (
            <section className="em-table-shell rounded-xl">
              <div
                className="px-4 py-2.5 flex flex-wrap items-center justify-between gap-2"
                style={{ borderBottom: '1px solid var(--border-subtle)' }}
              >
                <div className="flex flex-wrap items-center gap-2 text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                  <FileText className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                  <span className="tabular-nums">已识别 {parsedLinks.length} 条链接</span>
                  <span className="font-normal" style={{ color: 'var(--text-muted)' }}>
                    {privacyMode ? maskResourceName(sourceLabel) : sourceLabel}
                  </span>
                </div>
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={toggleAll}
                    className="em-btn-secondary em-coarse-target h-11 sm:h-7 px-3 sm:px-2.5 rounded-lg text-xs tabular-nums disabled:opacity-45"
                  >
                    {selectedIndexes.size === parsedLinks.length ? '取消全选' : '全选'} ({selectedIndexes.size}/{parsedLinks.length})
                  </button>
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={() => {
                      if (submitting) return
                      draftVersionRef.current += 1
                      clearParsed()
                    }}
                    className="em-btn-danger em-coarse-target h-11 w-11 sm:h-7 sm:w-7 rounded-lg inline-flex items-center justify-center disabled:opacity-45"
                    aria-label="清空预览列表"
                    title="清空预览"
                  >
                    <Trash2 className="w-3.5 h-3.5" />
                  </button>
                </div>
              </div>

              {/* Archive whitelist extraction report & warnings */}
              {archiveReport && (
                <div
                  className="px-4 py-2.5 space-y-2"
                  style={{
                    borderBottom: '1px solid var(--border-subtle)',
                    backgroundColor: 'var(--info-soft)',
                  }}
                >
                  <div
                    className="flex flex-wrap items-center gap-2 text-xs leading-relaxed"
                    style={{ color: 'var(--text-primary)' }}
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
                      className="rounded-lg px-3 py-2 text-xs leading-relaxed flex items-start gap-2"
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

              <div className="max-h-72 overflow-y-auto divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
                {parsedLinks.map((item) => {
                  const checked = selectedIndexes.has(item.index)
                  const kStyle = getKindStyle(item.kind)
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
                      className="flex items-start gap-2.5 px-3.5 py-2.5 min-h-[44px] cursor-pointer transition-colors"
                      style={{
                        backgroundColor: checked ? 'var(--accent-soft)' : 'transparent',
                        opacity: checked ? 1 : 0.6,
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
                            className="text-xs font-semibold uppercase px-1.5 py-0.5 rounded shrink-0"
                            style={{
                              backgroundColor: kStyle.bg,
                              color: kStyle.fg,
                              border: `1px solid ${kStyle.border}`,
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
        </div>

        {/* Right Column: Category Radio Cards + Custom Path + Direct Suggested Folder + Collapsible Advanced + Submit */}
        <div className="lg:col-span-5 space-y-4">
          <section className="em-panel rounded-xl space-y-3.5">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
                <Folder className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                目标保存目录
              </h2>
              <button
                type="button"
                onClick={goConfigureCategories}
                className="em-coarse-target inline-flex items-center justify-center h-11 sm:h-auto min-w-[44px] sm:min-w-0 px-2 sm:px-0 -mr-2 sm:mr-0 rounded-lg text-xs font-medium hover:underline"
                style={{ color: 'var(--accent-ink)' }}
              >
                管理分类
              </button>
            </div>

            {flatFolders.length > 0 ? (
              <div
                role="radiogroup"
                aria-label="选择 115 分类目录"
                className="grid grid-cols-1 sm:grid-cols-2 gap-2"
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
                      className="text-left rounded-lg px-3 py-2.5 transition-colors active:scale-[0.98] flex items-start justify-between gap-2 cursor-pointer disabled:opacity-55 disabled:cursor-not-allowed"
                      style={{
                        backgroundColor: active ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                        border: `1px solid ${active ? 'var(--accent)' : 'var(--border-control)'}`,
                      }}
                    >
                      <div className="min-w-0">
                        <div className="text-xs font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                          {f.label}
                        </div>
                        <div className="text-xs font-mono truncate mt-0.5" style={{ color: 'var(--text-muted)' }}>
                          {privacyMode ? maskPath(f.path) : f.path}
                        </div>
                      </div>
                      {active && <Check className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--accent)' }} />}
                    </button>
                  )
                })}
              </div>
            ) : (
              <div
                className="rounded-xl p-3.5 flex flex-wrap items-center justify-between gap-2.5 text-xs"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  border: '1px dashed var(--border-control)',
                  color: 'var(--text-secondary)',
                }}
              >
                <span>暂未配置快捷分类目录，可在下方手填路径或前往添加常用分类。</span>
                <button
                  type="button"
                  onClick={goConfigureCategories}
                  className="em-btn-secondary em-coarse-target h-11 sm:h-8 px-3 rounded-lg text-xs shrink-0"
                >
                  前往配置分类
                </button>
              </div>
            )}

            <div className="space-y-1.5 pt-1">
              <label htmlFor="em-download-path" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                115 目标保存路径{privacyMode ? '（隐私模式下已脱敏并锁定编辑）' : ''}
              </label>
              <input
                id="em-download-path"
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
                className="em-input h-9 px-3 text-base sm:text-xs font-mono disabled:opacity-65"
              />
            </div>

            {/* Directly editable suggested_folder_name in main area whenever parsed or filled */}
            {(parsedLinks.length > 0 || folderName.trim().length > 0) && (
              <div
                className="space-y-1.5 pt-2"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <label
                  htmlFor="em-download-subfolder-main"
                  className="block text-xs font-medium"
                  style={{ color: 'var(--text-secondary)' }}
                >
                  批量子目录名（识别自标题/文件名，可直接修改或清空）
                </label>
                <input
                  id="em-download-subfolder-main"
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
                  placeholder={privacyMode ? '••••••（隐私脱敏模式已锁定）' : '留空则按默认规则自动归档'}
                  className="em-input h-9 px-3 text-base sm:text-xs disabled:opacity-65"
                />
              </div>
            )}

            <button
              type="button"
              onClick={() => void handleSubmit()}
              disabled={
                submitting ||
                parsingFile ||
                parsingText ||
                (statusLoaded && !authorized) ||
                !identityVerified ||
                submitBlockedByFileMode
              }
              className="em-btn-primary em-coarse-target w-full h-11 sm:h-10 rounded-xl text-sm inline-flex items-center justify-center gap-2 disabled:opacity-55"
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
          </section>

          <CollapsiblePanel
            title="高级投递选项"
            summary={`子目录：${
              folderName.trim()
                ? privacyMode
                  ? maskResourceName(folderName.trim())
                  : folderName.trim()
                : '自动'
            } · 记住路径：${rememberPath ? '是' : '否'} · TG 通知：${notifyTg ? '开' : '关'}`}
            icon={<SlidersHorizontal className="w-4 h-4" />}
            defaultOpen={false}
          >
            <div className="space-y-3.5">
              <div className="space-y-1.5">
                <label htmlFor="em-download-subfolder" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                  批量下载子文件夹名（留空自动生成或沿用标题行）
                </label>
                <input
                  id="em-download-subfolder"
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
                  className="em-input h-9 px-3 text-base sm:text-xs disabled:opacity-65"
                />
              </div>

              <div className="space-y-3 pt-1">
                <ThemedCheckbox
                  checked={rememberPath}
                  onChange={(v) => {
                    if (!submitting) {
                      draftVersionRef.current += 1
                      setRememberPath(v)
                    }
                  }}
                  label="将本次保存路径记住为默认下载目录"
                  description="下次打开下载页或快速投递台时自动预填该目录"
                />

                <ThemedCheckbox
                  checked={notifyTg}
                  onChange={(v) => {
                    if (!submitting) {
                      draftVersionRef.current += 1
                      setNotifyTg(v)
                    }
                  }}
                  label="离线下载完成后同步推送汇总至 Telegram"
                  description="仅当 Telegram Bot 已启用并在线时推送"
                />
              </div>
            </div>
          </CollapsiblePanel>
        </div>
      </div>
    </motion.div>
  )
}
