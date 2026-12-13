/** ForkRunDialog 渲染测试（renderToStaticMarkup，无 DOM）。
 *
 * 覆盖验收清单的三条流在界面上的可见形态：
 * - 确认流：警示文案 + 「创建岔路」按钮可见（busy 时禁用）；
 * - 取消流：关闭后什么都不渲染，打开时有「取消」按钮；
 * - 失败流：错误文案显示在弹窗内，弹窗保持打开；
 * - 重放流：模式分段控件泾渭分明，replay 下指令禁用并说明原因、
 *   警示块换成中性的零副作用说明。
 * 点击后的业务流转由 agent/forkFlow.test.ts 覆盖。
 */

import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import ForkRunDialog from './ForkRunDialog'

const baseProps = {
  forkPointLabel: '#3 · 完成 read_file',
  sourceLabel: '跑源任务',
  sourceProvider: 'fake',
  sourceModel: 'fake-model',
  onConfirm: () => {},
  onCancel: () => {},
}

describe('ForkRunDialog', () => {
  it('取消流：关闭后什么都不渲染（什么都不发生）', () => {
    const html = renderToStaticMarkup(<ForkRunDialog {...baseProps} open={false} />)
    expect(html).toBe('')
  })

  it('确认流（重来，默认）：模式控件选中重来、副作用警示与确认 / 取消按钮可见', () => {
    const html = renderToStaticMarkup(<ForkRunDialog {...baseProps} open />)
    expect(html).toContain('dialog__title')
    expect(html).toContain('从这里重跑')
    expect(html).toContain('#3 · 完成 read_file')
    expect(html).toContain('原指令：跑源任务')
    // 模式分段控件：两个语义都在，默认选中「重来」。
    expect(html).toContain('role="radiogroup"')
    expect(html).toContain('aria-checked="true"')
    expect(html).toContain('重放')
    // 验收硬性要求：明示「分叉点之后的工具将重新执行」。
    expect(html).toContain('分叉点之后的工具将重新执行')
    expect(html).toContain('创建岔路')
    expect(html).toContain('>取消</button>')
    // 指令可编辑（默认态没有任何禁用控件）。
    expect(html).not.toContain('disabled=')
  })

  it('重放流：指令禁用并说明原因，警示块换成中性的零副作用说明', () => {
    const html = renderToStaticMarkup(
      <ForkRunDialog {...baseProps} open defaultMode="replay" />,
    )
    // 指令输入禁用 + 原因说明。
    expect(html).toContain('disabled=""')
    expect(html).toContain('重放不支持改写指令：模型输入取自请求存档、逐字一致')
    // 中性说明替代红色警示：零副作用 + 换模型公平对比卖点。
    expect(html).toContain('重放是零副作用的受控对比')
    expect(html).toContain('工具结果沿用历史、一个都不执行')
    expect(html).toContain('同一局面的公平对比')
    expect(html).not.toContain('分叉点之后的工具将重新执行')
    expect(html).not.toContain('fork-warning')
    expect(html).toContain('fork-note')
    // 确认按钮按语义区分文案。
    expect(html).toContain('创建重放岔路')
    // 换模型高级项点出公平对比。
    expect(html).toContain('同一输入喂不同模型，公平对比')
  })

  it('指令输入与「换模型」高级项默认沿用原模型', () => {
    const html = renderToStaticMarkup(
      <ForkRunDialog
        {...baseProps}
        open
        providers={[
          { provider: 'fake', model: 'fake-model' },
          { provider: 'fake2', model: 'fake2-default-model' },
        ]}
      />,
    )
    expect(html).toContain('新指令（改写或追加当时的指令）')
    expect(html).toContain('高级：换模型（可选，默认沿用原 Run 的模型）')
    expect(html).toContain('当前：fake · fake-model')
    // 已注册 provider 来自设置页同一数据源，渲染为下拉选项
    // （server 渲染会给选中项加 selected=""，这里只断言选项内容）。
    expect(html).toContain('沿用默认</option>')
    expect(html).toContain('<option value="fake2">fake2</option>')
  })

  it('没有 provider 列表时退化为自由输入，不阻塞主流程', () => {
    const html = renderToStaticMarkup(<ForkRunDialog {...baseProps} open />)
    expect(html).toContain('留空沿用默认')
    expect(html).not.toContain('<select')
  })

  it('busy 时按钮（含模式控件）禁用并提示正在创建', () => {
    const html = renderToStaticMarkup(<ForkRunDialog {...baseProps} open busy />)
    expect(html).toContain('正在创建岔路…')
    expect((html.match(/disabled=""/g) ?? []).length).toBeGreaterThanOrEqual(4)
  })

  it('失败流：错误显示在弹窗内（弹窗保持打开）', () => {
    const html = renderToStaticMarkup(
      <ForkRunDialog
        {...baseProps}
        open
        error={{ title: '这一步之后没有可重放的内容', message: '可以改选「重来」或换一个更早的分叉点。' }}
      />,
    )
    expect(html).toContain('role="alert"')
    expect(html).toContain('这一步之后没有可重放的内容')
    expect(html).toContain('换一个更早的分叉点')
    expect(html).toContain('创建岔路')
  })
})
