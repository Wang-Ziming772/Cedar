import React, { useEffect, useRef, useState } from 'react';
import {
  BookOpen,
  CheckCircle2,
  Database,
  ExternalLink,
  FileText,
  FolderPlus,
  Hash,
  Layers,
  Loader2,
  PanelRightOpen,
  RefreshCw,
  Trash2,
  UploadCloud,
} from 'lucide-react';
import { ApiError, cedarApi } from '../lib/api';
import type {
  DashboardStats,
  DocumentItem,
  InspectorTarget,
  KnowledgeBaseItem,
  SourceVersionItem,
} from '../lib/types';

interface CorpusStageProps {
  partitionId: string;
  role: string;
  knowledgeBases: KnowledgeBaseItem[];
  activeKbId: string | null;
  sourceVersions: SourceVersionItem[];
  inspectorOpen: boolean;
  onToggleInspector: () => void;
  onInspect: (target: InspectorTarget) => void;
  onSelectKbId: (kbId: string) => void;
  onRefreshCorpus: () => Promise<void>;
  onCompareVersions: (oldId: string, newId: string) => void;
}

function formatBytes(bytes: number): string {
  if (!bytes || bytes < 1024) return `${bytes || 0} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export const CorpusStage: React.FC<CorpusStageProps> = ({
  partitionId,
  role,
  knowledgeBases,
  activeKbId,
  sourceVersions,
  inspectorOpen,
  onToggleInspector,
  onInspect,
  onSelectKbId,
  onRefreshCorpus,
  onCompareVersions,
}) => {
  const canEdit = role === 'owner' || role === 'editor';
  const canDeleteKb = role === 'owner';

  const [subTab, setSubTab] = useState<'documents' | 'versions'>('documents');
  const [documents, setDocuments] = useState<DocumentItem[]>([]);
  const [loadingDocs, setLoadingDocs] = useState(false);
  const [stats, setStats] = useState<DashboardStats | null>(null);

  // Create KB modal/inline state
  const [creatingKb, setCreatingKb] = useState(false);
  const [kbName, setKbName] = useState('');
  const [kbDesc, setKbDesc] = useState('');
  const [kbBusy, setKbBusy] = useState(false);

  // Upload state
  const [dragging, setDragging] = useState(false);
  const [uploadingFiles, setUploadingFiles] = useState<string[]>([]);
  const [feedback, setFeedback] = useState<string | null>(null);

  // Quick compare selection from Frozen Source Versions
  const [pickedOldId, setPickedOldId] = useState<string>('');
  const [pickedNewId, setPickedNewId] = useState<string>('');

  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const selectedKb =
    knowledgeBases.find((k) => k.id === activeKbId) ?? knowledgeBases[0] ?? null;

  const loadKbDocuments = async (kbId: string) => {
    setLoadingDocs(true);
    try {
      const list = await cedarApi.listDocuments(partitionId, kbId);
      setDocuments(list);
    } catch {
      setDocuments([]);
    } finally {
      setLoadingDocs(false);
    }
  };

  useEffect(() => {
    cedarApi
      .getDashboard(partitionId)
      .then(setStats)
      .catch(() => setStats(null));
  }, [partitionId, knowledgeBases.length, documents.length]);

  useEffect(() => {
    if (selectedKb) {
      void loadKbDocuments(selectedKb.id);
    } else {
      setDocuments([]);
    }
  }, [partitionId, selectedKb?.id]);

  // Poll ONLY while documents are actively processing/indexing (zero idle CPU/GPU load)
  useEffect(() => {
    const hasInFlight = documents.some(
      (d) => d.status !== 'ready' && d.status !== 'failed',
    );
    if (!hasInFlight || !selectedKb) return;

    const timer = setInterval(() => {
      void loadKbDocuments(selectedKb.id);
      void onRefreshCorpus();
    }, 2500);

    return () => clearInterval(timer);
  }, [documents, selectedKb?.id]);

  const handleCreateKb = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!kbName.trim()) return;
    setKbBusy(true);
    setFeedback(null);
    try {
      const created = await cedarApi.createKnowledgeBase(partitionId, {
        name: kbName.trim(),
        description: kbDesc.trim() || undefined,
      });
      setKbName('');
      setKbDesc('');
      setCreatingKb(false);
      await onRefreshCorpus();
      onSelectKbId(created.id);
    } catch (err) {
      setFeedback(err instanceof ApiError ? err.message : '创建知识库失败');
    } finally {
      setKbBusy(false);
    }
  };

  const handleDeleteKb = async (kb: KnowledgeBaseItem) => {
    if (!window.confirm(`确定删除知识库「${kb.name}」及其全部文档吗？\n依赖这些资料的会话回答和核验报告也将被撤回。`)) return;
    try {
      await cedarApi.deleteKnowledgeBase(partitionId, kb.id);
      await onRefreshCorpus();
    } catch (err) {
      setFeedback(err instanceof ApiError ? err.message : '删除知识库失败');
    }
  };

  const handleFilesSelected = async (files: FileList | null) => {
    if (!files || files.length === 0 || !selectedKb) return;
    const list = Array.from(files);
    setUploadingFiles(list.map((f) => f.name));
    setFeedback(null);

    const errors: string[] = [];
    for (const file of list) {
      try {
        await cedarApi.uploadDocument(partitionId, selectedKb.id, file);
      } catch (err) {
        errors.push(`${file.name}: ${err instanceof ApiError ? err.message : '上传失败'}`);
      }
    }

    setUploadingFiles([]);
    await loadKbDocuments(selectedKb.id);
    await onRefreshCorpus();
    if (errors.length > 0) {
      setFeedback(errors.join('；'));
    } else {
      setFeedback(`已上传 ${list.length} 份资料，后台正在完成解析与向量入库。`);
    }
  };

  const handleReindex = async (docId: string) => {
    try {
      await cedarApi.reindexDocument(partitionId, docId);
      if (selectedKb) await loadKbDocuments(selectedKb.id);
    } catch (err) {
      setFeedback(err instanceof ApiError ? err.message : '触发重建索引失败');
    }
  };

  const handleDeleteDoc = async (doc: DocumentItem) => {
    if (!window.confirm(`确定从知识库删除「${doc.original_name}」吗？\n依赖这份资料的会话回答和核验报告也将被撤回。`)) return;
    try {
      await cedarApi.deleteDocument(partitionId, doc.id);
      if (selectedKb) await loadKbDocuments(selectedKb.id);
      await onRefreshCorpus();
    } catch (err) {
      setFeedback(err instanceof ApiError ? err.message : '删除文档失败');
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 }}>
      <header className="stage-header">
        <div className="stage-title-group">
          <Database size={16} style={{ color: 'var(--accent-primary)' }} />
          <h2 className="stage-title">资料库与冻结原件管理</h2>
          {stats && (
            <span className="badge mono">
              {stats.ready_document_count}/{stats.document_count} 就绪 ·{' '}
              {stats.chunk_count.toLocaleString()} 切片 · {formatBytes(stats.storage_bytes)}
            </span>
          )}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <div className="segmented-group">
            <button
              type="button"
              className={`segmented-btn ${subTab === 'documents' ? 'active' : ''}`}
              onClick={() => setSubTab('documents')}
            >
              知识库文档 ({documents.length})
            </button>
            <button
              type="button"
              className={`segmented-btn ${subTab === 'versions' ? 'active' : ''}`}
              onClick={() => setSubTab('versions')}
            >
              冻结来源版本 ({sourceVersions.length})
            </button>
          </div>

          {canEdit && (
            <button
              type="button"
              className="btn btn-primary btn-sm"
              onClick={() => setCreatingKb((v) => !v)}
            >
              <FolderPlus size={13} />
              <span>新建知识库</span>
            </button>
          )}

          {!inspectorOpen && (
            <button type="button" className="btn btn-sm" onClick={onToggleInspector}>
              <PanelRightOpen size={13} />
              <span>原文抽屉</span>
            </button>
          )}
        </div>
      </header>

      <div className="workbench-scroll">
        <div
          style={{
            maxWidth: 980,
            margin: '0 auto',
            display: 'flex',
            flexDirection: 'column',
            gap: 16,
          }}
        >
          {creatingKb && (
            <form
              onSubmit={handleCreateKb}
              className="surface-card"
              style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'flex-end' }}
            >
              <div style={{ flex: '1 1 220px' }}>
                <label style={{ display: 'block', fontSize: 11.8, marginBottom: 4 }}>
                  知识库名称
                </label>
                <input
                  type="text"
                  autoFocus
                  required
                  className="field-input"
                  placeholder="例如：SQLite 标准库手册 / 设备通讯协议"
                  value={kbName}
                  onChange={(e) => setKbName(e.target.value)}
                />
              </div>
              <div style={{ flex: '2 1 280px' }}>
                <label style={{ display: 'block', fontSize: 11.8, marginBottom: 4 }}>
                  说明备注（可选）
                </label>
                <input
                  type="text"
                  className="field-input"
                  placeholder="存放同一产品不同版本的技术文档"
                  value={kbDesc}
                  onChange={(e) => setKbDesc(e.target.value)}
                />
              </div>
              <div style={{ display: 'flex', gap: 6 }}>
                <button type="button" className="btn" onClick={() => setCreatingKb(false)}>
                  取消
                </button>
                <button type="submit" className="btn btn-primary" disabled={kbBusy}>
                  {kbBusy && <Loader2 size={13} className="spin" />}
                  <span>确认创建</span>
                </button>
              </div>
            </form>
          )}

          {feedback && (
            <div
              className="surface-card"
              style={{
                padding: '9px 14px',
                fontSize: 12.5,
                borderColor: 'var(--accent-primary-border)',
                color: 'var(--text-primary)',
              }}
            >
              {feedback}
            </div>
          )}

          {subTab === 'documents' ? (
            knowledgeBases.length === 0 ? (
              <div
                className="surface-card"
                style={{ padding: '36px 24px', textAlign: 'center' }}
              >
                <Database
                  size={34}
                  style={{ color: 'var(--accent-primary)', marginBottom: 10 }}
                />
                <h3 style={{ margin: '0 0 8px', fontSize: 16 }}>先创建您的第一个知识库</h3>
                <p style={{ margin: '0 0 16px', color: 'var(--text-secondary)', fontSize: 13 }}>
                  知识库用于组织同一领域的 PDF、DOCX、Markdown 等原始手册，并自动维护混合检索索引与冻结原文快照。
                </p>
                {canEdit && (
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => setCreatingKb(true)}
                  >
                    <FolderPlus size={14} />
                    <span>立即创建知识库</span>
                  </button>
                )}
              </div>
            ) : (
              <>
                {/* Knowledge Base Pills Bar */}
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    flexWrap: 'wrap',
                    gap: 8,
                  }}
                >
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                    {knowledgeBases.map((kb) => {
                      const active = selectedKb?.id === kb.id;
                      return (
                        <button
                          key={kb.id}
                          type="button"
                          onClick={() => onSelectKbId(kb.id)}
                          className={`btn btn-sm ${active ? 'btn-primary' : ''}`}
                        >
                          <Database size={12} />
                          <span>{kb.name}</span>
                          <span className="mono" style={{ opacity: 0.8 }}>
                            ({kb.ready_document_count}/{kb.document_count})
                          </span>
                        </button>
                      );
                    })}
                  </div>

                  {selectedKb && canDeleteKb && (
                    <button
                      type="button"
                      className="btn btn-ghost btn-sm"
                      onClick={() => handleDeleteKb(selectedKb)}
                    >
                      <Trash2 size={12} />
                      <span>删除当前知识库</span>
                    </button>
                  )}
                </div>

                {/* Drag & Drop Upload Zone */}
                {selectedKb && canEdit && (
                  <div
                    className={`dropzone ${dragging ? 'dragging' : ''}`}
                    onDragOver={(e) => {
                      e.preventDefault();
                      setDragging(true);
                    }}
                    onDragLeave={() => setDragging(false)}
                    onDrop={(e) => {
                      e.preventDefault();
                      setDragging(false);
                      void handleFilesSelected(e.dataTransfer.files);
                    }}
                    onClick={() => fileInputRef.current?.click()}
                  >
                    <input
                      ref={fileInputRef}
                      type="file"
                      multiple
                      accept=".pdf,.docx,.md,.markdown,.txt,.html,.htm,.csv,.json"
                      style={{ display: 'none' }}
                      onChange={(e) => {
                        void handleFilesSelected(e.target.files);
                        e.target.value = '';
                      }}
                    />
                    <UploadCloud
                      size={26}
                      style={{ color: 'var(--accent-primary)', marginBottom: 6 }}
                    />
                    <div style={{ fontWeight: 600, fontSize: 13.5 }}>
                      拖放两版技术资料到此处，或点击选择本机文件上传至「{selectedKb.name}」
                    </div>
                    <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 3 }}>
                      支持 PDF、Word (.docx)、Markdown、TXT、HTML 等格式 · 上传后保存原件，建立向量与 SQLite FTS5 全文索引
                    </div>
                    {uploadingFiles.length > 0 && (
                      <div
                        style={{
                          marginTop: 10,
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 6,
                          color: 'var(--accent-primary)',
                          fontSize: 12,
                        }}
                      >
                        <Loader2 size={13} className="spin" />
                        <span>正在上传：{uploadingFiles.join(', ')}</span>
                      </div>
                    )}
                  </div>
                )}

                {/* Document List Table */}
                <div className="audit-table-wrap">
                  <table className="audit-table">
                    <thead>
                      <tr>
                        <th>文档原件名</th>
                        <th>索引状态</th>
                        <th>切片数</th>
                        <th>大小</th>
                        <th>最近更新</th>
                        <th style={{ textAlign: 'right' }}>操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {loadingDocs && documents.length === 0 ? (
                        <tr>
                          <td colSpan={6} style={{ padding: 24, textAlign: 'center' }}>
                            <Loader2 size={15} className="spin" /> 正在加载文档列表…
                          </td>
                        </tr>
                      ) : documents.length === 0 ? (
                        <tr>
                          <td
                            colSpan={6}
                            style={{
                              padding: 28,
                              textAlign: 'center',
                              color: 'var(--text-muted)',
                            }}
                          >
                            当前知识库暂无文档，请从上方拖入技术资料
                          </td>
                        </tr>
                      ) : (
                        documents.map((doc) => (
                          <tr key={doc.id} className="audit-row">
                            <td>
                              <div
                                style={{
                                  display: 'flex',
                                  alignItems: 'center',
                                  gap: 7,
                                  fontWeight: 500,
                                }}
                              >
                                <FileText size={14} style={{ color: 'var(--accent-primary)' }} />
                                <span>{doc.original_name}</span>
                              </div>
                            </td>
                            <td>
                              {doc.status === 'ready' ? (
                                <span className="badge badge-supported">
                                  <CheckCircle2 size={11} />
                                  <span>就绪</span>
                                </span>
                              ) : doc.status === 'failed' ? (
                                <span className="badge badge-conflict" title={doc.error_code || ''}>
                                  失败 {doc.error_code ? `(${doc.error_code})` : ''}
                                </span>
                              ) : (
                                <span className="badge badge-unverified">
                                  <Loader2 size={11} className="spin" />
                                  <span>入库中 ({doc.status})</span>
                                </span>
                              )}
                            </td>
                            <td className="mono">{doc.chunk_count}</td>
                            <td className="mono">{formatBytes(doc.size_bytes)}</td>
                            <td className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                              {new Date(doc.updated_at).toLocaleString()}
                            </td>
                            <td style={{ textAlign: 'right' }}>
                              <div
                                style={{
                                  display: 'inline-flex',
                                  alignItems: 'center',
                                  gap: 4,
                                }}
                              >
                                <button
                                  type="button"
                                  className="btn btn-ghost btn-sm"
                                  onClick={() =>
                                    onInspect({ kind: 'document', partitionId, document: doc })
                                  }
                                >
                                  <BookOpen size={12} />
                                  <span>查阅</span>
                                </button>
                                {canEdit && (
                                  <>
                                    <button
                                      type="button"
                                      className="btn btn-ghost btn-sm"
                                      onClick={() => handleReindex(doc.id)}
                                      title="重新切分并构建索引"
                                    >
                                      <RefreshCw size={12} />
                                    </button>
                                    <button
                                      type="button"
                                      className="btn btn-ghost btn-sm"
                                      onClick={() => handleDeleteDoc(doc)}
                                      title="删除文档"
                                    >
                                      <Trash2 size={12} />
                                    </button>
                                  </>
                                )}
                              </div>
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>
              </>
            )
          ) : (
            /* Frozen Source Versions Sub-tab */
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              {pickedOldId && pickedNewId && pickedOldId !== pickedNewId && (
                <div
                  className="surface-card"
                  style={{
                    borderColor: 'var(--accent-primary-border)',
                    background: 'var(--accent-primary-soft)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 12,
                  }}
                >
                  <div style={{ fontSize: 13 }}>
                    已选定旧版与新版冻结来源，可直接带入核验工作台发起对比。
                  </div>
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    onClick={() => onCompareVersions(pickedOldId, pickedNewId)}
                  >
                    <Layers size={13} />
                    <span>使用这两版发起资料核验</span>
                  </button>
                </div>
              )}

              <div className="audit-table-wrap">
                <table className="audit-table">
                  <thead>
                    <tr>
                      <th>版本标签</th>
                      <th>来源类型与原件</th>
                      <th>SHA-256 指纹</th>
                      <th>状态</th>
                      <th style={{ textAlign: 'right' }}>操作与快捷比对</th>
                    </tr>
                  </thead>
                  <tbody>
                    {sourceVersions.length === 0 ? (
                      <tr>
                        <td
                          colSpan={5}
                          style={{
                            padding: 28,
                            textAlign: 'center',
                            color: 'var(--text-muted)',
                          }}
                        >
                          暂无冻结来源版本，上传文档后将自动建立版本记录
                        </td>
                      </tr>
                    ) : (
                      sourceVersions.map((ver) => (
                        <tr key={ver.id} className="audit-row">
                          <td style={{ fontWeight: 600 }}>{ver.label}</td>
                          <td>
                            <span
                              className={`role-tag ${ver.kind === 'web' ? 'web' : 'new'}`}
                              style={{ marginRight: 6 }}
                            >
                              {ver.kind === 'web' ? 'WEB' : 'DOC'}
                            </span>
                            <span>{ver.original_name}</span>
                          </td>
                          <td className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                            <Hash size={11} style={{ display: 'inline', verticalAlign: 'middle' }} />
                            {ver.sha256.slice(0, 14)}
                          </td>
                          <td>
                            <span
                              className={`badge ${
                                ver.status === 'ready' ? 'badge-supported' : 'badge-unverified'
                              }`}
                            >
                              {ver.read_on_demand ? '首次读取时解析' : ver.status}
                            </span>
                          </td>
                          <td style={{ textAlign: 'right' }}>
                            <div
                              style={{
                                display: 'inline-flex',
                                alignItems: 'center',
                                gap: 5,
                              }}
                            >
                              {ver.kind !== 'web' && (
                                <>
                                  <button
                                    type="button"
                                    className={`btn btn-sm ${
                                      pickedOldId === ver.id ? 'btn-primary' : 'btn-ghost'
                                    }`}
                                    onClick={() => setPickedOldId(ver.id)}
                                  >
                                    设为旧版
                                  </button>
                                  <button
                                    type="button"
                                    className={`btn btn-sm ${
                                      pickedNewId === ver.id ? 'btn-primary' : 'btn-ghost'
                                    }`}
                                    onClick={() => setPickedNewId(ver.id)}
                                  >
                                    设为新版
                                  </button>
                                </>
                              )}
                              <button
                                type="button"
                                className="btn btn-ghost btn-sm"
                                onClick={() =>
                                  onInspect({
                                    kind: 'source-version',
                                    partitionId,
                                    version: ver,
                                  })
                                }
                              >
                                <BookOpen size={12} />
                                <span>段落</span>
                              </button>
                              <a
                                href={`/api/v1/partitions/${encodeURIComponent(partitionId)}/source-versions/${encodeURIComponent(ver.id)}/original`}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="btn btn-ghost btn-sm"
                                style={{ textDecoration: 'none' }}
                                title="打开或下载冻结原件"
                              >
                                <ExternalLink size={12} />
                              </a>
                            </div>
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
