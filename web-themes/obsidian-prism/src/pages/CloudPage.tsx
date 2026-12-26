import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  Trash2,
  CheckCircle2,
  AlertCircle,
  AlertTriangle,
  Clock,
  CheckSquare,
  Square,
  ListChecks,
  Search,
  X,
  RefreshCw,
  QrCode,
  ShieldCheck,
  Cloud,
  FolderArchive,
} from 'lucide-react'
import { toast } from 'sonner'
import { motion } from 'motion/react'
import {
  api,
  clearCloudClientCache,
  getCachedCloudPage,
  getLastCloudPage,
  setCachedCloudPage,
  type ClearCloudFlag,
  type CloudTasksResponse,
} from '@shared/api/client'
import {
  scrollToSettingAnchor,
  type RouteTab,
  type SettingsSection,
  type TaskFilter,
} from '@shared/hooks/useUrlRouter'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { SegmentedControl } from '@shared/components/SegmentedControl'
import {
  maskLink,
  maskResourceName,
  maskText,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { RefreshControlBar } from '../components/RefreshControlBar'
import { PaginationBar } from '../components/PaginationBar'
import { CloudFilesBrowser } from '../components/CloudFilesBrowser'

export type CloudSubView = 'tasks' | 'files'

interface Props {
  view?: CloudSubView
  onViewChange?: (next: CloudSubView) => void
  onNavigate?: (
    tab: RouteTab,
    section?: SettingsSection,
    replace?: boolean,
    taskFilter?: TaskFilter,
  ) => void
  onRequestQrAuth?: () => void
}

interface CloudConfirmAction {
  title: string
  description: string
  targetLabel?: string
  consequences?: string[]
  confirmLabel: string
  tone: 'danger' | 'warning'
  run: () => Promise<void>
}

export default function CloudPage({ view, onViewChange, onNavigate, onRequestQrAuth }: Props) {
  const { privacyMode } = usePrivacyMode()
  const [localView, setLocalView] = useState<CloudSubView>(() => {
    if (view) return view
    if (typeof window !== 'undefined') {
      return new URLSearchParams(window.location.search).get('view') === 'files' ? 'files' : 'tasks'
    }
    return 'tasks'
  })
  const activeView: CloudSubView = view ?? localView

  const handleSubViewChange = (next: CloudSubView) => {
    if (next === activeView) return
    if (onViewChange) {
      onViewChange(next)
      return
    }
    setLocalView(next)
    try {
      const url = new URL(window.location.href)
      if (next === 'files') url.searchParams.set('view', 'files')
      else url.searchParams.delete('view')
      window.history.replaceState(window.history.state, '', url.toString())
    } catch {}
  }

  const initialPage = getLastCloudPage()
  const initialCache = getCachedCloudPage(initialPage)

  const [page, setPage] = useState(initialPage)
  const [data, setData] = useState<CloudTasksResponse | null>(initialCache)
  const [loading, setLoading] = useState(!initialCache)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [busyHash, setBusyHash] = useState<string | null>(null)

  // 200ms debounced local filter
  const [filterInput, setFilterInput] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')

  // Request sequence guard prevents fast page clicks from rendering out-of-order responses
  const reqSeqRef = useRef(0)

  // On-demand batch mode (default OFF for uncluttered browsing)
  const [batchMode, setBatchMode] = useState(false)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [batchBusy, setBatchBusy] = useState(false)

  // Unified DangerConfirmModal
  const [confirmState, setConfirmState] = useState<CloudConfirmAction | null>(null)
  const [confirmBusy, setConfirmBusy] = useState(false)

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(filterInput.trim().toLowerCase())
    }, 200)
    return () => window.clearTimeout(timer)
  }, [filterInput])

  const load = async (targetPage = page, force = false) => {
    if (!force) {
      const mem = getCachedCloudPage(targetPage)
      if (mem) {
        reqSeqRef.current += 1
        setData(mem)
        setPage(mem.page || targetPage)
        setSelected(new Set())
        setLoadError(null)
        setLoading(false)
        return
      }
    }

    const seq = ++reqSeqRef.current
    setLoading(true)
    setLoadError(null)
    try {
      const res = await api.cloudTasks(targetPage, force)
      if (seq !== reqSeqRef.current) return

      const resolvedPage = res.page || targetPage
      // Rate-limit preservation: keep previously cached list intact when throttled
      if (res.rate_limited) {
        const prev = getCachedCloudPage(resolvedPage) || data
        const merged: CloudTasksResponse = prev
          ? {
              ...prev,
              rate_limited: true,
              error_code: res.error_code,
              error: res.error || prev.error,
              updated_text: res.updated_text || prev.updated_text,
            }
          : res
        setData(merged)
        toast.warning(res.error || '115 云端任务接口触发限流，已沿用上次缓存列表')
      } else {
        if (res.ok) setCachedCloudPage(resolvedPage, res)
        setData(res)
        setPage(resolvedPage)
        setSelected(new Set())
      }
    } catch (err: any) {
      if (seq !== reqSeqRef.current) return
      const msg = err?.message || '获取 115 云端任务失败'
      setLoadError(msg)
      toast.error(msg)
    } finally {
      if (seq === reqSeqRef.current) {
        setLoading(false)
      }
    }
  }

  useEffect(() => {
    if (activeView === 'tasks' && !getCachedCloudPage(page) && !data) {
      void load(page, false)
    }
  }, [activeView])

  const handleOpenCookieSettings = () => {
    if (onNavigate) {
      onNavigate('settings', 'core')
    }
    scrollToSettingAnchor('cloud-extract-cookie')
  }

  const tasks = data?.tasks || []
  const filteredTasks = useMemo(() => {
    if (!debouncedQuery) return tasks
    return tasks.filter((t) => {
      const hay = `${t.name || ''} ${t.status_label || ''} ${t.info_hash || ''}`.toLowerCase()
      return hay.includes(debouncedQuery)
    })
  }, [tasks, debouncedQuery])

  const isUnavailable =
    Boolean(loadError && !data) || Boolean(data && !data.ok && !data.rate_limited)

  const selectableHashes = filteredTasks
    .map((t) => t.info_hash)
    .filter((h): h is string => Boolean(h))
  const allSelected = selectableHashes.length > 0 && selectableHashes.every((h) => selected.has(h))
  const selectedCount = selected.size

  const toggleSelect = (infoHash: string) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(infoHash)) next.delete(infoHash)
      else next.add(infoHash)
      return next
    })
  }

  const toggleSelectAll = () => {
    if (allSelected) setSelected(new Set())
    else setSelected(new Set(selectableHashes))
  }

  const requestDeleteSingle = (infoHash: string, name: string, deleteSource: boolean) => {
    setConfirmState({
      title: deleteSource ? '删除云端任务及网盘源文件' : '仅移除云端任务记录',
      description: deleteSource
        ? '此操作会同时删除 115 网盘中对应的已下载源文件，删除后不可直接撤销。'
        : '仅从 115 离线任务列表移除记录，网盘中已下载的文件将被完整保留。',
      targetLabel: privacyMode ? maskResourceName(name) : name,
      consequences: deleteSource
        ? ['移除 115 离线任务条目', '同步永久删除对应的网盘源文件（不可逆）']
        : ['移除 115 离线任务条目', '保留网盘内全部已下载文件'],
      confirmLabel: deleteSource ? '确认删除含源文件' : '确认仅删记录',
      tone: deleteSource ? 'danger' : 'warning',
      run: async () => {
        setBusyHash(infoHash)
        try {
          const res = await api.deleteCloudTask(infoHash, deleteSource)
          if (res.ok) toast.success(deleteSource ? '已删除任务及源文件' : '已移除任务记录')
          else toast.error('删除云端任务失败')
          clearCloudClientCache()
          await load(page, true)
        } finally {
          setBusyHash(null)
        }
      },
    })
  }

  const requestBatchDelete = (deleteSource: boolean) => {
    const hashes = Array.from(selected)
    if (hashes.length === 0) return
    setConfirmState({
      title: deleteSource
        ? `批量删除 ${hashes.length} 条任务及网盘源文件`
        : `批量移除 ${hashes.length} 条任务记录`,
      description: deleteSource
        ? `即将批量删除选中的 ${hashes.length} 条 115 云端任务并同步删除对应的网盘源文件！`
        : `即将批量移除选中的 ${hashes.length} 条云端任务记录，网盘源文件不受影响。`,
      consequences: deleteSource
        ? [`涉及 ${hashes.length} 条云端离线任务`, '对应的 115 网盘源文件将被一并删除（高危不可逆）']
        : [`涉及 ${hashes.length} 条云端离线任务记录`, '所有已下载源文件保持原样'],
      confirmLabel: deleteSource ? '确认批量删含源文件' : '确认批量仅删记录',
      tone: deleteSource ? 'danger' : 'warning',
      run: async () => {
        setBatchBusy(true)
        try {
          const res = await api.batchDeleteCloudTasks(hashes, deleteSource)
          if (res.failed > 0) {
            toast.info(`批量删除完成：成功 ${res.deleted} 条，失败 ${res.failed} 条`)
          } else {
            toast.success(`已成功批量删除 ${res.deleted} 条云端任务`)
          }
          clearCloudClientCache()
          setSelected(new Set())
          await load(page, true)
        } finally {
          setBatchBusy(false)
        }
      },
    })
  }

  // Strictly safe ClearCloudFlag: 0 | 1 | 2 (NEVER flag 4!)
  const requestClear = (flag: ClearCloudFlag) => {
    if (isUnavailable) return
    const meta: Record<ClearCloudFlag, { title: string; label: string; tone: 'warning' | 'danger'; desc: string }> = {
      0: {
        title: '清空 115 云端已完成任务记录',
        label: '已完成任务记录（不删源文件）',
        tone: 'warning',
        desc: '仅清理 115 云端已完成状态的离线任务记录（flag=0），已下载到网盘的文件完全保留。',
      },
      2: {
        title: '清空 115 云端失败任务',
        label: '失败任务',
        tone: 'warning',
        desc: '将移除 115 云端所有已失败的离线任务条目（flag=2），不影响正常网盘文件。',
      },
      1: {
        title: '清空 115 云端全部任务记录',
        label: '全部任务记录（不删源文件）',
        tone: 'danger',
        desc: '将清空 115 离线列表中的全部任务记录（flag=1，仅删记录不删源文件），请确认当前无正在进行的重要下载。',
      },
    }
    const m = meta[flag]
    setConfirmState({
      title: m.title,
      description: m.desc,
      confirmLabel: `确认清空${flag === 0 ? '已完成' : flag === 2 ? '失败任务' : '全部记录'}`,
      tone: m.tone,
      run: async () => {
        const res = await api.clearCloudTasks(flag)
        if (res.ok) toast.success(`已清空 ${m.label}`)
        else toast.error('清空云端任务失败')
        clearCloudClientCache()
        setSelected(new Set())
        await load(1, true)
      },
    })
  }

  const runConfirm = async () => {
    if (!confirmState) return
    setConfirmBusy(true)
    try {
      await confirmState.run()
      setConfirmState(null)
    } catch (err: any) {
      toast.error(err?.message || '操作失败')
    } finally {
      setConfirmBusy(false)
    }
  }

  const batchControlsSlot = (
    <div className="flex flex-wrap items-center gap-2">
      {batchMode && selectableHashes.length > 0 && (
        <button
          type="button"
          onClick={toggleSelectAll}
          disabled={batchBusy}
          className="prism-btn-secondary h-8 px-2.5 rounded-lg text-xs inline-flex items-center gap-1.5"
        >
          {allSelected ? (
            <CheckSquare className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
          ) : (
            <Square className="w-3.5 h-3.5" style={{ color: 'var(--text-muted)' }} />
          )}
          <span>{allSelected ? '取消全选' : '全选本页'}</span>
        </button>
      )}
      {batchMode && selectedCount > 0 ? (
        <>
          <span className="font-semibold tabular-nums" style={{ color: 'var(--accent)' }}>
            已选 {selectedCount} 条
          </span>
          <button
            type="button"
            disabled={batchBusy}
            onClick={() => requestBatchDelete(false)}
            className="prism-btn-secondary h-8 px-2.5 rounded-lg text-xs disabled:opacity-50"
          >
            批量仅删记录
          </button>
          <button
            type="button"
            disabled={batchBusy}
            onClick={() => requestBatchDelete(true)}
            className="h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1 cursor-pointer transition-transform active:scale-[0.97] disabled:opacity-50"
            style={{ backgroundColor: 'var(--danger-solid, var(--danger))', color: 'var(--danger-solid-fg, #FFFFFF)' }}
          >
            <Trash2 className="w-3 h-3" />
            批量删含源文件
          </button>
        </>
      ) : (
        <span className="tabular-nums" style={{ color: 'var(--text-secondary)' }}>
          {debouncedQuery
            ? `本页匹配 ${filteredTasks.length} / ${tasks.length} 条 · `
            : `共 ${data?.total_count ?? 0} 条 · `}
          第 {page} / {data?.page_count ?? 1} 页
        </span>
      )}
    </div>
  )

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.2, ease: [0.23, 1, 0.32, 1] }}
      className="space-y-5"
    >
      {/* Header, Sub-View Switcher & Safe Clear Actions */}
      <div className="flex flex-col gap-3.5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-xl sm:text-2xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
              {activeView === 'files' ? '网盘浏览与云解压' : '115 云端任务'}
            </h1>
            <p className="text-xs mt-1 tabular-nums" style={{ color: 'var(--text-secondary)' }}>
              {activeView === 'files'
                ? '官方 OpenAPI 只读浏览网盘文件，按需启用 Cookie 通道在线预览并解压 .zip / .rar / .7z'
                : `总计 ${data?.total_count ?? 0} 条 · 第 ${data?.page ?? page} / ${data?.page_count ?? 1} 页`}
            </p>
          </div>

          <SegmentedControl<CloudSubView>
            ariaLabel="115 云端子视图切换"
            size="sm"
            value={activeView}
            onChange={handleSubViewChange}
            options={[
              { value: 'tasks', label: '离线任务', icon: <Cloud className="w-3.5 h-3.5" /> },
              { value: 'files', label: '网盘浏览与云解压', icon: <FolderArchive className="w-3.5 h-3.5" /> },
            ]}
          />
        </div>

        {activeView === 'tasks' && (
          <div className="flex flex-wrap items-center justify-end gap-2">
            <button
              type="button"
              disabled={isUnavailable || tasks.length === 0}
              onClick={() => {
                setBatchMode((v) => {
                  if (v) setSelected(new Set())
                  return !v
                })
              }}
              className="h-8 px-3 rounded-xl text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer transition-[background-color,color,transform] duration-150 active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
              style={{
                backgroundColor: batchMode ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                color: batchMode ? 'var(--accent)' : 'var(--text-primary)',
                border: `1px solid ${batchMode ? 'var(--accent-border)' : 'var(--border-control)'}`,
              }}
            >
              <ListChecks className="w-3.5 h-3.5" />
              {batchMode ? '退出批量' : '批量选择'}
            </button>
            {/* Neutral secondary button for Clear Completed (no misleading green background) */}
            <button
              type="button"
              disabled={isUnavailable || loading}
              onClick={() => requestClear(0)}
              className="prism-btn-secondary h-8 px-3 rounded-xl text-xs disabled:opacity-45"
            >
              清空已完成
            </button>
            <button
              type="button"
              disabled={isUnavailable || loading}
              onClick={() => requestClear(2)}
              className="h-8 px-3 rounded-xl text-xs font-medium cursor-pointer transition-transform active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
              style={{
                backgroundColor: 'var(--warning-soft)',
                color: 'var(--warning)',
                border: '1px solid var(--warning-border)',
              }}
            >
              清空失败
            </button>
            <button
              type="button"
              disabled={isUnavailable || loading}
              onClick={() => requestClear(1)}
              className="h-8 px-3 rounded-xl text-xs font-medium cursor-pointer transition-transform active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
              style={{
                backgroundColor: 'var(--danger-soft)',
                color: 'var(--danger)',
                border: '1px solid var(--danger-border)',
              }}
            >
              清空全部记录
            </button>
          </div>
        )}
      </div>

      {activeView === 'files' ? (
        <CloudFilesBrowser
          onOpenCookieSettings={handleOpenCookieSettings}
          onRequestQrAuth={onRequestQrAuth}
        />
      ) : (
        <>

      {/* Permanent >=12px Safe Flag Guardrail Explanation */}
      <div
        className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed flex items-start gap-2"
        style={{
          backgroundColor: 'var(--bg-surface)',
          border: '1px solid var(--border-subtle)',
          color: 'var(--text-secondary)',
        }}
      >
        <ShieldCheck className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--accent)' }} />
        <span>
          <strong style={{ color: 'var(--text-primary)' }}>安全护栏：</strong>
          上方「清空已完成（flag=0）」「清空失败（flag=2）」「清空全部记录（flag=1）」均<strong>仅清理离线列表记录，绝不删除 115 网盘源文件</strong>；仅当您在单行或批量模式中主动点击「含源文件」并二次确认后，才会删除网盘文件。
        </span>
      </div>

      {/* Refresh Control Bar (default manual refresh, built-in 2px top progress bar) */}
      <RefreshControlBar
        storageKey="tg115_refresh_cloud"
        defaultIntervalSec={0}
        updatedText={data?.updated_text}
        cached={data?.cached}
        loading={loading}
        onForceRefresh={() => load(page, true)}
      />

      {/* Rate-Limited Preservation Banner */}
      {data?.rate_limited && (
        <div
          role="alert"
          className="rounded-2xl px-4 py-3.5 flex flex-wrap items-center justify-between gap-3 text-xs leading-relaxed"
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
                115 云端接口触发限流{data.error_code ? `（错误码 ${data.error_code}）` : ''} · 已保留当前列表缓存
              </div>
              <div style={{ color: 'var(--text-secondary)' }}>
                {data.error
                  ? maskText(data.error, privacyMode)
                  : '建议等待 1–3 分钟后再手动刷新，避免连续翻页触发风控。'}
              </div>
            </div>
          </div>
          <button
            type="button"
            disabled={loading}
            onClick={() => void load(page, true)}
            className="prism-btn-secondary h-8 px-3 rounded-lg text-xs shrink-0"
          >
            稍后重试
          </button>
        </div>
      )}

      {/* Unauthorized / Hard Failure Card */}
      {isUnavailable && (
        <div
          role="alert"
          className="rounded-2xl p-5 flex flex-col sm:flex-row sm:items-center justify-between gap-4 text-xs leading-relaxed"
          style={{
            backgroundColor: 'var(--danger-soft)',
            border: '1px solid var(--danger-border)',
          }}
        >
          <div className="flex items-start gap-3">
            <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
            <div className="space-y-1">
              <div className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                无法获取 115 云端离线任务列表
              </div>
              <div style={{ color: 'var(--text-secondary)' }}>
                {data?.error
                  ? maskText(data.error, privacyMode)
                  : loadError || '请检查 115 开放平台授权状态或网络连接后重试。'}
              </div>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={() => {
                if (onRequestQrAuth) onRequestQrAuth()
                else if (onNavigate) onNavigate('dashboard')
              }}
              className="prism-btn-secondary h-9 px-3.5 rounded-xl text-xs inline-flex items-center gap-1.5"
            >
              <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              检查 115 扫码授权
            </button>
            <button
              type="button"
              disabled={loading}
              onClick={() => void load(page, true)}
              className="prism-btn-primary h-9 min-w-[104px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5"
            >
              <RefreshCw
                data-loading-spinner={loading ? 'true' : undefined}
                className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`}
              />
              <span>{loading ? '重试中…' : '立即重试'}</span>
            </button>
          </div>
        </div>
      )}

      {/* Local Search Bar (200ms debounced) */}
      {data && !isUnavailable && (
        <div className="flex items-center justify-between gap-3">
          <div className="relative w-full sm:max-w-sm">
            <Search
              className="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
              style={{ color: 'var(--text-muted)' }}
            />
            <input
              type="text"
              aria-label="过滤本页 115 云端任务"
              value={filterInput}
              onChange={(e) => setFilterInput(e.target.value)}
              placeholder="按文件名、状态或 InfoHash 过滤本页…"
              className="prism-input h-9 pl-9 pr-8 text-base sm:text-xs"
            />
            {filterInput && (
              <button
                type="button"
                onClick={() => {
                  setFilterInput('')
                  setDebouncedQuery('')
                }}
                aria-label="清空过滤词"
                className="absolute right-2 top-1/2 -translate-y-1/2 w-6 h-6 rounded-md inline-flex items-center justify-center cursor-pointer"
                style={{ color: 'var(--text-secondary)' }}
              >
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        </div>
      )}

      {/* Top Pagination + Batch Controls */}
      {data && !isUnavailable && (
        <PaginationBar
          position="top"
          page={page}
          totalPages={data.page_count || 1}
          totalCount={data.total_count}
          loading={loading}
          onPageChange={(p) => void load(p, false)}
          leftSlot={batchControlsSlot}
        />
      )}

      {/* Task Rows — Fixed Desktop Grid Tracks + Zero Button Wrapping + 2px Hairline Loading */}
      {(loading || !isUnavailable || filteredTasks.length > 0) && (
      <section
        className="relative rounded-2xl overflow-hidden"
        style={{
          backgroundColor: 'var(--bg-surface)',
          border: '1px solid var(--border-subtle)',
        }}
      >
        {data && loading && <div className="prism-thin-progress z-10" aria-hidden="true" />}

        <div className="divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
        {/* Desktop Fixed Column Header (Always stays mounted during pagination refresh — 0px CLS) */}
        {filteredTasks.length > 0 && (
          <div
            className="hidden md:grid items-center gap-4 px-4 py-2.5 text-xs font-medium whitespace-nowrap"
            style={{
              gridTemplateColumns: batchMode
                ? '28px minmax(0, 1fr) 124px 192px'
                : 'minmax(0, 1fr) 124px 192px',
              backgroundColor: 'var(--bg-subtle)',
              color: 'var(--text-secondary)',
              borderColor: 'var(--border-subtle)',
            }}
          >
            {batchMode && <span />}
            <span>任务名称 / 哈希与添加时间</span>
            <span>云端状态</span>
            <span className="text-right">操作</span>
          </div>
        )}

        {loading && !data ? (
          <div className="divide-y" style={{ borderColor: 'var(--border-subtle)' }} aria-busy="true" aria-label="正在加载 115 云端任务">
            {[1, 2, 3, 4, 5, 6].map((n) => (
              <div key={n} className="p-4 flex items-center justify-between gap-4" style={{ borderColor: 'var(--border-subtle)' }}>
                <div className="space-y-2 flex-1">
                  <div className="prism-skeleton h-4 w-3/4" />
                  <div className="prism-skeleton h-3.5 w-1/3" />
                </div>
                <div className="flex gap-2 shrink-0">
                  <div className="prism-skeleton h-8 w-20 rounded-lg" />
                  <div className="prism-skeleton h-8 w-20 rounded-lg" />
                </div>
              </div>
            ))}
          </div>
        ) : filteredTasks.length === 0 ? (
          <div className="p-12 text-center space-y-2">
            <div className="text-xs sm:text-sm" style={{ color: 'var(--text-secondary)' }}>
              {debouncedQuery
                ? `本页未找到匹配「${filterInput.trim()}」的云端任务`
                : '当前页没有任何云端离线任务'}
            </div>
            {debouncedQuery && (
              <button
                type="button"
                onClick={() => {
                  setFilterInput('')
                  setDebouncedQuery('')
                }}
                className="prism-btn-secondary h-8 px-3 rounded-lg text-xs"
              >
                清空过滤条件
              </button>
            )}
          </div>
        ) : (
          filteredTasks.map((t) => {
            const isSelected = Boolean(batchMode && t.info_hash && selected.has(t.info_hash))
            const isDone = t.status === 2 || t.percent === 100
            const isFailed = t.status === -1
            return (
              <div
                key={t.info_hash || t.name}
                className="p-4 flex flex-col gap-3 md:grid md:items-center md:gap-4 prism-row-hover"
                style={{
                  gridTemplateColumns: batchMode
                    ? '28px minmax(0, 1fr) 124px 192px'
                    : 'minmax(0, 1fr) 124px 192px',
                  backgroundColor: isSelected ? 'var(--accent-soft)' : undefined,
                  borderColor: 'var(--border-subtle)',
                }}
              >
                {batchMode && (
                  <div className="flex items-center">
                    {t.info_hash ? (
                      <button
                        type="button"
                        role="checkbox"
                        aria-checked={isSelected}
                        data-touch-target="true"
                        onClick={() => toggleSelect(t.info_hash!)}
                        className="relative p-0.5 rounded shrink-0 after:content-[''] after:absolute after:-inset-2"
                        aria-label={`选择 ${privacyMode ? maskResourceName(t.name) : t.name}`}
                      >
                        {isSelected ? (
                          <CheckSquare className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                        ) : (
                          <Square className="w-4 h-4" style={{ color: 'var(--text-muted)' }} />
                        )}
                      </button>
                    ) : null}
                  </div>
                )}

                <div className="min-w-0">
                  <div className="flex items-start gap-2">
                    {isDone ? (
                      <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--success)' }} />
                    ) : isFailed ? (
                      <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
                    ) : (
                      <Clock className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--info)' }} />
                    )}
                    <span className="text-sm font-medium break-all" style={{ color: 'var(--text-primary)' }}>
                      {privacyMode ? maskResourceName(t.name) : t.name}
                    </span>
                  </div>
                  <div
                    className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs pl-6 tabular-nums"
                    style={{ color: 'var(--text-secondary)' }}
                  >
                    {t.info_hash && (
                      <span className="font-mono text-xs" style={{ color: 'var(--text-muted)' }}>
                        {privacyMode ? maskLink(t.info_hash) : `${t.info_hash.slice(0, 14)}…`}
                      </span>
                    )}
                    {t.add_time_text && (
                      <span className="font-mono text-xs" style={{ color: 'var(--text-muted)' }}>
                        {t.add_time_text}
                      </span>
                    )}
                  </div>
                </div>

                <div className="pl-6 md:pl-0">
                  <span
                    className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium whitespace-nowrap tabular-nums"
                    style={
                      isDone
                        ? {
                            backgroundColor: 'var(--success-soft)',
                            color: 'var(--success)',
                            border: '1px solid var(--success-border)',
                          }
                        : isFailed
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
                    {t.status_label}
                  </span>
                </div>

                <div className="flex items-center md:justify-end gap-2 pl-6 md:pl-0 shrink-0 flex-nowrap whitespace-nowrap">
                  {t.info_hash && (
                    <>
                      <button
                        type="button"
                        disabled={busyHash === t.info_hash || batchBusy}
                        onClick={() => requestDeleteSingle(t.info_hash!, t.name, false)}
                        className="prism-btn-secondary h-8 px-2.5 rounded-lg text-xs whitespace-nowrap disabled:opacity-45"
                      >
                        仅删记录
                      </button>
                      <button
                        type="button"
                        disabled={busyHash === t.info_hash || batchBusy}
                        onClick={() => requestDeleteSingle(t.info_hash!, t.name, true)}
                        className="h-8 px-2.5 rounded-lg text-xs font-medium inline-flex items-center gap-1 whitespace-nowrap cursor-pointer transition-transform active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
                        style={{
                          backgroundColor: 'var(--danger-soft)',
                          color: 'var(--danger)',
                          border: '1px solid var(--danger-border)',
                        }}
                      >
                        <Trash2 className="w-3 h-3 shrink-0" />
                        含源文件
                      </button>
                    </>
                  )}
                </div>
              </div>
            )
          })
        )}
        </div>
      </section>
      )}

      {/* Bottom Pagination */}
      {data && !isUnavailable && ((data.page_count || 1) > 1 || selectedCount > 0) && (
        <PaginationBar
          position="bottom"
          page={page}
          totalPages={data.page_count || 1}
          totalCount={data.total_count}
          loading={loading}
          onPageChange={(p) => void load(p, false)}
          leftSlot={selectedCount > 0 ? batchControlsSlot : undefined}
        />
      )}

      <DangerConfirmModal
        open={Boolean(confirmState)}
        title={confirmState?.title || ''}
        description={confirmState?.description || ''}
        targetLabel={confirmState?.targetLabel}
        consequences={confirmState?.consequences}
        confirmLabel={confirmState?.confirmLabel || '确认'}
        tone={confirmState?.tone || 'danger'}
        loading={confirmBusy}
        onConfirm={runConfirm}
        onCancel={() => setConfirmState(null)}
      />
        </>
      )}
    </motion.div>
  )
}
