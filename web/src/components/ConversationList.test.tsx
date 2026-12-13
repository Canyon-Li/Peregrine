/** ConversationList：紧凑列表、选中态与新建入口测试。 */

import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import type { Conversation } from '../api/types'
import ConversationList from './ConversationList'

const conversation: Conversation = {
  id: 'conv-1',
  title: 'Web redesign',
  message_count: 12,
  created_at: '2026-08-20T00:00:00+00:00',
  updated_at: '2026-08-20T01:00:00+00:00',
  forked_from_conversation_id: null,
  forked_from_run_id: null,
  fork_event_sequence: null,
}

describe('ConversationList', () => {
  it('渲染新建入口、标题、状态与选中态', () => {
    const html = renderToStaticMarkup(
      <ConversationList
        conversations={[conversation]}
        selectedId="conv-1"
        statusByConversation={{ 'conv-1': 'running' }}
        onSelect={() => {}}
        onNew={() => {}}
      />,
    )
    expect(html).toContain('工作')
    expect(html).toContain('Web redesign')
    expect(html).toContain('工作中')
    expect(html).toContain('conversation-item__status--running')
    expect(html).toContain('conversation-item active')
    expect(html).not.toContain('12 messages')
  })

  it('空列表提供轻量空状态', () => {
    const html = renderToStaticMarkup(
      <ConversationList conversations={[]} selectedId={null} onSelect={() => {}} onNew={() => {}} />,
    )
    expect(html).toContain('暂无对话')
  })

  it('分叉副本带“分叉自源会话”标记与悬停血缘说明', () => {
    const forked: Conversation = {
      ...conversation,
      id: 'conv-fork',
      title: 'Web redesign（分叉）',
      forked_from_conversation_id: 'conv-1',
      forked_from_run_id: 'run-abc123def456',
      fork_event_sequence: 7,
    }
    const html = renderToStaticMarkup(
      <ConversationList
        conversations={[conversation, forked]}
        selectedId={null}
        forkSources={{ 'conv-1': 'Web redesign' }}
        onSelect={() => {}}
        onNew={() => {}}
      />,
    )
    // 只有分叉副本带标记；原对话没有。
    expect(html.split('conversation-item__fork').length - 1).toBe(1)
    expect(html).toContain('分叉自 Web redesign')
    // 悬停说明：分叉自哪个会话 / 哪次 Run 的哪一步。
    expect(html).toContain(
      'title="分叉自「Web redesign」 · Run run-abc1 · 第 7 步"',
    )
  })

  it('源会话标题缺失时回退为“源会话”', () => {
    const forked: Conversation = {
      ...conversation,
      id: 'conv-fork',
      title: 'Web redesign（分叉）',
      forked_from_conversation_id: 'conv-missing',
      forked_from_run_id: null,
      fork_event_sequence: null,
    }
    const html = renderToStaticMarkup(
      <ConversationList
        conversations={[forked]}
        selectedId={null}
        onSelect={() => {}}
        onNew={() => {}}
      />,
    )
    expect(html).toContain('分叉自 源会话')
  })

  it('突出 working / approval / failed，弱化 completed，并展示当前动作', () => {
    const conversations = ['running', 'pending', 'failed', 'completed'].map((status) => ({
      ...conversation,
      id: status,
      title: status,
    }))
    const html = renderToStaticMarkup(
      <ConversationList
        conversations={conversations}
        selectedId="running"
        statusByConversation={{ running: 'running', pending: 'pending', failed: 'failed', completed: 'completed' }}
        activityByConversation={{ running: 'Typing in Notes', pending: 'Waiting for approval' }}
        onSelect={() => {}}
        onNew={() => {}}
      />,
    )
    expect(html).toContain('Typing in Notes')
    expect(html).toContain('Waiting for approval')
    expect(html).toContain('工作中')
    expect(html).toContain('等待中')
    expect(html).toContain('失败')
    expect(html).toContain('conversation-item__status--completed">✓')
    expect(html).not.toContain('>已完成</span>')
  })
})
