/** 「从这里重跑」分叉流程的纯逻辑层：参数组装、终态判断、错误解释。
 *
 * 拆出来是为了让确认流 / 取消流 / 错误流在 node 测试环境（无 DOM）下可测；
 * 组件只做展示与接线，不携带业务判断。
 */

import type { RunStatus } from '../api/types'
import type { ForkRunMode, ForkRunParams, ForkRunResult } from '../api/runs'
import { RpcMethodErrorCode } from '../rpc/methods'
import { RpcError } from '../rpc/errors'

/** 与 backend app/run/models.py 的 TERMINAL_STATUSES 保持一致。 */
export const TERMINAL_RUN_STATUSES: readonly RunStatus[] = [
  'completed',
  'failed',
  'cancelled',
  'interrupted',
]

export function runCanBeForked(status: string): boolean {
  return (TERMINAL_RUN_STATUSES as readonly string[]).includes(status)
}

/** 弹窗表单的原始输入（未 trim，空白 = 沿用默认）。 */
export interface ForkFormState {
  mode: ForkRunMode
  instruction: string
  provider: string
  model: string
}

/** 把表单输入组装成 run.fork 参数。
 *
 * - 可选项 trim 后为空则整个省略（沿用默认）；
 * - mode 显式携带（泾渭分明的两个语义，不靠后端默认值）；
 * - replay 时丢弃 instruction（后端禁止组合；重放输入必须与存档逐字一致），
 *   即使 UI 层已禁用输入框，这里再兜一层。
 */
export function buildForkParams(
  runId: string,
  eventSequence: number,
  form: ForkFormState,
): ForkRunParams {
  const params: ForkRunParams = {
    run_id: runId,
    event_sequence: eventSequence,
    mode: form.mode,
  }
  if (form.mode !== 'replay') {
    const instruction = form.instruction.trim()
    if (instruction) params.instruction = instruction
  }
  const provider = form.provider.trim()
  if (provider) params.provider = provider
  const model = form.model.trim()
  if (model) params.model = model
  return params
}

export interface ForkErrorDetail {
  title: string
  message: string
}

/** 把 run.fork 的失败翻译成用户能懂中文；非终态与「无可重放步」（INVALID_STATE）
 * 单独给兜底文案，其余保留原始 message。 */
export function describeForkError(cause: unknown): ForkErrorDetail {
  if (cause instanceof RpcError) {
    if (cause.code === RpcMethodErrorCode.InvalidState) {
      // 重放模式下分叉点之后没有存档的模型步可重放。
      if (cause.message.includes('nothing to replay')) {
        return {
          title: '这一步之后没有可重放的内容',
          message: '分叉点之后没有存档的模型步了。可以改选「重来」从这里重新执行，或换一个更早的分叉点再重放。',
        }
      }
      return {
        title: '这条 Run 现在不能重跑',
        message: '只有已经结束（完成 / 失败 / 取消 / 中断）的 Run 才能分叉，请稍后刷新再试。',
      }
    }
    if (cause.code === RpcMethodErrorCode.ResourceNotFound) {
      return {
        title: '找不到源 Run',
        message: '这条执行可能已被删除，请刷新列表。',
      }
    }
    return { title: '创建岔路失败', message: cause.message }
  }
  return {
    title: '创建岔路失败',
    message: cause instanceof Error ? cause.message : String(cause),
  }
}

export interface ForkFlowDeps {
  forkRun: (params: ForkRunParams) => Promise<ForkRunResult>
  /** 成功：页面据此关闭弹窗、提示并跳转到岔路会话。 */
  onSuccess: (result: ForkRunResult) => void
  /** 失败：弹窗内展示错误，弹窗不关闭、源页面不动。 */
  onError: (detail: ForkErrorDetail) => void
}

/** 确认后的执行流：调 run.fork，成功走 onSuccess、失败走 onError，永不抛出。 */
export async function runForkFlow(
  params: ForkRunParams,
  deps: ForkFlowDeps,
): Promise<void> {
  try {
    deps.onSuccess(await deps.forkRun(params))
  } catch (cause) {
    deps.onError(describeForkError(cause))
  }
}
