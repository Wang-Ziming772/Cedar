import React from 'react';
import type { EvidencePath, RankReceipt } from '../lib/types';

const branch: Record<string, string> = {
  ok: '正常', literal: '冻结原文查找', empty: '未命中', degraded: '部分降级', structure: '原文定位', adjacent: '相邻段落补读',
  restored: '复用原证据，已重新核对来源',
  partial: '部分可用', incompatible: '索引模型不匹配',
  unreadable: '资料不可读', unavailable: '不可用', skipped: '跳过', disabled: '未启用',
};
const dropped: Record<string, string> = {
  grade: '评分未保留', not_graded: '未进入评分', context_budget: '上下文预算',
  not_generated: '未进入生成', candidate_limit: '候选上限', duplicate: '重复段落',
  rank_limit: '精排数量上限', quota: '来源配额', rerank: '精排未保留', redundant: '信息重复',
};


interface Props {
  rounds?: EvidencePath['rounds'];
  path?: EvidencePath;
  title?: string;
}

function passageLabel(row: RankReceipt): string {
  if (typeof row.ordinal !== 'number') return row.id.slice(0, 6);
  return (row.page ? 'p. ' + row.page + ' · ' : '') + String(row.ordinal + 1);
}

/** Share the same vocabulary across chat, paper comparisons and two-version reviews. */
export const RetrievalDetails: React.FC<Props> = React.memo(function RetrievalDetails({
  rounds = [], path, title = '补查明细',
}) {
  // Reports can contain dozens of searches. Do not build every history table at rest.
  const [open, setOpen] = React.useState(false);
  if (!path && !rounds.length) return null;
  const summary = path
    ? '检索与引用明细 · 本地 ' + rounds.length + ' 轮 · 生成 ' + (path.generation_ms ?? 0) + ' ms'
    : title + ' · ' + rounds.length + ' 轮';
  const headings = ['段落', '向量', 'FTS5', '融合', '精排', '入选'];
  if (path) headings.push('评分', '去向');
  return (
    <details className="audit-path" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>{summary}</summary>
      {open && <>
        {typeof path?.first_answer_ms === 'number' && <p>首段输出 {path.first_answer_ms} ms
          {typeof path.first_delta_ms === 'number' && ' · 首个增量 ' + path.first_delta_ms + ' ms'}
        </p>}
        {path?.grade_fallback && <p>证据评分失败，已沿用上次成功的排序。</p>}
        {rounds.map((round, i) => (
          <section key={i}>
            <p>{i + 1}. {branch[round.status] || round.status}
              {round.status !== 'literal' && ' · ' + round.candidates + ' 个候选，保留 ' + round.selected + ' 个'}
              {typeof round.literal_added === 'number' && ' · 原文补充 ' + round.literal_added + ' 段'}
              {typeof round.search_ms === 'number' && ' · 召回 ' + round.search_ms + ' ms'}
              {typeof round.rerank_ms === 'number' && ' · 精排 ' + round.rerank_ms + ' ms'}
            </p>
            {round.dense && <small>向量 {branch[round.dense] || round.dense} · FTS5 {branch[round.sparse || ''] || round.sparse}
              {' · 精排 '}{branch[round.rerank || ''] || round.rerank}
              {round.rerank === 'unavailable' && '，按融合顺序保留'}
            </small>}
            {round.rows.length > 0 && <div className="audit-table-scroll">
              <table aria-label={summary + ' · 第 ' + (i + 1) + ' 轮排名'}>
                <thead><tr>{headings.map((name) => <th scope="col" key={name}>{name}</th>)}</tr></thead>
                <tbody>
                  {round.rows.map((r, j) => <tr key={r.id + j}>
                    <td className="mono">{passageLabel(r)}</td>
                    {[r.dense_rank, r.sparse_rank, r.rrf_rank, r.rerank_rank, r.selected_rank]
                      .map((rank, index) => <td key={index}>{rank ?? '—'}</td>)}
                    {path && <>
                      <td>{r.grade_rank ?? '—'}</td>
                      <td>{r.context ? r.context + (r.cited ? ' · 已引用' : ' · 未引用')
                        : r.dropped ? dropped[r.dropped] || r.dropped : '—'}</td>
                    </>}
                  </tr>)}
                </tbody>
              </table>
            </div>}
            {round.truncated && <small>仅展示入围的 {round.rows.length} 个候选。</small>}
          </section>
        ))}
      </>}
    </details>
  );
});
