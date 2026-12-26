import React, { useEffect, useRef, useState } from 'react'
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
} from 'lucide-react'
import { toast } from 'sonner'
import { motion } from 'motion/react'
import {
  api,
  getCachedStatus,
  setCachedStatus,
  type CategoryFolder,
  type ParsedLink,
} from '@shared/api/client'
import {
  scrollToSettingAnchor,
  type RouteTab,
  type SettingsSection,
} from '@shared/hooks/useUrlRouter'
import {
  maskAccount,
  maskLink,
  maskPath,
  maskResourceName,
  maskText,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { CollapsiblePanel } from '@shared/components/CollapsiblePanel'
import { ThemedCheckbox } from '@shared/components/ThemedCheckbox'

interface Props {
  onNavigate: (tab: RouteTab, section?: SettingsSection) => void
  onTriggerQr?: () => void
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

  const [savePath, setSavePath] = useState(
    cachedStatus?.remembered_save_path || cachedStatus?.default_save_path || '',
  )
  const [categories, setCategories] = useState<CategoryFolder[]>(cachedStatus?.categories || [])
  const [notifyTg, setNotifyTg] = useState(Boolean(cachedStatus?.notify_tg_on_web_download ?? true))
  const [rememberPath, setRememberPath] = useState(true)
  const [statusLoaded, setStatusLoaded] = useState(Boolean(cachedStatus))
  const [authorized, setAuthorized] = useState(Boolean(cachedStatus?.authorized ?? true))
  const [canQrAuth, setCanQrAuth] = useState(cachedStatus?.can_qr_auth !== false)

  // Split file-parsing and text-parsing loading locks
  const [parsingFile, setParsingFile] = useState(false)
  const [parsingText, setParsingText] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [dragOver, setDragOver] = useState(false)
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const userEditedPathRef = useRef(false)

  useEffect(() => {
    let active = true
    api
      .status()
      .then((st) => {
        if (!active) return
        setCachedStatus(st)
        setStatusLoaded(true)
        setAuthorized(Boolean(st.authorized))
        setCanQrAuth(st.can_qr_auth !== false)
        setCategories(st.categories || [])
        setNotifyTg(Boolean(st.notify_tg_on_web_download))
        if (!userEditedPathRef.current) {
          setSavePath((prev) => prev || st.remembered_save_path || st.default_save_path || '')
        }
      })
      .catch(() => {})
    return () => {
      active = false
    }
  }, [])

  const applyParsedResult = (
    links: ParsedLink[],
    suggestedFolder: string,
    label: string,
    warning?: string | null,
  ) => {
    setParsedLinks(links)
    setSelectedIndexes(new Set(links.map((l) => l.index)))
    setSourceLabel(label)
    if (suggestedFolder) setFolderName(suggestedFolder)
    setQuotaWarning(warning || null)
  }

  const handleFileSelected = async (file: File) => {
    if (parsingFile) return
    setParsingFile(true)
    try {
      const res = await api.parseFile(file)
      if (!res.links || res.links.length === 0) {
        toast.error(`${res.doc_kind || '文件'} 中未检测到有效下载链接`)
        return
      }
      applyParsedResult(
        res.links,
        res.suggested_folder_name || '',
        `${res.doc_kind || '文件'} · ${res.file_name || file.name}`,
        res.quota_warning,
      )
      toast.success(`已识别 ${res.link_count} 个链接，确认勾选后即可投递`)
    } catch (err: any) {
      toast.error(err?.message || '文件解析失败')
    } finally {
      setParsingFile(false)
    }
  }

  const handleParseText = async () => {
    if (parsingText) return
    if (!rawText.trim()) {
      toast.error('请先粘贴包含链接的文本')
      return
    }
    setParsingText(true)
    try {
      const res = await api.parseText(rawText)
      if (!res.links || res.links.length === 0) {
        toast.error('未从文本中识别到 magnet / ed2k / thunder / torrent 链接')
        return
      }
      applyParsedResult(
        res.links,
        res.suggested_folder_name || '',
        '文本智能解析',
        res.quota_warning,
      )
      toast.success(`已识别 ${res.link_count} 个链接`)
    } catch (err: any) {
      toast.error(err?.message || '文本解析失败')
    } finally {
      setParsingText(false)
    }
  }

  const toggleIndex = (idx: number) => {
    setSelectedIndexes((prev) => {
      const next = new Set(prev)
      if (next.has(idx)) next.delete(idx)
      else next.add(idx)
      return next
    })
  }

  const toggleAll = () => {
    if (selectedIndexes.size === parsedLinks.length) {
      setSelectedIndexes(new Set())
    } else {
      setSelectedIndexes(new Set(parsedLinks.map((l) => l.index)))
    }
  }

  const clearParsed = () => {
    setParsedLinks([])
    setSelectedIndexes(new Set())
    setSourceLabel('')
    setFolderName('')
    setQuotaWarning(null)
  }

  const handleSubmit = async () => {
    if (submitting) return
    if (statusLoaded && !authorized) {
      toast.error('115 开放平台尚未授权，请先完成扫码绑定')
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
      toast.success(`已投递 ${res.accepted_count} 个任务至 ${maskPath(res.target_display_path, privacyMode)}`)
      setRawText('')
      clearParsed()
      onNavigate('tasks')
    } catch (err: any) {
      toast.error(err?.message || '提交下载失败')
    } finally {
      setSubmitting(false)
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
              className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 shrink-0"
            >
              <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              立即扫码授权
            </button>
          ) : (
            <button
              type="button"
              onClick={goConfigureAppId}
              className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 shrink-0"
            >
              <Settings className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              配置 115 AppID
            </button>
          )}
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
          <span>{privacyMode ? maskText(quotaWarning) : quotaWarning}</span>
        </div>
      )}

      {/* Two-Column High-Efficiency Dispatch Workbench */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-start">
        {/* Left Column: Links Input + File Dropzone + Parsed Preview */}
        <div className="lg:col-span-7 space-y-4">
          <section className="em-panel rounded-xl space-y-3">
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
                disabled={parsingText || !rawText.trim() || privacyMode}
                className="em-btn-secondary h-8 min-w-[106px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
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
              readOnly={privacyMode}
              onChange={(e) => {
                if (!privacyMode) setRawText(e.target.value)
              }}
              placeholder={
                privacyMode
                  ? '隐私脱敏模式已开启：链接文本已隐藏并锁定编辑（关闭顶栏隐私开关后可输入）'
                  : '粘贴 magnet:? / ed2k:// / thunder:// / .torrent 链接\n支持多行混合粘贴，首尾非链接标题行会自动提取为子目录名'
              }
              className="em-input p-3 text-base sm:text-xs font-mono leading-relaxed resize-y"
            />
            <p className="text-xs leading-relaxed flex items-start gap-1.5" style={{ color: 'var(--text-secondary)' }}>
              <Info className="w-3.5 h-3.5 shrink-0 mt-0.5" style={{ color: 'var(--accent)' }} />
              <span>
                命名规则：文本首尾非链接行（或上传的文件名）会自动作为批量子目录名；多条投递时将在目标路径下自动建同名子目录归档，单条则直接保存至目标路径。
              </span>
            </p>

            {/* Compact Drag-and-Drop File Bar (locked against re-entry while parsingFile) */}
            <div
              onDragOver={(e) => {
                e.preventDefault()
                if (!parsingFile) setDragOver(true)
              }}
              onDragLeave={() => setDragOver(false)}
              onDrop={(e) => {
                e.preventDefault()
                setDragOver(false)
                if (parsingFile) return
                const f = e.dataTransfer.files?.[0]
                if (f) void handleFileSelected(f)
              }}
              onClick={() => {
                if (!parsingFile) fileInputRef.current?.click()
              }}
              role="button"
              tabIndex={parsingFile ? -1 : 0}
              aria-disabled={parsingFile}
              onKeyDown={(e) => {
                if (parsingFile) return
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  fileInputRef.current?.click()
                }
              }}
              className={`rounded-xl border border-dashed px-4 py-3.5 flex items-center gap-3 transition-colors ${
                parsingFile ? 'cursor-wait opacity-70' : 'cursor-pointer'
              }`}
              style={{
                backgroundColor: dragOver && !parsingFile ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                borderColor: dragOver && !parsingFile ? 'var(--accent)' : 'var(--border-control)',
              }}
            >
              <input
                ref={fileInputRef}
                type="file"
                disabled={parsingFile}
                accept=".txt,.csv,.html,.htm,.xlsx,.xlsm,.xls,.torrent"
                className="hidden"
                onChange={(e) => {
                  const f = e.target.files?.[0]
                  if (f && !parsingFile) void handleFileSelected(f)
                  e.target.value = ''
                }}
              />
              <div
                className="w-9 h-9 rounded-lg flex items-center justify-center shrink-0"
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
              <div className="min-w-0">
                <div className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                  {parsingFile ? '正在解析上传文件，请稍候…' : '点击选择或将链接文件拖拽到此处'}
                </div>
                <div className="text-xs truncate mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                  支持 .txt · .csv · .html/.htm · .xlsx/.xlsm/.xls · .torrent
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
                    onClick={toggleAll}
                    className="em-btn-secondary h-7 px-2.5 rounded-lg text-xs tabular-nums"
                  >
                    {selectedIndexes.size === parsedLinks.length ? '取消全选' : '全选'} ({selectedIndexes.size}/{parsedLinks.length})
                  </button>
                  <button
                    type="button"
                    onClick={clearParsed}
                    className="em-btn-danger h-7 w-7 rounded-lg inline-flex items-center justify-center"
                    aria-label="清空预览列表"
                    title="清空预览"
                  >
                    <Trash2 className="w-3.5 h-3.5" />
                  </button>
                </div>
              </div>

              <div className="max-h-72 overflow-y-auto divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
                {parsedLinks.map((item) => {
                  const checked = selectedIndexes.has(item.index)
                  const kStyle = getKindStyle(item.kind)
                  return (
                    <div
                      key={item.index}
                      onClick={() => toggleIndex(item.index)}
                      className="flex items-start gap-2.5 px-3.5 py-2.5 cursor-pointer transition-colors"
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
                            className="text-[11px] font-semibold uppercase px-1.5 py-0.5 rounded shrink-0"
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
                className="text-xs font-medium hover:underline"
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
                      onClick={() => {
                        userEditedPathRef.current = true
                        setSavePath(f.path)
                      }}
                      className="text-left rounded-lg px-3 py-2.5 transition-colors active:scale-[0.98] flex items-start justify-between gap-2 cursor-pointer"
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
                  className="em-btn-secondary h-8 px-3 rounded-lg text-xs shrink-0"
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
                readOnly={privacyMode}
                onChange={(e) => {
                  if (!privacyMode) {
                    userEditedPathRef.current = true
                    setSavePath(e.target.value)
                  }
                }}
                placeholder={privacyMode ? '/•••/•••（隐私脱敏模式已锁定）' : '/影视/电影/外语电影'}
                className="em-input h-9 px-3 text-base sm:text-xs font-mono"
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
                  readOnly={privacyMode}
                  onChange={(e) => {
                    if (!privacyMode) setFolderName(e.target.value)
                  }}
                  placeholder={privacyMode ? '••••••（隐私脱敏模式已锁定）' : '留空则按默认规则自动归档'}
                  className="em-input h-9 px-3 text-base sm:text-xs"
                />
              </div>
            )}

            <button
              type="button"
              onClick={() => void handleSubmit()}
              disabled={submitting || (statusLoaded && !authorized)}
              className="em-btn-primary w-full h-10 rounded-xl text-sm inline-flex items-center justify-center gap-2 disabled:opacity-55"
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
                  readOnly={privacyMode}
                  onChange={(e) => {
                    if (!privacyMode) setFolderName(e.target.value)
                  }}
                  placeholder={privacyMode ? '••••••（隐私脱敏模式已锁定）' : '例如：2026-4K合集'}
                  className="em-input h-9 px-3 text-base sm:text-xs"
                />
              </div>

              <div className="space-y-3 pt-1">
                <ThemedCheckbox
                  checked={rememberPath}
                  onChange={setRememberPath}
                  label="将本次保存路径记住为默认下载目录"
                  description="下次打开下载页或快速投递台时自动预填该目录"
                />

                <ThemedCheckbox
                  checked={notifyTg}
                  onChange={setNotifyTg}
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
