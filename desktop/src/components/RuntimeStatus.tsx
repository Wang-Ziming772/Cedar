import React, { useEffect, useRef, useState } from 'react';
import { Cpu, RefreshCw, X } from 'lucide-react';
import { cedarApi } from '../lib/api';
import type { RetrievalServiceHealth, WorkspaceHealth } from '../lib/types';

export function indexLabel(health: WorkspaceHealth) {
  switch (health.verification?.active_index_sample) {
    case 'empty': return '暂无已发布的核验索引';
    case 'ok': return '核验索引抽查正常';
    case 'rebuild_required': return '核验索引与当前模型不匹配，需重建';
    case undefined: return '未取得核验索引状态';
    default: return '核验索引抽查异常';
  }
}

function serviceLabel(data: WorkspaceHealth) {
  if (data.status === 'ok') return '服务就绪';
  const services: Record<string, string> = {
    sqlite: '数据库', qdrant: '向量服务', config: '模型配置', job_worker: '后台任务',
  };
  const affected = Object.entries(services)
    .filter(([k]) => data.checks?.[k] && data.checks[k] !== 'ok')
    .map(([, name]) => name);
  if (data.verification?.mode === 'workbench' && !data.verification.accepting_tasks) {
    affected.push('核验服务');
  }
  return affected.length ? affected.join('、') + '异常' : '部分服务不可用';
}

function RetrievalService({ label, info }: { label: string; info?: RetrievalServiceHealth }) {
  const status = info?.status;
  const wording = status === 'configured' ? '接口已配置'
    : status === 'disabled' ? '已关闭' : '状态未知';
  return (
    <div>
      <dt>{label}</dt>
      <dd title={info?.model || undefined}>
        {info?.model && <span className="mono">{info.model.split('/').pop()}</span>}
        <small data-loaded={status === 'configured'}>{wording}</small>
      </dd>
    </div>
  );
}

export const RuntimeStatus: React.FC = () => {
  const modal = useRef<HTMLDialogElement>(null);
  const request = useRef<AbortController | null>(null);
  const [data, setData] = useState<WorkspaceHealth | null>(null);
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);

  useEffect(() => () => request.current?.abort(), []);

  async function refresh() {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setPending(true);
    setFailed(false);
    try {
      const next = await cedarApi.getWorkspaceHealth(controller.signal);
      if (!controller.signal.aborted) setData(next);
    } catch {
      if (!controller.signal.aborted) setFailed(true);
    } finally {
      if (!controller.signal.aborted) setPending(false);
    }
  }

  return (
    <>
      <button type="button" className="icon-btn" title="本机服务与模型" aria-label="本机服务与模型"
        aria-haspopup="dialog" onClick={() => {
          modal.current?.showModal();
          setData(null);
          void refresh();
        }}>
        <Cpu size={15} />
      </button>
      <dialog className="runtime-status" ref={modal} aria-labelledby="runtime-heading"
        onClose={() => request.current?.abort()}
        onClick={(event) => { if (event.target === event.currentTarget) modal.current?.close(); }}>
        <div>
          <header className="modal-header">
            <strong id="runtime-heading">本机服务与模型</strong>
            <button type="button" className="icon-btn" aria-label="关闭服务状态" onClick={() => modal.current?.close()}>
              <X size={16} />
            </button>
          </header>
          <div className="modal-body" aria-live="polite" aria-busy={pending}>
            {failed ? <p>暂时无法读取状态，请检查本机 Cedar 服务。</p> : data ? (
              <>
                <dl>
                  <div>
                    <dt>工作台</dt>
                    <dd>Cedar {data.version}
                      <small>{serviceLabel(data)}</small>
                    </dd>
                  </div>
                  <div>
                    <dt>回答</dt>
                    <dd className="mono">{data.details?.config?.deepseek?.model ?? '状态未知'}
                      <small>云端 · 仅检查配置</small>
                    </dd>
                  </div>
                  <RetrievalService label="向量化" info={data.details?.embedding} />
                  <RetrievalService label="重排" info={data.details?.reranker} />
                  <div><dt>资料核验</dt><dd>{indexLabel(data)}</dd></div>
                </dl>
                <p>全文检索使用 SQLite FTS5。这里只检查模型接口配置，刷新不会请求模型或重建索引。</p>
              </>
            ) : <p>正在读取本机服务状态…</p>}
          </div>
          <footer className="modal-footer">
            <button type="button" className="btn btn-sm" onClick={refresh} disabled={pending}>
              <RefreshCw size={13} className={pending ? 'spin' : ''} /> 刷新状态
            </button>
          </footer>
        </div>
      </dialog>
    </>
  );
};
