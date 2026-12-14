import React from 'react';
import { ChevronDown, FileSearch } from 'lucide-react';
import type { EvidencePath, FactCheck, InspectorTarget } from '../lib/types';
import { RetrievalDetails } from './RetrievalDetails';
import type { CitationItem } from './MarkdownView';

interface Props {
  partitionId: string;
  citations?: CitationItem[] | null;
  path?: EvidencePath | null;
  checks?: FactCheck[];
  onInspect: (target: InspectorTarget) => void;
}

const status = { supported: '有支持', conflict: '与原文冲突', insufficient: '证据不足', unchecked: '未核查' };
const origin = { quotation: '原文', calculation: '计算', inference: '推断', paraphrase: '转述' };
const method = { rule: '规则核对', model: '模型复核', partial: '复核未完成' };
const evidenceFields: Record<string, string> = {
  model: '模型', value: '数值', metric: '指标', k: 'K 值', split: '划分',
  dataset: '数据集', conditions: '条件', unit: '单位',
};
const reasons: Record<string, string> = {
  page_locator: '页码与引用位置一致', different_page: '页码与引用位置不符',
  different_table: '表号与引用位置不符', unconfirmed_table: '未确认对应表号',
  unconfirmed_unit: '原表未标明这一单位',
  different_objects: '实验对象不同', different_versions: '版本不同', different_datasets: '数据集不同',
  different_metrics: '指标或 K 值不同', different_splits: '样本划分不同', different_field: '字段含义不同',
  different_conditions: '训练或实验条件不同',
  source_blank: '原表该格未报告分值',
  direction: '变化方向相反', polarity: '肯定与否定相反', unit: '单位不符', value: '数值不符',
  effective_date: '计划和当前生效状态不一致', overgeneralized: '结论超出证据范围',
  conflicting_evidence: '引文给出的结果不同', missing_value: '未定位到数值', scope_missing: '缺少对应条件',
  review_limit: '达到本次核查上限', qualified: '已保留不确定性', ambiguous_row: '无法唯一定位表行',
  review_inconclusive: '补查后仍缺证', quantity: '数值与单位一致', verbatim: '摘录逐字匹配',
  table_cell: '已核对原表行列与数值', read_scope: '已将结论限定到已读范围',
  uncited_quantity: '数值缺少直接引用', semantic_review: '结合原文核查语义',
  joint_review: '仍需多处证据共同支持', uncertain_scope: '无法确认对应条件',
};
export const ChatEvidence: React.FC<Props> = React.memo(function ChatEvidence({
  partitionId, citations, path, checks = [], onInspect,
}) {
  const files = new Map<string, CitationItem>();
  for (const cite of citations ?? []) {
    const info = cite.reading_coverage;
    if (info?.page_count || info?.issues?.length || info?.reading_limits?.length) {
      files.set(cite.source_version_id || cite.document_id || cite.title, cite);
    }
  }
  if (!(checks.length || path || files.size)) return null;
  const changed = checks.filter((c) => c.withdrawn).length;
  const verified = checks.filter((c) => c.status === 'supported').length;
  const unchecked = checks.filter((c) => c.status === 'unchecked').length;
  const uncertain = checks.filter((c) => c.status === 'insufficient' && !c.withdrawn).length;
  return (
    <details className="chat-audit">
      <summary>
        <FileSearch size={14} />
        <span>查看证据</span>
        {checks.length > 0 && <span>关键陈述 {verified}/{checks.length} 有支持</span>}
        {changed > 0 && <strong>撤回 {changed} 项</strong>}
        {path?.partial && <strong>部分问题仍缺证据</strong>}
        {path?.rounds.some((r) => r.status === 'degraded') && <strong>检索降级</strong>}
        {path?.files && path.files.included < path.files.requested &&
          <strong>回答覆盖 {path.files.included}/{path.files.requested} 份文件</strong>}
        <ChevronDown size={13} />
      </summary>
      {(unchecked > 0 || uncertain > 0) && (
        <p className="audit-coverage">
          {uncertain > 0 && <span>{uncertain} 项证据不足。 </span>}
          {unchecked > 0 && <span>{unchecked} 项尚未核查。 </span>}
          未确认的陈述请对照原文判断。
        </p>
      )}
      {path?.partial && <p className="audit-coverage">已补查所选资料，仍有问题缺少直接依据。请逐项核对下方引文。</p>}
      {path?.files && <p className="audit-coverage">指定 {path.files.requested} 份文件
        {' · '}召回 {path.files.retrieved} 份 · 送入回答 {path.files.included} 份 · 直接引用 {path.files.cited} 份
      </p>}
      {checks.map((check, index) => (
        <div className="fact-review" key={index}>
          <div>
            <b className={'fact-' + check.status}>{status[check.status]}{check.withdrawn ? ' · 已撤回' : ''}</b>
            <small>{[check.origin && origin[check.origin], method[check.method], reasons[check.reason],
              check.expanded && '扩读邻段'].filter(Boolean).join(' · ')}</small>
          </div>
          <p>{check.claim}</p>
          {check.references.map((ref, n) => (
            <button type="button" className="fact-reference" key={n} onClick={() => {
              if (ref.span_id && ref.source_version_id && ref.offset_base === 'span') {
                onInspect({ kind: 'verification-evidence', partitionId, rowChange: check.claim,
                  evidence: {
                    span_id: ref.span_id, source_version_id: ref.source_version_id, role: 'excerpt',
                    excerpt: ref.quote, start: ref.start, end: ref.end, parse_build_id: ref.parse_build_id ?? undefined,
                  } });
              } else {
                onInspect({ kind: 'citation', partitionId, citation: ref });
              }
            }}>
              <span>{ref.source_id.startsWith('near:') ? '邻段' : ref.source_id}
                {ref.page ? ' · p. ' + ref.page : ''}
                {ref.field && evidenceFields[ref.field] ? ' · ' + evidenceFields[ref.field] : ''}</span>
              <span>{ref.quote}</span>
            </button>
          ))}
        </div>
      ))}
      {Array.from(files.values()).map((file) => {
        const info = file.reading_coverage!;
        return <p key={file.source_version_id || file.title} className="audit-coverage">
          <b>{file.title}</b> {info.page_count ? info.page_count + ' 页' : ''}
          {info.missing_pages?.length ? ' · 未读页 ' + info.missing_pages.join('、') : ''}
          {info.issues?.includes('INDEX_TEXT_ONLY')
            ? ' · 仅有索引摘录，未能核对原件位置'
            : info.selection_truncated || info.issues?.length ? ' · 仅读取部分内容' : ''}
          {info.reading_limits?.length ? ' · 仅读取文字层，图中数值与公式尚未核查' : ''}
        </p>;
      })}
      {path && <RetrievalDetails path={path} rounds={path.rounds} />}
    </details>
  );
});
