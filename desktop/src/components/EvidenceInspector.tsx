import React, { useEffect, useRef, useState } from 'react';
import {
  BookOpen,
  ExternalLink,
  FileCheck2,
  FileText,
  Globe,
  Hash,
  Loader2,
  X,
} from 'lucide-react';
import { ApiError, cedarApi } from '../lib/api';
import type {
  DocumentContentResponse,
  EvidenceDetailResponse,
  EvidenceSpanItem,
  InspectorTarget,
  SourcePreviewResponse,
} from '../lib/types';

interface EvidenceInspectorProps {
  target: InspectorTarget | null;
  title: string;
  emptyHint: string;
  onClose: () => void;
}

function renderHighlightedText(text: string, excerpt?: string | null, range?: {start?: number; end?: number}): React.ReactNode {
  if (typeof range?.start === 'number' && typeof range.end === 'number') {
    // The backend indexes Unicode code points, including supplementary characters.
    const points = Array.from(text);
    if (range.start < 0 || range.end > points.length || range.end <= range.start) return text;
    const slice = points.slice(range.start, range.end).join('');
    if (excerpt && slice !== excerpt) return text;
    return <>{points.slice(0, range.start).join('')}<mark className="archival-mark">{slice}</mark>
      {points.slice(range.end).join('')}</>;
  }
  if (!excerpt || excerpt.trim().length < 1) {
    return text;
  }
  const needle = excerpt.trim();
  const idx = text.indexOf(needle);
  if (idx === -1) {
    return text;
  }
  return (
    <>
      {text.slice(0, idx)}
      <mark className="archival-mark">{text.slice(idx, idx + needle.length)}</mark>
      {text.slice(idx + needle.length)}
    </>
  );
}

function formatLocator(locator?: Record<string, unknown> | null): string {
  if (!locator) return '';
  const parts: string[] = [];
  if (locator.page !== undefined && locator.page !== null) {
    parts.push(`P.${String(locator.page)}`);
  }
  if (locator.section) {
    parts.push(String(locator.section));
  }
  if (locator.table_id) parts.push('表 ' + locator.table_id);
  if (locator.line_start !== undefined) {
    parts.push(`L${String(locator.line_start)}`);
  }
  return parts.join(' · ');
}

export const EvidenceInspector: React.FC<EvidenceInspectorProps> = ({
  target,
  title,
  emptyHint,
  onClose,
}) => {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [evidenceDetail, setEvidenceDetail] = useState<EvidenceDetailResponse | null>(null);
  const [preview, setPreview] = useState<SourcePreviewResponse | null>(null);
  const [docContent, setDocContent] = useState<DocumentContentResponse | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);

  const highlightedRef = useRef<HTMLDivElement | null>(null);

  const activeHighlightSpanId =
    target?.kind === 'verification-evidence'
      ? target.evidence.span_id
      : target?.kind === 'citation'
        ? target.citation.span_id || evidenceDetail?.id || docContent?.span_id || undefined
        : target?.kind === 'source-version'
          ? target.highlightSpanId
          : undefined;

  const activeQuote =
    target?.kind === 'verification-evidence'
      ? target.evidence.excerpt
      : target?.kind === 'citation'
        ? target.citation.quote
        : target?.kind === 'source-version'
          ? target.highlightExcerpt
          : undefined;

  useEffect(() => {
    if (!target) {
      setEvidenceDetail(null);
      setPreview(null);
      setDocContent(null);
      setError(null);
      return;
    }

    let cancelled = false;
    setLoading(true);
    setError(null);
    setEvidenceDetail(null);
    setPreview(null);
    setDocContent(null);

    const load = async () => {
      try {
        if (target.kind === 'verification-evidence') {
          const ev = await cedarApi.getEvidenceSpan(target.partitionId, target.evidence.span_id);
          if (cancelled) return;
          if (ev.source_version_id !== target.evidence.source_version_id ||
            (target.evidence.parse_build_id && ev.parse_build_id !== target.evidence.parse_build_id)) {
            throw new Error('Evidence version mismatch');
          }
          setEvidenceDetail(ev);
          const startOffset = Math.max(0, ev.ordinal - 8);
          const pv = await cedarApi.previewSourceVersion(
            target.partitionId,
            ev.source_version_id,
            startOffset,
            40,
            ev.parse_build_id,
          );
          if (!cancelled) setPreview(pv);
        } else if (target.kind === 'citation') {
          const cit = target.citation;
          if (cit.span_id) {
            const ev = await cedarApi.getEvidenceSpan(target.partitionId, cit.span_id);
            if (cancelled) return;
            if ((cit.source_version_id && ev.source_version_id !== cit.source_version_id)
              || (cit.parse_build_id && ev.parse_build_id !== cit.parse_build_id)) throw new Error('Evidence version mismatch');
            setEvidenceDetail(ev);
            const startOffset = Math.max(0, ev.ordinal - 6);
            const pv = await cedarApi.previewSourceVersion(
              target.partitionId,
              ev.source_version_id,
              startOffset,
              48,
              ev.parse_build_id,
            );
            if (!cancelled) setPreview(pv);
          } else if (cit.document_id) {
            const dc = await cedarApi.getDocumentContent(
              target.partitionId,
              cit.document_id,
              cit.chunk_id,
            );
            if (cancelled) return;
            setDocContent(dc);
            if (dc.source_version_id) {
              try {
                const pv = await cedarApi.previewSourceVersion(
                  target.partitionId,
                  dc.source_version_id,
                  0,
                  40,
                );
                if (!cancelled) setPreview(pv);
              } catch {
                // Document may not have frozen spans yet
              }
            }
          }
        } else if (target.kind === 'source-version') {
          const pv = await cedarApi.previewSourceVersion(
            target.partitionId,
            target.version.id,
            0,
            60,
          );
          if (!cancelled) setPreview(pv);
        } else if (target.kind === 'document') {
          const dc = await cedarApi.getDocumentContent(target.partitionId, target.document.id);
          if (!cancelled) setDocContent(dc);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof ApiError ? err.message : '无法读取来源原文详情。');
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    void load();
    return () => {
      cancelled = true;
    };
  }, [target]);

  useEffect(() => {
    if (!loading && highlightedRef.current) {
      const focus = highlightedRef.current.querySelector('mark') || highlightedRef.current;
      focus.scrollIntoView({ block: 'center' });
    }
  }, [loading, preview, activeHighlightSpanId]);

  const handleLoadMoreSpans = async () => {
    if (!target || !preview || preview.next_offset === null) return;
    setLoadingMore(true);
    try {
      const more = await cedarApi.previewSourceVersion(
        target.partitionId,
        preview.source.id,
        preview.next_offset,
        60,
        preview.parse_build_id,
      );
      setPreview((prev) =>
        prev && prev.source.id === preview.source.id && prev.parse_build_id === preview.parse_build_id
          ? {
              ...more,
              spans: [...prev.spans, ...more.spans],
            }
          : prev,
      );
    } catch {
      // ignore
    } finally {
      setLoadingMore(false);
    }
  };

  if (!target) {
    return (
      <aside className="cedar-inspector" aria-label={title}>
        <div className="inspector-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: 7, fontWeight: 600 }}>
            <BookOpen size={15} style={{ color: 'var(--accent-primary)' }} />
            <span>{title}</span>
          </div>
          <button type="button" className="icon-btn" onClick={onClose} title="收起面板">
            <X size={15} />
          </button>
        </div>
        <div
          className="inspector-body"
          style={{ alignItems: 'center', justifyContent: 'center', textAlign: 'center' }}
        >
          <FileCheck2 size={32} style={{ color: 'var(--text-muted)', opacity: 0.6 }} />
          <div style={{ fontSize: 12.5, color: 'var(--text-muted)', maxWidth: 260 }}>
            {emptyHint}
          </div>
        </div>
      </aside>
    );
  }

  const resolvedSource = preview?.source || evidenceDetail?.source || null;
  const highlightedSpan = target.kind === 'source-version'
    ? preview?.spans.find((span) => span.id === activeHighlightSpanId)
    : undefined;
  const locator = evidenceDetail?.locator ?? highlightedSpan?.locator;
  const isPdf = resolvedSource?.mime_type === 'application/pdf' || locator?.kind === 'pdf';
  const confirmedChunkPage =
    target.kind === 'citation' && target.citation.chunk_id && target.citation.quote &&
    docContent?.span_id && docContent.content.includes(target.citation.quote)
      ? docContent.page
      : null;
  const page = locator?.page ?? confirmedChunkPage;
  const pdfPage = isPdf && typeof page === 'number' && Number.isSafeInteger(page) && page > 0
    ? page
    : null;
  const originalUrl = preview?.original_url
    ? `${preview.original_url}${pdfPage === null ? '' : `#page=${pdfPage}`}`
    : null;
  const originalLabel = isPdf
    ? (pdfPage === null ? '查看 PDF' : `查看 PDF 第 ${pdfPage} 页`)
    : `打开冻结原件 (${resolvedSource?.original_name || '原文件'})`;

  return (
    <aside className="cedar-inspector" aria-label={title}>
      <div className="inspector-header">
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 7,
            minWidth: 0,
            fontWeight: 600,
          }}
        >
          <BookOpen size={15} style={{ color: 'var(--accent-primary)', flexShrink: 0 }} />
          <span
            style={{
              whiteSpace: 'nowrap',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
            }}
          >
            {title}
          </span>
        </div>
        <button type="button" className="icon-btn" onClick={onClose} title="关闭证据面板">
          <X size={15} />
        </button>
      </div>

      <div className="inspector-body">
        {/* Header Metadata Card */}
        <div className="surface-card" style={{ padding: '11px 13px' }}>
          <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 6 }}>
            {target.kind === 'verification-evidence' && (
              <span className={`role-tag ${target.evidence.role}`}>
                {target.evidence.role === 'old'
                  ? 'OLD 旧版'
                  : target.evidence.role === 'new'
                    ? 'NEW 新版'
                    : target.evidence.role === 'paper' ? '论文原表'
                    : target.evidence.role === 'external' ? '扩展阅读'
                    : target.evidence.role === 'excerpt' ? '核查摘录' : 'OFFICIAL 官网'}
              </span>
            )}
            {target.kind === 'citation' && (
              <>
                <span className="badge badge-supported mono">{target.citation.source_id}</span>
                <span
                  className={`role-tag ${target.citation.source_type === 'web' ? 'web' : 'new'}`}
                >
                  {target.citation.source_type === 'web' ? 'WEB 网页' : 'DOC 文档'}
                </span>
              </>
            )}
            {resolvedSource && (
              <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                <Hash size={10} style={{ display: 'inline', verticalAlign: 'middle' }} />
                {resolvedSource.sha256.slice(0, 12)}
              </span>
            )}
          </div>

          <div style={{ marginTop: 6, fontWeight: 600, fontSize: 13.2 }}>
            {resolvedSource?.label ||
              (target.kind === 'citation'
                ? target.citation.title
                : target.kind === 'document'
                  ? target.document.original_name
                  : '冻结证据片段')}
          </div>

          {target.kind === 'verification-evidence' && target.rowChange && (
            <div style={{ marginTop: 4, fontSize: 11.8, color: 'var(--text-secondary)' }}>
              对应结论：{target.rowChange}
            </div>
          )}

          {/* Action Links: Original File or External URL */}
          <div style={{ marginTop: 9, display: 'flex', flexWrap: 'wrap', gap: 6 }}>
            {originalUrl && (
              <a
                href={originalUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn-sm"
                style={{ textDecoration: 'none' }}
              >
                <FileText size={12} />
                <span>{originalLabel}</span>
                <ExternalLink size={11} />
              </a>
            )}
            {target.kind === 'citation' && target.citation.url && (
              <a
                href={target.citation.url}
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn-sm"
                style={{ textDecoration: 'none' }}
              >
                <Globe size={12} />
                <span>访问原始网页链接</span>
                <ExternalLink size={11} />
              </a>
            )}
            {resolvedSource?.final_url && (
              <a
                href={resolvedSource.final_url}
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn-sm"
                style={{ textDecoration: 'none' }}
              >
                <Globe size={12} />
                <span>打开官网源地址</span>
                <ExternalLink size={11} />
              </a>
            )}
          </div>
        </div>

        {/* Cited Verbatim Excerpt */}
        {activeQuote && !error && !loading && (
          <div>
            <div
              style={{
                fontSize: 11,
                fontWeight: 600,
                color: 'var(--text-muted)',
                marginBottom: 5,
                textTransform: 'uppercase',
                letterSpacing: '0.04em',
              }}
            >
              逐字核对摘录 (Verbatim Quote)
            </div>
            <div className="excerpt-quote-box">{activeQuote}</div>
          </div>
        )}

        {loading && (
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              padding: '16px 4px',
              color: 'var(--text-muted)',
              fontSize: 12.5,
            }}
          >
            <Loader2 size={15} className="spin" />
            <span>正在定位冻结原文与上下文段落…</span>
          </div>
        )}

        {error && (
          <div
            style={{
              padding: '10px 12px',
              borderRadius: 'var(--radius-sm)',
              background: 'var(--status-conflict-bg)',
              border: '1px solid var(--status-conflict-border)',
              color: 'var(--status-conflict)',
              fontSize: 12.5,
            }}
          >
            {error}
          </div>
        )}

        {/* Fallback Indexed Chunk Content (when no frozen span preview) */}
        {!loading && docContent && !preview && (
          <div>
            <div
              style={{
                fontSize: 11,
                fontWeight: 600,
                color: 'var(--text-muted)',
                marginBottom: 5,
              }}
            >
              文档切片正文 {docContent.page ? `· 第 ${docContent.page} 页` : ''}
            </div>
            <div className="span-item highlighted" style={{ whiteSpace: 'pre-wrap' }}>
              {renderHighlightedText(docContent.content, activeQuote)}
            </div>
          </div>
        )}

        {/* Frozen Source Spans Context Stream */}
        {!loading && preview && preview.spans.length > 0 && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                fontSize: 11,
                fontWeight: 600,
                color: 'var(--text-muted)',
              }}
            >
              <span>冻结版本段落上下文 ({preview.spans.length} 段)</span>
              {resolvedSource?.published_at && (
                <span className="mono">发布于 {resolvedSource.published_at}</span>
              )}
            </div>

            {preview.spans.map((span: EvidenceSpanItem) => {
              const anchor = target.kind === 'citation'
                ? target.citation.anchors?.find((x) => x.span_id === span.id)
                : undefined;
              const primary = span.id === activeHighlightSpanId;
              const isTarget = primary || !!anchor;
              const loc = formatLocator(span.locator) || span.section || '';
              return (
                <div
                  key={span.id}
                  ref={primary ? highlightedRef : undefined}
                  className={`span-item ${isTarget ? 'highlighted' : ''}`}
                >
                  <div
                    className="mono"
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 8,
                      fontSize: 10.5,
                      color: isTarget ? 'var(--accent-primary)' : 'var(--text-muted)',
                      marginBottom: 4,
                    }}
                  >
                    <span>
                      §{span.ordinal + 1} {loc ? `· ${loc}` : ''}
                    </span>
                    {isTarget && <span style={{ fontWeight: 600 }}>● 当前引用定位</span>}
                  </div>
                  <div style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
                    {anchor ? renderHighlightedText(span.text, undefined, anchor)
                      : isTarget ? renderHighlightedText(span.text, activeQuote,
                        target.kind === 'verification-evidence' ? target.evidence : undefined)
                      : span.text}
                  </div>
                </div>
              );
            })}

            {preview.next_offset !== null && (
              <button
                type="button"
                className="btn btn-sm"
                onClick={handleLoadMoreSpans}
                disabled={loadingMore}
              >
                {loadingMore ? <Loader2 size={12} className="spin" /> : null}
                <span>继续加载后续原文段落</span>
              </button>
            )}
          </div>
        )}
      </div>
    </aside>
  );
};
