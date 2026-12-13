/** 岔路双栏对比视图（工单 05）：源 Run 与岔路 Run 的事件时间线并排对齐。
 *
 * 只读展示——不提供任何重跑入口（那是 ForkRunDialog 的事，避免两条交互
 * 逻辑耦合）。数据组装（步骤对齐 / 事件类型过滤 / 分歧点）全部在
 * agent/runCompare 纯逻辑层，这里只做取数与渲染：
 * - RunCompareView：纯展示（静态渲染可测）；
 * - RunCompareDialog：包一层弹窗与岔路 Trace 取数（react-query），
 *   多条岔路时可在弹窗内切换对比对象。
 */

import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { getRunTrace } from '../api/runs'
import type { AgentEvent, Run } from '../api/types'
import { runStatusLabel } from '../agent/labels'
import type { CompareFilter, CompareRow } from '../agent/runCompare'
import {
  COMPARE_FILTERS,
  buildCompareRows,
  describeCompareEvent,
} from '../agent/runCompare'
import { EmptyState } from './PageStates'
import { Button } from './ui'

/** 一侧时间线的头部信息。 */
export interface CompareSideInfo {
  runId: string
  /** Run 的原始指令（user_message），为空时兜底。 */
  title: string
  status: string
  provider: string | null
  model: string | null
}

function CompareSideHeader({
  info,
  tag,
}: {
  info: CompareSideInfo
  tag: string
}): React.JSX.Element {
  return (
    <div className="compare-side">
      <span className="compare-side__tag">{tag}</span>
      <strong className="compare-side__title">{info.title}</strong>
      <span className="compare-side__meta">
        <span className="mono">{info.runId.slice(0, 8)}</span>
        <span>{runStatusLabel(info.status)}</span>
        <span>{info.provider && info.model ? `${info.provider} · ${info.model}` : '—'}</span>
      </span>
    </div>
  )
}

function CompareCell({
  events,
  empty,
}: {
  events: AgentEvent[]
  empty?: string
}): React.JSX.Element {
  if (events.length === 0) {
    return <div className="compare-cell compare-cell--empty">{empty ?? '—'}</div>
  }
  return (
    <div className="compare-cell">
      <ul className="compare-cell__events">
        {events.map((event) => {
          const line = describeCompareEvent(event)
          return (
            <li key={event.event_id} className={line.failed ? 'is-failed' : undefined}>
              <span>{line.label}</span>
              {line.meta ? <small>{line.meta}</small> : null}
            </li>
          )
        })}
      </ul>
    </div>
  )
}

/** 纯展示的双栏对比视图（静态渲染测试的目标）。 */
export function RunCompareView({
  source,
  fork,
  forkOptions,
  onSelectFork,
  forkEventSequence,
  rows,
  filter,
  onFilterChange,
}: {
  source: CompareSideInfo
  fork: CompareSideInfo
  /** 全部可对比的岔路（含当前）；多于一条时出现切换器。 */
  forkOptions: Array<{ runId: string; label: string }>
  onSelectFork?: (runId: string) => void
  forkEventSequence: number
  rows: CompareRow[]
  filter: CompareFilter
  onFilterChange: (filter: CompareFilter) => void
}): React.JSX.Element {
  return (
    <div className="run-compare">
      <div className="compare-header">
        <CompareSideHeader info={source} tag="原 Run" />
        <div className="compare-header__middle">
          <span className="compare-header__fork-point">
            分叉点：第 {forkEventSequence} 个事件
          </span>
          {forkOptions.length > 1 && onSelectFork ? (
            <label className="compare-header__switch">
              <span>对比岔路</span>
              <select
                className="input"
                value={fork.runId}
                onChange={(event) => onSelectFork(event.target.value)}
              >
                {forkOptions.map((option) => (
                  <option key={option.runId} value={option.runId}>{option.label}</option>
                ))}
              </select>
            </label>
          ) : null}
        </div>
        <CompareSideHeader info={fork} tag="岔路 Run" />
      </div>
      <div className="trace-filters" aria-label="对比筛选">
        {COMPARE_FILTERS.map((item) => (
          <button
            key={item.id}
            type="button"
            className={filter === item.id ? 'active' : ''}
            aria-pressed={filter === item.id}
            onClick={() => onFilterChange(item.id)}
          >
            {item.label}
          </button>
        ))}
      </div>
      {rows.every((row) => row.left.length === 0 && row.right.length === 0) ? (
        <EmptyState title="没有匹配的事件" hint="切换筛选条件查看其它事件。" />
      ) : (
        <div className="compare-rows" aria-label="步骤对齐的双栏时间线">
          {rows.map((row) => (
            <div
              key={row.key}
              className={[
                'compare-row',
                `compare-row--${row.relation}`,
                row.diverged ? 'compare-row--diverged' : '',
              ]
                .filter(Boolean)
                .join(' ')}
            >
              <div className="compare-row__label">
                {row.label}
                {row.diverged ? (
                  <span className="compare-row__divergence" role="note">结果从这里开始不同</span>
                ) : null}
                {row.relation === 'prefix' ? (
                  <span className="compare-row__hint">分叉前的共同历史</span>
                ) : null}
              </div>
              <CompareCell events={row.left} />
              {/* prefix 行空的是右栏（岔路复制了这段历史、不重放），说明语放在右栏。 */}
              <CompareCell
                events={row.right}
                empty={row.relation === 'prefix' ? '（岔路复制了这段历史）' : undefined}
              />
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

/** 双栏对比弹窗：负责岔路 Trace 取数，视图只读。 */
export default function RunCompareDialog({
  open,
  onClose,
  sourceRun,
  sourceEvents,
  sourceProvider,
  sourceModel,
  forks,
  forkRunId,
  onSelectFork,
}: {
  open: boolean
  onClose: () => void
  /** 源 Run（左侧）。 */
  sourceRun: Run | null
  /** 源 Run 的 Trace 事件（运行详情页已加载的那份）。 */
  sourceEvents: AgentEvent[]
  sourceProvider?: string | null
  sourceModel?: string | null
  /** 该源 Run 的全部岔路（切换器选项）。 */
  forks: Run[]
  forkRunId: string | null
  onSelectFork: (runId: string) => void
}): React.JSX.Element | null {
  const [filter, setFilter] = useState<CompareFilter>('all')
  // 与运行详情页共用 ['run-trace', id] 缓存键，弹窗内不重复打请求。
  const forkTraceQuery = useQuery({
    queryKey: ['run-trace', forkRunId],
    queryFn: () => getRunTrace(forkRunId as string),
    enabled: open && forkRunId !== null,
  })
  if (!open || forkRunId === null) return null
  const fork = forks.find((item) => item.id === forkRunId)
  if (!fork || !sourceRun) return null

  const forkEventSequence = fork.fork_event_sequence ?? 0
  const rows = buildCompareRows(
    sourceEvents,
    forkTraceQuery.data?.events ?? [],
    forkEventSequence,
    filter,
  )
  const forkOptions = forks.map((item) => ({
    runId: item.id,
    label: `${item.user_message || '未命名岔路'} · Run ${item.id.slice(0, 8)}`,
  }))

  return (
    <div className="dialog-overlay" role="presentation">
      <div className="dialog dialog--compare" role="dialog" aria-modal="true" aria-label="岔路对比">
        <div className="dialog__header-row">
          <h3 className="dialog__title">岔路对比</h3>
          <Button variant="ghost" size="sm" onClick={onClose}>关闭</Button>
        </div>
        {forkTraceQuery.isPending ? (
          <div className="compare-loading">正在加载岔路时间线…</div>
        ) : forkTraceQuery.isError ? (
          <div className="compare-loading">岔路时间线暂时无法加载：{String(forkTraceQuery.error)}</div>
        ) : (
          <RunCompareView
            source={{
              runId: sourceRun.id,
              title: sourceRun.user_message || '未命名执行',
              status: sourceRun.status,
              provider: sourceProvider ?? null,
              model: sourceModel ?? null,
            }}
            fork={{
              runId: fork.id,
              title: fork.user_message || '未命名岔路',
              status: fork.status,
              provider: forkTraceQuery.data?.run.provider ?? null,
              model: forkTraceQuery.data?.run.model ?? null,
            }}
            forkOptions={forkOptions}
            onSelectFork={onSelectFork}
            forkEventSequence={forkEventSequence}
            rows={rows}
            filter={filter}
            onFilterChange={setFilter}
          />
        )}
      </div>
    </div>
  )
}
