import React, { useEffect, useRef, useState } from 'react'
import {
  Palette,
  CheckCircle2,
  ExternalLink,
  Trash2,
  RefreshCw,
  Loader2,
  PackagePlus,
  Github,
  FileArchive,
  Upload,
  Globe,
  LifeBuoy,
  Sliders,
  Rows3,
  AlertTriangle,
} from 'lucide-react'
import { toast } from 'sonner'
import { motion } from 'motion/react'
import {
  api,
  getCachedThemes,
  getClientCacheEpoch,
  setCachedThemes,
  type ThemeItem,
  type ThemeListResponse,
  type ThemeStoreResponse,
} from '@shared/api/client'
import { SegmentedControl } from '@shared/components/SegmentedControl'
import { CollapsiblePanel } from '@shared/components/CollapsiblePanel'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import {
  getPrivacySafeErrorMessage,
  maskPath,
  maskResourceName,
  maskText,
  toastPrivacyError,
  toastPrivacyMessage,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { EmeraldSwitch } from '../components/EmeraldSwitch'

export type EmeraldDensity = 'ultra-compact' | 'compact' | 'comfortable'

export interface EmeraldThemeOptions {
  density: EmeraldDensity
  row_tint: boolean
  reduce_motion: boolean
}

interface Props {
  themeOptions: EmeraldThemeOptions
  onThemeOptionsChange: (patch: Partial<EmeraldThemeOptions>) => void
}

function getSourceMeta(source: string) {
  if (source === 'official') {
    return { label: '官方', dot: '#34D399' }
  }
  return { label: '已安装', dot: '#38BDF8' }
}

function isOfficialTheme(t: { id?: string; source?: string } | null | undefined): boolean {
  if (!t) return false
  // P1-R07: Trust ONLY server-verified official source, never an untrusted external/store theme reusing an official ID
  return t.source === 'official'
}

function getSafeThemeTitle(
  t: { id?: string; title?: string; name?: string; source?: string },
  privacyMode: boolean,
  fallback = '第三方皮肤',
): string {
  if (privacyMode && !isOfficialTheme(t)) return fallback
  return t.title || t.name || t.id || fallback
}

function getSafeThemeDesc(
  t: { id?: string; description?: string; source?: string },
  privacyMode: boolean,
  fallback = '已安装的第三方前端主题插件',
): string {
  if (privacyMode && !isOfficialTheme(t)) return fallback
  return t.description || 'Telegram-115Bot 官方或社区前端主题插件'
}

export default function ThemesPage({ themeOptions, onThemeOptionsChange }: Props) {
  const { privacyMode } = usePrivacyMode()
  const initialCache = getCachedThemes()

  const [listData, setListData] = useState<ThemeListResponse | null>(initialCache)
  const [loading, setLoading] = useState(!initialCache)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [activatingId, setActivatingId] = useState<string | null>(null)
  const [previewingId, setPreviewingId] = useState<string | null>(null)
  const [deletingTarget, setDeletingTarget] = useState<ThemeItem | null>(null)
  const [deletingBusy, setDeletingBusy] = useState(false)

  // Install from GitHub
  const [ghUrl, setGhUrl] = useState('')
  const [ghThemeId, setGhThemeId] = useState('')
  const [installingGh, setInstallingGh] = useState(false)

  // Install from Zip
  const [installingZip, setInstallingZip] = useState(false)
  const [zipDragOver, setZipDragOver] = useState(false)
  const zipInputRef = useRef<HTMLInputElement | null>(null)

  // Remote Store
  const [storeUrlInput, setStoreUrlInput] = useState(initialCache?.store_url || '')
  const [savingStoreUrl, setSavingStoreUrl] = useState(false)
  const [storeData, setStoreData] = useState<ThemeStoreResponse | null>(null)
  const [storeLoading, setStoreLoading] = useState(false)
  const [installingStoreUrl, setInstallingStoreUrl] = useState<string | null>(null)

  const loadSeqRef = useRef(0)

  const loadThemes = async () => {
    const seq = ++loadSeqRef.current
    const startEpoch = getClientCacheEpoch()
    setLoading(true)
    setLoadError(null)
    try {
      const res = await api.listThemes()
      if (seq !== loadSeqRef.current || startEpoch !== getClientCacheEpoch()) return
      setCachedThemes(res, startEpoch)
      setListData(res)
      setStoreUrlInput(res.store_url || '')
    } catch (err: any) {
      if (seq !== loadSeqRef.current || startEpoch !== getClientCacheEpoch()) return
      const msg = err?.message || '读取皮肤列表失败'
      setLoadError(msg)
      toastPrivacyError(err, '读取皮肤列表失败')
    } finally {
      if (seq === loadSeqRef.current) {
        setLoading(false)
      }
    }
  }

  useEffect(() => {
    void loadThemes()
  }, [])

  const handleActivate = async (themeId: string) => {
    if (activatingId !== null) return
    setActivatingId(themeId)
    try {
      await api.activateTheme(themeId)
      toastPrivacyMessage('success', '已切换皮肤，正在加载界面…', `已切换为「${themeId}」，正在加载界面…`)
      window.setTimeout(() => {
        window.location.href = '/'
      }, 240)
    } catch (err: any) {
      toastPrivacyError(err, '切换皮肤失败')
      setActivatingId(null)
    }
  }

  const handlePreview = async (themeId: string) => {
    if (previewingId !== null) return
    setPreviewingId(themeId)
    try {
      const res = await api.startThemePreview(themeId)
      const targetUrl =
        res?.preview_url && res.preview_url.startsWith('/') ? res.preview_url : '/'
      const popup = window.open(targetUrl, '_blank')
      if (!popup) {
        toast.info('已开启皮肤预览会话，若浏览器拦截了新标签页请手动打开首页 /')
      }
    } catch (err: any) {
      toastPrivacyError(err, '启动皮肤预览失败')
    } finally {
      setPreviewingId(null)
    }
  }

  const handleConfirmDelete = async () => {
    if (!deletingTarget || deletingBusy) return
    setDeletingBusy(true)
    try {
      await api.deleteTheme(deletingTarget.id)
      toastPrivacyMessage(
        'success',
        '已卸载所选皮肤',
        `已卸载皮肤「${deletingTarget.title || deletingTarget.id}」`,
      )
      setDeletingTarget(null)
      await loadThemes()
    } catch (err: any) {
      toastPrivacyError(err, '卸载皮肤失败')
    } finally {
      setDeletingBusy(false)
    }
  }

  const handleInstallGithub = async (e: React.FormEvent) => {
    e.preventDefault()
    if (installingGh) return
    if (privacyMode) {
      toast.info('隐私脱敏模式已开启，请先关闭顶栏隐私开关后再安装外部皮肤')
      return
    }
    if (!ghUrl.trim()) {
      toast.error('请填写 GitHub 仓库或 Zip 直链')
      return
    }
    setInstallingGh(true)
    try {
      const res = await api.installThemeFromGithub(ghUrl.trim(), ghThemeId.trim() || undefined)
      toastPrivacyMessage(
        'success',
        '皮肤安装成功',
        res.message || `已安装皮肤「${res.theme?.title || res.theme?.id}」`,
      )
      setGhUrl('')
      setGhThemeId('')
      await loadThemes()
    } catch (err: any) {
      toastPrivacyError(err, '从 GitHub 安装皮肤失败')
    } finally {
      setInstallingGh(false)
    }
  }

  const handleInstallZip = async (file: File) => {
    if (installingZip) return
    setInstallingZip(true)
    try {
      const res = await api.installThemeFromZip(file)
      toastPrivacyMessage(
        'success',
        '皮肤包安装成功',
        res.message || `已安装皮肤「${res.theme?.title || res.theme?.id}」`,
      )
      await loadThemes()
    } catch (err: any) {
      toastPrivacyError(err, '上传安装皮肤包失败')
    } finally {
      setInstallingZip(false)
    }
  }

  const fetchStore = async (force = false) => {
    if (storeLoading) return
    setStoreLoading(true)
    try {
      const res = await api.getThemeStore(force)
      setStoreData(res)
      if (!res.ok && res.error) {
        toastPrivacyError(new Error(res.error), '拉取远程皮肤商店失败')
      }
    } catch (err: any) {
      toastPrivacyError(err, '拉取远程皮肤商店失败')
    } finally {
      setStoreLoading(false)
    }
  }

  const handleSaveStoreUrl = async () => {
    if (savingStoreUrl) return
    if (privacyMode) {
      toast.info('隐私脱敏模式已开启，请先关闭顶栏隐私开关后再修改远程商店地址')
      return
    }
    setSavingStoreUrl(true)
    try {
      const res = await api.updateThemeStoreUrl(storeUrlInput.trim())
      toast.success('已保存远程商店订阅源')
      setStoreUrlInput(res.store_url || '')
      if (res.store_url) {
        await fetchStore(true)
      }
    } catch (err: any) {
      toastPrivacyError(err, '保存商店地址失败')
    } finally {
      setSavingStoreUrl(false)
    }
  }

  const handleInstallFromStore = async (url: string, themeId?: string) => {
    if (installingStoreUrl !== null) return
    setInstallingStoreUrl(url)
    try {
      const res = await api.installThemeFromGithub(url, themeId)
      toastPrivacyMessage(
        'success',
        '商店皮肤安装成功',
        res.message || `已安装皮肤「${res.theme?.title || themeId || '新皮肤'}」`,
      )
      await loadThemes()
    } catch (err: any) {
      toastPrivacyError(err, '从商店安装失败')
    } finally {
      setInstallingStoreUrl(null)
    }
  }

  const activeThemeItem = listData?.themes.find(
    (t) => t.id === (listData.active_theme || 'emerald-command'),
  )
  const isPreviewMode =
    (typeof window !== 'undefined' &&
      Boolean(new URLSearchParams(window.location.search).get('theme_preview'))) ||
    Boolean(
      listData?.effective_theme &&
        listData?.active_theme &&
        listData.effective_theme !== listData.active_theme,
    )
  const bypassUrl = listData?.bypass_url || '/?theme=obsidian-prism'
  const themesList = listData?.themes || []
  const gridColsClass =
    themesList.length <= 2
      ? 'grid grid-cols-1 md:grid-cols-2 gap-4'
      : 'grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4'

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
      className="space-y-5"
    >
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-lg sm:text-xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
            皮肤插件中心
          </h1>
          <p className="text-xs mt-0.5" style={{ color: 'var(--text-secondary)' }}>
            管理官方与第三方 SPA 皮肤插件，即时微调 Emerald Command 密度与异常行高亮参数
          </p>
        </div>

        <button
          type="button"
          onClick={() => void loadThemes()}
          disabled={loading}
          className="em-btn-secondary h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] min-w-[96px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
        >
          <RefreshCw
            data-loading-spinner={loading ? 'true' : undefined}
            className={`w-3.5 h-3.5 shrink-0 ${loading ? 'animate-spin' : ''}`}
            style={{ color: 'var(--accent)' }}
          />
          <span>{loading ? '刷新中…' : '刷新列表'}</span>
        </button>
      </div>

      {/* Active Theme Summary + Direct >=12px Escape-Hatch Explanation + Emerald Options */}
      <section className="em-panel rounded-xl space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="flex items-start gap-3 min-w-0 flex-1">
            <div
              className="w-9 h-9 rounded-lg flex items-center justify-center shrink-0 mt-0.5"
              style={{
                backgroundColor: 'var(--accent-soft)',
                color: 'var(--accent-ink)',
                border: '1px solid var(--accent-border)',
              }}
            >
              <Palette className="w-4 h-4" />
            </div>
            <div className="min-w-0 space-y-1">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-sm font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                  当前激活：
                  {activeThemeItem
                    ? getSafeThemeTitle(activeThemeItem, privacyMode)
                    : privacyMode &&
                      listData?.active_theme &&
                      !isOfficialTheme({ id: listData.active_theme })
                    ? '第三方皮肤'
                    : listData?.active_theme || 'Emerald Command · 翡翠工作台'}
                </span>
                {activeThemeItem?.version && (
                  <span
                    className="text-xs font-mono px-2 py-0.5 rounded"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      color: 'var(--text-secondary)',
                      border: '1px solid var(--border-subtle)',
                    }}
                  >
                    v{activeThemeItem.version}
                  </span>
                )}
                {isPreviewMode && (
                  <span
                    className="text-xs font-medium px-2 py-0.5 rounded-full"
                    style={{
                      backgroundColor: 'var(--warning-soft)',
                      color: 'var(--warning)',
                      border: '1px solid var(--warning-border)',
                    }}
                  >
                    临时预览中
                  </span>
                )}
              </div>
              <div
                className="text-xs leading-relaxed flex flex-wrap items-center gap-x-1.5 gap-y-0.5"
                style={{ color: 'var(--text-secondary)' }}
              >
                <LifeBuoy className="w-3.5 h-3.5 shrink-0 inline" style={{ color: 'var(--accent)' }} />
                <span>
                  <strong style={{ color: 'var(--text-primary)' }}>应急逃生门：</strong>
                  若第三方皮肤异常或白屏，随时访问{' '}
                  <a
                    href={bypassUrl}
                    className="font-mono font-medium underline underline-offset-2"
                    style={{ color: 'var(--accent-ink)' }}
                  >
                    {bypassUrl}
                  </a>{' '}
                  即可绕过当前皮肤，直接切回官方默认兜底皮肤（Obsidian Prism）进行卸载或恢复。
                </span>
              </div>
            </div>
          </div>
        </div>

        {/* Emerald Command Exclusive Persisted Options */}
        <CollapsiblePanel
          settingId="theme-density"
          scrollMarginClassName="scroll-mt-28"
          title="Emerald Command 视觉参数"
          summary="超紧 / 紧凑 / 舒适密度、异常状态行高亮与减弱动效即时同步"
          icon={<Sliders className="w-4 h-4" />}
          defaultOpen={true}
        >
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
            <div className="flex flex-wrap items-center justify-between gap-2.5">
              <div>
                <div className="text-xs font-semibold flex items-center gap-1.5" style={{ color: 'var(--text-primary)' }}>
                  <Sliders className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                  表格与面板密度
                </div>
                <div className="text-xs mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                  超紧 / 紧凑 / 舒适即时同步
                </div>
              </div>
              <SegmentedControl<EmeraldDensity>
                ariaLabel="表格与面板密度"
                size="sm"
                value={themeOptions.density}
                onChange={(density) => onThemeOptionsChange({ density })}
                options={[
                  { value: 'ultra-compact', label: '超紧' },
                  { value: 'compact', label: '紧凑' },
                  { value: 'comfortable', label: '舒适' },
                ]}
              />
            </div>

            <div
              data-setting-id="theme-row-tint"
              className="scroll-mt-28 flex items-center justify-between gap-3"
            >
              <div>
                <div className="text-xs font-semibold flex items-center gap-1.5" style={{ color: 'var(--text-primary)' }}>
                  <Rows3 className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                  异常状态行高亮
                </div>
                <div className="text-xs mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                  仅突出失败与待重试行，正常行保持清爽中性
                </div>
              </div>
              <EmeraldSwitch
                checked={themeOptions.row_tint}
                onChange={(row_tint) => onThemeOptionsChange({ row_tint })}
                ariaLabel="切换异常状态行高亮"
              />
            </div>

            <div className="flex items-center justify-between gap-3">
              <div>
                <div className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                  减弱动效
                </div>
                <div className="text-xs mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                  关闭页面切入过渡（保留加载旋转提示）
                </div>
              </div>
              <EmeraldSwitch
                checked={themeOptions.reduce_motion}
                onChange={(reduce_motion) => onThemeOptionsChange({ reduce_motion })}
                ariaLabel="减弱动效"
              />
            </div>
          </div>
        </CollapsiblePanel>
      </section>

      {/* Themes Catalog Grid (L1 Cache + Skeleton + High-Contrast Error Retry) */}
      {loading && !listData ? (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4" aria-busy="true">
          {[1, 2].map((n) => (
            <div
              key={n}
              className="h-72 rounded-xl animate-pulse"
              style={{ backgroundColor: 'var(--bg-surface)', border: '1px solid var(--border-strong)' }}
            />
          ))}
        </div>
      ) : !listData && loadError ? (
        <div
          role="alert"
          className="em-panel rounded-2xl py-8 text-center space-y-3"
          style={{ borderColor: 'var(--danger-border)' }}
        >
          <div
            className="w-10 h-10 rounded-xl mx-auto flex items-center justify-center"
            style={{ backgroundColor: 'var(--danger-soft)', color: 'var(--danger)' }}
          >
            <AlertTriangle className="w-5 h-5" />
          </div>
          <div className="space-y-1">
            <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
              皮肤列表加载失败
            </h2>
            <p className="text-xs" style={{ color: 'var(--danger)' }}>
              {getPrivacySafeErrorMessage(loadError, '读取皮肤列表失败，请稍后重试', privacyMode)}
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadThemes()}
            className="em-btn-primary h-9 min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            立即重试
          </button>
        </div>
      ) : (
        <div className={gridColsClass}>
          {themesList.map((t) => {
            const src = getSourceMeta(t.source)
            const isActive = t.active || listData?.active_theme === t.id
            const isActivating = activatingId === t.id
            const isPreviewing = previewingId === t.id

            return (
              <article
                key={t.id}
                className="rounded-xl overflow-hidden flex flex-col transition-colors"
                style={{
                  backgroundColor: 'var(--bg-surface)',
                  border: `1px solid ${isActive ? 'var(--accent)' : 'var(--border-strong)'}`,
                  boxShadow: 'var(--card-shadow)',
                }}
              >
                <div
                  className="relative aspect-[16/10] overflow-hidden"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    borderBottom: '1px solid var(--border-subtle)',
                  }}
                >
                  {t.has_preview && t.preview_url ? (
                    <img
                      src={t.preview_url}
                      alt={
                        privacyMode && !isOfficialTheme(t)
                          ? '第三方皮肤预览'
                          : `${getSafeThemeTitle(t, privacyMode)} 预览`
                      }
                      className="w-full h-full object-cover"
                    />
                  ) : (
                    <div className="w-full h-full flex flex-col items-center justify-center gap-2">
                      <Palette className="w-7 h-7" style={{ color: 'var(--accent)', opacity: 0.6 }} />
                      <span className="text-xs font-mono" style={{ color: 'var(--text-muted)' }}>
                        {privacyMode && !isOfficialTheme(t) ? 'custom-theme' : t.id}
                      </span>
                    </div>
                  )}

                  <div className="absolute top-2.5 left-2.5 flex items-center gap-1.5">
                    <span className="inline-flex items-center gap-1.5 text-xs font-semibold px-2.5 py-0.5 rounded-full bg-zinc-950/90 text-white border border-white/15 backdrop-blur-md">
                      <span
                        className="w-1.5 h-1.5 rounded-full shrink-0"
                        style={{ backgroundColor: src.dot }}
                      />
                      {src.label}
                    </span>
                    <span className="text-xs font-mono px-2 py-0.5 rounded-full bg-zinc-950/90 text-white border border-white/15 backdrop-blur-md">
                      v{t.version}
                    </span>
                  </div>

                  {isActive && (
                    <span
                      className="absolute top-2.5 right-2.5 inline-flex items-center gap-1 text-xs font-semibold px-2.5 py-0.5 rounded-full"
                      style={{
                        backgroundColor: 'var(--accent-solid)',
                        color: 'var(--accent-solid-fg)',
                      }}
                    >
                      <CheckCircle2 className="w-3.5 h-3.5" />
                      当前生效
                    </span>
                  )}
                </div>

                <div className="p-4 flex-1 flex flex-col justify-between gap-3.5">
                  <div className="space-y-1.5">
                    <div className="space-y-0.5">
                      <h2 className="text-sm font-semibold leading-snug" style={{ color: 'var(--text-primary)' }}>
                        {getSafeThemeTitle(t, privacyMode)}
                      </h2>
                      {t.author && (!privacyMode || isOfficialTheme(t)) && (
                        <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
                          作者：{t.author}
                        </div>
                      )}
                    </div>
                    <p className="text-xs leading-relaxed line-clamp-2" style={{ color: 'var(--text-secondary)' }}>
                      {getSafeThemeDesc(t, privacyMode)}
                    </p>
                    {t.repo_url && (
                      <div className="text-xs font-mono truncate" style={{ color: 'var(--text-muted)' }}>
                        {privacyMode ? (
                          <span>仓库：{maskPath(t.repo_url)}</span>
                        ) : /^https?:\/\//i.test(t.repo_url) ? (
                          <a
                            href={t.repo_url}
                            target="_blank"
                            rel="noreferrer"
                            className="hover:underline"
                            style={{ color: 'var(--text-secondary)' }}
                          >
                            {t.repo_url}
                          </a>
                        ) : (
                          <span>{t.repo_url}</span>
                        )}
                      </div>
                    )}
                    {t.tags && t.tags.length > 0 && (!privacyMode || isOfficialTheme(t)) && (
                      <div className="flex flex-wrap gap-1 pt-0.5">
                        {t.tags.slice(0, 5).map((tag) => (
                          <span
                            key={tag}
                            className="text-xs font-mono px-1.5 py-0.5 rounded"
                            style={{
                              backgroundColor: 'var(--bg-subtle)',
                              color: 'var(--text-secondary)',
                              border: '1px solid var(--border-subtle)',
                            }}
                          >
                            {tag}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>

                  {/* Secondary buttons on cards keep viewport <= 1 solid Primary CTA */}
                  <div
                    className="pt-3 flex flex-wrap items-center gap-2"
                    style={{ borderTop: '1px solid var(--border-subtle)' }}
                  >
                    <button
                      type="button"
                      disabled={isActive || activatingId !== null}
                      onClick={() => void handleActivate(t.id)}
                      className="em-btn-secondary h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] min-w-[96px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                      style={
                        !isActive
                          ? { borderColor: 'var(--accent)', color: 'var(--accent-ink)' }
                          : undefined
                      }
                    >
                      {isActivating && (
                        <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                      )}
                      <span>{isActive ? '已激活' : isActivating ? '启用中…' : '启用此皮肤'}</span>
                    </button>

                    <button
                      type="button"
                      disabled={previewingId !== null}
                      onClick={() => void handlePreview(t.id)}
                      className="em-btn-secondary h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] min-w-[74px] px-2.5 rounded-lg text-xs inline-flex items-center justify-center gap-1 disabled:opacity-50"
                    >
                      {isPreviewing ? (
                        <>
                          <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin" style={{ color: 'var(--accent)' }} />
                          <span>打开中…</span>
                        </>
                      ) : (
                        <>
                          <span>预览</span>
                          <ExternalLink className="w-3 h-3" style={{ color: 'var(--text-muted)' }} />
                        </>
                      )}
                    </button>

                    {t.removable && (
                      <button
                        type="button"
                        onClick={() => setDeletingTarget(t)}
                        className="em-btn-danger ml-auto h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] px-2.5 rounded-lg text-xs inline-flex items-center justify-center gap-1"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                        卸载
                      </button>
                    )}
                  </div>
                </div>
              </article>
            )
          })}
        </div>
      )}

      {/* Default-Collapsed Installer & Remote Store */}
      <CollapsiblePanel
        settingId="theme-install"
        title="安装新皮肤与远程商店源"
        summary="GitHub URL 安装、本地 .zip 上传与远程 themes.json 订阅"
        icon={<PackagePlus className="w-4 h-4" />}
        defaultOpen={false}
      >
        <div className="space-y-5">
          <form onSubmit={handleInstallGithub} className="space-y-2.5">
            <div className="text-xs font-semibold flex items-center gap-1.5" style={{ color: 'var(--text-primary)' }}>
              <Github className="w-4 h-4" style={{ color: 'var(--accent)' }} />
              从 GitHub 仓库或 Zip 直链安装
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
              <input
                type={privacyMode ? 'text' : 'url'}
                aria-label="GitHub 仓库或 Zip 直链"
                value={privacyMode ? maskPath(ghUrl) : ghUrl}
                readOnly={privacyMode}
                onChange={(e) => {
                  if (!privacyMode) setGhUrl(e.target.value)
                }}
                placeholder={
                  privacyMode
                    ? 'https://••••••/•••（隐私脱敏模式已锁定）'
                    : 'https://github.com/owner/theme-repo 或 .zip 直链'
                }
                className="em-input sm:col-span-2 h-9 px-3 text-base sm:text-xs font-mono"
              />
              <input
                type="text"
                aria-label="自定义皮肤 ID"
                value={privacyMode ? maskResourceName(ghThemeId) : ghThemeId}
                readOnly={privacyMode}
                onChange={(e) => {
                  if (!privacyMode) setGhThemeId(e.target.value)
                }}
                placeholder="自定义皮肤 ID（可选）"
                className="em-input h-9 px-3 text-base sm:text-xs font-mono"
              />
            </div>
            <button
              type="submit"
              disabled={installingGh || privacyMode}
              className="em-btn-primary h-8 min-w-[132px] px-4 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
            >
              {installingGh && (
                <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
              )}
              <span>{installingGh ? '下载校验中…' : '从 GitHub 安装'}</span>
            </button>
          </form>

          <div className="pt-4 space-y-2.5" style={{ borderTop: '1px solid var(--border-subtle)' }}>
            <div className="text-xs font-semibold flex items-center gap-1.5" style={{ color: 'var(--text-primary)' }}>
              <FileArchive className="w-4 h-4" style={{ color: 'var(--accent)' }} />
              上传本地 .zip 皮肤压缩包
            </div>
            <div
              onDragOver={(e) => {
                e.preventDefault()
                if (!installingZip) setZipDragOver(true)
              }}
              onDragLeave={() => setZipDragOver(false)}
              onDrop={(e) => {
                e.preventDefault()
                setZipDragOver(false)
                if (installingZip) return
                const f = e.dataTransfer.files?.[0]
                if (f) void handleInstallZip(f)
              }}
              onClick={() => {
                if (!installingZip) zipInputRef.current?.click()
              }}
              role="button"
              tabIndex={installingZip ? -1 : 0}
              aria-disabled={installingZip}
              onKeyDown={(e) => {
                if (installingZip) return
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  zipInputRef.current?.click()
                }
              }}
              className={`rounded-xl border-2 border-dashed p-5 text-center transition-colors ${
                installingZip ? 'cursor-wait opacity-70' : 'cursor-pointer'
              }`}
              style={{
                backgroundColor: zipDragOver && !installingZip ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                borderColor: zipDragOver && !installingZip ? 'var(--accent)' : 'var(--border-control)',
              }}
            >
              <input
                ref={zipInputRef}
                type="file"
                disabled={installingZip}
                accept=".zip"
                className="hidden"
                onChange={(e) => {
                  const f = e.target.files?.[0]
                  if (f && !installingZip) void handleInstallZip(f)
                  e.target.value = ''
                }}
              />
              <div className="flex flex-col items-center gap-1.5">
                {installingZip ? (
                  <Loader2 data-loading-spinner="true" className="w-5 h-5 animate-spin" style={{ color: 'var(--accent)' }} />
                ) : (
                  <Upload className="w-5 h-5" style={{ color: 'var(--accent)' }} />
                )}
                <span className="text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                  {installingZip ? '正在解压并校验 theme.json，请稍候…' : '点击选择或拖入 .zip 皮肤包'}
                </span>
                <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                  需包含合法的 <code>theme.json</code> 与构建产物 <code>index.html</code>
                </span>
              </div>
            </div>
          </div>

          <div className="pt-4 space-y-2.5" style={{ borderTop: '1px solid var(--border-subtle)' }}>
            <div className="text-xs font-semibold flex items-center gap-1.5" style={{ color: 'var(--text-primary)' }}>
              <Globe className="w-4 h-4" style={{ color: 'var(--accent)' }} />
              远程皮肤商店订阅源（themes.json）
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <input
                type={privacyMode ? 'text' : 'url'}
                aria-label="远程皮肤商店订阅地址"
                value={privacyMode ? maskPath(storeUrlInput) : storeUrlInput}
                readOnly={privacyMode}
                onChange={(e) => {
                  if (!privacyMode) setStoreUrlInput(e.target.value)
                }}
                placeholder={
                  privacyMode
                    ? 'https://••••••/•••（隐私脱敏模式已锁定）'
                    : 'https://example.com/themes.json'
                }
                className="em-input flex-1 min-w-[220px] h-9 px-3 text-base sm:text-xs font-mono"
              />
              <button
                type="button"
                disabled={savingStoreUrl || privacyMode}
                onClick={() => void handleSaveStoreUrl()}
                className="em-btn-secondary h-9 min-w-[96px] px-3.5 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
              >
                {savingStoreUrl && (
                  <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                )}
                <span>{savingStoreUrl ? '保存中…' : '保存源地址'}</span>
              </button>
              <button
                type="button"
                disabled={storeLoading}
                onClick={() => void fetchStore(true)}
                className="em-btn-secondary h-9 min-w-[96px] px-3.5 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
              >
                <RefreshCw
                  data-loading-spinner={storeLoading ? 'true' : undefined}
                  className={`w-3.5 h-3.5 shrink-0 ${storeLoading ? 'animate-spin' : ''}`}
                />
                <span>{storeLoading ? '拉取中…' : '拉取目录'}</span>
              </button>
            </div>
            {(storeData?.store_url || listData?.store_url) && (
              <div className="text-xs font-mono truncate" style={{ color: 'var(--text-muted)' }}>
                当前商店源：{maskPath(storeData?.store_url || listData?.store_url || '', privacyMode)}
              </div>
            )}

            {storeData && storeData.themes && storeData.themes.length > 0 && (
              <div
                className="rounded-lg divide-y"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  border: '1px solid var(--border-subtle)',
                  borderColor: 'var(--border-subtle)',
                }}
              >
                {storeData.themes.map((st, idx) => {
                  const dlUrl = st.download_url || st.url || st.repo_url || ''
                  const isInstallingThis = installingStoreUrl === dlUrl
                  const anyStoreInstalling = installingStoreUrl !== null
                  return (
                    <div
                      key={st.id || idx}
                      className="p-3 flex flex-wrap items-center justify-between gap-3 text-xs"
                      style={{ borderColor: 'var(--border-subtle)' }}
                    >
                      <div className="min-w-0 space-y-0.5 flex-1">
                        <div className="font-semibold" style={{ color: 'var(--text-primary)' }}>
                          {getSafeThemeTitle({ ...st, source: 'store' }, privacyMode, '商店皮肤插件')}
                          {st.version && (
                            <span className="ml-2 font-mono text-xs" style={{ color: 'var(--text-muted)' }}>
                              v{st.version}
                            </span>
                          )}
                        </div>
                        {st.description && (
                          <div className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                            {getSafeThemeDesc({ ...st, source: 'store' }, privacyMode, '远程商店第三方皮肤插件')}
                          </div>
                        )}
                        {st.repo_url && (
                          <div className="text-xs font-mono truncate" style={{ color: 'var(--text-muted)' }}>
                            {maskPath(st.repo_url, privacyMode)}
                          </div>
                        )}
                      </div>
                      {dlUrl && (
                        <button
                          type="button"
                          disabled={anyStoreInstalling}
                          onClick={() => void handleInstallFromStore(dlUrl, st.id)}
                          className="em-btn-secondary h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] min-w-[96px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 shrink-0 disabled:opacity-50"
                          style={{ borderColor: 'var(--accent)', color: 'var(--accent-ink)' }}
                        >
                          {isInstallingThis && (
                            <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                          )}
                          <span>{isInstallingThis ? '安装中…' : '一键安装'}</span>
                        </button>
                      )}
                    </div>
                  )
                })}
              </div>
            )}
          </div>
        </div>
      </CollapsiblePanel>

      <DangerConfirmModal
        open={Boolean(deletingTarget)}
        title="确认卸载外部皮肤插件"
        description="将永久移除该已安装皮肤目录；若当前正在激活此皮肤，系统将安全回退至官方默认皮肤 Obsidian Prism。"
        targetLabel={
          deletingTarget
            ? privacyMode && !isOfficialTheme(deletingTarget)
              ? '第三方皮肤插件'
              : `${deletingTarget.title || deletingTarget.name} (${deletingTarget.id})`
            : undefined
        }
        confirmLabel="确认卸载皮肤"
        tone="danger"
        loading={deletingBusy}
        onConfirm={handleConfirmDelete}
        onCancel={() => setDeletingTarget(null)}
      />
    </motion.div>
  )
}
