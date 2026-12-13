/** 分叉流程纯逻辑层测试：确认流（含跳转数据）、错误流（非终态 / 无可重放步兜底）
 * 与参数组装（含 restart / replay 两种模式）。
 *
 * 项目没有 jsdom，点击交互不可测；确认/取消的按钮接线由 ForkRunDialog 的
 * 静态渲染测试覆盖（按钮文案 + disabled），这里覆盖真正的业务流：
 * 只有 runForkFlow 这一条路径会触发 forkRun —— 取消流走不到它，天然不发生。
 */

import { describe, expect, it, vi } from 'vitest'

import type { ForkRunResult } from '../api/runs'
import type { Run } from '../api/types'
import { RpcError } from '../rpc/errors'
import {
  buildForkParams,
  describeForkError,
  runCanBeForked,
  runForkFlow,
} from './forkFlow'

const forkResult: ForkRunResult = {
  forked_from_run_id: 'run-1',
  fork_event_sequence: 3,
  mode: 'restart',
  run: { id: 'run-2', status: 'completed' } as Run,
  conversation_id: 'conv-fork',
  result: null,
}

describe('buildForkParams', () => {
  it('改写的指令进入参数（trim 后），mode 显式携带', () => {
    expect(
      buildForkParams('run-1', 7, {
        mode: 'restart',
        instruction: '  换个思路  ',
        provider: '',
        model: '',
      }),
    ).toEqual({
      run_id: 'run-1',
      event_sequence: 7,
      mode: 'restart',
      instruction: '换个思路',
    })
  })

  it('留空指令 / 模型时整个省略（沿用默认）', () => {
    expect(
      buildForkParams('run-1', 0, {
        mode: 'restart',
        instruction: '   ',
        provider: '',
        model: '  ',
      }),
    ).toEqual({ run_id: 'run-1', event_sequence: 0, mode: 'restart' })
  })

  it('provider / model 覆盖可单独出现', () => {
    expect(
      buildForkParams('run-1', 3, {
        mode: 'restart',
        instruction: '',
        provider: 'fake2',
        model: 'other-model',
      }),
    ).toEqual({
      run_id: 'run-1',
      event_sequence: 3,
      mode: 'restart',
      provider: 'fake2',
      model: 'other-model',
    })
  })

  it('replay 模式：mode=replay 且即使填了指令也不携带（后端禁止组合）', () => {
    expect(
      buildForkParams('run-1', 5, {
        mode: 'replay',
        instruction: '改成别的',
        provider: '',
        model: '',
      }),
    ).toEqual({ run_id: 'run-1', event_sequence: 5, mode: 'replay' })
  })

  it('replay 模式换模型：provider / model 照常携带（公平对比）', () => {
    expect(
      buildForkParams('run-1', 5, {
        mode: 'replay',
        instruction: '',
        provider: ' fake2 ',
        model: ' other-model ',
      }),
    ).toEqual({
      run_id: 'run-1',
      event_sequence: 5,
      mode: 'replay',
      provider: 'fake2',
      model: 'other-model',
    })
  })
})

describe('runCanBeForked', () => {
  it('四种终态可分叉，非终态不可', () => {
    for (const status of ['completed', 'failed', 'cancelled', 'interrupted']) {
      expect(runCanBeForked(status)).toBe(true)
    }
    for (const status of ['running', 'pending']) {
      expect(runCanBeForked(status)).toBe(false)
    }
  })
})

describe('runForkFlow（确认流）', () => {
  it('成功：forkRun 收到组装后的参数，onSuccess 拿到岔路会话（跳转依据）', async () => {
    const forkRun = vi.fn().mockResolvedValue(forkResult)
    const onSuccess = vi.fn()
    const onError = vi.fn()

    await runForkFlow(
      { run_id: 'run-1', event_sequence: 3, mode: 'restart', instruction: '换个思路' },
      { forkRun, onSuccess, onError },
    )

    expect(forkRun).toHaveBeenCalledWith({
      run_id: 'run-1',
      event_sequence: 3,
      mode: 'restart',
      instruction: '换个思路',
    })
    expect(onError).not.toHaveBeenCalled()
    // 页面用 result.conversation_id 调 onOpenConversation 跳转到岔路会话。
    expect(onSuccess).toHaveBeenCalledWith(forkResult)
    expect(onSuccess.mock.calls[0][0].conversation_id).toBe('conv-fork')
  })

  it('replay 成功：mode 回显随结果返回', async () => {
    const forkRun = vi.fn().mockResolvedValue({ ...forkResult, mode: 'replay' })
    const onSuccess = vi.fn()

    await runForkFlow(
      { run_id: 'run-1', event_sequence: 3, mode: 'replay' },
      { forkRun, onSuccess, onError: vi.fn() },
    )

    expect(forkRun).toHaveBeenCalledWith({
      run_id: 'run-1',
      event_sequence: 3,
      mode: 'replay',
    })
    expect(onSuccess.mock.calls[0][0].mode).toBe('replay')
  })

  it('失败：翻译成中文错误交给 onError，不抛出、也不触发跳转', async () => {
    const forkRun = vi.fn().mockRejectedValue(
      new RpcError(-32001, 'only a terminal run can be forked (current: running)'),
    )
    const onSuccess = vi.fn()
    const onError = vi.fn()

    await runForkFlow(
      { run_id: 'run-1', event_sequence: 0, mode: 'restart' },
      { forkRun, onSuccess, onError },
    )

    expect(onSuccess).not.toHaveBeenCalled()
    expect(onError).toHaveBeenCalledWith({
      title: '这条 Run 现在不能重跑',
      message: '只有已经结束（完成 / 失败 / 取消 / 中断）的 Run 才能分叉，请稍后刷新再试。',
    })
  })
})

describe('describeForkError', () => {
  it('INVALID_STATE（非终态）给优雅兜底文案', () => {
    const detail = describeForkError(new RpcError(-32001, 'any'))
    expect(detail.title).toContain('不能重跑')
  })

  it('INVALID_STATE + nothing to replay 提示改选重来或更早分叉点', () => {
    const detail = describeForkError(
      new RpcError(-32001, 'nothing to replay after the fork point: the archived trace is empty'),
    )
    expect(detail.title).toContain('没有可重放')
    expect(detail.message).toContain('重来')
    expect(detail.message).toContain('更早的分叉点')
  })

  it('RESOURCE_NOT_FOUND 提示刷新', () => {
    expect(describeForkError(new RpcError(-32000, 'run not found')).title).toContain('找不到')
  })

  it('未知错误保留原始 message', () => {
    const detail = describeForkError(new RpcError(-32603, 'boom'))
    expect(detail).toEqual({ title: '创建岔路失败', message: 'boom' })
  })

  it('非 RpcError 的普通异常也能兜住', () => {
    expect(describeForkError(new Error('network')).message).toBe('network')
    expect(describeForkError('字符串异常').message).toBe('字符串异常')
  })
})
