/** Design token 防回归：index.css 只允许一套 :root，旧命名只减不增，
 * 字号只允许 5 档刻度，文字色对比度必须过 AA。
 *
 * 背景：本文件曾有两套 :root（玻璃/蓝皮肤 + V2 皮肤）靠源码顺序互相覆盖，
 * 合并时还发现 V2 块里的自引用定义（--x: var(--x)）会让 token 整体失效——
 * --text-secondary/--text-tertiary 当时就是这样坏的。本测试守住合并成果：
 * 新代码只用语义 token；deprecated 别名每迁移一处就把上限调小，清零后删除。
 */

import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

const cssPath = join(import.meta.dirname, 'index.css')
const css = readFileSync(cssPath, 'utf8')

/** deprecated 别名 → 当前引用数上限。迁移一处就调小一个，禁止调大。 */
const LEGACY_MAX: Record<string, number> = {
  '--bg-app': 5,
  '--bg-sidebar': 1,
  '--bg-surface': 8,
  '--bg-surface-raised': 7,
  '--bg-surface-hover': 9,
  '--border-subtle': 24,
  '--text-primary': 35,
}

/** 合并时删掉的死 token：定义和引用都不允许回归。 */
const REMOVED_TOKENS = [
  '--shadow-drawer',
  '--bg-panel',
  '--bg-hover',
  '--bg-elevated',
  '--text-dim',
  '--muted',
  '--ok',
  '--warn',
  '--text-muted',
  '--radius-control',
  '--radius-surface',
  '--radius-composer',
  ...([1, 2, 3, 4, 5, 6, 8] as const).map((n) => `--space-${n}`),
]

/** 字号刻度：全站只有这 5 档（值改动允许，档位增减要走设计评审）。 */
const FONT_SCALE = ['--fs-micro', '--fs-small', '--fs-body', '--fs-title', '--fs-display'] as const

function countUsage(name: string, source: string): number {
  return (source.match(new RegExp(`var\\(${name}\\)`, 'g')) ?? []).length
}

function countDefinitions(name: string): number {
  return (css.match(new RegExp(`^\\s*${name}:`, 'gm')) ?? []).length
}

function tokenHex(name: string): string {
  const match = css.match(new RegExp(`^\\s*${name}:\\s*(#[0-9a-fA-F]{6})\\s*;`, 'm'))
  if (!match) throw new Error(`token ${name} 不是字面 hex，无法做对比度计算`)
  return match[1]
}

/** TSX 内联样式也绕得过 CSS 检查，所以源码里一并扫。 */
function collectSourceFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((entry) => {
    const full = join(dir, entry)
    if (statSync(full).isDirectory()) return entry === 'node_modules' ? [] : collectSourceFiles(full)
    return /\.(ts|tsx)$/.test(entry) ? [full] : []
  })
}
const sourceFiles = collectSourceFiles(import.meta.dirname).filter((f) => !f.endsWith('.test.ts'))
const sourceText = sourceFiles.map((f) => readFileSync(f, 'utf8')).join('\n')

describe('design tokens', () => {
  it(':root 只定义一次', () => {
    expect((css.match(/^:root\s*\{/gm) ?? []).length).toBe(1)
  })

  it('每个 token 名只定义一次（同名双定义是两套皮肤并存的病根）', () => {
    const names = [...css.matchAll(/^\s*(--[a-z0-9-]+):/gm)].map((m) => m[1])
    const duplicated = [...new Set(names.filter((name, i) => names.indexOf(name) !== i))]
    expect(duplicated).toEqual([])
  })

  it('不允许自引用定义（--x: var(--x) 会让 token 失效，计算值为空）', () => {
    const selfRefs = css.match(/^\s*(--[a-z0-9-]+):\s*var\(\1\);/gm) ?? []
    expect(selfRefs).toEqual([])
  })

  it('deprecated 别名的引用只减不增', () => {
    for (const [name, max] of Object.entries(LEGACY_MAX)) {
      const used = countUsage(name, css) + countUsage(name, sourceText)
      expect(used, `${name} 引用 ${used} 处，超过上限 ${max}——新代码请改用语义 token`).toBeLessThanOrEqual(max)
    }
  })

  it('已删除的死 token 不得回归', () => {
    for (const name of REMOVED_TOKENS) {
      expect(countDefinitions(name), `${name} 不应再被定义`).toBe(0)
      expect(
        countUsage(name, css) + countUsage(name, sourceText),
        `${name} 不应再被引用`,
      ).toBe(0)
    }
  })

  it('CSS 里引用的 token 都有定义（防拼写错误静默失效）', () => {
    const used = [...new Set([...css.matchAll(/var\((--[a-z0-9-]+)\)/g)].map((m) => m[1]))]
    const defined = new Set([...css.matchAll(/^\s*(--[a-z0-9-]+):/gm)].map((m) => m[1]))
    expect(used.filter((name) => !defined.has(name))).toEqual([])
  })
})

describe('字号刻度', () => {
  it('CSS 的 font-size 只能用 5 档 token（inherit / 相对单位 / 锚定刻度的 clamp 白名单）', () => {
    const sizes = [...css.matchAll(/font-size:\s*([^;]+);/g)].map((m) => m[1].trim())
    const bad = sizes.filter((value) =>
      !/^var\(--fs-(micro|small|body|title|display)\)$/.test(value)
      && value !== 'inherit'
      && value !== '0.91em'
      // 响应式标题允许 clamp()，但下限必须锚定在 5 档刻度上。
      && !/^clamp\((10|12|13|16|20)px,/.test(value))
    expect(bad, `出现刻度外字号：${bad.join(', ')}`).toEqual([])
  })

  it('TSX 内联 fontSize 必须取刻度值（10/12/13/16/20）', () => {
    const inline = [...sourceText.matchAll(/fontSize:\s*(\d+(?:\.\d+)?)/g)].map((m) => Number(m[1]))
    const bad = inline.filter((n) => ![10, 12, 13, 16, 20].includes(n))
    expect(bad, `内联字号超出刻度：${bad.join(', ')}`).toEqual([])
  })

  it('5 档 token 都有定义且被使用', () => {
    for (const name of FONT_SCALE) {
      expect(countDefinitions(name), `${name} 应有定义`).toBe(1)
      expect(countUsage(name, css), `${name} 应有使用`).toBeGreaterThan(0)
    }
  })
})

describe('对比度（WCAG AA）', () => {
  const luminance = (hexValue: string): number => {
    const [r, g, b] = [0, 2, 4].map((i) => parseInt(hexValue.slice(1 + i, 3 + i), 16))
    const channel = (c: number): number => {
      const s = c / 255
      return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4
    }
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
  }
  const ratio = (fg: string, bg: string): number => {
    const [l1, l2] = [luminance(fg), luminance(bg)].sort((a, b) => b - a)
    return (l1 + 0.05) / (l2 + 0.05)
  }

  it('文字色在四档底层 + 侧栏底上全部 ≥ 4.5:1', () => {
    const backgrounds = {
      bg: tokenHex('--bg'),
      surface: tokenHex('--surface'),
      raised: tokenHex('--surface-raised'),
      hover: tokenHex('--surface-hover'),
      sidebar: tokenHex('--bg-sidebar'),
    }
    const textTokens = [
      '--text', '--text-secondary', '--text-tertiary',
      '--accent', '--success', '--warning', '--danger',
    ]
    const failures: string[] = []
    for (const token of textTokens) {
      const fg = tokenHex(token)
      for (const [bgName, bgValue] of Object.entries(backgrounds)) {
        const r = ratio(fg, bgValue)
        if (r < 4.5) failures.push(`${token} on ${bgName}: ${r.toFixed(2)}:1`)
      }
    }
    expect(failures, `对比度不足：\n${failures.join('\n')}`).toEqual([])
  })
})
