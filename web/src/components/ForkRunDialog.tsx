/** 「从这里重跑」分叉对话框：改写/追加指令、可选换模型，明示工具将重新执行。
 *
 * 展示组件：表单状态留在内部（每次打开重置），确认时把原始输入交给父级，
 * 由父级经 agent/forkFlow 组装参数并调用 run.fork —— 失败显示在弹窗内，
 * 取消直接关闭，什么都不发生。
 *
 * 模式泾渭分明（backend ForkMode 对应）：
 * - 重来（restart，默认）：分叉点后工具重新执行，红色警示 + 确认；
 * - 重放（replay）：零副作用，工具结果沿用历史、模型输入取自请求存档
 *   逐字一致，故禁用指令输入（后端禁止 replay + instruction 组合）。
 */

import { useEffect, useState } from 'react'

import type { ForkRunMode } from '../api/runs'
import type { ForkErrorDetail, ForkFormState } from '../agent/forkFlow'
import { Button, Input, Textarea } from './ui'

/** 已注册 provider（来自设置页同一数据源 model_settings.get）。 */
export interface ForkProviderOption {
  provider: string
  model: string
}

const MODE_OPTIONS: Array<{ value: ForkRunMode; label: string; hint: string }> = [
  { value: 'restart', label: '重来', hint: '分叉点之后的工具重新执行' },
  { value: 'replay', label: '重放', hint: '零副作用：工具结果沿用历史' },
]

export interface ForkRunDialogProps {
  open: boolean
  busy?: boolean
  /** 确认失败时的错误（弹窗内展示，弹窗保持打开）。 */
  error?: ForkErrorDetail | null
  /** 分叉点在人读时间线上的描述，如「#12 · 完成 read_file」。 */
  forkPointLabel: string
  /** 源 Run 的原始指令，仅作参考展示（不预填，避免重复下发）。 */
  sourceLabel?: string | null
  sourceProvider?: string | null
  sourceModel?: string | null
  /** 已注册 provider 列表；为空时退化为自由输入，不阻塞主流程。 */
  providers?: ForkProviderOption[]
  /** 初始（以及每次打开时重置到）的重跑语义，默认「重来」。 */
  defaultMode?: ForkRunMode
  onConfirm: (form: ForkFormState) => void
  onCancel: () => void
}

export default function ForkRunDialog({
  open,
  busy = false,
  error = null,
  forkPointLabel,
  sourceLabel,
  sourceProvider,
  sourceModel,
  providers = [],
  defaultMode = 'restart',
  onConfirm,
  onCancel,
}: ForkRunDialogProps): React.JSX.Element | null {
  const [mode, setMode] = useState<ForkRunMode>(defaultMode)
  const [instruction, setInstruction] = useState('')
  const [provider, setProvider] = useState('')
  const [model, setModel] = useState('')

  // 每次打开都回到初始态：指令留空 = 沿用后端默认续跑指令。
  useEffect(() => {
    if (open) {
      setMode(defaultMode)
      setInstruction('')
      setProvider('')
      setModel('')
    }
  }, [open, defaultMode])

  if (!open) return null

  const replay = mode === 'replay'

  // 选中已注册 provider 时预填其默认模型，仍可手改；清空则一并清掉。
  const selectProvider = (next: string): void => {
    setProvider(next)
    const match = providers.find((item) => item.provider === next)
    setModel(match ? match.model : '')
  }

  return (
    <div className="dialog-overlay" role="presentation">
      <div className="dialog dialog--fork" role="dialog" aria-modal="true" aria-label="从这里重跑">
        <h3 className="dialog__title">从这里重跑</h3>
        <div className="dialog__message">
          <p>分叉点：<code>{forkPointLabel}</code></p>
          {sourceLabel ? <p className="fork-form__source">原指令：{sourceLabel}</p> : null}
        </div>
        <div className="fork-form">
          <div className="fork-mode-picker" role="radiogroup" aria-label="重跑方式">
            {MODE_OPTIONS.map((option) => (
              <button
                key={option.value}
                type="button"
                role="radio"
                aria-checked={mode === option.value}
                className={mode === option.value ? 'active' : ''}
                disabled={busy}
                onClick={() => setMode(option.value)}
              >
                <strong>{option.label}</strong>
                <small>{option.hint}</small>
              </button>
            ))}
          </div>
          <label className="fork-form__field">
            <span>
              {replay
                ? '重放不支持改写指令：模型输入取自请求存档、逐字一致'
                : '新指令（改写或追加当时的指令）'}
            </span>
            <Textarea
              rows={3}
              placeholder={
                replay
                  ? '重放模式沿用当时的输入，无需也不能改写'
                  : '留空则使用默认续跑指令；例如：换个思路，先跑测试再继续'
              }
              value={instruction}
              disabled={busy || replay}
              onChange={(event) => setInstruction(event.target.value)}
            />
          </label>
          <details className="fork-form__advanced">
            <summary>
              高级：换模型（可选，默认沿用原 Run 的模型{replay ? '；重放换模型 = 同一输入喂不同模型，公平对比' : ''}）
            </summary>
            <label className="fork-form__field">
              <span>Provider（留空沿用默认）</span>
              {providers.length > 0 ? (
                <select
                  className="input"
                  value={provider}
                  disabled={busy}
                  onChange={(event) => selectProvider(event.target.value)}
                >
                  <option value="">沿用默认</option>
                  {providers.map((item) => (
                    <option key={item.provider} value={item.provider}>{item.provider}</option>
                  ))}
                </select>
              ) : (
                <Input
                  value={provider}
                  placeholder="留空沿用默认"
                  disabled={busy}
                  onChange={(event) => setProvider(event.target.value)}
                />
              )}
            </label>
            <label className="fork-form__field">
              <span>模型（留空沿用默认）</span>
              <Input
                value={model}
                placeholder="留空沿用默认"
                disabled={busy}
                onChange={(event) => setModel(event.target.value)}
              />
            </label>
            <p className="fork-form__hint">
              当前：{sourceProvider ?? '—'} · {sourceModel ?? '—'}
            </p>
          </details>
          {replay ? (
            <div className="fork-note" role="note">
              <strong>重放是零副作用的受控对比</strong>
              <p>
                工具结果沿用历史、一个都不执行，也不会弹审批；每步发给模型的输入与当时逐字一致，
                因此换一个模型就是同一局面的公平对比。
              </p>
            </div>
          ) : (
            <div className="fork-warning" role="note">
              <strong>分叉点之后的工具将重新执行</strong>
              <p>可能写文件、运行命令，审批也要重新走一遍。原会话与原 Run 保持不变。</p>
            </div>
          )}
          {error ? (
            <div className="error-text fork-form__error" role="alert">
              <strong>{error.title}</strong>
              <p>{error.message}</p>
            </div>
          ) : null}
        </div>
        <div className="dialog__actions">
          <Button variant="ghost" size="sm" disabled={busy} onClick={onCancel}>取消</Button>
          <Button
            variant="primary"
            size="sm"
            disabled={busy}
            onClick={() => onConfirm({ mode, instruction, provider, model })}
          >
            {busy
              ? '正在创建岔路…'
              : replay ? '创建重放岔路' : '创建岔路'}
          </Button>
        </div>
      </div>
    </div>
  )
}
