/** Run API：全部走共享 JSON-RPC WebSocket。 */

import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'
import type {
  AgentEvent,
  AgentRunTrace,
  AgentResult,
  Run,
  RunUsageSummary,
} from './types'

export interface RunListQuery {
  conversationId?: string
  status?: string
  /** 按分叉父 Run 过滤：找「某个 Run 的岔路」（分叉 Run 在新会话里）。 */
  forkedFromRunId?: string
  limit?: number
}

export async function listRuns(query: RunListQuery = {}): Promise<Run[]> {
  const params: Record<string, unknown> = {}
  if (query.conversationId) params.conversation_id = query.conversationId
  if (query.status) params.status = query.status
  if (query.forkedFromRunId) params.forked_from_run_id = query.forkedFromRunId
  params.limit = query.limit ?? 50
  const data = await rpcClient.call<{ runs: Run[] }>(RpcMethods.runList, params)
  return data.runs
}

export async function getRun(runId: string): Promise<Run> {
  const data = await rpcClient.call<{ run: Run }>(RpcMethods.runGet, {
    run_id: runId,
  })
  return data.run
}

export async function cancelRun(runId: string): Promise<Run> {
  const data = await rpcClient.call<{ run: Run }>(RpcMethods.runCancel, {
    run_id: runId,
  })
  return data.run
}

/** 暂停（中断）Run：保留 Checkpoint，可从断点恢复。 */
export async function interruptRun(runId: string): Promise<Run> {
  const data = await rpcClient.call<{ run: Run }>(RpcMethods.runInterrupt, {
    run_id: runId,
  })
  return data.run
}

export async function recoverRun(
  runId: string,
): Promise<{ recovered_from_run_id: string; run: Run; result: AgentResult | null }> {
  return rpcClient.call(RpcMethods.runRecover, { run_id: runId })
}

/** 分叉的重跑语义：restart 重来（工具重新执行）｜ replay 重放（零副作用）。 */
export type ForkRunMode = 'restart' | 'replay'

/** run.fork 的参数：instruction / provider / model 省略时沿用默认。
 * replay 模式下禁止携带 instruction（后端 -32602：重放输入必须与存档逐字一致）。
 */
export interface ForkRunParams {
  run_id: string
  event_sequence: number
  mode?: ForkRunMode
  instruction?: string
  provider?: string
  model?: string
}

/** run.fork 的返回：岔路挂在新会话上，源 Run / 源会话不变；mode 为本次语义回显。 */
export interface ForkRunResult {
  forked_from_run_id: string
  fork_event_sequence: number
  mode: ForkRunMode
  run: Run
  conversation_id: string
  result: AgentResult | null
}

/** 从终态 Run 的某个事件点开一条岔路（新会话 + 新 Run，工具重新执行）。 */
export async function forkRun(params: ForkRunParams): Promise<ForkRunResult> {
  return rpcClient.call(RpcMethods.runFork, { ...params })
}

export async function getRunTrace(
  runId: string,
): Promise<{ run: AgentRunTrace; events: AgentEvent[]; usage: RunUsageSummary }> {
  return rpcClient.call(RpcMethods.traceGet, { run_id: runId })
}
