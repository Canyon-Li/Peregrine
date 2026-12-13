/** Execution Trace：验证分步结构和技术证据完整保留。 */

import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import type { AgentEvent } from '../api/types'
import ExecutionTrace from './ExecutionTrace'

function event(partial: Partial<AgentEvent>): AgentEvent {
  return {
    event_id: 'event-1',
    run_id: 'run-1',
    conversation_id: 'conversation-1',
    sequence: 1,
    type: 'model_started',
    event_time: '2026-08-22T00:00:00Z',
    step: 1,
    provider: 'fake',
    model: 'fake-model',
    message: null,
    tool_call: null,
    tool_result: null,
    usage: null,
    stop_reason: null,
    approval_decision: null,
    ...partial,
  }
}

describe('ExecutionTrace', () => {
  it('按 Step 展示工具、审批和原始 JSON', () => {
    const events = [
      event({ event_id: 'model-1', type: 'model_started' }),
      event({
        event_id: 'approval-1',
        sequence: 2,
        type: 'tool_approval_completed',
        approval_decision: 'approved',
        tool_call: { id: 'call-1', name: 'write_file', arguments: { path: '/tmp/a.md' } },
      }),
      event({
        event_id: 'tool-1',
        sequence: 3,
        type: 'tool_completed',
        tool_result: {
          tool_call_id: 'call-1',
          tool_name: 'write_file',
          success: true,
          output: 'delivered',
          error: null,
          duration_ms: 125,
        },
      }),
    ]
    const html = renderToStaticMarkup(<ExecutionTrace events={events} />)
    // 分组标题中文化；事件类型仍是后端协议标识，保留英文。
    expect(html).toContain('第 1 步')
    expect(html).toContain('tool approval completed')
    expect(html).toContain('write_file')
    expect(html).toContain('125ms')
    expect(html).toContain('&quot;approval_decision&quot;: &quot;approved&quot;')
  })

  it('提供 onForkEvent 时每个事件旁出现「从此重跑」入口（带序列号，不展开详情）', () => {
    const events = [
      event({ event_id: 'model-1', type: 'model_started' }),
      event({ event_id: 'model-2', sequence: 2, type: 'model_completed' }),
    ]
    const html = renderToStaticMarkup(
      <ExecutionTrace events={events} onForkEvent={() => {}} />,
    )
    expect((html.match(/fork-entry/g) ?? []).length).toBe(2)
    expect(html).toContain('从第 1 个事件从这里重跑')
    expect(html).toContain('从第 2 个事件从这里重跑')
  })

  it('不提供 onForkEvent 时不渲染分叉入口', () => {
    const html = renderToStaticMarkup(<ExecutionTrace events={[event({})]} />)
    expect(html).not.toContain('fork-entry')
  })
})
