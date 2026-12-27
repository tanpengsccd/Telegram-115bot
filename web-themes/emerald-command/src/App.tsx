import React, { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  LayoutDashboard,
  DownloadCloud,
  ListTodo,
  Cloud,
  Palette,
  Settings,
  LogOut,
  Loader2,
  ExternalLink,
  Search,
  ChevronRight,
  Sliders,
  KeyRound,
  Sparkles,
  FileCode2,
  Sun,
  Moon,
  Monitor,
  QrCode,
  LifeBuoy,
  Rows3,
  Cpu,
  EyeOff,
  ShieldCheck,
  AlertTriangle,
  RefreshCw,
  FolderOpen,
} from 'lucide-react'
import { MotionConfig } from 'motion/react'
import { Toaster, toast } from 'sonner'
import {
  ApiError,
  api,
  clearAccountScopedCaches,
  clearAllClientCache,
  markAuthSessionActive,
  setUnauthorizedHandler,
  type ThemeMode,
} from '@shared/api/client'
import {
  THEME_MODE_STORAGE_KEY,
  useColorMode,
} from '@shared/hooks/useColorMode'
import {
  getPrivacySafeErrorMessage,
  maskAccount,
  readStoredPrivacyMode,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import {
  scrollToSettingAnchor,
  useUrlRouter,
  type RouteTab,
  type SettingsSection,
  type TaskFilter,
} from '@shared/hooks/useUrlRouter'
import { CommandPalette, type CommandItem } from '@shared/components/CommandPalette'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { PrivacyModeToggle } from '@shared/components/PrivacyModeToggle'
import { EmeraldBrandMark } from './components/EmeraldBrandMark'
import { ColorModeToggle } from './components/ColorModeToggle'
import LoginPage from './pages/LoginPage'
import SetupWizardPage from './pages/SetupWizardPage'
import type { EmeraldDensity, EmeraldThemeOptions } from './pages/ThemesPage'
import type { CloudSubView } from './pages/CloudPage'

// Lazy-load authenticated workbench modules so unauthenticated visitors download zero admin JS
const DashboardPage = lazy(() => import('./pages/DashboardPage'))
const DownloadPage = lazy(() => import('./pages/DownloadPage'))
const TasksPage = lazy(() => import('./pages/TasksPage'))
const CloudPage = lazy(() => import('./pages/CloudPage'))
const ThemesPage = lazy(() => import('./pages/ThemesPage'))
const SettingsPage = lazy(() => import('./pages/SettingsPage'))

const TOP_NAV: Array<{
  id: RouteTab
  label: string
  shortLabel: string
  icon: React.ComponentType<{ className?: string; style?: React.CSSProperties }>
}> = [
  { id: 'dashboard', label: '总览', shortLabel: '总览', icon: LayoutDashboard },
  { id: 'download', label: '添加下载', shortLabel: '下载', icon: DownloadCloud },
  { id: 'tasks', label: '任务队列', shortLabel: '队列', icon: ListTodo },
  { id: 'cloud', label: '115 云端', shortLabel: '云端', icon: Cloud },
  { id: 'themes', label: '皮肤中心', shortLabel: '皮肤', icon: Palette },
  { id: 'settings', label: '系统设置', shortLabel: '设置', icon: Settings },
]

const SETTINGS_DOMAINS: Array<{
  id: SettingsSection
  label: string
  shortLabel: string
  icon: React.ComponentType<{ className?: string; style?: React.CSSProperties }>
}> = [
  { id: 'general', label: '常规运行', shortLabel: '常规', icon: Sliders },
  { id: 'core', label: '核心凭证', shortLabel: '凭证', icon: KeyRound },
  { id: 'media', label: '媒体与清理', shortLabel: '媒体', icon: Sparkles },
  { id: 'backup', label: '配置与实时日志', shortLabel: '日志', icon: FileCode2 },
]

const DEFAULT_OPTIONS: EmeraldThemeOptions = {
  density: 'compact',
  row_tint: true,
  reduce_motion: false,
}

function normalizeDensity(val: unknown, fallback: EmeraldDensity = 'compact'): EmeraldDensity {
  if (val === 'ultra-compact' || val === 'compact' || val === 'comfortable') return val
  return fallback
}

function readLocalOptions(): EmeraldThemeOptions {
  try {
    const raw = window.localStorage.getItem('emerald_command_options')
    if (raw) {
      const parsed = JSON.parse(raw)
      return {
        density: normalizeDensity(parsed.density, 'compact'),
        row_tint: typeof parsed.row_tint === 'boolean' ? parsed.row_tint : true,
        reduce_motion: Boolean(parsed.reduce_motion),
      }
    }
  } catch {}
  return DEFAULT_OPTIONS
}

function hasLocalColorModeOverride(): boolean {
  try {
    const raw = window.localStorage.getItem(THEME_MODE_STORAGE_KEY)
    return raw === 'light' || raw === 'dark' || raw === 'system'
  } catch {
    return false
  }
}

function PageFallbackSkeleton() {
  return (
    <div className="space-y-4" aria-busy="true" aria-label="正在加载工作台模块">
      <div className="flex items-center justify-between gap-3">
        <div className="space-y-2">
          <div className="h-6 w-40 rounded-lg animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          <div className="h-3.5 w-64 rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
        </div>
        <div className="h-8 w-24 rounded-lg animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
      </div>
      <div
        className="rounded-xl overflow-hidden grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-px"
        style={{ backgroundColor: 'var(--border-subtle)', border: '1px solid var(--border-strong)' }}
      >
        {[1, 2, 3, 4].map((n) => (
          <div key={n} className="p-4 space-y-2.5" style={{ backgroundColor: 'var(--bg-surface)' }}>
            <div className="h-3.5 w-24 rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
            <div className="h-7 w-28 rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
            <div className="h-1.5 w-full rounded-full animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          </div>
        ))}
      </div>
      <div
        className="rounded-xl p-5 space-y-3"
        style={{ backgroundColor: 'var(--bg-surface)', border: '1px solid var(--border-strong)' }}
      >
        <div className="h-4 w-36 rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
        <div className="h-28 w-full rounded-lg animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
      </div>
    </div>
  )
}

export default function App() {
  // Light-First default with full Dark Emerald + System Tri-State & permanent Dark Reader lock
  const { mode, resolved, setMode } = useColorMode('light', {
    lightThemeColor: '#ECF2EE',
    darkThemeColor: '#0A100E',
  })
  const { privacyMode, togglePrivacyMode } = usePrivacyMode()
  const { tab, section, taskFilter, navigate } = useUrlRouter()

  const [checkingAuth, setCheckingAuth] = useState(true)
  const [bootError, setBootError] = useState<string | null>(null)
  const [retryingBoot, setRetryingBoot] = useState(false)
  const [initialized, setInitialized] = useState(true)
  const [username, setUsername] = useState<string | null>(null)
  const [loggingOut, setLoggingOut] = useState(false)

  const [themeOptions, setThemeOptions] = useState<EmeraldThemeOptions>(() => readLocalOptions())
  const [themeDisplayName, setThemeDisplayName] = useState('Emerald')
  const [cmdOpen, setCmdOpen] = useState(false)
  const [autoOpenQr, setAutoOpenQr] = useState(false)
  const [settingsDiscardNonce, setSettingsDiscardNonce] = useState(0)
  const [cloudViewTrigger, setCloudViewTrigger] = useState<{ view: CloudSubView; nonce: number } | null>(null)
  const [runtimePreview, setRuntimePreview] = useState(false)
  const [docsEnabled, setDocsEnabled] = useState(false)

  // Unsaved settings navigation guard (replaces window.confirm with DangerConfirmModal)
  const [settingsDirty, setSettingsDirty] = useState(false)
  const [settingsSaveBarHeight, setSettingsSaveBarHeight] = useState(0)
  const [topNavClearance, setTopNavClearance] = useState(68)
  const desktopHeaderRef = useRef<HTMLElement | null>(null)
  const mobileHeaderRef = useRef<HTMLElement | null>(null)
  const settingsSubbarRef = useRef<HTMLDivElement | null>(null)
  const [pendingLeaveAction, setPendingLeaveAction] = useState<(() => void) | null>(null)
  // P2-R01: Align mobile/tablet viewport breakpoint to 1024px (lg) so Toaster matches bottom nav & sticky save bar
  const [isMobileViewport, setIsMobileViewport] = useState(() =>
    typeof window !== 'undefined' && window.matchMedia
      ? window.matchMedia('(max-width: 1023px)').matches
      : false,
  )

  const optionsDebounceRef = useRef<number | null>(null)

  useEffect(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return
    const mq = window.matchMedia('(max-width: 1023px)')
    const onChange = (e: MediaQueryListEvent) => setIsMobileViewport(e.matches)
    setIsMobileViewport(mq.matches)
    if (typeof mq.addEventListener === 'function') {
      mq.addEventListener('change', onChange)
      return () => mq.removeEventListener('change', onChange)
    }
    mq.addListener(onChange)
    return () => mq.removeListener(onChange)
  }, [])

  // P2-05: Measure actual sticky top header + settings sub-bar height so top-center/top-right Toasts never overlap nav chrome
  useEffect(() => {
    if (typeof window === 'undefined') return
    const fallback = tab === 'settings' ? 124 : 68
    const measure = () => {
      const nodes = [desktopHeaderRef.current, mobileHeaderRef.current, settingsSubbarRef.current]
      let maxBottom = 0
      for (const el of nodes) {
        if (!el) continue
        const r = el.getBoundingClientRect()
        if (r.height > 0 && r.bottom > 0 && r.top >= -1 && r.bottom <= 240) {
          maxBottom = Math.max(maxBottom, Math.ceil(r.bottom))
        }
      }
      setTopNavClearance(maxBottom > 0 ? maxBottom + 12 : fallback)
    }
    measure()
    window.addEventListener('resize', measure)
    window.addEventListener('scroll', measure, { passive: true })
    let ro: ResizeObserver | null = null
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(measure)
      if (desktopHeaderRef.current) ro.observe(desktopHeaderRef.current)
      if (mobileHeaderRef.current) ro.observe(mobileHeaderRef.current)
      if (settingsSubbarRef.current) ro.observe(settingsSubbarRef.current)
    }
    return () => {
      window.removeEventListener('resize', measure)
      window.removeEventListener('scroll', measure)
      ro?.disconnect()
    }
  }, [tab, isMobileViewport, username, initialized])

  const isPreviewMode =
    runtimePreview ||
    (typeof window !== 'undefined' &&
      Boolean(new URLSearchParams(window.location.search).get('theme_preview')))

  // Apply Emerald exclusive options to <html> data attributes immediately
  useEffect(() => {
    document.documentElement.dataset.density = themeOptions.density
    document.documentElement.dataset.rowTint = themeOptions.row_tint ? 'true' : 'false'
    document.documentElement.dataset.reduceMotion = themeOptions.reduce_motion ? 'true' : 'false'
    try {
      window.localStorage.setItem('emerald_command_options', JSON.stringify(themeOptions))
    } catch {}
  }, [themeOptions])

  useEffect(() => {
    return () => {
      if (optionsDebounceRef.current !== null) {
        window.clearTimeout(optionsDebounceRef.current)
      }
    }
  }, [])

  // Reset dirty flag if user is not on settings tab & clean cloud-only URL params when leaving cloud tab
  useEffect(() => {
    if (tab !== 'settings') {
      setSettingsDirty(false)
      setSettingsSaveBarHeight(0)
    }
    if (tab !== 'cloud') {
      setCloudViewTrigger(null)
      if (typeof window !== 'undefined') {
        try {
          const url = new URL(window.location.href)
          if (url.searchParams.has('view') || url.searchParams.has('cid')) {
            url.searchParams.delete('view')
            url.searchParams.delete('cid')
            window.history.replaceState(window.history.state, '', url.toString())
          }
        } catch {}
      }
    }
  }, [tab])

  // Cold-start parallel boot: distinguish 401 (login) vs network/5xx disconnect
  const runBoot = useCallback(
    async (isRetry = false) => {
      if (isRetry) setRetryingBoot(true)
      else setCheckingAuth(true)
      setBootError(null)

      try {
        const [setupRes, meRes, rtRes] = await Promise.allSettled([
          api.setupStatus(),
          api.me(),
          api.themeRuntime(),
        ])

        if (rtRes.status === 'fulfilled' && rtRes.value) {
          const rt = rtRes.value
          setDocsEnabled(rt.docs_enabled === true)
          setRuntimePreview(
            Boolean(rt.effective_theme && rt.active_theme && rt.effective_theme !== rt.active_theme),
          )
          if (rt.theme_meta?.name) {
            setThemeDisplayName(rt.theme_meta.name)
          }
          // Sync server theme_mode only if user has no local override
          if (
            !hasLocalColorModeOverride() &&
            (rt.theme_mode === 'light' || rt.theme_mode === 'dark' || rt.theme_mode === 'system')
          ) {
            setMode(rt.theme_mode)
          }
          if (rt.theme_options && typeof rt.theme_options === 'object') {
            setThemeOptions((prev) => ({
              density: normalizeDensity(rt.theme_options?.density, prev.density),
              row_tint:
                typeof rt.theme_options?.row_tint === 'boolean'
                  ? rt.theme_options.row_tint
                  : prev.row_tint,
              reduce_motion:
                typeof rt.theme_options?.reduce_motion === 'boolean'
                  ? rt.theme_options.reduce_motion
                  : prev.reduce_motion,
            }))
          }
        }

        if (setupRes.status === 'fulfilled' && setupRes.value && !setupRes.value.initialized) {
          setInitialized(false)
          setUsername(null)
          return
        }

        if (meRes.status === 'fulfilled' && meRes.value) {
          setInitialized(true)
          setUsername(meRes.value.username)
          return
        }

        // me failed: check whether 401 (unauthenticated) vs network / 5xx fault
        const meErr = meRes.status === 'rejected' ? meRes.reason : null
        const setupErr = setupRes.status === 'rejected' ? setupRes.reason : null

        if (meErr instanceof ApiError && meErr.status === 401) {
          setInitialized(true)
          setUsername(null)
          return
        }

        // Network or 5xx error -> show high-contrast disconnect screen with Retry
        const errMsg =
          (meErr instanceof Error && meErr.message) ||
          (setupErr instanceof Error && setupErr.message) ||
          '无法连接 Telegram-115Bot 控制台服务，请检查网络或服务进程状态'
        setBootError(errMsg)
      } finally {
        setCheckingAuth(false)
        setRetryingBoot(false)
      }
    },
    [setMode],
  )

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setUsername(null)
    })
    void runBoot(false)
  }, [runBoot])

  const handleColorModeChange = useCallback(
    (next: ThemeMode) => {
      setMode(next)
      if (username) {
        api.patchThemeOptions({ theme_id: 'emerald-command', theme_mode: next }).catch(() => {
          toast.error('外观模式已本地生效，但同步至服务端失败')
        })
      }
    },
    [setMode, username],
  )

  const handleThemeOptionsChange = useCallback(
    (patch: Partial<EmeraldThemeOptions>) => {
      setThemeOptions((prev) => {
        const next = { ...prev, ...patch }
        if (username) {
          if (optionsDebounceRef.current !== null) {
            window.clearTimeout(optionsDebounceRef.current)
          }
          optionsDebounceRef.current = window.setTimeout(() => {
            optionsDebounceRef.current = null
            api
              .patchThemeOptions({
                theme_id: 'emerald-command',
                options: next,
              })
              .catch(() => {
                toast.error('保存主题选项至服务端失败，已仅在本地保留')
              })
          }, 250)
        }
        return next
      })
    },
    [username],
  )

  const guardedNavigate = useCallback(
    (
      nextTab: RouteTab,
      nextSection?: SettingsSection,
      replace = false,
      nextTaskFilter?: TaskFilter,
      after?: () => void,
    ) => {
      const leavingDirtySettings =
        tab === 'settings' &&
        settingsDirty &&
        (nextTab !== 'settings' || (nextSection && nextSection !== section))

      if (leavingDirtySettings) {
        setPendingLeaveAction(() => () => {
          setSettingsDirty(false)
          setSettingsDiscardNonce((n) => n + 1)
          navigate(nextTab, nextSection, replace, nextTaskFilter)
          after?.()
        })
        return
      }
      navigate(nextTab, nextSection, replace, nextTaskFilter)
      after?.()
    },
    [tab, section, settingsDirty, navigate],
  )

  const executeLogout = useCallback(async () => {
    if (loggingOut) return
    setLoggingOut(true)
    let serverRevoked = false
    try {
      await api.logout()
      serverRevoked = true
    } catch {
      serverRevoked = false
    } finally {
      clearAccountScopedCaches()
      clearAllClientCache()
      setSettingsDirty(false)
      setUsername(null)
      setLoggingOut(false)
      if (serverRevoked) {
        toast.success('已安全退出登录')
      } else {
        toast.warning('本地已清理，但服务端会话吊销未确认，请检查网络后重新登录或再次退出')
      }
    }
  }, [loggingOut])

  const handleLogout = useCallback(() => {
    if (loggingOut) return
    if (tab === 'settings' && settingsDirty) {
      setPendingLeaveAction(() => () => {
        setSettingsDirty(false)
        setSettingsDiscardNonce((n) => n + 1)
        void executeLogout()
      })
      return
    }
    void executeLogout()
  }, [loggingOut, tab, settingsDirty, executeLogout])

  const handleTogglePrivacy = useCallback(() => {
    const next = !privacyMode
    togglePrivacyMode()
    toast.success(
      next
        ? '已开启敏感信息脱敏模式（账号、路径与资源名已打码）'
        : '已关闭敏感信息脱敏模式（已恢复明文显示）',
    )
  }, [privacyMode, togglePrivacyMode])

  const jumpToSetting = useCallback(
    (targetTab: RouteTab, targetSection: SettingsSection | undefined, settingId: string) => {
      const leavingDirtySettings =
        tab === 'settings' &&
        settingsDirty &&
        (targetTab !== 'settings' || (targetSection && targetSection !== section))

      if (leavingDirtySettings) {
        setPendingLeaveAction(() => () => {
          setSettingsDirty(false)
          setSettingsDiscardNonce((n) => n + 1)
          navigate(targetTab, targetSection)
          scrollToSettingAnchor(settingId)
        })
        return
      }
      navigate(targetTab, targetSection)
      scrollToSettingAnchor(settingId)
    },
    [tab, section, settingsDirty, navigate],
  )

  const openCloudSubView = useCallback(
    (view: CloudSubView) => {
      const leavingDirtySettings = tab === 'settings' && settingsDirty
      const run = () => {
        setSettingsDirty(false)
        setSettingsDiscardNonce((n) => n + 1)
        navigate('cloud')
        setCloudViewTrigger((prev) => ({ view, nonce: (prev?.nonce ?? 0) + 1 }))
      }
      if (leavingDirtySettings) {
        setPendingLeaveAction(() => run)
        return
      }
      run()
    },
    [tab, settingsDirty, navigate],
  )

  const handleTriggerQr = useCallback(() => {
    guardedNavigate('dashboard', undefined, false, undefined, () => {
      setAutoOpenQr(true)
    })
  }, [guardedNavigate])

  const handleAutoOpenQrConsumed = useCallback(() => {
    setAutoOpenQr(false)
  }, [])

  // Command Palette bilingual index
  const commandItems = useMemo<CommandItem[]>(() => {
    return [
      {
        id: 'nav-dashboard',
        group: '工作台页面',
        label: '总览仪表台',
        breadcrumb: '工作台 / 总览',
        keywords: ['dashboard', 'home', 'kpi', 'storage', 'quota', '空间', '配额'],
        icon: <LayoutDashboard className="w-4 h-4" />,
        onSelect: () => guardedNavigate('dashboard'),
      },
      {
        id: 'nav-download',
        group: '工作台页面',
        label: '添加离线下载',
        breadcrumb: '工作台 / 添加下载',
        keywords: ['download', 'magnet', 'ed2k', 'torrent', '磁力', '投递'],
        icon: <DownloadCloud className="w-4 h-4" />,
        onSelect: () => guardedNavigate('download'),
      },
      {
        id: 'nav-tasks',
        group: '工作台页面',
        label: '统一任务队列',
        breadcrumb: '工作台 / 任务队列',
        keywords: ['tasks', 'queue', 'retry', 'sse', '队列'],
        icon: <ListTodo className="w-4 h-4" />,
        onSelect: () => guardedNavigate('tasks'),
      },
      {
        id: 'nav-cloud',
        group: '工作台页面',
        label: '115 云端离线任务',
        breadcrumb: '工作台 / 115 云端',
        keywords: ['cloud', '115', 'clear', '云端'],
        icon: <Cloud className="w-4 h-4" />,
        onSelect: () => openCloudSubView('tasks'),
      },
      {
        id: 'nav-cloud-files',
        group: '工作台页面',
        label: '网盘浏览与云端在线解压',
        breadcrumb: '工作台 / 115 云端 / 网盘浏览与云解压',
        keywords: [
          'cloud',
          'files',
          'extract',
          'unzip',
          'archive',
          'zip',
          'rar',
          '7z',
          '网盘浏览',
          '云解压',
          '在线解压',
          '压缩包',
        ],
        icon: <FolderOpen className="w-4 h-4" />,
        onSelect: () => openCloudSubView('files'),
      },
      {
        id: 'nav-themes',
        group: '工作台页面',
        label: '皮肤插件中心',
        breadcrumb: '工作台 / 皮肤中心',
        keywords: ['themes', 'skin', 'emerald', 'obsidian', '皮肤', '商店'],
        icon: <Palette className="w-4 h-4" />,
        onSelect: () => guardedNavigate('themes'),
      },
      {
        id: 'set-auto-retry',
        group: '系统设置',
        label: '自动重试机制与退避上限',
        breadcrumb: '系统设置 / 常规运行',
        keywords: ['auto retry', 'backoff', '重试'],
        icon: <Sliders className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'general', 'auto-retry'),
      },
      {
        id: 'set-notify-tg',
        group: '系统设置',
        label: 'Web/API 下载完成通知 Telegram',
        breadcrumb: '系统设置 / 常规运行',
        keywords: ['notify', 'telegram', '通知'],
        icon: <Sliders className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'general', 'notify-tg'),
      },
      {
        id: 'set-default-path',
        group: '系统设置',
        label: '默认下载目录与重载磁盘配置',
        breadcrumb: '系统设置 / 常规运行',
        keywords: ['default path', 'reload', '默认目录'],
        icon: <Sliders className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'general', 'default-save-path'),
      },
      {
        id: 'set-tg-bot',
        group: '系统设置',
        label: 'Telegram Bot Token 与允许用户 ID',
        breadcrumb: '系统设置 / 核心凭证',
        keywords: ['bot token', 'allowed user', 'tg', '热重启'],
        icon: <KeyRound className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'core', 'tg-bot'),
      },
      {
        id: 'set-appid-115',
        group: '系统设置',
        label: '115 开放平台 AppID',
        breadcrumb: '系统设置 / 核心凭证',
        keywords: ['115', 'appid', 'open'],
        icon: <KeyRound className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'core', 'app-id-115'),
      },
      {
        id: 'set-cloud-extract-cookie',
        group: '系统设置',
        label: '115 云端解压 Cookie / 扫码通道',
        breadcrumb: '系统设置 / 核心凭证',
        keywords: [
          'cloud extract',
          'cookie',
          'qr',
          'unzip',
          'p115',
          'alipaymini',
          'wechatmini',
          '云解压',
          '在线解压',
          '扫码',
          '凭据',
        ],
        icon: <KeyRound className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'core', 'cloud-extract-cookie'),
      },
      {
        id: 'set-mcp-service',
        group: '系统设置',
        label: 'MCP 服务配置（开关 / 权限模式 / Token / 客户端 JSON）',
        breadcrumb: '系统设置 / 核心凭证',
        keywords: [
          'mcp',
          'model context protocol',
          'mcp 服务配置',
          'mcp 权限模式',
          'mcp token',
          'streamable',
          'stdio',
          'claude',
          'cursor',
          'ai',
          '脱敏',
        ],
        icon: <Cpu className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'core', 'mcp-service'),
      },
      {
        id: 'set-category-folder',
        group: '系统设置',
        label: '分类下载目录可视化编辑',
        breadcrumb: '系统设置 / 核心凭证',
        keywords: ['category', 'folder', '分类', '目录'],
        icon: <KeyRound className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'core', 'category-folder'),
      },
      {
        id: 'set-clean-policy',
        group: '系统设置',
        label: '垃圾清理开关与体积阈值（50M/100M/200M/400M）',
        breadcrumb: '系统设置 / 媒体与清理',
        keywords: ['clean_policy', 'less_than', '垃圾清理', '体积'],
        icon: <Sparkles className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'media', 'clean-less-than'),
      },
      {
        id: 'set-strm',
        group: '系统设置',
        label: 'STRM 软链路径映射（CD2 / STRM）',
        breadcrumb: '系统设置 / 媒体与清理',
        keywords: ['strm', 'cd2', 'mount_root'],
        icon: <Sparkles className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'media', 'strm-emby'),
      },
      {
        id: 'set-emby',
        group: '系统设置',
        label: 'Emby 媒体库刷新通知',
        breadcrumb: '系统设置 / 媒体与清理',
        keywords: ['emby', 'server', 'api key', '媒体库'],
        icon: <Sparkles className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'media', 'emby-notify'),
      },
      {
        id: 'set-debounce-params',
        group: '系统设置',
        label: '消息合并与交互防抖参数',
        breadcrumb: '系统设置 / 媒体与清理',
        keywords: ['debounce', 'merge', 'timeout', '防抖', '合并', '超时', '面板防抖'],
        icon: <Sliders className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'media', 'debounce-params'),
      },
      {
        id: 'set-config-backup',
        group: '系统设置',
        label: 'config.yaml 备份导出与导入迁移',
        breadcrumb: '系统设置 / 配置与实时日志',
        keywords: ['backup', 'export', 'import', 'yaml', '备份'],
        icon: <FileCode2 className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'backup', 'config-backup'),
      },
      {
        id: 'set-api-key',
        group: '系统设置',
        label: 'REST API 密钥查看与重置',
        breadcrumb: '系统设置 / 配置与实时日志',
        keywords: ['api key', 'rotate', 'curl', '密钥'],
        icon: <FileCode2 className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'backup', 'api-key'),
      },
      {
        id: 'set-password',
        group: '系统设置',
        label: '修改 Web 登录账号与密码',
        breadcrumb: '系统设置 / 配置与实时日志',
        keywords: ['password', 'admin', '改密'],
        icon: <FileCode2 className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'backup', 'change-password'),
      },
      {
        id: 'set-live-logs',
        group: '系统设置',
        label: '实时 SSE 运行日志终端',
        breadcrumb: '系统设置 / 配置与实时日志',
        keywords: ['logs', 'sse', 'terminal', '日志'],
        icon: <FileCode2 className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'backup', 'live-logs'),
      },
      {
        id: 'set-em-density',
        group: 'Emerald 专属选项',
        label: '调节表格与工作台行密度（超紧/紧凑/舒适）',
        breadcrumb: '皮肤中心 / 专属选项',
        keywords: ['density', 'ultra-compact', 'compact', 'comfortable', '密度'],
        icon: <Sliders className="w-4 h-4" />,
        onSelect: () => jumpToSetting('themes', undefined, 'theme-density'),
      },
      {
        id: 'set-em-row-tint',
        group: 'Emerald 专属选项',
        label: themeOptions.row_tint ? '关闭异常状态行高亮' : '开启异常状态行高亮',
        breadcrumb: '皮肤中心 / 专属选项',
        keywords: ['row_tint', 'tint', '行着色', '状态行'],
        icon: <Rows3 className="w-4 h-4" />,
        onSelect: () => {
          handleThemeOptionsChange({ row_tint: !themeOptions.row_tint })
          toast.success(
            themeOptions.row_tint ? '已关闭异常状态行高亮' : '已开启异常/失败/待重试状态行高亮',
          )
        },
      },
      {
        id: 'set-theme-install',
        group: 'Emerald 专属选项',
        label: '安装新皮肤（GitHub / Zip / 商店源）',
        breadcrumb: '皮肤中心 / 安装插件',
        keywords: ['install', 'github', 'zip', 'store', '安装皮肤'],
        icon: <Palette className="w-4 h-4" />,
        onSelect: () => jumpToSetting('themes', undefined, 'theme-install'),
      },
      {
        id: 'act-mode-light',
        group: '快捷操作',
        label: '切换为浅色模式（翡翠白）',
        keywords: ['light', 'theme', '浅色', '明亮'],
        icon: <Sun className="w-4 h-4" />,
        onSelect: () => {
          handleColorModeChange('light')
          toast.success('已切换为浅色模式')
        },
      },
      {
        id: 'act-mode-dark',
        group: '快捷操作',
        label: '切换为深色模式（暗翠）',
        keywords: ['dark', 'theme', '深色', '暗翠'],
        icon: <Moon className="w-4 h-4" />,
        onSelect: () => {
          handleColorModeChange('dark')
          toast.success('已切换为暗翠深色模式')
        },
      },
      {
        id: 'act-mode-system',
        group: '快捷操作',
        label: '外观主题跟随操作系统',
        keywords: ['system', 'auto', '跟随系统'],
        icon: <Monitor className="w-4 h-4" />,
        onSelect: () => {
          handleColorModeChange('system')
          toast.success('主题外观已设为跟随系统')
        },
      },
      {
        id: 'act-qr-auth',
        group: '快捷操作',
        label: '发起 115 开放平台扫码授权',
        keywords: ['qr', '115', 'auth', '扫码'],
        icon: <QrCode className="w-4 h-4" />,
        onSelect: handleTriggerQr,
      },
      ...(docsEnabled
        ? [
            {
              id: 'act-swagger',
              group: '快捷操作',
              label: '新标签打开 Swagger API 文档',
              keywords: ['swagger', 'openapi', 'docs', 'api'],
              icon: <ExternalLink className="w-4 h-4" />,
              onSelect: () => window.open('/docs', '_blank', 'noopener,noreferrer'),
            },
          ]
        : []),
      {
        id: 'act-privacy-mode',
        group: '快捷操作',
        label: privacyMode
          ? '关闭敏感信息脱敏 / 隐私模式（恢复明文）'
          : '开启敏感信息脱敏 / 隐私模式（隐藏账号与资源名）',
        keywords: ['privacy', 'mask', 'hide', 'sensitive', '隐私', '脱敏', '打码', '防窥'],
        icon: privacyMode ? <ShieldCheck className="w-4 h-4" /> : <EyeOff className="w-4 h-4" />,
        onSelect: () => handleTogglePrivacy(),
      },
      {
        id: 'act-fallback-default',
        group: '快捷操作',
        label: '切回官方默认安全皮肤 Obsidian Prism（应急逃生门）',
        breadcrumb: '/?theme=obsidian-prism',
        keywords: ['obsidian-prism', 'fallback', 'escape', '回退', '应急', '兜底', '默认皮肤'],
        icon: <LifeBuoy className="w-4 h-4" />,
        onSelect: () => {
          window.location.href = '/?theme=obsidian-prism'
        },
      },
    ]
  }, [
    guardedNavigate,
    jumpToSetting,
    openCloudSubView,
    handleColorModeChange,
    handleThemeOptionsChange,
    themeOptions.row_tint,
    handleTogglePrivacy,
    handleTriggerQr,
    privacyMode,
    docsEnabled,
  ])

  const breadcrumbs = useMemo<Array<{ label: string; onClick?: () => void }>>(() => {
    const base = [{ label: '工作台', onClick: () => guardedNavigate('dashboard') }]
    if (tab === 'dashboard') {
      return [...base, { label: '运行总览' }]
    }
    if (tab === 'settings') {
      const domain = SETTINGS_DOMAINS.find((d) => d.id === section)
      return [
        ...base,
        { label: '系统设置', onClick: () => guardedNavigate('settings', 'general') },
        { label: domain?.label || '常规运行' },
      ]
    }
    const found = TOP_NAV.find((n) => n.id === tab)
    return [...base, { label: found?.label || '总览' }]
  }, [tab, section, guardedNavigate])

  if (checkingAuth) {
    return (
      <div className="min-h-screen em-canvas flex items-center justify-center p-6">
        <div className="em-panel rounded-2xl max-w-xs w-full flex flex-col items-center text-center gap-3">
          <EmeraldBrandMark size={40} />
          <div className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
            <Loader2
              data-loading-spinner="true"
              className="w-4 h-4 animate-spin"
              style={{ color: 'var(--accent)' }}
            />
            正在连接翡翠工作台…
          </div>
          <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
            正在并行核验初始化状态与管理员会话
          </p>
        </div>
      </div>
    )
  }

  // Network / 5xx Disconnect Fault Screen (never misrouted to LoginPage)
  if (bootError) {
    return (
      <div className="min-h-screen em-canvas flex items-center justify-center p-6">
        <div
          role="alert"
          className="em-panel rounded-2xl max-w-md w-full space-y-4 text-center"
          style={{ borderColor: 'var(--danger-border)' }}
        >
          <div
            className="w-12 h-12 rounded-2xl mx-auto flex items-center justify-center"
            style={{ backgroundColor: 'var(--danger-soft)', color: 'var(--danger)' }}
          >
            <AlertTriangle className="w-6 h-6" />
          </div>
          <div className="space-y-1.5">
            <h1 className="text-base font-semibold" style={{ color: 'var(--text-primary)' }}>
              控制台服务暂时无法连接
            </h1>
            <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
              {getPrivacySafeErrorMessage(bootError, '服务连接暂不可用，请检查服务状态后重试', privacyMode)}
            </p>
          </div>
          <div className="flex flex-wrap items-center justify-center gap-2.5 pt-1">
            <button
              type="button"
              disabled={retryingBoot}
              onClick={() => void runBoot(true)}
              className="em-btn-primary h-10 min-w-[128px] px-5 rounded-xl text-xs sm:text-sm inline-flex items-center justify-center gap-2 disabled:opacity-60"
            >
              <RefreshCw
                data-loading-spinner={retryingBoot ? 'true' : undefined}
                className={`w-4 h-4 shrink-0 ${retryingBoot ? 'animate-spin' : ''}`}
              />
              <span>{retryingBoot ? '连接中…' : '立即重试'}</span>
            </button>
            <a
              href="/?theme=obsidian-prism"
              className="em-btn-secondary h-10 px-4 rounded-xl text-xs sm:text-sm inline-flex items-center justify-center gap-1.5"
            >
              <LifeBuoy className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
              <span>应急默认皮肤</span>
            </a>
          </div>
        </div>
      </div>
    )
  }

  if (!initialized) {
    return (
      <MotionConfig reducedMotion={themeOptions.reduce_motion ? 'always' : 'user'}>
        <SetupWizardPage
          colorMode={mode}
          onColorModeChange={handleColorModeChange}
          onComplete={(u) => {
            markAuthSessionActive()
            setInitialized(true)
            setUsername(u)
            toast.success('初始化完成，欢迎使用 Emerald Command')
          }}
        />
        <Toaster position="bottom-right" richColors theme={resolved} />
      </MotionConfig>
    )
  }

  if (!username) {
    return (
      <MotionConfig reducedMotion={themeOptions.reduce_motion ? 'always' : 'user'}>
        <LoginPage
          colorMode={mode}
          onColorModeChange={handleColorModeChange}
          onSuccess={(u) => {
            markAuthSessionActive()
            setUsername(u)
            toast.success(`欢迎回来，${maskAccount(u, readStoredPrivacyMode())}`)
          }}
        />
        <Toaster position="bottom-right" richColors theme={resolved} />
      </MotionConfig>
    )
  }

  const badgeText = isPreviewMode ? '预览' : themeDisplayName
  // P2-R01 & P1-1: Desktop (>= 1024px) sticky save bar clearance from viewport bottom (+ 16px breathing room);
  // on very tall viewports with short collapsed settings content, switch Toaster to top-right to prevent collision or top clipping
  const desktopToastBottom =
    tab === 'settings' && settingsDirty ? Math.max(84, settingsSaveBarHeight + 16) : 20
  const useTopRightForShortSettings =
    !isMobileViewport &&
    tab === 'settings' &&
    settingsDirty &&
    typeof window !== 'undefined' &&
    desktopToastBottom > Math.floor(window.innerHeight * 0.45)

  return (
    <MotionConfig reducedMotion={themeOptions.reduce_motion ? 'always' : 'user'}>
      <div className="min-h-screen em-canvas flex flex-col">
        {/* DESKTOP SINGLE-TIER 56px COMMAND BAR (>= 1024px lg, z-40) */}
        <header ref={desktopHeaderRef} className="hidden lg:block sticky top-0 z-40 shrink-0">
          <div
            className="h-14"
            style={{
              backgroundColor: 'var(--bg-glass)',
              backdropFilter: 'blur(12px)',
              WebkitBackdropFilter: 'blur(12px)',
              borderBottom: '1px solid var(--border-strong)',
            }}
          >
            <div className="max-w-[1400px] h-full mx-auto px-3 xl:px-6 flex items-center justify-between gap-1.5 xl:gap-3">
              {/* Brand Mark (zero overflow at 1024px, full title at 1280px+, badge at 2xl) */}
              <button
                type="button"
                onClick={() => guardedNavigate('dashboard')}
                className="flex items-center gap-2 shrink-0 text-left rounded-lg active:scale-[0.98] transition-transform"
                title="返回运行总览"
              >
                <EmeraldBrandMark size={26} />
                <div className="leading-tight flex items-center gap-1.5">
                  <span className="text-sm font-semibold tracking-tight whitespace-nowrap" style={{ color: 'var(--text-primary)' }}>
                    <span className="hidden xl:inline">Telegram-</span>115Bot
                  </span>
                  <span
                    className={`${isPreviewMode ? 'inline-flex' : 'hidden 2xl:inline-flex'} items-center text-xs font-mono font-semibold px-1.5 py-0.5 rounded whitespace-nowrap`}
                    style={{
                      backgroundColor: isPreviewMode ? 'var(--warning-soft)' : 'var(--accent-soft)',
                      color: isPreviewMode ? 'var(--warning)' : 'var(--accent-ink)',
                      border: `1px solid ${isPreviewMode ? 'var(--warning-border)' : 'var(--accent-border)'}`,
                    }}
                    title={badgeText}
                  >
                    {badgeText}
                  </span>
                </div>
              </button>

              {/* Center Horizontal Primary Navigation Capsule Tray (all 6 fit cleanly at 1024px) */}
              <nav
                aria-label="主工作台导航"
                className="flex items-center p-1 rounded-xl gap-0.5 shrink-0"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  border: '1px solid var(--border-strong)',
                }}
              >
                {TOP_NAV.map((item) => {
                  const Icon = item.icon
                  const active = tab === item.id
                  return (
                    <button
                      key={item.id}
                      type="button"
                      aria-current={active ? 'page' : undefined}
                      onClick={() =>
                        item.id === 'settings'
                          ? guardedNavigate('settings', section)
                          : guardedNavigate(item.id)
                      }
                      className="h-8 px-2 xl:px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap transition-[background-color,color,border-color,transform] duration-150 active:scale-[0.97]"
                      style={{
                        backgroundColor: active ? 'var(--bg-surface)' : 'transparent',
                        color: active ? 'var(--accent-ink)' : 'var(--text-secondary)',
                        border: `1px solid ${active ? 'var(--accent-border)' : 'transparent'}`,
                        boxShadow: active ? '0 1px 2px rgba(15, 23, 42, 0.08)' : 'none',
                      }}
                    >
                      <Icon className="w-3.5 h-3.5 shrink-0" style={{ color: active ? 'var(--accent)' : 'inherit' }} />
                      <span>{item.label}</span>
                    </button>
                  )
                })}
              </nav>

              {/* Right Controls: Cmd+K + Tri-State Switcher + Privacy + User & Logout */}
              <div className="flex items-center gap-1.5 xl:gap-2 shrink-0">
                <button
                  type="button"
                  onClick={() => setCmdOpen(true)}
                  className="em-btn-secondary h-8 px-2 xl:px-2.5 rounded-lg inline-flex items-center gap-1.5 text-xs"
                  style={{ color: 'var(--text-secondary)' }}
                  title="打开全局命令面板 (⌘K / Ctrl+K)"
                  aria-label="打开全局命令面板"
                >
                  <Search className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                  <span className="hidden xl:inline">搜索命令…</span>
                  <kbd
                    className="hidden xl:inline-flex px-1.5 py-0.5 text-xs font-mono rounded"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      color: 'var(--text-secondary)',
                      border: '1px solid var(--border-subtle)',
                    }}
                  >
                    ⌘K
                  </kbd>
                </button>

                <ColorModeToggle mode={mode} onChange={handleColorModeChange} />

                <PrivacyModeToggle
                  privacyMode={privacyMode}
                  onToggle={handleTogglePrivacy}
                  variant="pill"
                />

                <div
                  className="inline-flex items-center gap-1 xl:gap-1.5 px-1.5 xl:pl-2.5 xl:pr-1 h-8 rounded-lg text-xs shrink-0"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-strong)',
                  }}
                >
                  <span className="hidden xl:inline-block w-1.5 h-1.5 rounded-full shrink-0" style={{ backgroundColor: 'var(--accent)' }} />
                  <span className="hidden xl:inline font-mono text-xs max-w-[92px] truncate" style={{ color: 'var(--text-primary)' }}>
                    {privacyMode ? maskAccount(username) : username}
                  </span>
                  <button
                    type="button"
                    disabled={loggingOut}
                    onClick={handleLogout}
                    className="em-btn-ghost h-6 px-1.5 rounded-md inline-flex items-center gap-1 text-xs disabled:opacity-60"
                    title={`退出登录 (${privacyMode ? maskAccount(username) : username})`}
                    aria-label={loggingOut ? '正在退出登录' : '退出登录'}
                  >
                    {loggingOut ? (
                      <>
                        <Loader2
                          data-loading-spinner="true"
                          className="w-3.5 h-3.5 animate-spin shrink-0"
                          style={{ color: 'var(--accent)' }}
                        />
                        <span className="hidden xl:inline">退出中…</span>
                      </>
                    ) : (
                      <LogOut className="w-3.5 h-3.5 shrink-0" />
                    )}
                  </button>
                </div>
              </div>
            </div>
          </div>
        </header>

        {/* COMPACT & MOBILE STICKY TOP BAR (< 1024px lg, solid opaque surface) */}
        <header
          ref={mobileHeaderRef}
          className="em-mobile-topbar lg:hidden sticky top-0 z-40"
          style={{
            backgroundColor: 'var(--bg-surface)',
            borderBottom: '1px solid var(--border-strong)',
          }}
        >
          <div className="em-mobile-topbar-inner h-14 safe-px flex items-center justify-between gap-1.5">
            <button
              type="button"
              onClick={() => guardedNavigate('dashboard')}
              className="em-mobile-brand flex items-center gap-1.5 sm:gap-2 min-w-0 min-h-[44px]"
            >
              <EmeraldBrandMark size={28} />
              <div className="flex items-center gap-1.5 min-w-0">
                <span className="text-sm font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                  {breadcrumbs[breadcrumbs.length - 1]?.label || themeDisplayName}
                </span>
                {isPreviewMode && (
                  <span
                    className="text-xs font-medium px-1.5 py-0.5 rounded shrink-0"
                    style={{
                      backgroundColor: 'var(--warning-soft)',
                      color: 'var(--warning)',
                      border: '1px solid var(--warning-border)',
                    }}
                  >
                    预览
                  </span>
                )}
              </div>
            </button>

            <div className="em-mobile-topbar-actions flex items-center gap-0.5 sm:gap-1 shrink-0">
              <button
                type="button"
                onClick={() => setCmdOpen(true)}
                aria-label="打开命令面板"
                className="w-11 h-11 rounded-xl inline-flex items-center justify-center shrink-0 active:scale-[0.97] transition-transform"
              >
                <span
                  className="em-btn-secondary w-9 h-9 sm:w-10 sm:h-10 rounded-xl flex items-center justify-center"
                  style={{ color: 'var(--accent)' }}
                >
                  <Search className="w-4 h-4" />
                </span>
              </button>
              {/* Compact single cycling toggle on narrow phones (<640px) with genuine 44x44px hit area and zero overlap */}
              <button
                type="button"
                onClick={() => {
                  const next = mode === 'light' ? 'dark' : mode === 'dark' ? 'system' : 'light'
                  handleColorModeChange(next)
                }}
                aria-label={`切换外观模式（当前：${mode === 'light' ? '浅色' : mode === 'dark' ? '深色' : '跟随系统'}）`}
                title={`点击切换浅/深/系统（当前：${mode === 'light' ? '浅色' : mode === 'dark' ? '深色' : '跟随系统'}）`}
                className="sm:hidden w-11 h-11 rounded-xl inline-flex items-center justify-center shrink-0 active:scale-[0.97] transition-transform"
              >
                <span
                  className="em-btn-secondary w-9 h-9 rounded-xl flex items-center justify-center"
                  style={{ color: 'var(--accent)' }}
                >
                  {mode === 'light' ? (
                    <Sun className="w-4 h-4" />
                  ) : mode === 'dark' ? (
                    <Moon className="w-4 h-4" />
                  ) : (
                    <Monitor className="w-4 h-4" />
                  )}
                </span>
              </button>
              <div className="hidden sm:inline-flex">
                <ColorModeToggle mode={mode} onChange={handleColorModeChange} />
              </div>
              <PrivacyModeToggle
                privacyMode={privacyMode}
                onToggle={handleTogglePrivacy}
                variant="icon-md"
              />
              <button
                type="button"
                disabled={loggingOut}
                onClick={handleLogout}
                aria-label={loggingOut ? '退出中…' : '退出登录'}
                className="w-11 h-11 rounded-xl inline-flex items-center justify-center shrink-0 active:scale-[0.97] transition-transform disabled:opacity-60"
              >
                <span
                  className="em-btn-secondary w-9 h-9 sm:w-10 sm:h-10 rounded-xl flex items-center justify-center"
                  style={{ color: 'var(--text-secondary)' }}
                >
                  {loggingOut ? (
                    <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin" style={{ color: 'var(--accent)' }} />
                  ) : (
                    <LogOut className="w-4 h-4" />
                  )}
                </span>
              </button>
            </div>
          </div>
        </header>

        {/* SETTINGS-ONLY DOMAIN SUB-BAR (Breadcrumbs + 4 Setting Domains; unsticks at max-height: 500px) */}
        {tab === 'settings' && (
          <div
            ref={settingsSubbarRef}
            className="em-settings-subbar sticky top-14 z-30"
            style={{
              backgroundColor: 'var(--bg-subbar)',
              backdropFilter: 'blur(10px)',
              WebkitBackdropFilter: 'blur(10px)',
              borderBottom: '1px solid var(--border-strong)',
            }}
          >
            <div className="max-w-[1400px] mx-auto safe-px lg:px-6 py-2 flex flex-wrap items-center justify-between gap-2.5">
              {/* Clickable Breadcrumb (desktop lg+) */}
              <nav aria-label="面包屑导航" className="hidden lg:flex items-center gap-1.5 text-xs min-w-0">
                {breadcrumbs.map((crumb, idx) => {
                  const isLast = idx === breadcrumbs.length - 1
                  return (
                    <React.Fragment key={idx}>
                      {idx > 0 && (
                        <ChevronRight className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
                      )}
                      {crumb.onClick && !isLast ? (
                        <button
                          type="button"
                          onClick={crumb.onClick}
                          className="font-medium hover:underline truncate"
                          style={{ color: 'var(--text-secondary)' }}
                        >
                          {crumb.label}
                        </button>
                      ) : (
                        <span
                          aria-current={isLast ? 'page' : undefined}
                          className="font-semibold truncate"
                          style={{ color: 'var(--text-primary)' }}
                        >
                          {crumb.label}
                        </span>
                      )}
                    </React.Fragment>
                  )
                })}
              </nav>

              {/* Settings 4-Domain Tabs */}
              <div
                role="tablist"
                aria-label="系统设置配置域"
                className="flex items-center gap-1.5 overflow-x-auto no-scrollbar w-full lg:w-auto"
              >
                {SETTINGS_DOMAINS.map((dom) => {
                  const DomIcon = dom.icon
                  const active = section === dom.id
                  return (
                    <button
                      key={dom.id}
                      type="button"
                      role="tab"
                      aria-selected={active}
                      onClick={() => guardedNavigate('settings', dom.id)}
                      className="h-9 lg:h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap shrink-0 transition-[background-color,color,border-color,transform] duration-150 active:scale-[0.97]"
                      style={{
                        backgroundColor: active ? 'var(--accent-soft)' : 'var(--bg-surface)',
                        color: active ? 'var(--accent-ink)' : 'var(--text-secondary)',
                        border: `1px solid ${active ? 'var(--accent)' : 'var(--border-control)'}`,
                      }}
                    >
                      <DomIcon className="w-3.5 h-3.5 shrink-0" style={{ color: active ? 'var(--accent)' : 'inherit' }} />
                      <span>{dom.label}</span>
                    </button>
                  )
                })}
              </div>
            </div>
          </div>
        )}

        {/* MAIN WORKSPACE */}
        <main className="em-main-workspace flex-1 w-full max-w-[1400px] mx-auto safe-px sm:px-5 lg:px-6 py-4 sm:py-5 safe-content-pb">
          <Suspense fallback={<PageFallbackSkeleton />}>
            {tab === 'dashboard' && (
              <DashboardPage
                onNavigate={guardedNavigate}
                autoOpenQr={autoOpenQr}
                onAutoOpenQrConsumed={handleAutoOpenQrConsumed}
                docsEnabled={docsEnabled}
              />
            )}
            {tab === 'download' && (
              <DownloadPage onNavigate={guardedNavigate} onTriggerQr={handleTriggerQr} />
            )}
            {tab === 'tasks' && (
              <TasksPage
                initialFilter={taskFilter}
                onFilterChange={(nextFilter) => guardedNavigate('tasks', undefined, true, nextFilter)}
              />
            )}
            {tab === 'cloud' && (
              <CloudPage
                onNavigate={guardedNavigate}
                onTriggerQr={handleTriggerQr}
                requestedView={cloudViewTrigger}
              />
            )}
            {tab === 'themes' && (
              <ThemesPage
                themeOptions={themeOptions}
                onThemeOptionsChange={handleThemeOptionsChange}
              />
            )}
            {tab === 'settings' && (
              <SettingsPage
                section={section}
                onSectionChange={(sec) => guardedNavigate('settings', sec)}
                onDirtyChange={setSettingsDirty}
                onSaveBarHeightChange={setSettingsSaveBarHeight}
                onUsernameChange={(nextUser) => {
                  setUsername((prev) => (prev ? nextUser : prev))
                }}
                discardSignal={settingsDiscardNonce}
                docsEnabled={docsEnabled}
              />
            )}
          </Suspense>
        </main>

        {/* COMPACT & MOBILE SAFE AREA BOTTOM NAVIGATION BAR (< 1024px lg, opaque elevated surface) */}
        <nav
          aria-label="移动端底部导航"
          className="em-mobile-bottombar lg:hidden fixed bottom-0 inset-x-0 z-40 safe-pb"
          style={{
            backgroundColor: 'var(--bg-elevated)',
            borderTop: '1px solid var(--border-strong)',
            boxShadow: 'var(--elevated-bar-shadow)',
          }}
        >
          <div className="grid grid-cols-6">
            {TOP_NAV.map((item) => {
              const Icon = item.icon
              const active = tab === item.id
              return (
                <button
                  key={item.id}
                  type="button"
                  aria-current={active ? 'page' : undefined}
                  onClick={() =>
                    item.id === 'settings'
                      ? guardedNavigate('settings', section)
                      : guardedNavigate(item.id)
                  }
                  className="em-mobile-nav-btn min-h-[50px] flex flex-col items-center justify-center gap-0.5 text-xs font-medium transition-colors relative active:scale-[0.96]"
                  style={{ color: active ? 'var(--accent-ink)' : 'var(--text-secondary)' }}
                >
                  {active && (
                    <span
                      className="absolute top-0 left-3 right-3 h-0.5 rounded-b-full"
                      style={{ backgroundColor: 'var(--accent)' }}
                    />
                  )}
                  <Icon className="em-mobile-nav-icon w-[18px] h-[18px] shrink-0" style={{ color: active ? 'var(--accent)' : 'inherit' }} />
                  <span className="leading-none">{item.shortLabel}</span>
                </button>
              )
            })}
          </div>
        </nav>

        {/* Accessible Native Cmd+K Command Palette */}
        <CommandPalette open={cmdOpen} onOpenChange={setCmdOpen} items={commandItems} />

        {/* Unsaved Settings Leave Confirmation Modal */}
        <DangerConfirmModal
          open={Boolean(pendingLeaveAction)}
          title="存在未保存的配置改动"
          description="当前系统设置表单包含尚未保存至 config.yaml 的修改。直接离开将丢弃这些改动，是否继续？"
          confirmLabel="放弃更改并离开"
          cancelLabel="留在当前页"
          tone="warning"
          onConfirm={() => {
            const action = pendingLeaveAction
            setPendingLeaveAction(null)
            action?.()
          }}
          onCancel={() => setPendingLeaveAction(null)}
        />

        {/* Responsive Sonner Toaster: Desktop bottom-right (or top-right below full header/subbar on short tall pages), Tablet/Mobile top-center below active header */}
        <Toaster
          position={isMobileViewport ? 'top-center' : useTopRightForShortSettings ? 'top-right' : 'bottom-right'}
          richColors
          theme={resolved}
          offset={
            isMobileViewport
              ? { top: topNavClearance, left: 12, right: 12 }
              : useTopRightForShortSettings
              ? { top: topNavClearance, right: 16 }
              : { bottom: desktopToastBottom, right: 16 }
          }
          mobileOffset={{ top: topNavClearance, left: 12, right: 12 }}
        />
      </div>
    </MotionConfig>
  )
}
