import React, { useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle, ArrowRightLeft, BookOpen, ChevronDown, ChevronRight, FileSearch,
  Loader2, Pencil, RefreshCw, Save, Search, X,
} from 'lucide-react';
import { ApiError, cedarApi, createRequestId } from '../lib/api';
import { RetrievalDetails } from './RetrievalDetails';
import type {
  PaperField, PaperPair, PaperRevision, PaperRow, VerificationEvidenceRef, VerificationRunSnapshot,
} from '../lib/types';

interface Props {
  partitionId: string;
  report: PaperRevision;
  writable: boolean;
  cloud: boolean;
  highlight?: string;
  onInspect: (evidence: VerificationEvidenceRef, description: string) => void;
  onRevision: (report: PaperRevision) => void;
  onRecheck: (run: VerificationRunSnapshot) => void;
}

const origin = { excerpt: '原文', inference: '按指标惯例', manual: '人工修改 · 待复查', unknown: '缺少证据' };
const statusText = {
  comparable: '可计算差值', incomparable: '条件不同', insufficient: '证据不足',
  discrepancy: '数值存在分歧', conflict: '同条件下的冲突', agreement: '同条件同值',
};
const stopText: Record<string, string> = {
  source_blank: '原表有未给出数值的单元格',
  read_failed: '读取失败，未完成复查',
  fields_complete: '目标字段已覆盖', no_new_evidence: '补查未发现新证据', supplement_limit: '已补查一次',
  not_found: '已读范围未找到对应实验', unreadable: '没有可读原文', review_unavailable: '模型补查未完成',
};
const mainFields: PaperField[] = ['model', 'dataset', 'split', 'metric', 'k', 'value', 'unit'];
const isDispute = (pair: PaperPair) => ['conflict', 'discrepancy'].includes(pair.status);
const page = (ref?: VerificationEvidenceRef) => ref?.location?.page ? 'p. ' + ref.location.page : '';
const valueOf = (r: PaperRow, key: PaperField) => r.cells[key].value || '—';
const citationFor = (r: PaperRow, key: PaperField) => r.evidence.find((e) => e.id === r.cells[key].ref_ids[0]);

export const PaperReport: React.FC<Props> = ({
  partitionId, report, writable, cloud, highlight, onInspect, onRevision, onRecheck,
}) => {
  const [paper, setPaper] = useState('');
  const [filter, setFilter] = useState('');
  const [expanded, setExpanded] = useState(highlight || '');
  const [editing, setEditing] = useState('');
  const [draft, setDraft] = useState<Partial<Record<PaperField, string>>>({});
  const [notes, setNotes] = useState('');
  const [busy, setBusy] = useState<'save' | 'check' | null>(null);
  const [error, setError] = useState('');
  const disputes = useMemo(() => {
    const compact = (s: string) => s.normalize('NFKC').toLowerCase().replace(/\s+/g, '');
    const goal = compact(report.goal || '');
    const named = new Set(report.rows.filter((r) => {
      const label = compact(r.cells.model.value).split(/[\[(]/)[0];
      return label.length > 2 && goal.includes(label);
    }).map((r) => r.id));
    const priority = (p: PaperPair) => Number(named.has(p.left) || named.has(p.right));
    return report.comparisons.filter(isDispute).sort((a, b) => priority(b) - priority(a));
  }, [report]);
  const [pairIds, setPairIds] = useState<string[]>(() => disputes.length ? [disputes[0].left, disputes[0].right] : []);
  const disputeIndex = disputes.findIndex((p) => pairIds.includes(p.left) && pairIds.includes(p.right));
  const labels = new Map(report.sources.map((s) => [s.source_version_id, s.label]));
  const byId = new Map(report.rows.map((r, i) => [r.id, { row: r, number: 'R' + (i + 1) }]));
  const editable = writable && report.current_revision === report.revision;
  const fields = Object.keys(report.columns) as PaperField[];
  const pair = pairIds.length === 2 ? report.comparisons.find((p) =>
    pairIds.includes(p.left) && pairIds.includes(p.right)) : undefined;
  const rows = report.rows.filter((r) => {
    if (paper && r.source_version_id !== paper) return false;
    if (!filter.trim()) return true;
    const query = filter.trim().toLowerCase();
    return [labels.get(r.source_version_id), r.notes, ...fields.map((f) => r.cells[f].value)]
      .some((v) => v?.toLowerCase().includes(query));
  });

  useEffect(() => {
    if (highlight) document.getElementById('experiment-' + highlight)?.scrollIntoView({ block: 'nearest' });
  }, [highlight]);

  const startEdit = (row: PaperRow) => {
    setExpanded(row.id);
    setEditing(row.id);
    setDraft({});
    setNotes(row.notes);
    setError('');
  };
  const togglePair = (id: string) => setPairIds((current) => {
    if (current.includes(id)) return current.filter((v) => v !== id);
    return current.length === 2 ? [id] : [...current, id];
  });
  const open = (row: PaperRow, key: PaperField, ref = citationFor(row, key)) => {
    if (ref) onInspect(ref, [labels.get(row.source_version_id), valueOf(row, 'model'),
      report.columns[key] + ' ' + valueOf(row, key), row.table?.caption].filter(Boolean).join(' · '));
  };

  async function save(row: PaperRow) {
    if (busy || !editable) return;
    setBusy('save');
    setError('');
    try {
      const next = await cedarApi.saveArtifactRevision(partitionId, report.artifact_id, {
        base_revision: report.revision, rows: [{ id: row.id, cells: draft, notes }],
      });
      if (next.kind !== 'paper_comparison') throw new Error('Unexpected artifact');
      setEditing('');
      onRevision(next);
    } catch (err) {
      setError(err instanceof ApiError && err.code === 'ARTIFACT_REVISION_CONFLICT'
        ? '报告已有更新版本。请保留本次输入，打开最新修订后再合并。'
        : err instanceof ApiError ? err.message : '保存失败，已保留输入。');
    } finally {
      setBusy(null);
    }
  }

  async function recheck(row: PaperRow) {
    if (busy || !writable || editing) return;
    setBusy('check');
    setError('');
    try {
      onRecheck(await cedarApi.startVerificationRun(partitionId, {
        client_request_id: createRequestId(), task_type: 'paper_comparison',
        parent_revision: { artifact_id: report.artifact_id, revision: report.revision },
        row_ids: [row.id], allow_cloud: cloud,
      }));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : '无法复查这一行。');
    } finally {
      setBusy(null);
    }
  }

  const showCell = (row: PaperRow, key: PaperField) => {
    const cell = row.cells[key];
    const reference = citationFor(row, key);
    const label = cell.reason === 'source_blank' ? '原表留空' : cell.value;
    return reference ? (
      <button type="button" className={'paper-cell ' + (key === 'value' ? 'paper-number' : '')}
        title={origin[cell.origin] + ' · ' + (page(reference) || reference.display_location || '查看摘录')}
        aria-label={byId.get(row.id)?.number + ' ' + report.columns[key] + ' ' + label + ' 查看原文'}
        onClick={() => open(row, key, reference)}>
        {label}
        {key === 'value' && <small>{page(reference) || '原文'}</small>}
      </button>
    ) : <span className={cell.origin === 'manual' ? 'paper-edited' : 'paper-absent'}
      title={origin[cell.origin]}>{cell.value || '—'}{cell.origin === 'manual' && <Pencil size={11} />}</span>;
  };

  const showOperand = (id: string) => {
    const hit = byId.get(id);
    if (!hit) return null;
    const row = hit.row;
    return (
      <button type="button" className="paper-operand" title={labels.get(row.source_version_id)} onClick={() => open(row, 'value')}
        disabled={!citationFor(row, 'value')}>
        <span className="mono">{hit.number}</span>
        <span>{[valueOf(row, 'model'), row.cells.conditions?.value, valueOf(row, 'split')].filter(Boolean).join(' · ')}</span>
        <strong className="mono">{valueOf(row, 'value')}</strong>
        <small>{page(citationFor(row, 'value'))}</small>
      </button>
    );
  };

  const detail = (row: PaperRow) => {
    const edit = row.id === editing;
    return (
      <div className="paper-row-detail">
        <div className="paper-heading">
          <b>{labels.get(row.source_version_id)}</b>
          <div className="paper-actions">
            {edit ? <>
              <button type="button" className="btn btn-sm" disabled={!!busy} onClick={() => setEditing('')}>取消</button>
              <button type="button" className="btn btn-primary btn-sm" disabled={!!busy} onClick={() => void save(row)}>
                <Save size={13} /> 保存修订
              </button>
            </> : <>
              {editable && <button type="button" className="btn btn-sm" disabled={!!editing || !!busy}
                onClick={() => startEdit(row)}><Pencil size={13} /> 编辑本行</button>}
              {writable && <button type="button" className="btn btn-sm" disabled={!!editing || !!busy}
                onClick={() => void recheck(row)} title={cloud ? '沿用原任务的模型补查授权' : '仅在本机复查'}>
                {busy === 'check' ? <Loader2 className="spin" size={13} /> : <RefreshCw size={13} />}
                复查本行
              </button>}
            </>}
          </div>
        </div>
        {row.table?.caption && <p>{row.table.caption}</p>}
        {edit && <p className="paper-edited">修改事实后，这一格需重新核实，涉及本行的差值将失效。仅改备注不影响证据。</p>}
        <dl className="paper-fields">
          {fields.map((field) => (
            <div key={field}>
              <dt>{report.columns[field]}</dt>
              <dd>
                {edit ? (
                  <input className="field-input" aria-label={report.columns[field]} maxLength={350}
                    value={draft[field] ?? row.cells[field].value}
                    onChange={(e) => setDraft({ ...draft, [field]: e.target.value })} />
                ) : <>
                  {showCell(row, field)}
                  <small>{origin[row.cells[field].origin]}</small>
                </>}
              </dd>
            </div>
          ))}
        </dl>
        {edit ? (
          <label className="paper-label">备注
            <textarea className="field-textarea" value={notes} maxLength={8000} rows={2} onChange={(e) => setNotes(e.target.value)} />
          </label>
        ) : row.notes && <p className="paper-note">{row.notes}</p>}
        {row.recheck === 'not_found' && <p className="paper-edited">本次没有再次定位到该实验，保留复查前的记录。</p>}
        {error && <div role="alert" className="paper-error">{error}</div>}
      </div>
    );
  };

  return (
    <div className="paper-report">
      <div className="paper-heading">
        <span className="paper-kicker"><BookOpen size={14} /> 论文实验对比</span>
        <span className="paper-soft">{report.sources.length} 篇论文 · {report.rows.length} 条实验记录</span>
      </div>
      <p className="paper-summary">{report.summary}</p>
      {report.changes?.conflicts && <p className="paper-edited">这是历史版本的复查结果。当前修订已保留，可在上方切换查看。</p>}
      <div className="paper-tools">
        <select className="field-select" aria-label="选择论文" value={paper}
          onChange={(e) => setPaper(e.target.value)} disabled={!!editing}>
          <option value="">全部论文</option>
          {report.sources.map((s) => <option key={s.source_version_id} value={s.source_version_id}>{s.label}</option>)}
        </select>
        <label className="paper-search"><Search size={14} />
          <input aria-label="筛选实验" placeholder="模型、条件或数值" value={filter}
            disabled={!!editing} onChange={(e) => setFilter(e.target.value)} />
        </label>
        {disputes.length > 0 && (
          <button type="button" className="btn btn-sm paper-edited" disabled={!!editing} onClick={() => {
            const next = disputes[(disputeIndex + 1) % disputes.length];
            setPairIds([next.left, next.right]);
            setFilter('');
            setPaper('');
          }}><AlertTriangle size={13} /> {disputes.length > 1 && disputeIndex >= 0 ? '下一处分歧' : '查看分歧'}
            <span className="mono">{disputeIndex >= 0 ? (disputeIndex + 1) + ' / ' : ''}{disputes.length}</span>
          </button>
        )}
      </div>

      <div className={'paper-comparison' + (pair && isDispute(pair) ? ' disputed' : '')}>
        <div className="paper-heading">
          <b><ArrowRightLeft size={13} /> {pair ? statusText[pair.status] : pairIds.length ? '再勾选一行完成对照' : '勾选两行核对实验条件'}</b>
          {pairIds.length > 0 && <button type="button" className="btn btn-sm" onClick={() => setPairIds([])}>
            <X size={12} /> 清空对照
          </button>}
        </div>
        {pair && <>
          <div className="paper-operands">
            {showOperand(pair.left)}
            {showOperand(pair.right)}
          </div>
          {pair.calculation && <p>
            {pair.scope === 'column' ? '同表同列的原值差' : '同口径的原值差'}　{pair.calculation.operands[1].value}
            {' − '}{pair.calculation.operands[0].value} = <strong>{pair.calculation.value} {pair.calculation.unit}</strong>
          </p>}
          {pair.status === 'discrepancy' && <p>同名方法的原表数值不同。条件尚未核齐，不能据此断定复现失败。</p>}
          {pair.different.length > 0 && <p>以下条件不同，不能直接比较　{pair.different.map((k) => report.columns[k]).join('、')}</p>}
          {pair.missing.length > 0 && <p>还需核对　{pair.missing.map((k) => report.columns[k]).join('、')}</p>}
          {pair.shared_only.length > 0 && <p>表中未单列{pair.shared_only.map((k) => report.columns[k]).join('、')}，计算仅限本列。</p>}
        </>}
      </div>
      <div className="paper-grid-wrap" tabIndex={0} aria-label="实验对比表">
        <table className="paper-grid">
          <thead><tr>
            <th>对照</th><th>论文 / 设置</th>
            {mainFields.map((field) => <th key={field}>{report.columns[field]}</th>)}
            <th>复核</th>
          </tr></thead>
          <tbody>
            {rows.map((row) => {
              const no = byId.get(row.id)?.number;
              const openRow = expanded === row.id;
              const toggle = () => setExpanded(openRow ? '' : row.id);
              return (
                <React.Fragment key={row.id}>
                  <tr id={'experiment-' + row.id} className={pairIds.includes(row.id) ? 'selected' : ''}>
                    <td>
                      <label className="paper-select-row">
                        <input type="checkbox" aria-label={'对照 ' + no} checked={pairIds.includes(row.id)}
                          disabled={row.cells.value.reason === 'source_blank'}
                          onChange={() => togglePair(row.id)} />
                        <span className="mono">{no}</span>
                      </label>
                    </td>
                    <td>
                      <button type="button" className="paper-expand" aria-expanded={openRow} onClick={toggle}
                        title={labels.get(row.source_version_id)} disabled={!!editing}>
                        {openRow ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                        <span>{labels.get(row.source_version_id)}</span>
                      </button>
                    </td>
                    {mainFields.map((f) => (
                      <td key={f} className={'paper-col-' + f}>
                        {showCell(row, f)}
                        {f === 'model' && row.cells.conditions?.value &&
                          <small className="paper-row-condition">{showCell(row, 'conditions')}</small>}
                        {f === 'value' && <small className="paper-inline-unit">{showCell(row, 'unit')}</small>}
                      </td>
                    ))}
                    <td>
                      <button type="button" className={'paper-state ' + (row.gaps.length ? 'pending' : '')}
                        onClick={toggle} disabled={!!editing} aria-label={no + ' 实验详情'}>
                        {row.gaps.length ? row.gaps.length + ' 项待核' : '有支持'}
                      </button>
                    </td>
                  </tr>
                  {openRow && <tr><td className="paper-expanded" colSpan={mainFields.length + 3}>{detail(row)}</td></tr>}
                </React.Fragment>
              );
            })}
          </tbody>
        </table>
        {rows.length === 0 && <p className="paper-empty">没有符合筛选条件的实验。</p>}
      </div>
      <small>点击数值查看原文。展开论文行查看全部字段、编辑备注或单独复查。破折号表示已读范围内缺少证据。</small>
      <details className="paper-details">
        <summary>阅读范围、缺项与停止原因</summary>
        {report.sources.map((s) => {
          const c = report.coverage[s.source_version_id];
          return (
            <div className="paper-reading" key={s.source_version_id}>
              <b>{s.label}</b>
              {c && <p>{c.page_count ? c.page_count + ' 页 · ' : ''}读取 {c.selected} 段 · {c.table_hits} 项表格候选 · {stopText[c.stop_reason] || c.stop_reason}</p>}
              {c?.reading_limits?.length ? <small>读取文字层。图中数值和公式识别结果尚未核查。</small> : null}
              <RetrievalDetails rounds={c?.search_rounds} />
              {c?.warnings.map((warning, n) => <p key={n}>{warning}</p>)}
            </div>
          );
        })}
        <ul>{report.rows.filter((r) => r.gaps.length > 0).map((row) => (
          <li key={row.id}>{byId.get(row.id)?.number} · {valueOf(row, 'model')} 缺少{row.gaps.map((k) => report.columns[k]).join('、')}</li>
        ))}</ul>
      </details>
      {report.external?.length || report.external_gaps?.length ? (
        <section className="paper-reading">
          <h3>独立扩展阅读</h3>
          <p>以下公开来源单独列出，不参与实验对比和差值计算。</p>
          {report.external?.map((s) => s.preview ? (
            <button key={s.source_version_id} type="button" className="btn btn-sm" title={s.url}
              onClick={() => onInspect(s.preview!, '公开扩展阅读')}>
              <FileSearch size={13} /> {s.label}{s.page ? ' · 第 ' + s.page + ' 页' : ''}{s.matched === false ? ' · 仅预览' : ''}
            </button>
          ) : <span key={s.source_version_id}>{s.label}</span>)}
          {report.external_gaps?.map((gap, i) => <p key={i}>{gap}</p>)}
        </section>
      ) : null}
    </div>
  );
};
