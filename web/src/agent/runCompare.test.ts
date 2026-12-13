/** runCompare 纯逻辑测试：分叉点标记归组 / 时间线插桩 / 双栏对比行组装。 */

import { describe, expect, it } from 'vitest'

import type { AgentEvent, Run } from '../api/types'
import {
  buildCompareRows,
  buildForkMarkers,
  describeCompareEvent,
  forkOriginStep,
  matchesCompareFilter,
  placeForkMarkers,
} from './runCompare'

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

function toolDone(callId: string, name: string, ok: boolean, step: number, sequence: number): AgentEvent {
  return event({
    event_id: `evt-${sequence}`,
    sequence,
    type: 'tool_completed',
    step,
    tool_call: { id: callId, name, arguments: {} },
    tool_result: {
      tool_call_id: callId,
      tool_name: name,
      success: ok,
      output: ok ? 'ok' : null,
      error: ok ? null : 'boom',
      duration_ms: 12,
    },
  })
}

/** 最小可用 Run（对比页只关心血缘字段与展示字段）。 */
function run(partial: Partial<Run> & Pick<Run, 'id'>): Run {
  return {
    conversation_id: null,
    status: 'completed',
    user_message: '',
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
    ...partial,
  }
}

const fork = (id: string, forkEventSequence: number | null): Run =>
  run({ id, forked_from_run_id: 'run-1', fork_event_sequence: forkEventSequence })

/* ------------------------------------------------------------------ *
 * 分叉点标记
 * ------------------------------------------------------------------ */

describe('buildForkMarkers', () => {
  it('按分叉点事件序列号归组并升序排列', () => {
    expect(buildForkMarkers([fork('f1', 5), fork('f2', 2)])).toEqual([
      { sequence: 2, count: 1 },
      { sequence: 5, count: 1 },
    ])
  })

  it('同一分叉点的多条岔路合并计数', () => {
    expect(buildForkMarkers([fork('f1', 3), fork('f2', 3), fork('f3', 7)])).toEqual([
      { sequence: 3, count: 2 },
      { sequence: 7, count: 1 },
    ])
  })

  it('缺分叉点的岔路（历史数据）不产生标记', () => {
    expect(buildForkMarkers([fork('f1', null)])).toEqual([])
  })
})

describe('placeForkMarkers', () => {
  const entry = (sequence: number) => ({ sequence, label: `#${sequence}` })

  it('标记挂在「序列号盖住分叉点」的首个条目之后', () => {
    const rows = placeForkMarkers([entry(1), entry(3), entry(5)], [{ sequence: 3, count: 1 }])
    expect(rows.map((row) => (row.kind === 'fork' ? `fork@${row.marker.sequence}` : row.entry.sequence))).toEqual([
      1, 3, 'fork@3', 5,
    ])
  })

  it('分叉点落在合并条目区间中间时归位到分叉点之后第一条活动之前', () => {
    const rows = placeForkMarkers([entry(1), entry(3), entry(5)], [{ sequence: 4, count: 1 }])
    expect(rows.map((row) => (row.kind === 'fork' ? `fork@${row.marker.sequence}` : row.entry.sequence))).toEqual([
      1, 3, 'fork@4', 5,
    ])
  })

  it('多个标记按序列号依次插桩', () => {
    const rows = placeForkMarkers(
      [entry(2), entry(6)],
      [{ sequence: 6, count: 1 }, { sequence: 2, count: 1 }],
    )
    expect(rows.map((row) => (row.kind === 'fork' ? `fork@${row.marker.sequence}` : row.entry.sequence))).toEqual([
      2, 'fork@2', 6, 'fork@6',
    ])
  })

  it('分叉点晚于所有条目（或时间线为空）时补在末尾', () => {
    expect(placeForkMarkers([entry(1)], [{ sequence: 9, count: 1 }])).toEqual([
      { kind: 'entry', entry: { sequence: 1, label: '#1' } },
      { kind: 'fork', marker: { sequence: 9, count: 1 } },
    ])
    expect(placeForkMarkers([], [{ sequence: 9, count: 1 }])).toEqual([
      { kind: 'fork', marker: { sequence: 9, count: 1 } },
    ])
  })
})

/* ------------------------------------------------------------------ *
 * 事件类型过滤
 * ------------------------------------------------------------------ */

describe('matchesCompareFilter', () => {
  it('流式增量事件在任何筛选下都是噪声，不出现', () => {
    const delta = event({ type: 'model_output_delta' })
    expect(matchesCompareFilter(delta, 'all')).toBe(false)
    expect(matchesCompareFilter(delta, 'model')).toBe(false)
    expect(matchesCompareFilter(event({ type: 'model_reasoning_delta' }), 'all')).toBe(false)
  })

  it('model 筛选：只留模型事件', () => {
    expect(matchesCompareFilter(event({ type: 'model_started' }), 'model')).toBe(true)
    expect(matchesCompareFilter(event({ type: 'model_completed' }), 'model')).toBe(true)
    expect(matchesCompareFilter(event({ type: 'tool_started' }), 'model')).toBe(false)
  })

  it('tool 筛选：工具事件进、审批事件不进', () => {
    expect(matchesCompareFilter(event({ type: 'tool_started' }), 'tool')).toBe(true)
    expect(matchesCompareFilter(event({ type: 'tool_completed' }), 'tool')).toBe(true)
    expect(matchesCompareFilter(event({ type: 'tool_approval_required' }), 'tool')).toBe(false)
  })

  it('approval 筛选：只留审批事件', () => {
    expect(matchesCompareFilter(event({ type: 'tool_approval_required' }), 'approval')).toBe(true)
    expect(matchesCompareFilter(event({ type: 'tool_approval_completed' }), 'approval')).toBe(true)
    expect(matchesCompareFilter(event({ type: 'tool_started' }), 'approval')).toBe(false)
  })

  it('all 筛选放行生命周期等其余事件', () => {
    expect(matchesCompareFilter(event({ type: 'agent_started' }), 'all')).toBe(true)
    expect(matchesCompareFilter(event({ type: 'agent_started' }), 'model')).toBe(false)
  })
})

/* ------------------------------------------------------------------ *
 * 双栏对比行组装
 * ------------------------------------------------------------------ */

describe('forkOriginStep', () => {
  const source = [
    event({ event_id: 'a', sequence: 1, type: 'model_completed', step: 1 }),
    event({ event_id: 'b', sequence: 2, type: 'tool_started', step: 2 }),
  ]

  it('分叉点事件带步号时返回该步', () => {
    expect(forkOriginStep(source, 2)).toBe(2)
  })

  it('分叉点事件缺失（Trace 被清理）或无步号时退化为第 1 步', () => {
    expect(forkOriginStep(source, 99)).toBe(1)
    expect(forkOriginStep([event({ sequence: 1, type: 'agent_started' })], 1)).toBe(1)
  })
})

describe('buildCompareRows', () => {
  // 源 Run：步 1 回复 → 步 2 回复+工具 → 步 3 回复+工具 → 步 4 回复；在序列号 3（步 2
  // 的回复事件）分叉。岔路：步 1 复刻源步 2，步 2 换了工具且失败（分歧），步 3 停住，
  // 步 4 走了一条源没有的路。
  const sourceEvents: AgentEvent[] = [
    event({ event_id: 's-start', sequence: 1, type: 'agent_started' }),
    event({
      event_id: 's-1', sequence: 2, type: 'model_completed', step: 1,
      message: { role: 'assistant', content: '第一步结论' },
    }),
    event({
      event_id: 's-2', sequence: 3, type: 'model_completed', step: 2,
      message: { role: 'assistant', content: '第二步结论' },
    }),
    toolDone('c1', 'read_file', true, 2, 4),
    event({
      event_id: 's-3', sequence: 5, type: 'model_completed', step: 3,
      message: { role: 'assistant', content: '源走的路' },
    }),
    toolDone('c2', 'write_file', true, 3, 6),
    event({
      event_id: 's-4', sequence: 7, type: 'model_completed', step: 4,
      message: { role: 'assistant', content: '只有源走到这里' },
    }),
    event({ event_id: 's-end', sequence: 8, type: 'agent_completed' }),
  ]
  const forkEvents: AgentEvent[] = [
    event({ event_id: 'f-start', sequence: 1, type: 'agent_started', run_id: 'fork' }),
    event({
      event_id: 'f-1', sequence: 2, type: 'model_completed', step: 1, run_id: 'fork',
      message: { role: 'assistant', content: '第二步结论' },
    }),
    toolDone('c9', 'read_file', true, 1, 3),
    event({
      event_id: 'f-2', sequence: 4, type: 'model_completed', step: 2, run_id: 'fork',
      message: { role: 'assistant', content: '岔路换了主意' },
    }),
    toolDone('c8', 'run_shell_command', false, 2, 5),
    event({
      event_id: 'f-4', sequence: 6, type: 'model_completed', step: 4, run_id: 'fork',
      message: { role: 'assistant', content: '只有岔路走到这里' },
    }),
    event({ event_id: 'f-end', sequence: 7, type: 'agent_completed', run_id: 'fork' }),
  ]

  it('按「岔路第 k 步 ↔ 源第 origin+k-1 步」对齐，分叉前的共同历史右栏为空', () => {
    const rows = buildCompareRows(sourceEvents, forkEvents, 3)
    const labels = rows.map((row) => `${row.relation}:${row.label}`)
    // 生命周期置顶；步 1 是共同前缀；对齐区覆盖源步 2..3，源步 4 / 岔路步 4 各自单侧。
    expect(labels).toEqual([
      'run:运行生命周期',
      'prefix:第 1 步',
      'aligned:第 2 步',
      'aligned:第 3 步',
      'left-only:第 4 步',
      'right-only:第 5 步',
    ])
    expect(rows[0].left.map((item) => item.type)).toEqual(['agent_started', 'agent_completed'])
    expect(rows[0].right.map((item) => item.type)).toEqual(['agent_started', 'agent_completed'])
    expect(rows[1].left.map((item) => item.event_id)).toEqual(['s-1'])
    expect(rows[1].right).toEqual([])
    // 对齐：源步 2（回复+read_file）↔ 岔路步 1；源步 3 ↔ 岔路步 2。
    expect(rows[2].left.map((item) => item.event_id)).toEqual(['s-2', 'evt-4'])
    expect(rows[2].right.map((item) => item.event_id)).toEqual(['f-1', 'evt-3'])
    expect(rows[3].right.map((item) => item.event_id)).toEqual(['f-2', 'evt-5'])
    // 单侧：源步 4 之后岔路没走；岔路步 4 对应源坐标系第 5 步，源没走。
    expect(rows[4].right).toEqual([])
    expect(rows[5].left).toEqual([])
    expect(rows[5].right.map((item) => item.event_id)).toEqual(['f-4'])
  })

  it('分歧点标在对齐区第一条两侧签名不一致的行，且只标一条', () => {
    const rows = buildCompareRows(sourceEvents, forkEvents, 3)
    // 对齐区第一行（源步 2 ↔ 岔路步 1）事件形状完全一致 → 不算分歧。
    expect(rows[2].diverged).toBe(false)
    // 第二行：岔路换了工具且失败 → 结果从这里开始不同。
    expect(rows[3].diverged).toBe(true)
    // 只标第一条；后续（left-only / right-only）不再重复标记。
    expect(rows[4].diverged).toBe(false)
    expect(rows[5].diverged).toBe(false)
    // 共同前缀永不标记。
    expect(rows[1].diverged).toBe(false)
  })

  it('事件签名不含消息内容：同型不同文的对齐行不算分歧', () => {
    const forkSameShape: AgentEvent[] = [
      event({ event_id: 'g-1', sequence: 1, type: 'model_completed', step: 1, run_id: 'fork',
        message: { role: 'assistant', content: '模型换了完全不同的说法' } }),
    ]
    const rows = buildCompareRows(
      [event({ event_id: 'a-1', sequence: 1, type: 'model_completed', step: 1,
        message: { role: 'assistant', content: '原话' } })],
      forkSameShape,
      1,
    )
    expect(rows.find((row) => row.relation === 'aligned')?.diverged).toBe(false)
  })

  it('审批结论进入签名：通过与否算分歧', () => {
    const approved = event({
      event_id: 'ap-1', sequence: 1, type: 'tool_approval_completed', step: 1,
      approval_decision: 'approved', tool_call: { id: 'c1', name: 'run_shell_command', arguments: {} },
    })
    const denied = event({
      event_id: 'ap-2', sequence: 1, type: 'tool_approval_completed', step: 1, run_id: 'fork',
      approval_decision: 'denied', tool_call: { id: 'c1', name: 'run_shell_command', arguments: {} },
    })
    const rows = buildCompareRows([approved], [denied], 1)
    expect(rows.find((row) => row.relation === 'aligned')?.diverged).toBe(true)
  })

  it('筛选后两侧都为空的行不出现（如 approval 筛选下没有审批事件）', () => {
    const rows = buildCompareRows(sourceEvents, forkEvents, 3, 'approval')
    // 只剩生命周期行，且两侧都是空 → 行仍在（结构行），对齐区全空不出现。
    expect(rows.map((row) => row.relation)).toEqual(['run'])
    expect(rows[0].left).toEqual([])
    expect(rows[0].right).toEqual([])

    const modelRows = buildCompareRows(sourceEvents, forkEvents, 3, 'model')
    expect(modelRows.map((row) => row.label)).toEqual([
      '运行生命周期', '第 1 步', '第 2 步', '第 3 步', '第 4 步', '第 5 步',
    ])
    // 工具事件被筛掉后，源步 2 与岔路步 1 都只剩模型回复 → 签名一致。
    expect(modelRows[2].left.map((item) => item.event_id)).toEqual(['s-2'])
    expect(modelRows[2].right.map((item) => item.event_id)).toEqual(['f-1'])
  })
})

/* ------------------------------------------------------------------ *
 * 单元格文案
 * ------------------------------------------------------------------ */

describe('describeCompareEvent', () => {
  it('模型事件：回复 / 决定下一步，内容做紧凑预览', () => {
    const reply = describeCompareEvent(event({
      type: 'model_completed',
      message: { role: 'assistant', content: '一行'.repeat(80) },
    }))
    expect(reply.label).toBe('模型回复')
    expect(reply.meta).toContain('…')
    expect(reply.meta?.length).toBeLessThanOrEqual(61)

    const decision = describeCompareEvent(event({
      type: 'model_completed',
      message: {
        role: 'assistant', content: null,
        tool_calls: [{ id: 'c1', name: 'read_file', arguments: {} }],
      },
    }))
    expect(decision.label).toBe('模型决定下一步')
  })

  it('工具事件沿用活动时间线的同一套说法，失败标红', () => {
    const done = describeCompareEvent(toolDone('c1', 'read_file', true, 1, 1))
    expect(done.label).toBe('已读取文件')
    expect(done.meta).toBe('12ms')
    expect(done.failed).toBe(false)

    const failed = describeCompareEvent(toolDone('c2', 'run_shell_command', false, 1, 2))
    expect(failed.label).toBe('命令失败')
    expect(failed.failed).toBe(true)
  })

  it('审批事件按结论区分措辞，拒绝视为失败', () => {
    const approved = describeCompareEvent(event({
      type: 'tool_approval_completed', approval_decision: 'approved',
      tool_call: { id: 'c1', name: 'write_file', arguments: {} },
    }))
    expect(approved.label).toBe('审批通过')
    const denied = describeCompareEvent(event({
      type: 'tool_approval_completed', approval_decision: 'denied',
      tool_call: { id: 'c1', name: 'write_file', arguments: {} },
    }))
    expect(denied.label).toBe('审批拒绝')
    expect(denied.failed).toBe(true)
  })

  it('生命周期与预算事件保持与活动列表一致的词汇', () => {
    expect(describeCompareEvent(event({ type: 'agent_started' })).label).toBe('开始执行')
    expect(describeCompareEvent(event({ type: 'agent_completed' })).label).toBe('执行完成')
    expect(describeCompareEvent(event({ type: 'agent_failed' })).failed).toBe(true)
    expect(describeCompareEvent(event({ type: 'run_budget_exceeded' })).label).toBe('Run 用量达到硬上限')
    expect(describeCompareEvent(event({ type: 'model_started' })).label).toBe('模型思考')
  })
})
