import React, { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Check,
  Code2,
  Copy,
  Cpu,
  Eye,
  EyeOff,
  KeyRound,
  Link2,
  Loader2,
  Lock,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  Wrench,
} from 'lucide-react'
import { toast } from 'sonner'
import {
  api,
  type McpSettingsPayload,
  type UpdateMcpSettingsPayload,
} from '../api/client'
import { maskPath, maskText, usePrivacyMode } from '../hooks/usePrivacyMode'
import { copyToClipboard } from '../utils/clipboard'
import { CollapsiblePanel } from './CollapsiblePanel'
import { DangerConfirmModal } from './DangerConfirmModal'
import { LockedControlGuard } from './LockedControlGuard'
import { SegmentedControl } from './SegmentedControl'
import { ThemedCheckbox } from './ThemedCheckbox'

type ClientTemplateKind = 'streamable-http' | 'stdio-bridge'

interface InlineSwitchProps {
  checked: boolean
  disabled?: boolean
  onChange: (next: boolean) => void
  ariaLabel: string
  tone?: 'accent' | 'danger'
}

function InlineSwitch({
  checked,
  disabled = false,
  onChange,
  ariaLabel,
  tone = 'accent',
}: InlineSwitchProps) {
  const activeBg = tone === 'danger' ? 'var(--danger-solid, var(--danger))' : 'var(--accent-solid)'
  const activeBorder = tone === 'danger' ? 'var(--danger-border)' : 'var(--accent-border)'
  const activeKnob = tone === 'danger' ? 'var(--danger-solid-fg, #FFFFFF)' : 'var(--accent-solid-fg)'

  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={ariaLabel}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className="relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors duration-150 disabled:opacity-45 disabled:cursor-not-allowed active:scale-[0.97] disabled:active:scale-100 after:content-[''] after:absolute after:-inset-2.5"
      style={{
        backgroundColor: checked ? activeBg : 'var(--bg-subtle)',
        border: `1px solid ${checked ? activeBorder : 'var(--border-control, var(--border-strong))'}`,
      }}
    >
      <span
        className="inline-block h-4 w-4 rounded-full transition-transform duration-150"
        style={{
          backgroundColor: checked ? activeKnob : 'var(--text-secondary)',
          transform: checked ? 'translateX(22px)' : 'translateX(3px)',
        }}
      />
    </button>
  )
}

interface McpSettingsCardProps {
  scrollMarginClassName?: string
}

export function McpSettingsCard({ scrollMarginClassName = 'scroll-mt-24' }: McpSettingsCardProps = {}) {
  const { privacyMode, setPrivacyMode } = usePrivacyMode()

  const [mcp, setMcp] = useState<McpSettingsPayload | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [savingField, setSavingField] = useState<string | null>(null)

  const [showToken, setShowToken] = useState(false)
  const [templateKind, setTemplateKind] = useState<ClientTemplateKind>('streamable-http')
  const [includeRealToken, setIncludeRealToken] = useState(false)
  const [copiedKey, setCopiedKey] = useState<'endpoint' | 'token' | 'config' | null>(null)

  // Structured confirmations
  const [confirmEnableDestructive, setConfirmEnableDestructive] = useState(false)
  const [confirmRotateToken, setConfirmRotateToken] = useState<'custom' | 'reuse' | null>(null)
  const [rotating, setRotating] = useState(false)

  const isSavingAny = savingField !== null || rotating

  const loadMcp = useCallback(async () => {
    setLoading(true)
    setLoadError(null)
    try {
      const res = await api.getMcpSettings()
      setMcp(res)
    } catch (err: any) {
      setLoadError(err?.message || '读取 MCP 服务配置失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadMcp()
  }, [loadMcp])

  // Force hide plaintext token & real-token JSON whenever global privacy mode turns ON
  useEffect(() => {
    if (privacyMode) {
      setShowToken(false)
      setIncludeRealToken(false)
    }
  }, [privacyMode])

  const markCopied = (key: 'endpoint' | 'token' | 'config') => {
    setCopiedKey(key)
    window.setTimeout(() => {
      setCopiedKey((cur) => (cur === key ? null : cur))
    }, 1800)
  }

  const copyText = async (
    text: string,
    key: 'endpoint' | 'token' | 'config',
    successMessage: string,
  ) => {
    const ok = await copyToClipboard(text)
    if (ok) {
      markCopied(key)
      toast.success(successMessage)
    } else {
      toast.error('剪贴板写入失败，请手动选中复制')
    }
  }

  const patchMcp = async (
    patch: UpdateMcpSettingsPayload,
    fieldKey: string,
    successMessage: string,
  ) => {
    if (savingField !== null) return
    setSavingField(fieldKey)
    try {
      const updated = await api.updateMcpSettings(patch)
      setMcp(updated)
      toast.success(successMessage)
    } catch (err: any) {
      toast.error(err?.message || '更新 MCP 配置失败')
    } finally {
      setSavingField(null)
    }
  }

  const handleToggleDestructive = (next: boolean) => {
    if (isSavingAny || !mcp?.enabled || mcp.mode !== 'full') return
    if (next) {
      setConfirmEnableDestructive(true)
      return
    }
    void patchMcp(
      { allow_destructive: false },
      'allow_destructive',
      '已关闭 MCP 删除网盘源文件权限',
    )
  }

  const executeEnableDestructive = async () => {
    if (savingField !== null) return
    setSavingField('allow_destructive')
    try {
      const updated = await api.updateMcpSettings({ allow_destructive: true })
      setMcp(updated)
      setConfirmEnableDestructive(false)
      toast.success('已允许 MCP 单条/批量删除网盘源文件（clear_task 仍受护栏保护）')
    } catch (err: any) {
      toast.error(err?.message || '开启权限失败')
    } finally {
      setSavingField(null)
    }
  }

  const executeRotateToken = async () => {
    if (!confirmRotateToken || rotating) return
    const useWebApiKey = confirmRotateToken === 'reuse'
    setRotating(true)
    try {
      const updated = await api.rotateMcpToken(useWebApiKey)
      setMcp(updated)
      setConfirmRotateToken(null)
      if (!useWebApiKey && !privacyMode) {
        setShowToken(true)
      }
      toast.success(
        useWebApiKey
          ? '已切回复用 Web REST API Key'
          : '已生成全新的独立 MCP Token，请同步更新 AI 客户端配置',
      )
    } catch (err: any) {
      toast.error(err?.message || '轮换 MCP Token 失败')
    } finally {
      setRotating(false)
    }
  }

  const origin =
    typeof window !== 'undefined' ? window.location.origin : 'https://panel.example.com'
  const endpointPath = mcp?.endpoint_path || '/mcp'
  const realEndpointUrl = `${origin}${endpointPath}`
  const displayEndpointUrl = privacyMode
    ? `${maskPath(origin)}${endpointPath}`
    : realEndpointUrl

  const canRevealToken = !privacyMode && showToken && Boolean(mcp?.effective_token)
  const displayTokenText = privacyMode
    ? '••••••••••••••••••••••••••••••••'
    : canRevealToken
    ? mcp!.effective_token
    : mcp?.token_masked || '••••••••••••••••••••••••••••••••'

  const effectiveUseRealToken = includeRealToken && !privacyMode && Boolean(mcp?.effective_token)

  const clientConfigJson = useMemo(() => {
    const tokenVal = effectiveUseRealToken ? mcp!.effective_token : '<YOUR_MCP_TOKEN>'
    const urlVal = privacyMode ? displayEndpointUrl : realEndpointUrl

    if (templateKind === 'streamable-http') {
      return JSON.stringify(
        {
          mcpServers: {
            'telegram-115bot': {
              type: 'streamable-http',
              url: urlVal,
              headers: {
                Authorization: `Bearer ${tokenVal}`,
              },
            },
          },
        },
        null,
        2,
      )
    }

    return JSON.stringify(
      {
        mcpServers: {
          'telegram-115bot': {
            command: 'npx',
            args: [
              '-y',
              'mcp-remote',
              urlVal,
              '--header',
              `Authorization:Bearer ${tokenVal}`,
            ],
          },
        },
      },
      null,
      2,
    )
  }, [effectiveUseRealToken, mcp, privacyMode, displayEndpointUrl, realEndpointUrl, templateKind])

  const toolsList = mcp?.tools ?? []
  const totalToolsCount = mcp?.tool_counts?.total ?? toolsList.length
  const readOnlyCount =
    mcp?.tool_counts?.read_only ?? toolsList.filter((tool) => tool.read_only).length
  const writeCount =
    mcp?.tool_counts?.write ?? Math.max(0, totalToolsCount - readOnlyCount)
  const exposedCount =
    mcp?.tool_counts?.exposed ?? toolsList.filter((tool) => tool.exposed).length

  return (
    <div className="space-y-4">
      <section
        data-setting-id="mcp-service"
        className={`rounded-2xl space-y-5 ${scrollMarginClassName}`}
        style={{
          backgroundColor: 'var(--bg-surface)',
          border: '1px solid var(--border-subtle)',
          boxShadow: 'var(--card-shadow)',
          padding: 'var(--space-card, 1.25rem)',
        }}
      >
        {/* 1. Top Status & Master Switch Strip */}
        <div className="space-y-3.5">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="space-y-1 min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2">
                <Cpu className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                  MCP 服务接入（Model Context Protocol）
                </h2>
                <span
                  className="inline-flex items-center text-xs font-medium px-2 py-0.5 rounded-full"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    color: 'var(--text-secondary)',
                    border: '1px solid var(--border-subtle)',
                  }}
                >
                  即时生效
                </span>
                {mcp ? (
                  <span
                    className="inline-flex items-center gap-1.5 text-xs font-medium px-2 py-0.5 rounded-full tabular-nums"
                    style={
                      mcp.enabled
                        ? {
                            backgroundColor: 'var(--success-soft)',
                            color: 'var(--success)',
                            border: '1px solid var(--success-border)',
                          }
                        : {
                            backgroundColor: 'var(--bg-subtle)',
                            color: 'var(--text-secondary)',
                            border: '1px solid var(--border-subtle)',
                          }
                    }
                  >
                    <span
                      className="w-1.5 h-1.5 rounded-full shrink-0"
                      style={{
                        backgroundColor: mcp.enabled ? 'var(--success)' : 'var(--text-muted)',
                      }}
                    />
                    {mcp.enabled ? `已启用 · 暴露 ${exposedCount} 个工具` : '已停用'}
                  </span>
                ) : null}
              </div>
              <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                供 Claude Desktop、Cursor、Magpie 等 AI 客户端通过 Streamable HTTP 接入，支持离线任务管理、文件/压缩包上传解析与 115 云端在线解压进度查询；本卡片内修改立即生效，无需点击页面「保存全部配置」
                {mcp?.protocol_versions && mcp.protocol_versions.length > 0
                  ? `（协议 ${mcp.protocol_versions.join(' / ')}）`
                  : ''}
              </p>
            </div>

            <div className="flex items-center gap-2.5 shrink-0">
              {/* Fixed-width status slot prevents switch from shifting horizontally */}
              <div className="min-w-[68px] flex justify-end">
                {(loading || isSavingAny) && (
                  <span className="inline-flex items-center gap-1 text-xs" style={{ color: 'var(--accent)' }}>
                    <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                    <span>{loading ? '加载中' : '保存中'}</span>
                  </span>
                )}
              </div>
              <InlineSwitch
                checked={Boolean(mcp?.enabled)}
                disabled={loading || !mcp || isSavingAny}
                onChange={(next) =>
                  void patchMcp(
                    { enabled: next },
                    'enabled',
                    next ? '已启用 MCP 服务接入' : '已停用 MCP 服务接入',
                  )
                }
                ariaLabel="启用或停用 MCP 服务"
              />
            </div>
          </div>

          {loadError ? (
            <div
              role="alert"
              className="rounded-xl px-3.5 py-3 flex flex-wrap items-center justify-between gap-2 text-xs"
              style={{
                backgroundColor: 'var(--danger-soft)',
                border: '1px solid var(--danger-border)',
                color: 'var(--danger)',
              }}
            >
              <span className="font-medium">{privacyMode ? maskText(loadError) : loadError}</span>
              <button
                type="button"
                onClick={() => void loadMcp()}
                className="min-h-[34px] px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 transition-transform active:scale-[0.97]"
                style={{
                  backgroundColor: 'var(--bg-surface)',
                  color: 'var(--text-primary)',
                  border: '1px solid var(--border-control, var(--border-strong))',
                }}
              >
                <RefreshCw className="w-3.5 h-3.5" />
                重试加载
              </button>
            </div>
          ) : loading && !mcp ? (
            <div className="space-y-3 py-1" aria-busy="true">
              <div
                className="h-11 rounded-xl animate-pulse"
                style={{ backgroundColor: 'var(--bg-subtle)' }}
              />
              <div
                className="h-28 rounded-xl animate-pulse"
                style={{ backgroundColor: 'var(--bg-subtle)' }}
              />
            </div>
          ) : mcp ? (
            <LockedControlGuard
              locked={!mcp.enabled}
              reason="MCP 服务当前已停用，客户端无法连接；开启右上角主开关后可配置权限、Token 与接入 JSON。"
              actionLabel="立即启用 MCP"
              onAction={() =>
                void patchMcp({ enabled: true }, 'enabled', '已启用 MCP 服务接入')
              }
              className="space-y-5"
            >
              {/* Streamable HTTP Endpoint Row */}
              <div
                className="rounded-xl px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-xs"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  border: '1px solid var(--border-subtle)',
                }}
              >
                <div className="flex items-center gap-2 min-w-0 flex-1">
                  <Link2 className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                  <span className="shrink-0 font-medium" style={{ color: 'var(--text-secondary)' }}>
                    Streamable HTTP 端点
                  </span>
                  <code
                    className="font-mono truncate"
                    style={{ color: 'var(--text-primary)' }}
                    title={displayEndpointUrl}
                  >
                    {displayEndpointUrl}
                  </code>
                </div>
                <button
                  type="button"
                  onClick={() =>
                    void copyText(
                      privacyMode ? displayEndpointUrl : realEndpointUrl,
                      'endpoint',
                      privacyMode
                        ? '隐私模式下已复制脱敏端点占位地址'
                        : 'MCP Streamable HTTP 端点已复制',
                    )
                  }
                  className="min-h-[32px] min-w-[92px] px-2.5 rounded-lg text-xs font-medium inline-flex items-center justify-center gap-1.5 shrink-0 transition-transform active:scale-[0.97]"
                  style={{
                    backgroundColor: 'var(--bg-surface)',
                    color: 'var(--text-primary)',
                    border: '1px solid var(--border-control, var(--border-strong))',
                  }}
                >
                  {copiedKey === 'endpoint' ? (
                    <>
                      <Check className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--success)' }} />
                      <span>已复制</span>
                    </>
                  ) : (
                    <>
                      <Copy className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                      <span>复制端点</span>
                    </>
                  )}
                </button>
              </div>

              {/* 2. Permission Mode & Safety Policies */}
              <div
                className="pt-5 space-y-4"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                {/* Permission Mode Segmented Control */}
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="space-y-1 min-w-0 flex-1">
                    <div className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                      权限模式
                    </div>
                    <p className="text-xs leading-relaxed tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                      {mcp.mode === 'read_only'
                        ? `当前仅暴露 ${readOnlyCount} 个只读查询工具（含状态配额、文件上传解析预览、实时任务与云解压进度查询），阻断全部下载投递、重试与删除操作`
                        : `当前暴露 ${exposedCount} / ${totalToolsCount} 个工具（含 ${readOnlyCount} 只读 + ${writeCount} 读写操作，支持文档/压缩包解析投递与云解压）`}
                    </p>
                  </div>
                  <SegmentedControl<'read_only' | 'full'>
                    ariaLabel="MCP 权限模式"
                    size="sm"
                    disabled={isSavingAny}
                    value={mcp.mode}
                    onChange={(next) => {
                      if (next === mcp.mode || isSavingAny) return
                      void patchMcp(
                        { mode: next },
                        'mode',
                        next === 'read_only'
                          ? 'MCP 已切换为只读模式'
                          : 'MCP 已切换为读写模式',
                      )
                    }}
                    options={[
                      { value: 'read_only', label: '只读模式', badge: readOnlyCount },
                      { value: 'full', label: '读写模式', badge: totalToolsCount },
                    ]}
                  />
                </div>

                {/* Destructive Guard Switch — genuinely locked under read_only */}
                <div
                  className="pt-4 space-y-2.5"
                  style={{ borderTop: '1px solid var(--border-subtle)' }}
                >
                  <LockedControlGuard
                    locked={mcp.mode !== 'full'}
                    compact
                    reason="当前为只读模式，已禁用删除网盘源文件选项；切换为「读写模式」后可按需开启。"
                    actionLabel="切至读写模式"
                    onAction={() =>
                      void patchMcp({ mode: 'full' }, 'mode', 'MCP 已切换为读写模式')
                    }
                  >
                    <div className="flex items-start justify-between gap-4">
                      <div className="space-y-1 min-w-0">
                        <div className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                          允许 MCP 删除网盘源文件
                        </div>
                        <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                          默认关闭；仅当开启且处于读写模式时，允许单条/批量删除云端任务附带删除 115 网盘源文件
                        </p>
                      </div>
                      <InlineSwitch
                        checked={Boolean(mcp.allow_destructive)}
                        disabled={isSavingAny || mcp.mode !== 'full'}
                        onChange={handleToggleDestructive}
                        ariaLabel="允许 MCP 删除网盘源文件"
                        tone="danger"
                      />
                    </div>
                  </LockedControlGuard>
                  <div
                    className="rounded-xl px-3 py-2 flex items-start gap-2 text-xs leading-relaxed"
                    style={{
                      backgroundColor: 'var(--warning-soft)',
                      border: '1px solid var(--warning-border)',
                      color: 'var(--warning)',
                    }}
                  >
                    <ShieldAlert className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>
                      硬性安全护栏：<code className="font-mono font-semibold">clear_task</code> 工具永久锁定{' '}
                      <code className="font-mono font-semibold">flag=0/1/2</code>，无论此开关是否开启，均严禁批量删除网盘源文件。
                    </span>
                  </div>
                </div>

                {/* Mask Sensitive Tool Output Switch */}
                <div
                  className="pt-4 flex items-start justify-between gap-4"
                  style={{ borderTop: '1px solid var(--border-subtle)' }}
                >
                  <div className="space-y-1 min-w-0">
                    <div className="text-xs font-semibold flex items-center gap-1.5" style={{ color: 'var(--text-primary)' }}>
                      <ShieldCheck className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                      MCP 返回结果脱敏（隐藏账号、路径与资源名）
                    </div>
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      开启后，服务端向 AI 客户端返回的 115 昵称、UID、目录路径、文件名与链接将自动打码，降低模型上下文泄露风险
                    </p>
                  </div>
                  <InlineSwitch
                    checked={Boolean(mcp.mask_sensitive)}
                    disabled={isSavingAny}
                    onChange={(next) =>
                      void patchMcp(
                        { mask_sensitive: next },
                        'mask_sensitive',
                        next ? '已开启 MCP 返回结果脱敏' : '已关闭 MCP 返回结果脱敏',
                      )
                    }
                    ariaLabel="MCP 返回结果脱敏"
                  />
                </div>
              </div>

              {/* 3. Bearer Token Management */}
              <div
                className="pt-5 space-y-3"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <KeyRound className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                    <span className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                      Bearer 认证 Token
                    </span>
                    <span
                      className="text-xs font-medium px-2 py-0.5 rounded-full"
                      style={{
                        backgroundColor: 'var(--bg-subtle)',
                        color: 'var(--text-secondary)',
                        border: '1px solid var(--border-subtle)',
                      }}
                    >
                      {mcp.using_web_api_key ? '复用 Web API Key' : '独立 MCP Token'}
                    </span>
                  </div>
                  {privacyMode && (
                    <button
                      type="button"
                      onClick={() => setPrivacyMode(false)}
                      className="inline-flex items-center gap-1 text-xs font-medium underline-offset-2 hover:underline"
                      style={{ color: 'var(--warning)' }}
                    >
                      <Lock className="w-3 h-3" />
                      隐私模式已锁定查看/复制（点击关闭）
                    </button>
                  )}
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <div
                    className="flex-1 min-w-[200px] h-9 px-3 rounded-xl font-mono text-xs flex items-center truncate"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      border: '1px solid var(--border-control, var(--border-strong))',
                      color: 'var(--text-primary)',
                    }}
                  >
                    {displayTokenText}
                  </div>
                  <button
                    type="button"
                    disabled={privacyMode}
                    aria-disabled={privacyMode}
                    onClick={() => setShowToken((v) => !v)}
                    className="h-9 w-9 rounded-xl inline-flex items-center justify-center shrink-0 transition-transform active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed disabled:active:scale-100"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      border: '1px solid var(--border-control, var(--border-strong))',
                      color: 'var(--text-primary)',
                    }}
                    title={
                      privacyMode
                        ? '隐私脱敏模式已开启，关闭顶栏隐私开关后可查看'
                        : canRevealToken
                        ? '隐藏 Token'
                        : '显示 Token'
                    }
                    aria-label={
                      privacyMode
                        ? '隐私脱敏模式下禁止查看 MCP Token'
                        : canRevealToken
                        ? '隐藏 MCP Token'
                        : '显示 MCP Token'
                    }
                  >
                    {canRevealToken ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                  </button>
                  <button
                    type="button"
                    disabled={privacyMode || !mcp.effective_token}
                    aria-disabled={privacyMode || !mcp.effective_token}
                    title={privacyMode ? '隐私脱敏模式已开启，禁止复制明文 Token' : '复制 MCP Token'}
                    onClick={() => {
                      if (!mcp.effective_token) return
                      void copyText(mcp.effective_token, 'token', 'MCP Token 已复制到剪贴板')
                    }}
                    className="h-9 min-w-[104px] px-3 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 shrink-0 transition-transform active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed disabled:active:scale-100"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      border: '1px solid var(--border-control, var(--border-strong))',
                      color: 'var(--text-primary)',
                    }}
                  >
                    {copiedKey === 'token' ? (
                      <>
                        <Check className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--success)' }} />
                        <span>已复制</span>
                      </>
                    ) : (
                      <>
                        <Copy className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                        <span>复制 Token</span>
                      </>
                    )}
                  </button>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    disabled={isSavingAny}
                    onClick={() => setConfirmRotateToken('custom')}
                    className="min-h-[34px] min-w-[132px] px-3 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 transition-transform active:scale-[0.97] disabled:opacity-50 disabled:cursor-not-allowed"
                    style={{
                      backgroundColor: 'var(--danger-soft)',
                      color: 'var(--danger)',
                      border: '1px solid var(--danger-border)',
                    }}
                  >
                    <RefreshCw
                      data-loading-spinner={rotating ? 'true' : undefined}
                      className={`w-3.5 h-3.5 shrink-0 ${rotating ? 'animate-spin' : ''}`}
                    />
                    <span>
                      {rotating
                        ? '处理中…'
                        : mcp.has_custom_token
                        ? '轮换独立 Token'
                        : '生成独立 Token'}
                    </span>
                  </button>

                  {mcp.has_custom_token && (
                    <button
                      type="button"
                      disabled={isSavingAny}
                      onClick={() => setConfirmRotateToken('reuse')}
                      className="min-h-[34px] px-3 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 transition-transform active:scale-[0.97] disabled:opacity-50 disabled:cursor-not-allowed"
                      style={{
                        backgroundColor: 'var(--bg-subtle)',
                        color: 'var(--text-primary)',
                        border: '1px solid var(--border-control, var(--border-strong))',
                      }}
                    >
                      <RotateCcw className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                      <span>切回复用 Web API Key</span>
                    </button>
                  )}
                </div>
              </div>

              {/* 4. One-Click Client Configuration JSON */}
              <div
                className="pt-5 space-y-3"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <div className="flex flex-wrap items-center justify-between gap-2.5">
                  <div className="space-y-0.5">
                    <div className="flex items-center gap-2">
                      <Code2 className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                      <span className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                        一键复制客户端接入配置
                      </span>
                    </div>
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      {templateKind === 'streamable-http'
                        ? '推荐：将 JSON 粘贴到 Cursor / Claude Desktop / Magpie MCP Hub 配置文件的 mcpServers 节点下即可使用'
                        : '桥接模式：适用于暂不支持远程 Streamable HTTP 的旧客户端，运行端需预装 Node.js (npx)'}
                    </p>
                  </div>
                  <SegmentedControl<ClientTemplateKind>
                    ariaLabel="MCP 客户端配置模板类型"
                    size="sm"
                    value={templateKind}
                    onChange={setTemplateKind}
                    options={[
                      { value: 'streamable-http', label: 'Streamable HTTP（推荐）' },
                      { value: 'stdio-bridge', label: 'Stdio 桥接脚本' },
                    ]}
                  />
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2">
                  <ThemedCheckbox
                    checked={effectiveUseRealToken}
                    disabled={privacyMode}
                    onChange={setIncludeRealToken}
                    label={
                      <span>
                        包含真实 Token（默认用 <code className="font-mono">&lt;YOUR_MCP_TOKEN&gt;</code> 占位防截屏泄露）
                      </span>
                    }
                  />

                  <button
                    type="button"
                    onClick={() =>
                      void copyText(
                        clientConfigJson,
                        'config',
                        effectiveUseRealToken
                          ? '含真实 Token 的 MCP 客户端 JSON 已复制'
                          : 'MCP 客户端配置 JSON（占位符版）已复制',
                      )
                    }
                    className="min-h-[34px] min-w-[122px] px-3 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 shrink-0 transition-transform active:scale-[0.97]"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      border: '1px solid var(--border-control, var(--border-strong))',
                      color: 'var(--text-primary)',
                    }}
                  >
                    {copiedKey === 'config' ? (
                      <>
                        <Check className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--success)' }} />
                        <span>已复制 JSON</span>
                      </>
                    ) : (
                      <>
                        <Copy className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                        <span>复制配置 JSON</span>
                      </>
                    )}
                  </button>
                </div>

                <pre
                  className="text-xs font-mono rounded-xl p-3.5 overflow-x-auto leading-relaxed"
                  style={{
                    backgroundColor: '#0D1117',
                    color: '#E4E4E7',
                    border: '1px solid var(--border-control, var(--border-strong))',
                  }}
                >
                  {clientConfigJson}
                </pre>
              </div>
            </LockedControlGuard>
          ) : null}
        </div>
      </section>

      {/* 5. Default-Collapsed MCP Tools Inventory */}
      {mcp && (
        <CollapsiblePanel
          title={`查看 MCP 工具清单（共 ${totalToolsCount} 个，当前暴露 ${exposedCount} 个）`}
          summary={`只读工具 ${readOnlyCount} 个 · 读写工具 ${writeCount} 个 · 涵盖离线任务、文件/压缩包解析投递与云解压进度查询`}
          icon={<Wrench className="w-4 h-4" />}
          defaultOpen={false}
        >
          {!mcp.tools || mcp.tools.length === 0 ? (
            <div className="py-4 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
              暂无已注册的 MCP 工具元数据
            </div>
          ) : (
            <div className="divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
              {mcp.tools.map((tool) => (
                <div
                  key={tool.name}
                  className="py-2.5 first:pt-0 last:pb-0 space-y-1"
                  style={{ borderColor: 'var(--border-subtle)' }}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                      <code
                        className="text-xs font-mono font-semibold"
                        style={{ color: 'var(--text-primary)' }}
                      >
                        {tool.name}
                      </code>
                      {tool.title && tool.title !== tool.name && (
                        <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                          · {tool.title}
                        </span>
                      )}
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5 shrink-0">
                      <span
                        className="text-xs font-medium px-2 py-0.5 rounded-md"
                        style={{
                          backgroundColor: 'var(--bg-subtle)',
                          color: 'var(--text-secondary)',
                          border: '1px solid var(--border-subtle)',
                        }}
                      >
                        {tool.read_only ? '只读' : '读写'}
                      </span>
                      {tool.destructive && (
                        <span
                          className="text-xs font-medium px-2 py-0.5 rounded-md"
                          style={{
                            backgroundColor: 'var(--danger-soft)',
                            color: 'var(--danger)',
                            border: '1px solid var(--danger-border)',
                          }}
                        >
                          可删源文件
                        </span>
                      )}
                      <span
                        className="text-xs font-medium px-2 py-0.5 rounded-md"
                        style={
                          tool.exposed
                            ? {
                                backgroundColor: 'var(--success-soft)',
                                color: 'var(--success)',
                                border: '1px solid var(--success-border)',
                              }
                            : {
                                backgroundColor: 'var(--bg-subtle)',
                                color: 'var(--text-muted)',
                                border: '1px solid var(--border-subtle)',
                              }
                        }
                      >
                        {tool.exposed ? '已暴露' : '未暴露'}
                      </span>
                    </div>
                  </div>
                  {tool.description && (
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      {tool.description}
                    </p>
                  )}
                </div>
              ))}
            </div>
          )}
        </CollapsiblePanel>
      )}

      {/* Confirm Enable Destructive Source Deletion */}
      <DangerConfirmModal
        open={confirmEnableDestructive}
        title="开启 MCP 删除网盘源文件权限"
        description="开启后，在读写模式下 AI 客户端调用单条或批量删除 115 云端任务时，可附带删除 115 网盘中的对应源文件。"
        consequences={[
          '单条/批量删除云端任务支持 delete_source=true（不可逆删除源文件）',
          'clear_task 工具仍永久锁定 flag=0/1/2，始终禁止批量清空源文件',
          '可随时通过本开关一键关闭恢复保护',
        ]}
        confirmLabel="确认开启此权限"
        loadingLabel="开启中…"
        tone="warning"
        loading={savingField === 'allow_destructive'}
        onConfirm={executeEnableDestructive}
        onCancel={() => setConfirmEnableDestructive(false)}
      />

      {/* Confirm Rotate / Reuse MCP Token */}
      <DangerConfirmModal
        open={confirmRotateToken !== null}
        title={
          confirmRotateToken === 'reuse'
            ? '切回复用 Web REST API Key'
            : mcp?.has_custom_token
            ? '轮换独立 MCP Token'
            : '生成独立 MCP Token'
        }
        description={
          confirmRotateToken === 'reuse'
            ? '将清除当前独立 MCP Token 并改回复用 Web REST API Key，使用旧独立 Token 的 AI 客户端需要同步更新。'
            : '将签发一个仅用于 MCP 端点的全新独立随机 Bearer Token；旧 Token 将立即失效，需同步更新所有已连接的 AI 客户端配置。'
        }
        confirmLabel={
          confirmRotateToken === 'reuse'
            ? '确认切回复用'
            : mcp?.has_custom_token
            ? '确认轮换 Token'
            : '确认生成独立 Token'
        }
        loadingLabel="处理中…"
        tone="danger"
        loading={rotating}
        onConfirm={executeRotateToken}
        onCancel={() => setConfirmRotateToken(null)}
      />
    </div>
  )
}
