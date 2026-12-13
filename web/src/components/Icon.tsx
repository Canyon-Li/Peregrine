/** Peregrine Web 的统一 lucide 图标入口。 */

import {
  Activity,
  AlertCircle,
  Archive,
  Bot,
  Brain,
  Check,
  ChevronDown,
  Clock3,
  Download,
  ExternalLink,
  FileText,
  GitBranch,
  ListChecks,
  MessageSquare,
  MoreHorizontal,
  PanelLeftClose,
  PanelLeftOpen,
  Pause,
  Pencil,
  Pin,
  Plus,
  Send,
  Settings,
  ShieldCheck,
  Trash2,
  Workflow,
  X,
  type LucideIcon,
  type LucideProps,
} from 'lucide-react'
import type { ReactElement } from 'react'

export type IconName =
  | 'chat'
  | 'runs'
  | 'automations'
  | 'approvals'
  | 'artifacts'
  | 'memory'
  | 'settings'
  | 'plus'
  | 'send'
  | 'chevronDown'
  | 'download'
  | 'external'
  | 'check'
  | 'alert'
  | 'activity'
  | 'panelClose'
  | 'panelOpen'
  | 'file'
  | 'fork'
  | 'close'
  | 'pause'
  | 'agent'
  | 'more'
  | 'pin'
  | 'pencil'
  | 'trash'

const ICONS: Record<IconName, LucideIcon> = {
  chat: MessageSquare,
  runs: ListChecks,
  automations: Workflow,
  approvals: ShieldCheck,
  artifacts: Archive,
  memory: Brain,
  settings: Settings,
  plus: Plus,
  send: Send,
  chevronDown: ChevronDown,
  download: Download,
  external: ExternalLink,
  check: Check,
  alert: AlertCircle,
  activity: Activity,
  panelClose: PanelLeftClose,
  panelOpen: PanelLeftOpen,
  file: FileText,
  fork: GitBranch,
  close: X,
  pause: Pause,
  agent: Bot,
  more: MoreHorizontal,
  pin: Pin,
  pencil: Pencil,
  trash: Trash2,
}

export interface IconProps extends Omit<LucideProps, 'name'> {
  name: IconName
  size?: number
}

export function Icon({ name, size = 16, ...rest }: IconProps): ReactElement {
  const Component = ICONS[name]
  return <Component size={size} strokeWidth={1.8} aria-hidden="true" {...rest} />
}

export const ActivityClockIcon = Clock3
