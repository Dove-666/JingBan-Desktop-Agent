import { useEffect, useRef, useState } from 'react';
import {
  Activity, ChevronRight, Check, CircleAlert, FilePlus2, FolderOpen, HelpCircle,
  Layers3, LoaderCircle, Settings, ShieldCheck, SlidersHorizontal, Waves,
} from 'lucide-react';
import type { CSSProperties, ReactNode } from 'react';
import type { DecisionTrace, Dispatch, ExpectedDelivery, ProactiveProposal, ProposalChoice, ScreenEvent } from '../bridge';
import type { AssistanceThread } from '../assistanceThreads';
import { ExecutionDetails } from './ExecutionDetails';
import { AgentArtifactCards } from './AgentArtifactCards';
import './proactive-proposal.css';

const choiceLabel = {
  pending: '等你决定', accepted_agent: '已委托执行', accepted_explain: '已选择解释',
  dismissed: '已略过这次', snoozed: '已暂缓此应用', less_often: '已减少同类提醒',
};
const deliveryLabel = { auto: '自动判断', text: '文字回复', file: '生成文件' };
const appCategory: Record<string, string> = {
  coding: '编程', writing: '文档写作', reading: '资料阅读', media: '影音', meeting_or_fullscreen: '会议或全屏', other: '其他应用',
};
const eventKind: Record<string, string> = {
  achievement: '进展', error: '异常', interesting: '兴趣', work: '工作', media: '影音', other: '其他',
};
const factors = [
  ['importance', '重要性'], ['confidence', '可信度'], ['interruptibility', '打扰时机'],
  ['preference', '偏好调整'], ['cooldown_penalty', '冷却扣减'],
] as const;

function clockTime(raw?: string) {
  if (!raw) return;
  const date = new Date(raw);
  return Number.isFinite(date.getTime()) ? date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false }) : undefined;
}

function DecisionDetails({ trace }: { trace: DecisionTrace }) {
  const scores = trace.grid_scores;
  const scored = !trace.manual && trace.score !== undefined && trace.threshold !== undefined;
  return <div className="proposal-decision" data-testid="proposal-decision">
    {scores && <figure className="proposal-grid-figure"><div className="proposal-grid" aria-hidden="true">
      {scores.map((n, index) => <i key={index} style={{ '--cell-alpha': 0.08 + 0.92 * n } as CSSProperties} />)}
    </div><figcaption>画面变化分布</figcaption></figure>}
    <div className="proposal-evidence-text">
      <strong>{trace.manual ? '由你手动触发' : '主动判断记录'}</strong>
      {(appCategory[trace.app_category ?? ''] || eventKind[trace.event_kind ?? '']) &&
        <small className="proposal-context-label">{[appCategory[trace.app_category ?? ''], eventKind[trace.event_kind ?? '']].filter(Boolean).join(' · ')}</small>}
      {scored && <p>决策分 <b>{trace.score!.toFixed(2)}</b><span className="proposal-separator"> / </span>阈值 {trace.threshold!.toFixed(2)}</p>}
      {scored && <div className="proposal-factors">{factors.map(([key, label]) => {
        const value = trace[key];
        if (value === undefined) return null;
        const contribution = key === 'cooldown_penalty' ? -value : value;
        return <span key={key}>{label} {contribution > 0 ? '+' : ''}{contribution.toFixed(2)}</span>;
      })}</div>}
      {scores && <small>色块越明显，区域变化越大。</small>}
    </div>
  </div>;
}

function ResultBlock({ thread, conversationId, canSave, dispatch, explain }: {
  thread: AssistanceThread; conversationId: string; canSave: boolean; dispatch: Dispatch; explain: boolean;
}) {
  const { files, executions, request, replies } = thread;
  const delivery = replies.filter(m => m.metadata?.delivery).at(-1)?.metadata?.delivery;
  const lastTrace = executions.at(-1);
  const requestStatus = request.metadata?.request_status;
  const stop = requestStatus === 'cancelled' || lastTrace?.state === 'cancelled';
  const failed = requestStatus === 'failed' || lastTrace?.state === 'failed';
  const interrupted = requestStatus === 'interrupted' || lastTrace?.state === 'interrupted';
  const needsUser = lastTrace?.state === 'needs_user' || delivery?.run === 'needs_user';
  const unavailable = !!delivery && ['available', 'partial'].includes(delivery.availability) && !files.length;
  const refs = new Set(replies.flatMap(reply => reply.metadata?.artifact_refs ?? []));
  const lostFiles = [...refs].filter(ref => !files.some(f => f.reference === ref)).length;
  const verifyingFile = files.find(f => f.reference === delivery?.verified_reference);
  const passed = delivery?.verification === 'passed' && verifyingFile;
  const result = stop ? '执行已取消' : failed ? '任务未完成' : interrupted ? '执行已中断' :
    delivery?.availability === 'missing' ? '预期文件尚未交付' : unavailable || (lostFiles > 0 && !files.length) ? '已登记文件目前无法领取' :
    needsUser ? '需要你继续处理' :
    files.length ? '文件可领取' : replies.length ? (explain ? '原因说明已回复' : '已收到回复') :
    lastTrace?.state === 'completed' ? '执行已结束' : lastTrace?.state === 'running' ? '正在执行' :
    requestStatus === 'pending' ? '已提交请求' : '';
  return <div className="proposal-result">
    {executions.map((execution, i) => <ExecutionDetails execution={execution} key={execution.started_at || i} />)}
    {result && <div className={'proposal-result-line' + (failed || stop || interrupted || needsUser || unavailable || lostFiles || delivery?.availability === 'missing' ? ' attention' : '')}>
      <Activity size={15} aria-hidden="true"/><strong>{result}</strong>
      {delivery?.availability === 'partial' && <span>部分文件已登记</span>}
      {lostFiles > 0 && files.length > 0 && <span>{lostFiles} 个文件目前无法领取</span>}
    </div>}
    {files.length > 0 && <AgentArtifactCards artifacts={files} conversationId={conversationId} enabled={canSave} dispatch={dispatch}/>}
    {delivery?.verification === 'failed' && <p className="proposal-check attention"><CircleAlert size={15}/>分类时长核对未通过</p>}
    {passed && <details className="proposal-proof"><summary><ShieldCheck size={15}/>分类时长核对通过<ChevronRight size={14}/></summary>
      <div className="proposal-proof-body">{files.length > 1 && <b>{verifyingFile.name}</b>}
        {delivery?.total_minutes !== undefined && <span className="proposal-total">合计 <b>{delivery.total_minutes.toLocaleString()}</b> 分钟</span>}
        {!!delivery?.totals?.length && <table><caption>各分类时长{(delivery.category_count ?? 0) > delivery.totals.length ? '（部分）' : ''}</caption>
          <thead><tr><th scope="col">分类</th><th scope="col">分钟</th></tr></thead><tbody>{delivery.totals.map((row, i) =>
            <tr key={i}><th scope="row">{row.category}</th><td><span className="proposal-share" aria-hidden="true">
              <i style={{ width: `${delivery.total_minutes ? Math.min(100, row.minutes / delivery.total_minutes * 100) : 0}%` }}/></span>
              {row.minutes.toLocaleString()}</td></tr>)}</tbody></table>}
      </div></details>}
    {files.length > 0 && !passed && delivery?.verification !== 'failed' &&
      <p className="proposal-check">文件已登记，内容尚未核对。</p>}
  </div>;
}

export function ProactiveProposalCard({ conversationId, messageId, event, proposal, thread, canSave, busy, dispatch }: {
  conversationId: string; messageId: string; event: ScreenEvent; proposal: ProactiveProposal;
  thread?: AssistanceThread; canSave: boolean; busy: boolean; dispatch: Dispatch;
}) {
  const [submitting, setSubmitting] = useState<ProposalChoice | 'scope'>();
  const [error, setError] = useState(''), [errorCode, setErrorCode] = useState('');
  const [selection, setSelection] = useState<{ token: string; names: string[] }>();
  const [expected, setExpected] = useState<ExpectedDelivery>('auto');
  const [verify, setVerify] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const acted = useRef(false);
  const pending = proposal.status === 'pending';
  const needsFiles = proposal.intent === 'organize_files';
  const [scopeOpen, setScopeOpen] = useState(needsFiles);
  const time = clockTime(event.observed_at);
  const recorded = thread?.request.metadata;
  const csvSelection = !!selection?.names.length && selection.names.every(name => name.toLowerCase().endsWith('.csv'));
  useEffect(() => {
    setError(''); setErrorCode(''); setSubmitting(undefined);
    if (!pending && acted.current) heading.current?.focus({ preventScroll: true });
  }, [pending, conversationId, messageId]);

  function submit(choice: ProposalChoice) {
    if (submitting || !pending) return;
    setSubmitting(choice); setError(''); setErrorCode(''); acted.current = true;
    const scope = choice === 'agent' && (selection || expected !== 'auto') ?
      { ...(selection && { scopeToken: selection.token }), expectedDelivery: expected, verification: verify ? 'category_minutes' : 'none' } : {};
    dispatch('respondProactiveProposal', { conversationId, messageId, choice, ...scope }, result => {
      setSubmitting(undefined);
      if (!result.ok) {
        setError(result.error || '操作未能完成，请重试。'); setErrorCode(result.errorCode || '');
        if (result.errorCode === 'scope_expired') {
          setSelection(undefined); setVerify(false); setScopeOpen(true);
        }
      }
    });
  }
  function chooseFiles() {
    if (submitting) return;
    setSubmitting('scope'); setError(''); setErrorCode('');
    dispatch('chooseProposalInputs', { conversationId, messageId }, result => {
      setSubmitting(undefined);
      if (result.ok && result.scopeToken && result.fileNames?.length) {
        setSelection({ token: result.scopeToken, names: result.fileNames });
        if (!result.fileNames.every(name => name.toLowerCase().endsWith('.csv'))) setVerify(false);
      }
      else if (result.status !== 'cancelled') setError(result.error || '无法读取文件选择。');
    });
  }
  function button(choice: ProposalChoice, label: string, icon?: ReactNode) {
    return <button type="button" className={'proposal-btn ' + (choice === 'agent' ? 'primary' : '')}
      data-testid={'proposal-action-' + choice} disabled={!!submitting || (choice === 'agent' && needsFiles && !selection) || (busy && (choice === 'agent' || choice === 'explain'))}
      onClick={() => submit(choice)}>{submitting === choice ? <LoaderCircle size={15} className="spin"/> : icon}{label}</button>;
  }
  return <section className="proactive-proposal" data-testid="proactive-proposal-card"
    data-event-kind={event.event_type === 'error' ? 'error' : 'work'} data-proposal-status={proposal.status}
    aria-label={'这次协助：' + proposal.title}>
    <header className="proposal-header"><span className="proposal-brand"><Waves size={17}/>这次协助</span>
      <span className="proposal-state">{pending ? <i aria-hidden="true"/> : <Check size={13}/>} {choiceLabel[proposal.status]}</span></header>
    <h4 className="proposal-title" tabIndex={-1} ref={heading}>{proposal.title}</h4>
    {(event.app_name || time) && <p className="proposal-origin">{[event.app_name, time].filter(Boolean).join(' · ')}</p>}
    <details className="proposal-draft-disclosure"><summary><ChevronRight size={14}/>查看提案依据与任务草稿</summary>
      {event.decision_trace && <DecisionDetails trace={event.decision_trace}/>}
      <p className="proposal-draft">{proposal.draft_prompt}</p>
      {proposal.risk_hint && <p className="proposal-hint"><ShieldCheck size={14}/>{proposal.risk_hint}</p>}
    </details>
    {pending ? <>
      <details className="proposal-scope" open={scopeOpen} onToggle={e => setScopeOpen(e.currentTarget.open)}><summary><SlidersHorizontal size={14}/>任务范围
        {needsFiles && !selection && <span>执行前必选</span>}
        {!!selection && <span>{selection.names.length} 个文件</span>}</summary>
        <div className="proposal-scope-fields"><div className="proposal-scope-row">
          <span>{needsFiles ? '待整理的文件' : '输入文件'}</span><button type="button" className="proposal-btn" disabled={!!submitting} onClick={chooseFiles}>
            <FilePlus2 size={15}/>{selection ? '重新选择' : '选择文件'}</button></div>
          {selection && <div className="proposal-file-inputs"><ul>{selection.names.map((name, i) => <li key={i}>{name}</li>)}</ul>
            <button type="button" className="proposal-text-button" disabled={!!submitting} onClick={() => { setSelection(undefined); setVerify(false); }}>清除选择</button></div>}
          <label className="proposal-scope-row">交付形式<select value={expected} disabled={!!submitting}
            onChange={e => { const next = e.target.value as ExpectedDelivery; setExpected(next); if (next !== 'file') setVerify(false); }}>
            {Object.entries(deliveryLabel).map(([v, label]) => <option key={v} value={v}>{label}</option>)}</select></label>
          {expected === 'file' && <label className="proposal-verify"><input type="checkbox" checked={verify} disabled={!csvSelection || !!submitting}
            onChange={e => setVerify(e.target.checked)}/>核对分类时长 CSV{!csvSelection && '（需选择 CSV 输入文件）'}</label>}
        </div></details>
      <div className="proposal-actions">{button('agent', '交给 Agent 执行', <Layers3 size={15}/>)}{button('explain', '仅解释原因', <HelpCircle size={15}/>)}
        {button('dismiss', '这次略过')}</div>
      <details className="proposal-frequency"><summary><ChevronRight size={13}/>调整提醒频率</summary>
        <div>{button('snooze_app', '暂缓此应用 1 小时')}{button('less_often', '减少同类提醒')}</div></details>
    </> : <>
      {recorded && (!!recorded.input_names?.length || !!recorded.expected_delivery && recorded.expected_delivery !== 'auto') &&
        <div className="proposal-recorded"><FolderOpen size={15}/><span>{[
          recorded.input_names?.join('、'), recorded.expected_delivery && deliveryLabel[recorded.expected_delivery],
          recorded.verification === 'category_minutes' && '核对分类时长 CSV',
        ].filter(Boolean).join(' · ')}</span></div>}
      {thread && <ResultBlock thread={thread} conversationId={conversationId} canSave={canSave} dispatch={dispatch} explain={proposal.status === 'accepted_explain'}/>}
    </>}
    {error && <div className="proposal-error" role="alert" data-testid="proposal-error"><CircleAlert size={15}/><span>{error}</span>
      {errorCode === 'agent_unavailable' && <button type="button" className="proposal-btn" data-testid="proposal-open-agent-settings"
        onClick={() => dispatch('openAgentSettings')}><Settings size={14}/>前往设置</button>}</div>}
  </section>;
}
