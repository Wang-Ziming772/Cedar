import React, { useMemo, useState } from 'react';
import { Check, Copy, ExternalLink } from 'lucide-react';
import katex from 'katex';
import 'katex/dist/katex.min.css';
import type { Token } from 'markdown-it';
import { chatMarkdown } from '../lib/chatMarkdown';

export interface CitationItem {
  source_id: string;
  source_type: 'document' | 'web';
  title: string;
  document_id?: string | null;
  page?: number | null;
  chunk_id?: string | null;
  section?: string | null;
  evidence_id?: string | null;
  span_id?: string | null;
  source_version_id?: string | null;
  parse_build_id?: string | null;
  anchors?: Array<{ span_id: string; start: number; end: number; page?: number | null }>;
  reading_coverage?: {
    page_count?: number;
    missing_pages?: number[];
    issues?: string[];
    reading_limits?: string[];
    selection_truncated?: boolean;
  };
  url?: string | null;
  published_at?: string | null;
  accessed_at?: string | null;
  quote: string;
}

interface MarkdownViewProps {
  content: string;
  citations?: CitationItem[] | null;
  onSelectCitation?: (citation: CitationItem) => void;
}

function isSafeExternalUrl(raw: string): boolean {
  try {
    const parsed = new URL(raw, window.location.origin);
    return (
      parsed.protocol === 'http:' ||
      parsed.protocol === 'https:' ||
      parsed.protocol === 'mailto:'
    );
  } catch {
    return false;
  }
}

function normalizeCitationLookup(citations?: CitationItem[] | null): Map<string, CitationItem> {
  const map = new Map<string, CitationItem>();
  if (!citations) return map;
  for (const item of citations) {
    if (!item?.source_id) continue;
    const id = item.source_id.trim();
    map.set(id.toUpperCase(), item);
    if (/^\d+$/.test(id)) {
      map.set(`S${id}`, item);
    }
  }
  return map;
}

const CodeBlockCard: React.FC<{ language: string; code: string }> = ({ language, code }) => {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    } catch {
      // Clipboard fallback ignored
    }
  };

  return (
    <div className="code-card">
      <div className="code-card-header">
        <span>{language || 'text'}</span>
        <button type="button" className="btn btn-ghost btn-sm" onClick={handleCopy}>
          {copied ? <Check size={12} /> : <Copy size={12} />}
          <span>{copied ? '已复制' : '复制'}</span>
        </button>
      </div>
      <pre>
        <code>{code}</code>
      </pre>
    </div>
  );
};

function renderCitationTokens(
  rawGroup: string,
  lookup: Map<string, CitationItem>,
  onSelectCitation: ((citation: CitationItem) => void) | undefined,
  keyPrefix: string,
): React.ReactNode[] | null {
  const parts = rawGroup
    .split(/[,，;；\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (parts.length === 0) return null;

  const matched: Array<{ token: string; item: CitationItem }> = [];
  for (const p of parts) {
    const clean = p.replace(/^#/, '').toUpperCase();
    const candidate = lookup.get(clean) || (/^\d+$/.test(clean) ? lookup.get(`S${clean}`) : undefined);
    if (!candidate) {
      return null;
    }
    matched.push({ token: candidate.source_id, item: candidate });
  }

  return matched.map(({ token, item }, idx) => (
    <button
      key={`${keyPrefix}-cit-${idx}-${token}`}
      type="button"
      className="citation-pill"
      title={`${item.source_id} · ${item.title}${item.page ? ` (P.${item.page})` : ''}\n${item.quote.slice(0, 140)}`}
      onClick={() => onSelectCitation?.(item)}
    >
      {token}
    </button>
  ));
}

const Formula = React.memo(function Formula({ tex, display }: { tex: string; display: boolean }) {
  try {
    const html = katex.renderToString(tex, {
      displayMode: display,
      trust: false,
      strict: 'ignore',
      maxSize: 50,
      // Model output sometimes uses Markdown's escaped asterisk inside TeX.
      // Give each formula its own macros so definitions cannot leak to the next one.
      macros: { '\\*': '*' },
    });
    return <span className={display ? 'math-display' : undefined} dangerouslySetInnerHTML={{ __html: html }} />;
  } catch {
    return <span className={display ? 'math-display math-source' : 'math-source'}>{tex}</span>;
  }
});

interface RenderContext {
  lookup: Map<string, CitationItem>;
  onSelectCitation?: (citation: CitationItem) => void;
}

const citationMarker = /\[(S\d+(?:\s*[,，;；]\s*S?\d+)*)\]|【(S\d+(?:\s*[,，;；]\s*S?\d+)*)】/gi;

function renderText(text: string, context: RenderContext, key: string): React.ReactNode {
  if (!context.lookup.size) return text;
  const parts: React.ReactNode[] = [];
  let start = 0;
  for (const match of text.matchAll(citationMarker)) {
    const index = match.index!;
    const pills = renderCitationTokens(match[1] || match[2], context.lookup, context.onSelectCitation, `${key}-${index}`);
    if (!pills) continue;
    parts.push(text.slice(start, index), ...pills);
    start = index + match[0].length;
  }
  return start ? [...parts, text.slice(start)] : text;
}

interface TokenGroup {
  token: Token;
  key: string;
  children: React.ReactNode[];
}

const noCitations: RenderContext = { lookup: new Map() };

function renderGroup({ token, key, children }: TokenGroup): React.ReactNode {
  if (token.hidden) return <React.Fragment key={key}>{children}</React.Fragment>;
  if (token.tag === 'table') return <div className="table-wrap" key={key}><table>{children}</table></div>;
  if (token.tag === 'a') {
    const href = String(token.attrGet('href') || '');
    if (!isSafeExternalUrl(href)) return <React.Fragment key={key}>{children}</React.Fragment>;
    const url = new URL(href, window.location.origin);
    const external = /^https?:$/.test(url.protocol) && url.origin !== window.location.origin;
    return (
      <a key={key} href={href} title={String(token.attrGet('title') || '') || undefined}
        target={external ? '_blank' : undefined} rel={external ? 'noopener noreferrer' : undefined}>
        {children}
        {external && <ExternalLink size={11} className="prose-external-icon" aria-hidden="true" />}
      </a>
    );
  }
  const align = /^(?:text-align:)(left|center|right)$/.exec(String(token.attrGet('style') || ''));
  const start = token.attrGet('start');
  return React.createElement(token.tag, {
    key,
    ...(align && { style: { textAlign: align[1] } }),
    ...(start !== null && { start }),
  }, children);
}

function renderTokens(tokens: Token[], context: RenderContext, scope = 'md'): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  const groups: TokenGroup[] = [];
  let insideLink = false;

  for (const [index, token] of tokens.entries()) {
    const key = `${scope}-${index}`;
    if (token.nesting === 1) {
      groups.push({ token, key, children: [] });
      if (token.tag === 'a') insideLink = true;
      continue;
    }
    if (token.nesting === -1) {
      const group = groups.pop();
      if (group) (groups.at(-1)?.children ?? nodes).push(renderGroup(group));
      if (token.tag === 'a') insideLink = false;
      continue;
    }

    const children = groups.at(-1)?.children ?? nodes;
    switch (token.type) {
      case 'inline':
        children.push(...renderTokens(token.children ?? [], context, key));
        break;
      case 'math_inline':
      case 'math_display_inline':
      case 'math_block':
        children.push(<Formula key={key} tex={token.content.trim()} display={token.type !== 'math_inline'} />);
        break;
      case 'fence':
      case 'code_block':
        children.push(<CodeBlockCard key={key} language={token.info.trim().split(/\s+/, 1)[0]} code={token.content.replace(/\n$/, '')} />);
        break;
      case 'code_inline':
        children.push(<code key={key} className="inline-code">{token.content}</code>);
        break;
      case 'softbreak':
      case 'hardbreak':
        children.push(<br key={key} />);
        break;
      case 'hr':
        children.push(<hr key={key} />);
        break;
      case 'image':
        // Keep the description without issuing requests for model-supplied images.
        children.push(token.content);
        break;
      default:
        children.push(renderText(token.content, insideLink ? noCitations : context, key));
    }
  }
  return nodes;
}

export const MarkdownView = React.memo(function MarkdownView({
  content,
  citations,
  onSelectCitation,
}: MarkdownViewProps) {
  const tokens = useMemo(() => chatMarkdown.parse(content, {}), [content]);
  const context = { lookup: normalizeCitationLookup(citations), onSelectCitation };
  return <div className="cedar-prose">{renderTokens(tokens, context)}</div>;
});
