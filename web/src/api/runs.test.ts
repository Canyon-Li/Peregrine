/** Run API JSON-RPC 客户端测试（run.fork 契约封送）。 */

import { beforeEach, describe, expect, it, vi } from 'vitest'

const { callMock } = vi.hoisted(() => ({ callMock: vi.fn() }))

vi.mock('../rpc', () => ({ rpcClient: { call: callMock } }))

import { forkRun } from './runs'

describe('runs api', () => {
  beforeEach(() => callMock.mockReset())

  it('forkRun 发送 run.fork 与完整参数', async () => {
    callMock.mockResolvedValue({
      forked_from_run_id: 'run-1',
      fork_event_sequence: 3,
      mode: 'restart',
      run: { id: 'run-2', status: 'running' },
      conversation_id: 'conv-2',
      result: null,
    })
    const result = await forkRun({
      run_id: 'run-1',
      event_sequence: 3,
      mode: 'restart',
      instruction: '换个思路继续',
      provider: 'fake2',
      model: 'other-model',
    })
    expect(callMock).toHaveBeenCalledWith('run.fork', {
      run_id: 'run-1',
      event_sequence: 3,
      mode: 'restart',
      instruction: '换个思路继续',
      provider: 'fake2',
      model: 'other-model',
    })
    expect(result.conversation_id).toBe('conv-2')
    expect(result.forked_from_run_id).toBe('run-1')
  })

  it('forkRun 透传 replay 模式（不带 instruction）', async () => {
    callMock.mockResolvedValue({
      forked_from_run_id: 'run-1',
      fork_event_sequence: 5,
      mode: 'replay',
      run: { id: 'run-3' },
      conversation_id: 'conv-3',
      result: null,
    })
    const result = await forkRun({ run_id: 'run-1', event_sequence: 5, mode: 'replay' })
    expect(callMock).toHaveBeenCalledWith('run.fork', {
      run_id: 'run-1',
      event_sequence: 5,
      mode: 'replay',
    })
    expect(result.mode).toBe('replay')
  })

  it('forkRun 仅传必填项时发出的 params 最简', async () => {
    callMock.mockResolvedValue({ run: { id: 'run-2' }, conversation_id: 'conv-2' })
    await forkRun({ run_id: 'run-1', event_sequence: 0, instruction: undefined })
    // JSON 序列化会丢掉 undefined 字段；这里断言发出的 params 不含可选项的占位。
    expect(callMock).toHaveBeenCalledWith('run.fork', { run_id: 'run-1', event_sequence: 0 })
  })
})
