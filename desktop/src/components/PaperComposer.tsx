import React, { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowRight, BookOpen, Cloud, FileText, Library, Link2, Loader2, Search } from 'lucide-react';
import { ApiError, cedarApi, createRequestId } from '../lib/api';
import type { SourceVersionItem, VerificationRunSnapshot } from '../lib/types';

interface Props {
  partitionId: string;
  versions: SourceVersionItem[];
  writable: boolean;
  onSubmit: (run: VerificationRunSnapshot) => void;
  onGoToCorpus: () => void;
}

const split = (text: string) => [...new Set(text.split(/[,，、\n]+/).map((s) => s.trim()).filter(Boolean))];

export const PaperComposer: React.FC<Props> = ({
  partitionId, versions, writable, onSubmit, onGoToCorpus,
}) => {
  const [ids, setIds] = useState<string[]>([]);
  const [query, setQuery] = useState('');
  const [goal, setGoal] = useState('');
  const [metrics, setMetrics] = useState('');
  const [cloud, setCloud] = useState(false);
  const [external, setExternal] = useState(false);
  const [urls, setUrls] = useState('');
  const [terms, setTerms] = useState('');
  const [domains, setDomains] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [publicPapers, setPublicPapers] = useState<SourceVersionItem[]>([]);
  const [showLink, setShowLink] = useState(false);
  const [paperUrl, setPaperUrl] = useState('');
  const [adding, setAdding] = useState(false);
  const [linkError, setLinkError] = useState('');
  const [listError, setListError] = useState(false);
  const lifetime = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    // Reads the signed-in user's frozen versions from Cedar. Only Add contacts a publisher.
    cedarApi.publicPapers(partitionId, controller.signal).then((items) => {
      if (controller.signal.aborted) return;
      setPublicPapers((prev) => [...prev, ...items.filter((v) => !prev.some((p) => p.id === v.id))]);
    }).catch(() => {
      if (!controller.signal.aborted) setListError(true);
    });
    return () => controller.abort();
  }, [partitionId]);
  const ready = useMemo(() => [
    ...publicPapers, ...versions.filter((v) => v.kind === 'document'),
  ].filter((v) => v.read_on_demand || (v.active_build_id && ['ready', 'partial'].includes(v.status))), [versions, publicPapers]);
  const chosen = ready.filter((v) => ids.includes(v.id));
  const visible = ready.filter((v) => [v.original_name, v.label].some((s) => s.toLowerCase().includes(query.trim().toLowerCase())));
  const measures = split(metrics);
  const submitting = pending || adding || !writable;
  useEffect(() => {
    setIds((current) => current.filter((id) => ready.some((v) => v.id === id)));
  }, [ready]);

  async function addPaper() {
    const url = paperUrl.trim();
    const signal = lifetime.current?.signal;
    if (submitting || signal?.aborted || ids.length === 5 || !url) return;
    if (!/^https:\/\//i.test(url)) {
      setLinkError('请粘贴以 https:// 开头的公开论文链接。');
      return;
    }
    setAdding(true);
    setLinkError('');
    try {
      const item = await cedarApi.addPublicPaper(partitionId, url, signal);
      if (signal?.aborted) return;
      setPublicPapers((prev) => [item, ...prev.filter((v) => v.id !== item.id)]);
      setQuery('');
      setPaperUrl('');
      if (chosen.some((v) => v.sha256 === item.sha256)) {
        setLinkError('这份原文已在所选论文中。');
        return;
      }
      setIds((prev) => [...prev, item.id]);
      setError('');
    } catch (err) {
      if (!signal?.aborted) setLinkError(err instanceof ApiError ? err.message : '未能添加公开论文，请检查链接。');
    } finally {
      if (!signal?.aborted) setAdding(false);
    }
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (submitting || ids.length < 2 || !goal.trim()) return;
    if (measures.length > 6) {
      setError('最多指定 6 个指标。');
      return;
    }
    if (external && !urls.trim() && !(terms.trim() && domains.trim())) {
      setError('请填写公开链接，或同时指定公开搜索词和允许的域名。');
      return;
    }
    setPending(true);
    setError('');
    try {
      const created = await cedarApi.startVerificationRun(partitionId, {
        task_type: 'paper_comparison', client_request_id: createRequestId(),
        paper_source_version_ids: ids, goal: goal.trim(), metrics: measures, allow_cloud: cloud,
        web_policy: external ? {
          official_urls: urls.split(/\s+/).filter(Boolean), allow_search: !!terms.trim(),
          public_terms: split(terms), allowed_domains: split(domains),
        } : undefined,
      });
      onSubmit(created);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : '未能提交对比任务，请稍后重试。');
    } finally {
      setPending(false);
    }
  }
  return (
    <form className="paper-compose" onSubmit={submit}>
      <div className="paper-compose-intro">
        <span className="paper-kicker"><BookOpen size={15} /> 论文实验对比</span>
        <h2>哪些结果可以直接比较？</h2>
        <p>选择 2–5 篇论文。每个实验配置单独成行，点击数值可回看原表和物理页。</p>
      </div>

      <section className="paper-form-section">
        <div className="paper-heading">
          <h3>论文与版本 <span className="mono">{ids.length} / 5</span></h3>
          <div className="paper-actions">
            <button type="button" className="btn btn-sm" aria-expanded={showLink} disabled={!writable || adding}
              onClick={() => setShowLink((current) => !current)}>
              <Link2 size={14} /> 添加公开 PDF
            </button>
            <button type="button" className="btn btn-sm" onClick={onGoToCorpus}>
              <Library size={14} /> 去资料库
            </button>
          </div>
        </div>
        {showLink && (
          <div className="paper-link-box">
            <div className="paper-link-entry">
              <input className="field-input" aria-label="公开论文链接" autoFocus value={paperUrl} maxLength={2048}
                disabled={submitting || ids.length === 5} placeholder="粘贴 PDF 直链或 arXiv 论文链接"
                onChange={(e) => { setPaperUrl(e.target.value); setLinkError(''); }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.nativeEvent.isComposing) { e.preventDefault(); void addPaper(); }
                }} />
              <button className="btn btn-sm" type="button" disabled={submitting || !paperUrl.trim() || ids.length === 5}
                onClick={() => void addPaper()}>
                {adding ? <><Loader2 size={14} className="spin" /> 正在读取</> : '读取并选中'}
              </button>
            </div>
            <small>只访问指定站点，快照在本工作区仅自己可见。请勿粘贴含密钥或登录凭证的链接。</small>
            {linkError && <div role="alert" className="paper-error">{linkError}</div>}
          </div>
        )}
        {listError && <small role="status">暂时无法列出已读取的公开 PDF，仍可选择资料库文档。</small>}
        {ready.length === 0 ? (
          <div className="paper-empty">
            <FileText size={21} />
            <div>还没有可读论文。添加公开 PDF 链接，或在资料库上传带文字层的文件。</div>
          </div>
        ) : (
          <>
            {ready.length > 5 && (
              <label className="paper-search">
                <Search size={14} />
                <input placeholder="按标题、文件名或版本筛选" aria-label="筛选论文" value={query}
                  onChange={(e) => setQuery(e.target.value)} />
              </label>
            )}
            <div className="paper-options">
              {visible.map((v) => {
                const pos = ids.indexOf(v.id);
                const pages = v.coverage.page_count;
                const duplicate = pos < 0 && chosen.some((p) => p.sha256 === v.sha256);
                return (
                  <label key={v.id} className={pos >= 0 ? 'chosen' : ''} title={duplicate ? '内容与已选论文相同' : v.final_url || v.original_name}>
                    <input type="checkbox" checked={pos >= 0} disabled={submitting || duplicate || (pos < 0 && ids.length === 5)}
                      onChange={() => setIds(pos >= 0 ? ids.filter((id) => id !== v.id) : [...ids, v.id])} />
                    <span className="paper-title" title={v.original_name}>{v.label || v.original_name}</span>
                    <span className="paper-file-meta">{duplicate ? '已选同文 · ' : v.kind === 'web' ? '公开 · ' : ''}{v.read_on_demand ? '首次读取时解析 · ' : v.status === 'partial' ? '部分可读 · ' : ''}
                      {typeof pages === 'number' ? pages + ' 页' : v.original_name.split('.').pop()?.toUpperCase()}
                    </span>
                    <span className="mono" title={v.sha256}>{v.sha256.slice(0, 8)}</span>
                  </label>
                );
              })}
              {!visible.length && <p>没有匹配的版本。</p>}
            </div>
            {ready.length < 2 && <small>还需一份可读来源。</small>}
          </>
        )}
      </section>

      <section className="paper-form-section">
        <label className="paper-label">
          <span>对比目标</span>
          <textarea className="field-textarea" required rows={2} maxLength={4000} value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder="例如，比较各篇论文在 MS MARCO 上的重排实验，区分 Dev 和 Eval，检查转引分歧。" />
        </label>
        <label className="paper-label">
          <span>关注指标 <small>选填，逗号分隔</small></span>
          <input className="field-input" value={metrics} onChange={(e) => setMetrics(e.target.value)}
            placeholder="MRR@10，Recall@100，nDCG@10" />
        </label>
        <details className="paper-details">
          <summary>查看对比字段</summary>
          <p>模型、数据集、语种、划分、评测任务、候选规模、基线、指标、K、结果、单位、方向和其他条件。缺项会保留，条件不同的结果不排名。</p>
        </details>
      </section>
      <section className="paper-consent">
        <label>
          <input type="checkbox" checked={cloud} onChange={(e) => setCloud(e.target.checked)} />
          <Cloud size={15} /> 允许 DeepSeek 补查缺项
        </label>
        <small>默认仅在本机读表。启用后会将目标、已选论文的相关原文和已读字段发送给模型。</small>
        <label>
          <input type="checkbox" checked={external} onChange={(e) => setExternal(e.target.checked)} />
          单列公开扩展阅读
        </label>
        {external && (
          <div className="paper-extra-fields">
            <small>只发送下方公开搜索词，最多搜索 3 次、打开 6 个链接。补充来源单列，不参与原论文的数值计算。</small>
            <textarea className="field-textarea" aria-label="公开原文链接" placeholder="公开原文链接，每行一个"
              value={urls} onChange={(e) => setUrls(e.target.value)} />
            <input className="field-input" aria-label="公开搜索词" placeholder="公开搜索词，勿包含私有内容" value={terms} onChange={(e) => setTerms(e.target.value)} />
            <input className="field-input" aria-label="允许的域名" placeholder="允许的域名，例如 arxiv.org" value={domains} onChange={(e) => setDomains(e.target.value)} />
          </div>
        )}
      </section>
      {error && <div className="paper-error" role="alert">{error}</div>}
      <footer className="paper-form-actions">
        <small>{ids.length < 2 ? '请选择至少两篇论文' : !goal.trim() ? '填写对比目标后即可开始' : '任务可在后台继续'}</small>
        <button type="submit" className="btn btn-primary" disabled={submitting || ids.length < 2 || !goal.trim()}>
          {pending ? <Loader2 className="spin" size={14} /> : <ArrowRight size={15} />} 开始对比
        </button>
      </footer>
    </form>
  );
};
