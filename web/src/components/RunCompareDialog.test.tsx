/** RunCompareDialog 渲染测试（renderToStaticMarkup，无 DOM）。
 *
 * 覆盖工单 05 的界面可见形态：
 * - 双栏头部：原 Run / 岔路 Run 两侧信息 + 分叉点，多条岔路时可切换对比对象；
 * - 按事件类型（模型 / 工具 / 审批）过滤的按钮组；
 * - 按步骤对齐的行：共同前缀、单侧缺步、分歧点标记；
 * - 弹窗壳：关闭不渲染、取数中显示加载态。
 * 数据组装（对齐 / 过滤 / 分歧检测）由 agent/runCompare.test.ts 覆盖。
 */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import type { AgentEvent } from '../api/types'
import { buildCompareRows } from '../agent/runCompare'
import type { CompareFilter, CompareRow } from '../agent/runCompare'
import RunCompareDialog, { RunCompareView } from './RunCompareDialog'

function event(partial: Partial<AgentEvent>): AgentEvent {
  return {
    event_id: 'evt-1',
    run_id: 'run-1',
    conversation_id: null,
    sequence: 1,
    type: 'agent_started',
    event_time: '2026-08-20T00:00:00+00:00',
    step: null,
    provider: null,
    model: null,
    message: null,
    tool_call: null,
    tool_result: null,
    usage: null,
    stop_reason: null,
    approval_decision: null,
    ...partial,
  }
}

function side(runId: string, title: string) {
  return { runId, title, status: 'completed', provider: 'fake', model: 'fake-model' }
}

function viewRows(): CompareRow[] {
  return [
    {
      key: 'run',
      label: '运行生命周期',
      left: [event({ event_id: 's-start', type: 'agent_started' })],
      right: [event({ event_id: 'f-start', type: 'agent_started', run_id: 'fork' })],
      relation: 'run',
      diverged: false,
    },
    {
      key: 'prefix-1',
      label: '第 1 步',
      left: [event({ event_id: 's-1', type: 'model_completed', step: 1 })],
      right: [],
      relation: 'prefix',
      diverged: false,
    },
    {
      key: 'aligned-2',
      label: '第 2 步',
      left: [
        event({
          event_id: 's-2', sequence: 2, type: 'tool_completed', step: 2,
          tool_call: { id: 'c1', name: 'write_file', arguments: {} },
          tool_result: { tool_call_id: 'c1', tool_name: 'write_file', success: true, output: 'ok', error: null, duration_ms: 9 },
        }),
      ],
      right: [
        event({
          event_id: 'f-2', sequence: 2, type: 'tool_completed', step: 2, run_id: 'fork',
          tool_call: { id: 'c2', name: 'run_shell_command', arguments: {} },
          tool_result: { tool_call_id: 'c2', tool_name: 'run_shell_command', success: false, output: null, error: 'boom', duration_ms: 3 },
        }),
      ],
      relation: 'aligned',
      diverged: true,
    },
    {
      key: 'aligned-3',
      label: '第 3 步',
      left: [event({ event_id: 's-3', type: 'model_completed', step: 3 })],
      right: [],
      relation: 'left-only',
      diverged: false,
    },
    {
      key: 'aligned-4',
      label: '第 4 步',
      left: [],
      right: [event({ event_id: 'f-4', type: 'model_completed', step: 4, run_id: 'fork' })],
      relation: 'right-only',
      diverged: false,
    },
  ]
}

function renderView(overrides: Partial<Parameters<typeof RunCompareView>[0]> = {}): string {
  const props = {
    source: side('run-1', '跑源任务'),
    fork: side('run-2', '换个思路继续'),
    forkOptions: [{ runId: 'run-2', label: '换个思路继续 · Run run-2' }],
    onSelectFork: () => {},
    forkEventSequence: 3,
    rows: viewRows(),
    filter: 'all' as CompareFilter,
    onFilterChange: () => {},
    ...overrides,
  }
  return renderToStaticMarkup(<RunCompareView {...props} />)
}

describe('RunCompareView', () => {
  it('双栏头部：原 Run / 岔路 Run 的身份与模型，中间标出分叉点', () => {
    const html = renderView()
    expect(html).toContain('原 Run')
    expect(html).toContain('岔路 Run')
    expect(html).toContain('跑源任务')
    expect(html).toContain('换个思路继续')
    expect(html).toContain('run-1'.slice(0, 8))
    expect(html).toContain('fake · fake-model')
    expect(html).toContain('已完成')
    expect(html).toContain('分叉点：第 3 个事件')
  })

  it('事件类型过滤按钮组：四个语义齐全，当前项有 active 与 aria-pressed', () => {
    const html = renderView()
    for (const label of ['全部', '模型', '工具', '审批']) {
      expect(html).toContain(`>${label}</button>`)
    }
    expect((html.match(/aria-pressed="true"/g) ?? []).length).toBe(1)
    expect(html).toContain('aria-label="对比筛选"')
    expect(html).toContain('class="active"')
  })

  it('按步骤对齐的行：共同前缀右栏说明、单侧缺步与分歧点标记', () => {
    const html = renderView()
    // 共同前缀：右栏为空，说明岔路复制了这段历史。
    expect(html).toContain('分叉前的共同历史')
    expect(html).toContain('（岔路复制了这段历史）')
    // 分歧点：只在 diverged 行出现一次。
    expect((html.match(/结果从这里开始不同/g) ?? []).length).toBe(1)
    // 行的 CSS 关系类，供样式区分形态。
    expect(html).toContain('compare-row--prefix')
    expect(html).toContain('compare-row--left-only')
    expect(html).toContain('compare-row--right-only')
    expect(html).toContain('compare-row--diverged')
    // 事件单元格走与活动时间线同一套词汇，失败事件标 is-failed。
    expect(html).toContain('已写入文件')
    expect(html).toContain('命令失败')
    expect(html).toContain('is-failed')
  })

  it('多条岔路时出现切换器，选项含各岔路的标识', () => {
    const html = renderView({
      forkOptions: [
        { runId: 'run-2', label: '换个思路继续 · Run run-2' },
        { runId: 'run-3', label: '重放同一局面 · Run run-3' },
      ],
    })
    expect(html).toContain('对比岔路')
    expect(html).toContain('<select')
    expect(html).toContain('换个思路继续 · Run run-2')
    expect(html).toContain('重放同一局面 · Run run-3')
  })

  it('只有一条岔路时不渲染切换器', () => {
    const html = renderView()
    expect(html).not.toContain('<select')
  })

  it('筛选后两侧都为空时显示空状态而不是空表格', () => {
    const html = renderView({
      rows: [
        { key: 'run', label: '运行生命周期', left: [], right: [], relation: 'run', diverged: false },
      ],
    })
    expect(html).toContain('没有匹配的事件')
    expect(html).toContain('切换筛选条件查看其它事件')
  })
})

describe('RunCompareDialog（弹窗壳）', () => {
  function renderDialog(open: boolean, forkRunId: string | null = open ? 'run-2' : null): string {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    return renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <RunCompareDialog
          open={open}
          onClose={() => {}}
          sourceRun={{
            id: 'run-1',
            conversation_id: 'conv-1',
            status: 'completed',
            user_message: '跑源任务',
            created_at: '2026-08-20T00:00:00+00:00',
            started_at: null,
            updated_at: '2026-08-20T00:01:00+00:00',
            completed_at: null,
            error: null,
            stop_reason: null,
            recovered_from_run_id: null,
            forked_from_run_id: null,
            fork_event_sequence: null,
            source: null,
            source_id: null,
            scheduled_for: null,
            triggered_at: null,
            mode: 'normal',
          }}
          sourceEvents={[event({ event_id: 's-1', sequence: 1, type: 'agent_started' })]}
          sourceProvider="fake"
          sourceModel="fake-model"
          forks={[{
            id: 'run-2',
            conversation_id: 'conv-2',
            status: 'completed',
            user_message: '换个思路继续',
            created_at: '2026-08-20T00:02:00+00:00',
            started_at: null,
            updated_at: '2026-08-20T00:03:00+00:00',
            completed_at: null,
            error: null,
            stop_reason: null,
            recovered_from_run_id: null,
            forked_from_run_id: 'run-1',
            fork_event_sequence: 1,
            source: null,
            source_id: null,
            scheduled_for: null,
            triggered_at: null,
            mode: 'normal',
          }]}
          forkRunId={forkRunId}
          onSelectFork={() => {}}
        />
      </QueryClientProvider>,
    )
  }

  it('关闭时什么都不渲染', () => {
    expect(renderDialog(false)).toBe('')
  })

  it('打开时先渲染弹窗壳与加载态（岔路 Trace 取数中）', () => {
    const html = renderDialog(true)
    expect(html).toContain('role="dialog"')
    expect(html).toContain('岔路对比')
    expect(html).toContain('正在加载岔路时间线…')
    expect(html).toContain('>关闭</button>')
  })

  it('对比视图的数据组装走 buildCompareRows（分叉点取自岔路血缘）', () => {
    // 与组件内部同一套组装逻辑的抽查：分叉点序列号 1 → 对齐原点为源第 1 步，
    // 岔路步 1 对齐源步 1（同一行），不存在 prefix 行。
    const rows = buildCompareRows(
      [event({ event_id: 's-1', sequence: 1, type: 'model_completed', step: 1 })],
      [event({ event_id: 'f-1', sequence: 1, type: 'model_completed', step: 1, run_id: 'fork' })],
      1,
    )
    expect(rows.map((row) => row.relation)).toEqual(['run', 'aligned'])
    expect(rows[1].left[0].event_id).toBe('s-1')
    expect(rows[1].right[0].event_id).toBe('f-1')
  })
})
