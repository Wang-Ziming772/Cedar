import React, { useEffect, useState } from 'react';
import { FileText, Loader2, Search, X } from 'lucide-react';
import { cedarApi } from '../lib/api';
import type { DocumentItem, KnowledgeBaseItem } from '../lib/types';

interface Props {
  partitionId: string;
  libraries: KnowledgeBaseItem[];
  ids: string[];
  onChange: (ids: string[], name?: { id: string; label: string }) => void;
}

export const FileScope: React.FC<Props> = ({ partitionId, libraries, ids, onChange }) => {
  const [lib, setLib] = useState('');
  const [query, setQuery] = useState('');
  const [items, setItems] = useState<DocumentItem[]>([]);
  const [cursor, setCursor] = useState('');
  const [more, setMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const kb = libraries.find((item) => item.id === lib) ?? libraries[0];

  useEffect(() => {
    if (!kb) return;
    const request = new AbortController();
    setBusy(true);
    setError('');
    if (!cursor) setItems([]);
    const timeout = window.setTimeout(() => {
      void cedarApi.readyDocuments(partitionId, kb.id, query, cursor, request.signal)
        .then((docs) => {
          if (request.signal.aborted) return;
          setItems((prev) => cursor ? [...prev, ...docs] : docs);
          setMore(docs.length === 50 && docs[docs.length - 1].id !== cursor);
        })
        .catch(() => { if (!request.signal.aborted) setError('读取文件列表失败，请重试。'); })
        .finally(() => { if (!request.signal.aborted) setBusy(false); });
    }, query ? 200 : 0);
    return () => { request.abort(); window.clearTimeout(timeout); };
  }, [partitionId, kb?.id, query, cursor]);

  if (!kb && !ids.length) return null;
  return (
    <section className="file-scope">
      <div className="file-heading">
        <b>限定文件 · {ids.length}/8</b>
        {ids.length > 0 && <button type="button" className="btn btn-sm" onClick={() => onChange([])}>
          <X size={11} /> 清除限定
        </button>}
      </div>
      {kb ? <>
        {libraries.length > 1 && <select className="field-select" aria-label="从知识库选择文件"
          value={kb.id} onChange={(e) => { setLib(e.target.value); setCursor(''); }}>
          {libraries.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>}
        <label className="paper-search"><Search size={13} />
          <input aria-label="查找文件" value={query} placeholder="按文件名查找"
            onChange={(e) => { setQuery(e.target.value); setCursor(''); }} />
        </label>
        <div className="file-options">
          {items.map((doc) => {
            const picked = ids.includes(doc.id);
            return <label key={doc.id} title={doc.original_name} className={picked ? 'picked' : ''}>
              <input type="checkbox" checked={picked} disabled={!picked && ids.length >= 8}
                onChange={() => onChange(picked ? ids.filter((item) => item !== doc.id) : [...ids, doc.id],
                  { id: doc.id, label: doc.original_name })} />
              <FileText size={13} /><span>{doc.original_name}</span>
            </label>;
          })}
          {busy && <Loader2 className="spin" size={13} />}
          {!busy && !items.length && !error && <small>没有匹配的已入库文件。</small>}
          {!busy && more && items.length > 0 && <button type="button" className="btn btn-sm"
            onClick={() => setCursor(items[items.length - 1].id)}>加载更多</button>}
          {error && <small className="paper-error">{error}</small>}
        </div>
      </> : <small>请先选择知识库或清除已限定的文件。</small>}
      <small>选择后，本次及后续追问仅在指定文件中查找本地证据。未选择时沿用知识库范围。</small>
    </section>
  );
};
