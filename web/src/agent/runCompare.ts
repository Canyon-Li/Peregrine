/** 「Trace 时光机」分叉点标记与双栏对比的纯逻辑层（工单 05）。
 *
 * 两件事：
 * 1. 分叉点标记：把 run.list（按 forked_from_run_id 过滤）拿到的岔路 Run
 *    归组到时间线的分叉点事件上，渲染成「历史在这里拐了弯」；
 * 2. 双栏对比：把源 Run 与岔路 Run 的两条 Trace 事件流按步骤对齐成行，
 *    支持按事件类型（模型 / 工具 / 审批）过滤，并标出第一条分歧步。
 *
 * 拆成纯函数（无 React、无网络）是为了在 node 测试环境下可测；组件只做
 * 渲染与取数接线。对齐规则见 buildCompareRows 的注释。
 */

import type { AgentEvent, Run } from '../api/types'
import { formatDuration, toolActiveLabel, toolDoneLabel } from './turnPresentation'

/* ------------------------------------------------------------------ *
 * 分叉点标记
 * ------------------------------------------------------------------ */

export interface ForkPointMarker {
  /** 分叉点事件序列号（源 Run 的 Trace 坐标）。 */
  sequence: number
  /** 从这一点分出的岔路数。 */
  count: number
}

/** 把岔路 Run 按分叉点归组（血纂数据来自 Run.fork_event_sequence）。 */
export function buildForkMarkers(forks: Run[]): ForkPointMarker[] {
  const counts = new Map<number, number>()
  for (const fork of forks) {
    if (typeof fork.fork_event_sequence !== 'number') continue
    counts.set(
      fork.fork_event_sequence,
      (counts.get(fork.fork_event_sequence) ?? 0) + 1,
    )
  }
  return [...counts.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([sequence, count]) => ({ sequence, count }))
}

/** 时间线行：活动条目，或插进来的分叉标记。 */
export type TimelineRow<T> =
  | { kind: 'entry'; entry: T }
  | { kind: 'fork'; marker: ForkPointMarker }

/** 把分叉标记插进活动时间线：标记落在「分叉点之后第一条活动」的前面。
 *
 * 分叉点的语义是「历史到这里为止被复制」：序列号不大于分叉点的最后一条
 * 活动属于共同历史，标记紧随其后（也等价于插在分叉点之后第一条活动的
 * 前面——那条活动没有发生在岔路上）。分叉点落在合并条目区间中间时（如
 * tool_started 与 tool_completed 之间）同理归位；分叉点晚于所有可见活动
 * （或时间线为空）时标记收尾补在末尾。
 */
export function placeForkMarkers<T extends { sequence?: number }>(
  entries: T[],
  markers: ForkPointMarker[],
): TimelineRow<T>[] {
  const rows: TimelineRow<T>[] = []
  const ordered = [...markers].sort((a, b) => a.sequence - b.sequence)
  let markerIndex = 0
  for (const entry of entries) {
    // 序列号已越过分叉点的活动之前，先落下等待中的标记。
    while (
      markerIndex < ordered.length
      && (entry.sequence ?? Number.POSITIVE_INFINITY) > ordered[markerIndex].sequence
    ) {
      rows.push({ kind: 'fork', marker: ordered[markerIndex] })
      markerIndex += 1
    }
    rows.push({ kind: 'entry', entry })
  }
  // 分叉点晚于最后一条可见活动（或时间线为空）时，标记补在末尾。
  while (markerIndex < ordered.length) {
    rows.push({ kind: 'fork', marker: ordered[markerIndex] })
    markerIndex += 1
  }
  return rows
}

/* ------------------------------------------------------------------ *
 * 双栏对比：过滤与行组装
 * ------------------------------------------------------------------ */

export type CompareFilter = 'all' | 'model' | 'tool' | 'approval'

export const COMPARE_FILTERS: Array<{ id: CompareFilter; label: string }> = [
  { id: 'all', label: '全部' },
  { id: 'model', label: '模型' },
  { id: 'tool', label: '工具' },
  { id: 'approval', label: '审批' },
]

/** 流式增量事件对对比视图是噪声（最终消息已在），一律不展示。 */
const DELTA_EVENTS = new Set(['model_output_delta', 'model_reasoning_delta'])

export function matchesCompareFilter(
  event: AgentEvent,
  filter: CompareFilter,
): boolean {
  if (DELTA_EVENTS.has(event.type)) return false
  if (filter === 'all') return true
  if (filter === 'model') return event.type.startsWith('model_')
  if (filter === 'tool') {
    return event.type.startsWith('tool_') && !event.type.includes('approval')
  }
  return event.type.includes('approval')
}

export type CompareRowRelation =
  | 'run' // 生命周期事件（无步号），置顶各一行
  | 'prefix' // 分叉点之前的共同历史（右栏为空：岔路复制了这段，不重放）
  | 'aligned' // 对齐区：两侧都有这一步
  | 'left-only' // 对齐区：只有源 Run 走到这里
  | 'right-only' // 对齐区：只有岔路走到这里

export interface CompareRow {
  key: string
  /** 行标题：「运行生命周期」或源 Run 坐标系的「第 N 步」。 */
  label: string
  /** 左栏：源 Run 事件；右栏：岔路 Run 事件。 */
  left: AgentEvent[]
  right: AgentEvent[]
  relation: CompareRowRelation
  /** 第一条两侧不一致的行（「结果从这里开始不同」）；其余行为 false。 */
  diverged: boolean
}

/** 分叉点所在步（源 Run 坐标）：对齐原点——岔路的第 1 步对应源 Run 的这一步。
 *
 * 找不到对应事件（源 Trace 被清理等极端情况）或事件没有步号时退化为第 1 步。
 * 注意「重来」的协议安全边界可能回退半步（tool_calls / 结果配对），对齐按
 * 事件步号近似，足够看出「从哪一步开始不同」。
 */
export function forkOriginStep(
  sourceEvents: AgentEvent[],
  forkEventSequence: number,
): number {
  const event = sourceEvents.find((item) => item.sequence === forkEventSequence)
  if (event?.step != null) return event.step
  return 1
}

function groupByStep(events: AgentEvent[]): Map<number | null, AgentEvent[]> {
  const groups = new Map<number | null, AgentEvent[]>()
  for (const event of events) {
    const key = typeof event.step === 'number' ? event.step : null
    const list = groups.get(key) ?? []
    list.push(event)
    groups.set(key, list)
  }
  return groups
}

function steppedKeys(groups: Map<number | null, AgentEvent[]>): number[] {
  return [...groups.keys()].filter((key): key is number => key !== null)
}

/** 组装双栏对比的行：两条事件流按步骤对齐，过滤后两侧都为空的行不出现。
 *
 * 对齐规则（岔路是新 Run，步号从 1 重新计数，不能直接按步号硬对）：
 * - 以分叉点所在源步 origin 为原点：岔路第 k 步 ↔ 源 Run 第 origin+k-1 步；
 * - 源 Run 中早于 origin 的步是「分叉前的共同历史」，右栏为空（prefix）；
 * - 生命周期事件（无步号）各成一栏置顶；对齐区一侧缺失即 left/right-only。
 */
export function buildCompareRows(
  sourceEvents: AgentEvent[],
  forkEvents: AgentEvent[],
  forkEventSequence: number,
  filter: CompareFilter = 'all',
): CompareRow[] {
  const left = groupByStep(
    sourceEvents.filter((event) => matchesCompareFilter(event, filter)),
  )
  const right = groupByStep(
    forkEvents.filter((event) => matchesCompareFilter(event, filter)),
  )
  const origin = forkOriginStep(sourceEvents, forkEventSequence)

  const rows: Array<Omit<CompareRow, 'diverged'>> = [
    {
      key: 'run',
      label: '运行生命周期',
      left: left.get(null) ?? [],
      right: right.get(null) ?? [],
      relation: 'run',
    },
  ]

  for (const step of steppedKeys(left).sort((a, b) => a - b)) {
    if (step >= origin) continue
    const leftEvents = left.get(step) ?? []
    // 过滤后这步没有可展示事件（如 tool 筛选下纯模型回复的步）就不占一行。
    if (leftEvents.length === 0) continue
    rows.push({
      key: `prefix-${step}`,
      label: `第 ${step} 步`,
      left: leftEvents,
      right: [],
      relation: 'prefix',
    })
  }

  const maxLeft = Math.max(origin - 1, ...steppedKeys(left))
  const maxRight = Math.max(0, ...steppedKeys(right))
  const lastStep = Math.max(maxLeft, origin + maxRight - 1)
  for (let step = origin; step <= lastStep; step += 1) {
    const leftEvents = left.get(step) ?? []
    // 岔路步号换算回源坐标系。
    const rightEvents = right.get(step - origin + 1) ?? []
    if (leftEvents.length === 0 && rightEvents.length === 0) continue
    rows.push({
      key: `aligned-${step}`,
      label: `第 ${step} 步`,
      left: leftEvents,
      right: rightEvents,
      relation:
        leftEvents.length > 0 && rightEvents.length > 0
          ? 'aligned'
          : leftEvents.length > 0
            ? 'left-only'
            : 'right-only',
    })
  }

  // 分歧点：对齐区里第一条两侧事件签名不一致的行（共同前缀不算）。
  let marked = false
  return rows.map((row) => {
    if (row.relation === 'run' || row.relation === 'prefix' || marked) {
      return { ...row, diverged: false }
    }
    const same =
      row.left.length === row.right.length
      && row.left.every(
        (event, index) =>
          eventSignature(event) === eventSignature(row.right[index]),
      )
    if (same) return { ...row, diverged: false }
    marked = true
    return { ...row, diverged: true }
  })
}

/** 事件签名（分歧检测用）：类型 + 工具 + 成败 / 审批结论，不含消息内容。 */
function eventSignature(event: AgentEvent): string {
  const parts = [
    event.type,
    event.tool_call?.name ?? event.tool_result?.tool_name ?? '',
  ]
  if (event.tool_result) parts.push(event.tool_result.success ? 'ok' : 'fail')
  if (event.type === 'tool_approval_completed') {
    parts.push(event.approval_decision ?? '')
  }
  return parts.join('|')
}

/* ------------------------------------------------------------------ *
 * 双栏对比：单元格文案（与活动时间线共用一套词汇）
 * ------------------------------------------------------------------ */

export interface CompareEventLine {
  label: string
  meta: string | null
  failed: boolean
}

function line(label: string, meta: string | null = null, failed = false): CompareEventLine {
  return { label, meta, failed }
}

function preview(content: string | null | undefined): string | null {
  if (!content) return null
  const text = content.replaceAll(/\s+/g, ' ').trim()
  if (!text) return null
  return text.length > 60 ? `${text.slice(0, 60)}…` : text
}

/** 单个事件在对比单元格里的紧凑描述（预算/记忆等保留与活动列表一致的说法）。 */
export function describeCompareEvent(event: AgentEvent): CompareEventLine {
  switch (event.type) {
    case 'model_started':
      return line('模型思考')
    case 'model_completed':
      return line(
        event.message?.tool_calls?.length ? '模型决定下一步' : '模型回复',
        preview(event.message?.content),
      )
    case 'tool_started':
      return line(
        toolActiveLabel(event.tool_call?.name ?? '工具', event.tool_call?.arguments),
      )
    case 'tool_completed':
      return line(
        toolDoneLabel(
          event.tool_result?.tool_name ?? '工具',
          event.tool_call?.arguments,
          event.tool_result?.success ?? true,
        ),
        formatDuration(event.tool_result?.duration_ms ?? null),
        event.tool_result?.success === false,
      )
    case 'tool_approval_required':
      return line('等待审批', event.tool_call?.name ?? null)
    case 'tool_approval_completed':
      return line(
        event.approval_decision === 'approved' ? '审批通过' : '审批拒绝',
        event.tool_call?.name ?? null,
        event.approval_decision !== 'approved',
      )
    case 'agent_started':
      return line('开始执行')
    case 'agent_completed':
      return line('执行完成')
    case 'agent_failed':
      return line('执行失败', null, true)
    case 'memory_reflection_started':
      return line('保存有用上下文')
    case 'memory_reflection_completed':
      return line('上下文已保存')
    default:
      if (event.type === 'run_budget_exceeded') {
        return line('Run 用量达到硬上限', null, true)
      }
      if (event.type === 'run_budget_warning') return line('Run 用量进入预警区')
      if (event.type === 'run_budget_finalizing') return line('达到用量收口线')
      return line(event.type.replaceAll('_', ' '))
  }
}
