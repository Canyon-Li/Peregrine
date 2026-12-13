import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useMemo, useState } from 'react'

import { listArtifacts } from '../api/artifacts'
import { getModelSettings } from '../api/modelSettings'
import { cancelRun, forkRun, getRun, getRunTrace, listRuns, recoverRun } from '../api/runs'
import type { ForkErrorDetail, ForkFormState } from '../agent/forkFlow'
import { buildForkParams, runCanBeForked, runForkFlow } from '../agent/forkFlow'
import { runModeLabel, runStatusLabel, stopReasonLabel } from '../agent/labels'
import { buildForkMarkers } from '../agent/runCompare'
import { buildTurnView, formatDuration, formatTokens, humanizeRunError } from '../agent/turnPresentation'
import ArtifactList from '../components/ArtifactList'
import ContextInspector from '../components/ContextInspector'
import { ConfirmDialog } from '../components/ConfirmDialog'
import ExecutionTrace from '../components/ExecutionTrace'
import ForkRunDialog from '../components/ForkRunDialog'
import { Icon } from '../components/Icon'
import { ErrorState, LoadingState } from '../components/PageStates'
import { PageShell } from '../components/PageShell'
import RunCompareDialog from '../components/RunCompareDialog'
import { ActivityItems } from '../components/RunActivity'
import RunBadge from '../components/RunBadge'
import UsageInspector from '../components/UsageInspector'
import { toast } from '../stores/toasts'

/** 分叉目标：时间线上被选中的一步（事件序列号 + 人读描述）。 */
interface ForkTarget {
  sequence: number
  label: string
}

export default function RunDetailPage({
  runId,
  onBack,
  onOpenConversation,
}: {
  runId: string
  onBack: () => void
  onOpenConversation: (conversationId: string) => void
}): React.JSX.Element {
  const queryClient = useQueryClient()
  const [confirmCancel, setConfirmCancel] = useState(false)
  const [forkTarget, setForkTarget] = useState<ForkTarget | null>(null)
  const [forkBusy, setForkBusy] = useState(false)
  const [forkError, setForkError] = useState<ForkErrorDetail | null>(null)
  // 双栏对比选中的岔路 Run（null = 弹窗关闭）。
  const [compareForkId, setCompareForkId] = useState<string | null>(null)
  const runQuery = useQuery({ queryKey: ['run', runId], queryFn: () => getRun(runId), refetchInterval: 3000 })
  const traceQuery = useQuery({ queryKey: ['run-trace', runId], queryFn: () => getRunTrace(runId), refetchInterval: 3000 })
  const artifactsQuery = useQuery({ queryKey: ['artifacts', 'run', runId], queryFn: () => listArtifacts({ runId, limit: 100 }) })
  // 本 Run 的岔路（分叉 Run 在新会话里，按血缘而不是会话过滤）。
  const forksQuery = useQuery({
    queryKey: ['run-forks', runId],
    queryFn: () => listRuns({ forkedFromRunId: runId }),
    refetchInterval: 5000,
  })
  // 分叉弹窗打开时才取已注册 provider 列表（与设置页共用同一份数据源）。
  const forkProvidersQuery = useQuery({
    queryKey: ['model-settings'],
    queryFn: getModelSettings,
    enabled: forkTarget !== null,
    retry: false,
    staleTime: 60_000,
  })
  const run = runQuery.data
  const events = traceQuery.data?.events ?? []
  const turn = buildTurnView(events)
  const error = run && ['failed', 'interrupted'].includes(run.status)
    ? humanizeRunError(run.stop_reason, run.error)
    : null
  // 只有终态 Run 能分叉（后端 run.fork 对非终态返回 INVALID_STATE，前端直接不给入口）。
  const canFork = run ? runCanBeForked(run.status) : false
  // 岔路列表按创建时间倒序；同一分叉点存在多条岔路时，标记入口默认对比最新一条。
  const forks = forksQuery.data ?? []
  const forkMarkers = useMemo(() => buildForkMarkers(forks), [forks])

  const cancel = async (): Promise<void> => {
    try {
      await cancelRun(runId)
      toast.info('Run 已取消')
      void queryClient.invalidateQueries({ queryKey: ['run', runId] })
    } catch (cause) {
      toast.error(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setConfirmCancel(false)
    }
  }
  const recover = async (): Promise<void> => {
    try {
      const next = await recoverRun(runId)
      toast.success(`已恢复为 Run ${next.run.id.slice(0, 8)}`)
      void queryClient.invalidateQueries({ queryKey: ['runs'] })
    } catch (cause) {
      toast.error(cause instanceof Error ? cause.message : String(cause))
    }
  }
  const openFork = (sequence: number, label: string): void => {
    setForkError(null)
    setForkTarget({ sequence, label })
  }
  const cancelFork = (): void => {
    // 取消：什么都不发生，弹窗关闭即可。
    setForkTarget(null)
    setForkError(null)
  }
  const confirmFork = (form: ForkFormState): void => {
    if (!forkTarget) return
    setForkError(null)
    setForkBusy(true)
    void runForkFlow(buildForkParams(runId, forkTarget.sequence, form), {
      forkRun,
      onSuccess: (result) => {
        setForkBusy(false)
        setForkTarget(null)
        toast.success(`岔路已创建：Run ${result.run.id.slice(0, 8)}`)
        void queryClient.invalidateQueries({ queryKey: ['runs'] })
        void queryClient.invalidateQueries({ queryKey: ['run-forks', runId] })
        onOpenConversation(result.conversation_id)
      },
      onError: (detail) => {
        setForkBusy(false)
        setForkError(detail)
      },
    })
  }
  /** 从时间线标记进入对比：默认对比该分叉点最新的一条岔路。 */
  const openCompareAt = (sequence: number): void => {
    const latest = forks.find((fork) => fork.fork_event_sequence === sequence)
    if (latest) setCompareForkId(latest.id)
  }

  return (
    <PageShell
      title="运行详情"
      subtitle={`执行 ${runId.slice(0, 8)}`}
      maxWidth={1040}
      actions={
        <div className="page-actions">
          {/* 侧栏已有一项叫「执行历史」，这里用「返回列表」区分：同一个名字
              出现在两个不同位置会让人（和读屏软件）分不清点了会去哪。 */}
          <button className="btn btn-sm" onClick={onBack}><Icon name="panelOpen" size={14} /> 返回列表</button>
          {run ? <RunBadge status={run.status} /> : null}
          {run?.status === 'running' ? <button className="btn btn-danger btn-sm" onClick={() => setConfirmCancel(true)}>停止</button> : null}
          {run?.status === 'interrupted' ? <button className="btn btn-primary btn-sm" onClick={() => void recover()}>恢复</button> : null}
        </div>
      }
    >
      {runQuery.isPending || traceQuery.isPending ? <LoadingState label="正在加载 Run…" />
        : runQuery.isError || traceQuery.isError ? <ErrorState message={String(runQuery.error ?? traceQuery.error)} />
          : run ? (
            <div className="run-detail">
              <section className="run-summary">
                <div className="section-heading">
                  <div><h2>摘要</h2><p>{run.user_message || '未命名执行'}</p></div>
                  {run.conversation_id ? (
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => onOpenConversation(run.conversation_id as string)}
                    >
                      <Icon name="chat" size={14} /> 打开会话
                    </button>
                  ) : null}
                </div>
                {error ? <div className="run-error"><strong>{error.title}</strong><p>{error.message}</p></div> : null}
                <dl className="stat-strip">
                  <div><dt>状态</dt><dd>{runStatusLabel(run.status)}</dd></div>
                  <div><dt>模式</dt><dd>{runModeLabel(run.mode)}</dd></div>
                  <div><dt>步骤</dt><dd>{turn.steps || traceQuery.data?.run.steps || 0}</dd></div>
                  <div><dt>动作</dt><dd>{turn.toolCount}</dd></div>
                  <div><dt>Token 用量</dt><dd>{turn.usage ? formatTokens(turn.usage.totalTokens) : formatTokens(traceQuery.data?.run.total_tokens ?? 0)}</dd></div>
                  <div><dt>耗时</dt><dd>{formatDuration(turn.durationMs) || '—'}</dd></div>
                </dl>
              </section>

              <section className="run-detail-section">
                <div className="section-heading"><div><h2>用量</h2><p>主 Agent、Post-Run、缓存与 Provider 合计</p></div></div>
                <UsageInspector summary={traceQuery.data?.usage} />
              </section>

              <section className="run-detail-section">
                <div className="section-heading">
                  <div>
                    <h2>执行过程</h2>
                    <p>{canFork ? '人类可读的工作时间线，每一步都可从这里重跑' : '人类可读的工作时间线'}</p>
                  </div>
                </div>
                <ActivityItems
                  events={events}
                  onFork={canFork ? openFork : undefined}
                  forkMarkers={forkMarkers}
                  onCompareFork={forkMarkers.length > 0 ? openCompareAt : undefined}
                />
              </section>

              {forks.length > 0 ? (
                <section className="run-detail-section">
                  <div className="section-heading">
                    <div>
                      <h2>岔路</h2>
                      <p>从这条 Run 分叉出去的重来与重放，可并排对比两条时间线</p>
                    </div>
                  </div>
                  <ul className="run-forks">
                    {forks.map((fork) => (
                      <li key={fork.id} className="run-forks__item">
                        <div className="run-forks__info">
                          <strong>{fork.user_message || '未命名岔路'}</strong>
                          <span className="run-forks__meta">
                            Run {fork.id.slice(0, 8)}
                            {fork.fork_event_sequence !== null
                              ? ` · 分叉自第 ${fork.fork_event_sequence} 个事件`
                              : ''}
                            {' · '}{formatForkTime(fork.created_at)}
                          </span>
                        </div>
                        <RunBadge status={fork.status} />
                        <button
                          type="button"
                          className="btn btn-sm"
                          title={`对比本 Run 与岔路 Run ${fork.id.slice(0, 8)}`}
                          onClick={() => setCompareForkId(fork.id)}
                        >
                          <Icon name="fork" size={14} /> 对比
                        </button>
                      </li>
                    ))}
                  </ul>
                </section>
              ) : null}

              <section className="run-detail-section">
                <div className="section-heading"><div><h2>上下文</h2><p>每个模型步骤的输入与压缩</p></div></div>
                <ContextInspector events={events} />
              </section>

              <RunArtifactsSection artifacts={artifactsQuery.data ?? []} />

              <section className="run-detail-section">
                <div className="section-heading"><div><h2>追踪</h2><p>按模型步骤分组的完整执行事件</p></div></div>
                <dl className="technical-grid">
                  <div><dt>Run ID</dt><dd>{run.id}</dd></div>
                  <div><dt>会话</dt><dd>{run.conversation_id ?? '—'}</dd></div>
                  <div><dt>Provider</dt><dd>{traceQuery.data?.run.provider ?? '—'}</dd></div>
                  <div><dt>模型</dt><dd>{traceQuery.data?.run.model ?? '—'}</dd></div>
                  <div><dt>停止原因</dt><dd>{run.stop_reason ? stopReasonLabel(run.stop_reason) : '—'}</dd></div>
                  <div><dt>原始错误</dt><dd>{run.error ?? '—'}</dd></div>
                </dl>
                <ExecutionTrace events={events} onForkEvent={canFork ? openFork : undefined} />
              </section>
            </div>
          ) : null}
      <ConfirmDialog
        open={confirmCancel}
        title="停止这个 Run？"
        message="Peregrine 会在当前可取消的操作结束后停止。"
        confirmLabel="停止 Run"
        onConfirm={() => void cancel()}
        onCancel={() => setConfirmCancel(false)}
      />
      <ForkRunDialog
        open={forkTarget !== null}
        busy={forkBusy}
        error={forkError}
        forkPointLabel={forkTarget ? `#${forkTarget.sequence} · ${forkTarget.label}` : ''}
        sourceLabel={run?.user_message ?? null}
        sourceProvider={traceQuery.data?.run.provider ?? null}
        sourceModel={traceQuery.data?.run.model ?? null}
        providers={forkProvidersQuery.data?.providers.map((item) => ({
          provider: item.provider,
          model: item.model,
        }))}
        onConfirm={confirmFork}
        onCancel={cancelFork}
      />
      <RunCompareDialog
        open={compareForkId !== null}
        onClose={() => setCompareForkId(null)}
        sourceRun={run ?? null}
        sourceEvents={events}
        sourceProvider={traceQuery.data?.run.provider ?? null}
        sourceModel={traceQuery.data?.run.model ?? null}
        forks={forks}
        forkRunId={compareForkId}
        onSelectFork={setCompareForkId}
      />
    </PageShell>
  )
}

function formatForkTime(iso: string): string {
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString('zh-CN')
}

export function RunArtifactsSection({
  artifacts,
}: {
  artifacts: Awaited<ReturnType<typeof listArtifacts>>
}): React.JSX.Element | null {
  if (artifacts.length === 0) return null
  return (
    <section className="run-detail-section">
      <div className="section-heading"><div><h2>交付物</h2><p>本次执行产生的文件与链接</p></div></div>
      <ArtifactList artifacts={artifacts} compact />
    </section>
  )
}
