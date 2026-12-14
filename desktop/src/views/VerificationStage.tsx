import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  Cloud,
  Download,
  Edit3,
  FileCheck2,
  FileSpreadsheet,
  Filter,
  Globe,
  HelpCircle,
  Layers,
  Loader2,
  Lock,
  PanelRightOpen,
  Play,
  Plus,
  RefreshCw,
  Save,
  Square,
} from 'lucide-react';
import { ApiError, cedarApi, createRequestId } from '../lib/api';
import { PaperComposer } from '../components/PaperComposer';
import { PaperReport } from '../components/PaperReport';
import { RetrievalDetails } from '../components/RetrievalDetails';
import '../styles/research.css';
import { createTranslator, type LocaleCode } from '../lib/i18n';
import { consumeSseStream } from '../lib/sse';
import type {
  ArtifactRevisionSnapshot,
  InspectorTarget,
  RowEditInput,
  SourceVersionItem,
  VerificationEvidenceRef,
  VerificationReportRow,
  VerificationRunSnapshot,
} from '../lib/types';

interface VerificationStageProps {
  partitionId: string;
  locale: LocaleCode;
  activeRunId: string | null;
  initialArtifactRef?: { artifactId?: string; revision?: number; highlightRowId?: string } | null;
  writable: boolean;
  sourceVersions: SourceVersionItem[];
  preselectedPair?: { oldId?: string; newId?: string } | null;
  inspectorOpen: boolean;
  onToggleInspector: () => void;
  onInspect: (target: InspectorTarget) => void;
  onRunCreatedOrUpdated: (run: VerificationRunSnapshot) => void;
  onSelectRunId: (runId: string | null) => void;
  onGoToCorpus: () => void;
}

const GOAL_TEMPLATES = [
  '对比两版手册中新增、修改或废弃的接口参数、默认值与兼容性边界，产出可发给同事的迁移清单。',
  '逐项核查两版设备规范中的运行阈值、超时参数与适用条件变化，标出原文未明确说明的事项。',
  '核对新版发布说明相对旧版手册的重要行为变更，若启用官网则验证变更是否已正式生效。',
];

const STAGE_LABELS: Record<string, string> = {
  reading_sources: '读取版本与原文',
  reading_papers: '逐篇读表，补查实验条件',
  checking_conditions: '核对实验条件和单元格出处',
  queued: '排队等待执行槽位',
  preparing: '正在读取冻结原文段落与构建快照',
  comparing: '正在执行双版本字面与结构比对',
  investigating: 'ReAct 定向补查缺口与官网线索',
  checking_claims: '正在逐条独立审核结论与逐字引文',
};

function renderStatusBadge(status: string) {
  if (status === 'supported') {
    return (
      <span className="badge badge-supported">
        <CheckCircle2 size={11} />
        <span>有据支持</span>
      </span>
    );
  }
  if (status === 'conflict') {
    return (
      <span className="badge badge-conflict">
        <AlertCircle size={11} />
        <span>来源冲突</span>
      </span>
    );
  }
  return (
    <span className="badge badge-unverified">
      <HelpCircle size={11} />
      <span>待核实</span>
    </span>
  );
}

export const VerificationStage: React.FC<VerificationStageProps> = ({
  partitionId,
  locale,
  activeRunId,
  initialArtifactRef,
  writable,
  sourceVersions,
  preselectedPair,
  inspectorOpen,
  onToggleInspector,
  onInspect,
  onRunCreatedOrUpdated,
  onSelectRunId,
  onGoToCorpus,
}) => {
  const t = createTranslator(locale);
  const [taskType, setTaskType] = useState<'papers' | 'manuals'>(preselectedPair ? 'manuals' : 'papers');

  /* ── New Verification Composer State ── */
  const docVersions = useMemo(
    () => sourceVersions.filter((v) => v.kind !== 'web'),
    [sourceVersions],
  );
  const [oldVersionId, setOldVersionId] = useState('');
  const [newVersionId, setNewVersionId] = useState('');
  const [oldLabel, setOldLabel] = useState('');
  const [newLabel, setNewLabel] = useState('');
  const [oldScope, setOldScope] = useState('');
  const [newScope, setNewScope] = useState('');
  const [asOfDate, setAsOfDate] = useState('');
  const [goal, setGoal] = useState(GOAL_TEMPLATES[0]);
  const [allowCloud, setAllowCloud] = useState(false);
  const [enableOfficialWeb, setEnableOfficialWeb] = useState(false);
  const [officialUrlsText, setOfficialUrlsText] = useState('');
  const [allowWebSearch, setAllowWebSearch] = useState(false);
  const [publicTermsText, setPublicTermsText] = useState('');
  const [allowedDomainsText, setAllowedDomainsText] = useState('');
  const [submittingRun, setSubmittingRun] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  /* ── Active Run & Revision State ── */
  const [run, setRun] = useState<VerificationRunSnapshot | null>(null);
  const [loadingRun, setLoadingRun] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);

  const [report, setReport] = useState<ArtifactRevisionSnapshot | null>(null);
  const [loadingReport, setLoadingReport] = useState(false);
  const [exportingFormat, setExportingFormat] = useState<'md' | 'csv' | null>(null);

  // Filter & Row Selection
  const [statusFilter, setStatusFilter] = useState<'all' | 'supported' | 'conflict' | 'unverified'>(
    'all',
  );
  const [rowSearch, setRowSearch] = useState('');
  const [selectedRowIds, setSelectedRowIds] = useState<Set<string>>(new Set());

  // Inline Revision Editing
  const [editMode, setEditMode] = useState(false);
  const [editedTitle, setEditedTitle] = useState('');
  const [rowEdits, setRowEdits] = useState<Record<string, RowEditInput>>({});
  const [savingRevision, setSavingRevision] = useState(false);
  const [revisionFeedback, setRevisionFeedback] = useState<string | null>(null);
  const [showBudgetDetail, setShowBudgetDetail] = useState(false);

  const seenSeqRef = useRef<number>(0);
  const requestRef = useRef(0);

  // Pre-fill defaults when sourceVersions or preselectedPair changes
  useEffect(() => {
    if (preselectedPair) setTaskType('manuals');
    if (preselectedPair?.oldId) setOldVersionId(preselectedPair.oldId);
    if (preselectedPair?.newId) setNewVersionId(preselectedPair.newId);
  }, [preselectedPair]);

  useEffect(() => {
    if (docVersions.length >= 2 && !oldVersionId && !newVersionId) {
      const sorted = [...docVersions].sort((a, b) =>
        a.acquired_at.localeCompare(b.acquired_at),
      );
      setOldVersionId(sorted[0].id);
      setNewVersionId(sorted[sorted.length - 1].id);
    } else if (docVersions.length === 1 && !oldVersionId) {
      setOldVersionId(docVersions[0].id);
    }
  }, [docVersions, oldVersionId, newVersionId]);

  const loadArtifact = async (artifactId: string, revNumber: number, latestForRun = false) => {
    const requestNumber = ++requestRef.current;
    setLoadingReport(true);
    try {
      let snap = await cedarApi.getArtifactRevision(partitionId, artifactId, revNumber);
      if (latestForRun && snap.current_revision > snap.revision) {
        const current = await cedarApi.getArtifactRevision(partitionId, artifactId, snap.current_revision);
        if (current.run_id === snap.run_id) snap = current;
      }
      if (requestNumber !== requestRef.current) return;
      setReport(snap);
      setSelectedRowIds(new Set());
      setEditedTitle(snap.title);
      setRowEdits({});
      setEditMode(false);
    } catch (err) {
      if (requestNumber === requestRef.current) {
        setReport(null);
        setRunError(err instanceof ApiError ? err.message : '读取研究报告失败');
      }
    } finally {
      if (requestNumber === requestRef.current) setLoadingReport(false);
    }
  };

  // Load Run Snapshot & Subscribe to Durable Events with `after` Sequence Cursor
  useEffect(() => {
    if (!activeRunId) {
      setRun(null);
      setReport(null);
      setRunError(null);
      setSelectedRowIds(new Set());
      setEditMode(false);
      return;
    }

    let disposed = false;
    const abortController = new AbortController();

    const bootstrapAndSubscribe = async () => {
      setLoadingRun(true);
      setRunError(null);
      setRevisionFeedback(null);

      try {
        const initialSnap = await cedarApi.getVerificationRun(partitionId, activeRunId);
        if (disposed) return;
        setRun(initialSnap);
        seenSeqRef.current = initialSnap.last_event_id || 0;
        onRunCreatedOrUpdated(initialSnap);

        const targetArtId = initialArtifactRef?.artifactId || initialSnap.artifact?.id;
        const targetRev = initialArtifactRef?.revision || initialSnap.artifact?.revision;
        if (targetArtId && targetRev) {
          await loadArtifact(targetArtId, targetRev, !initialArtifactRef?.revision);
        } else {
          setReport(null);
        }
        setLoadingRun(false);

        let currentStatus = initialSnap.status;
        let snapshot = initialSnap;
        while (
          !disposed &&
          currentStatus !== 'completed' &&
          currentStatus !== 'failed' &&
          currentStatus !== 'cancelled'
        ) {
          try {
            await consumeSseStream(
              `/api/v1/partitions/${encodeURIComponent(partitionId)}/verification-runs/${encodeURIComponent(activeRunId)}/events?after=${seenSeqRef.current}`,
              {
                method: 'GET',
                signal: abortController.signal,
                headers:
                  seenSeqRef.current > 0
                    ? { 'Last-Event-ID': String(seenSeqRef.current) }
                    : undefined,
                onFrame: ({ id, event, data }) => {
                  const seq = id ? Number(id) : NaN;
                  if (Number.isFinite(seq)) {
                    if (seq <= seenSeqRef.current && event !== 'reset') {
                      return; // Strict sequence deduplication
                    }
                    seenSeqRef.current = seq;
                  }
                  const payload = (data ?? {}) as Record<string, unknown>;

                  if (event === 'reset' && payload.run) {
                    const resetSnap = payload.run as VerificationRunSnapshot;
                    currentStatus = resetSnap.status;
                    snapshot = resetSnap;
                    setRun(resetSnap);
                    onRunCreatedOrUpdated(resetSnap);
                    return;
                  }

                  {
                    const prev = snapshot;
                    const nextStatus =
                      typeof payload.status === 'string'
                        ? payload.status
                        : event === 'started' || event === 'recovered'
                          ? 'running'
                          : prev.status;
                    currentStatus = nextStatus;
                    const updated: VerificationRunSnapshot = {
                      ...prev,
                      status: nextStatus,
                      last_event_id: seenSeqRef.current,
                      progress: (payload.progress as VerificationRunSnapshot['progress']) ?? prev.progress,
                      quality:
                        (payload.quality as VerificationRunSnapshot['quality']) ?? prev.quality,
                      stop_reason:
                        typeof payload.stop_reason === 'string'
                          ? payload.stop_reason
                          : prev.stop_reason,
                      error_code:
                        typeof payload.error_code === 'string'
                          ? payload.error_code
                          : prev.error_code,
                      artifact:
                        (payload.artifact as VerificationRunSnapshot['artifact']) ?? prev.artifact,
                    };
                    snapshot = updated;
                    setRun(updated);
                    onRunCreatedOrUpdated(updated);
                  }
                },
              },
            );
          } catch {
            if (disposed || abortController.signal.aborted) break;
          }

          if (disposed) break;
          // Refresh authoritative snapshot after SSE exits or reconnects
          const latest = await cedarApi.getVerificationRun(partitionId, activeRunId);
          if (disposed) break;
          currentStatus = latest.status;
          snapshot = latest;
          seenSeqRef.current = Math.max(seenSeqRef.current, latest.last_event_id || 0);
          setRun(latest);
          onRunCreatedOrUpdated(latest);

          if (latest.artifact?.id && latest.artifact?.revision) {
            await loadArtifact(latest.artifact.id, latest.artifact.revision);
          }

          if (
            currentStatus !== 'completed' &&
            currentStatus !== 'failed' &&
            currentStatus !== 'cancelled'
          ) {
            await new Promise((r) => setTimeout(r, 1200));
          }
        }
      } catch (err) {
        if (!disposed) {
          setRunError(err instanceof ApiError ? err.message : '无法加载核验任务');
          setLoadingRun(false);
        }
      }
    };

    void bootstrapAndSubscribe();

    return () => {
      disposed = true;
      requestRef.current += 1;
      abortController.abort();
    };
  }, [partitionId, activeRunId]);

  const handleStartVerification = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!oldVersionId || !newVersionId) {
      setFormError('请分别选择旧版来源与新版来源。');
      return;
    }
    if (oldVersionId === newVersionId) {
      setFormError('旧版和新版必须是两个不同的冻结来源版本。');
      return;
    }
    if (!goal.trim()) {
      setFormError('请填写本次核验的目标问题或迁移关注点。');
      return;
    }

    setSubmittingRun(true);
    setFormError(null);
    try {
      const officialUrls = enableOfficialWeb
        ? officialUrlsText
            .split(/[\r\n,\s]+/)
            .map((s) => s.trim())
            .filter(Boolean)
        : [];
      const publicTerms =
        enableOfficialWeb && allowWebSearch
          ? publicTermsText
              .split(/[,，\n]+/)
              .map((s) => s.trim())
              .filter(Boolean)
          : [];
      const allowedDomains = enableOfficialWeb
        ? allowedDomainsText
            .split(/[,，\s\n]+/)
            .map((s) => s.trim())
            .filter(Boolean)
        : [];

      const created = await cedarApi.startVerificationRun(partitionId, {
        client_request_id: createRequestId(),
        old_source_version_id: oldVersionId,
        new_source_version_id: newVersionId,
        goal: goal.trim(),
        old_label: oldLabel.trim() || undefined,
        new_label: newLabel.trim() || undefined,
        as_of: asOfDate || undefined,
        scope:
          oldScope.trim() || newScope.trim()
            ? { old: oldScope.trim(), new: newScope.trim() }
            : undefined,
        allow_cloud: allowCloud,
        web_policy: enableOfficialWeb
          ? {
              official_urls: officialUrls,
              allow_search: allowWebSearch,
              public_terms: publicTerms,
              allowed_domains: allowedDomains,
            }
          : undefined,
      });

      onRunCreatedOrUpdated(created);
      onSelectRunId(created.id);
    } catch (err) {
      setFormError(err instanceof ApiError ? err.message : '发起核验任务失败');
    } finally {
      setSubmittingRun(false);
    }
  };

  const handleStopRun = async () => {
    if (!run) return;
    try {
      const cancelled = await cedarApi.cancelVerificationRun(partitionId, run.id);
      setRun(cancelled);
      onRunCreatedOrUpdated(cancelled);
    } catch (err) {
      setRunError(err instanceof ApiError ? err.message : '取消任务失败');
    }
  };

  const handleSaveRevision = async () => {
    if (!report) return;
    setSavingRevision(true);
    setRevisionFeedback(null);
    try {
      const rowsPayload = Object.values(rowEdits);
      const updated = await cedarApi.saveArtifactRevision(partitionId, report.artifact_id, {
        base_revision: report.revision,
        title: editedTitle.trim() !== report.title ? editedTitle.trim() : undefined,
        rows: rowsPayload,
      });
      setReport(updated);
      setEditedTitle(updated.title);
      setRowEdits({});
      setEditMode(false);
      setRevisionFeedback(`已保存为第 ${updated.revision} 修订。`);
    } catch (err) {
      if (err instanceof ApiError && err.code === 'ARTIFACT_REVISION_CONFLICT') {
        setRevisionFeedback('保存冲突：该报告已存在更新的修订，请切换至最新修订后再合并修改。');
      } else {
        setRevisionFeedback(err instanceof ApiError ? err.message : '保存修订失败');
      }
    } finally {
      setSavingRevision(false);
    }
  };

  const handleDeriveReverify = async () => {
    if (!report || selectedRowIds.size === 0) return;
    setRevisionFeedback(null);
    try {
      const derived = await cedarApi.startVerificationRun(partitionId, {
        client_request_id: createRequestId(),
        parent_revision: {
          artifact_id: report.artifact_id,
          revision: report.revision,
        },
        row_ids: Array.from(selectedRowIds),
        allow_cloud: run?.inputs?.allow_cloud ?? allowCloud,
      });
      setSelectedRowIds(new Set());
      onRunCreatedOrUpdated(derived);
      onSelectRunId(derived.id);
    } catch (err) {
      setRevisionFeedback(err instanceof ApiError ? err.message : '派生复查任务失败');
    }
  };

  const handleExport = async (format: 'md' | 'csv') => {
    if (!report) return;
    setExportingFormat(format);
    try {
      await cedarApi.downloadArtifactExport(
        partitionId,
        report.artifact_id,
        report.revision,
        format,
      );
    } catch (err) {
      setRevisionFeedback(err instanceof ApiError ? err.message : '导出文件失败');
    } finally {
      setExportingFormat(null);
    }
  };

  const updateRowDraft = (
    row: VerificationReportRow,
    field: keyof Omit<RowEditInput, 'id'>,
    value: string,
  ) => {
    setRowEdits((prev) => ({
      ...prev,
      [row.id]: {
        ...(prev[row.id] ?? { id: row.id }),
        [field]: value,
      },
    }));
  };

  const filteredRows = useMemo(() => {
    if (!report || report.kind === 'paper_comparison') return [];
    const q = rowSearch.trim().toLowerCase();
    return report.rows.filter((r) => {
      if (statusFilter !== 'all' && r.status !== statusFilter) return false;
      if (!q) return true;
      return (
        r.change.toLowerCase().includes(q) ||
        r.old_value.toLowerCase().includes(q) ||
        r.new_value.toLowerCase().includes(q) ||
        (r.conditions && r.conditions.toLowerCase().includes(q)) ||
        (r.recommendation && r.recommendation.toLowerCase().includes(q))
      );
    });
  }, [report, statusFilter, rowSearch]);

  const handleEvidenceClick = (ev: VerificationEvidenceRef, rowChange: string) => {
    onInspect({
      kind: 'verification-evidence',
      partitionId,
      evidence: ev,
      rowChange,
    });
  };

  /* ========================================================================
     Render Mode A: New Verification Task Composer
     ======================================================================== */
  if (!activeRunId) {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 }}>
        <header className="stage-header">
          <div className="stage-title-group">
            <FileCheck2 size={16} style={{ color: 'var(--accent-primary)' }} />
            <h2 className="stage-title">新建研究任务</h2>
            <div className="segmented-group research-tabs" role="group" aria-label="任务类型">
              <button type="button" className={'segmented-btn ' + (taskType === 'papers' ? 'active' : '')}
                aria-pressed={taskType === 'papers'} onClick={() => setTaskType('papers')}>论文实验对比</button>
              <button type="button" className={'segmented-btn ' + (taskType === 'manuals' ? 'active' : '')}
                aria-pressed={taskType === 'manuals'} onClick={() => setTaskType('manuals')}>双版本核验</button>
            </div>
            {!writable && (
              <span className="badge badge-unverified">
                <Lock size={11} />
                <span>{t('readOnlyMode')}</span>
              </span>
            )}
          </div>
          {!inspectorOpen && (
            <button type="button" className="btn btn-sm" onClick={onToggleInspector}>
              <PanelRightOpen size={13} />
              <span>原文抽屉</span>
            </button>
          )}
        </header>

        <div className="workbench-scroll">
          <div
            style={{
              maxWidth: 880,
              margin: '0 auto',
              display: 'flex',
              flexDirection: 'column',
              gap: 18,
            }}
          >
            {!writable && (
              <div
                className="surface-card"
                style={{
                  borderColor: 'var(--status-unverified-border)',
                  background: 'var(--status-unverified-bg)',
                  display: 'flex',
                  alignItems: 'center',
                  gap: 10,
                }}
              >
                <Lock size={16} style={{ color: 'var(--status-unverified)', flexShrink: 0 }} />
                <div style={{ fontSize: 12.8 }}>
                  当前工作区或您的角色处于<strong>只读模式</strong>：您可在左侧任务列表打开任意已保存的核验报告、定位冻结原文并导出 Markdown / CSV，但暂时无法提交新任务。
                </div>
              </div>
            )}

            {taskType === 'papers' ? (
              <PaperComposer key={partitionId} partitionId={partitionId} versions={sourceVersions} writable={writable}
                onGoToCorpus={onGoToCorpus}
                onSubmit={(created) => {
                  onRunCreatedOrUpdated(created);
                  onSelectRunId(created.id);
                }}
              />
            ) : docVersions.length < 2 ? (
              <div
                className="surface-card"
                style={{ padding: '28px 24px', textAlign: 'center' }}
              >
                <Layers
                  size={34}
                  style={{ color: 'var(--accent-primary)', marginBottom: 8 }}
                />
                <h3 style={{ margin: '0 0 8px', fontSize: 16 }}>
                  需要至少 2 份已入库的技术资料版本（当前 {docVersions.length} 份）
                </h3>
                <p
                  style={{
                    margin: '0 auto 16px',
                    maxWidth: 500,
                    fontSize: 13,
                    color: 'var(--text-secondary)',
                  }}
                >
                  请前往「资料库」上传旧版与新版技术手册（例如 v3.11 与 v3.12 手册），系统会自动生成带 SHA-256 校验的冻结来源版本。
                </p>
                <button type="button" className="btn btn-primary" onClick={onGoToCorpus}>
                  <Plus size={14} />
                  <span>前往资料库上传两版文档</span>
                </button>
              </div>
            ) : (
              <form
                onSubmit={handleStartVerification}
                style={{ display: 'flex', flexDirection: 'column', gap: 16 }}
              >
                {/* Old -> New Side-by-Side Version Selector */}
                <div className="version-pair-grid">
                  <div className="surface-card" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                      <span className="role-tag old">OLD · 旧版基线资料</span>
                      {oldVersionId && (
                        <button
                          type="button"
                          className="btn btn-ghost btn-sm"
                          onClick={() => {
                            const v = docVersions.find((x) => x.id === oldVersionId);
                            if (v) onInspect({ kind: 'source-version', partitionId, version: v });
                          }}
                        >
                          预览原件
                        </button>
                      )}
                    </div>
                    <select
                      className="field-select"
                      value={oldVersionId}
                      onChange={(e) => setOldVersionId(e.target.value)}
                      disabled={!writable}
                    >
                      <option value="">选择旧版资料…</option>
                      {docVersions.map((v) => (
                        <option key={v.id} value={v.id}>
                          {v.label} ({v.original_name} · #{v.sha256.slice(0, 6)})
                        </option>
                      ))}
                    </select>
                    <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
                      <input
                        type="text"
                        className="field-input"
                        placeholder="展示简称（如 v3.11）"
                        value={oldLabel}
                        onChange={(e) => setOldLabel(e.target.value)}
                        disabled={!writable}
                      />
                      <input
                        type="text"
                        className="field-input"
                        placeholder="限定章节（可选）"
                        value={oldScope}
                        onChange={(e) => setOldScope(e.target.value)}
                        disabled={!writable}
                      />
                    </div>
                  </div>

                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      color: 'var(--accent-primary)',
                    }}
                  >
                    <ArrowRight size={20} />
                  </div>

                  <div className="surface-card" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                      <span className="role-tag new">NEW · 新版目标资料</span>
                      {newVersionId && (
                        <button
                          type="button"
                          className="btn btn-ghost btn-sm"
                          onClick={() => {
                            const v = docVersions.find((x) => x.id === newVersionId);
                            if (v) onInspect({ kind: 'source-version', partitionId, version: v });
                          }}
                        >
                          预览原件
                        </button>
                      )}
                    </div>
                    <select
                      className="field-select"
                      value={newVersionId}
                      onChange={(e) => setNewVersionId(e.target.value)}
                      disabled={!writable}
                    >
                      <option value="">选择新版资料…</option>
                      {docVersions.map((v) => (
                        <option key={v.id} value={v.id}>
                          {v.label} ({v.original_name} · #{v.sha256.slice(0, 6)})
                        </option>
                      ))}
                    </select>
                    <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
                      <input
                        type="text"
                        className="field-input"
                        placeholder="展示简称（如 v3.12）"
                        value={newLabel}
                        onChange={(e) => setNewLabel(e.target.value)}
                        disabled={!writable}
                      />
                      <input
                        type="text"
                        className="field-input"
                        placeholder="限定章节（可选）"
                        value={newScope}
                        onChange={(e) => setNewScope(e.target.value)}
                        disabled={!writable}
                      />
                    </div>
                  </div>
                </div>

                {/* Goal & Cutoff Date */}
                <div className="surface-card" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      flexWrap: 'wrap',
                      gap: 8,
                    }}
                  >
                    <label style={{ fontWeight: 600, fontSize: 13 }}>
                      核验目标与待验证主张 (Goal)
                    </label>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12 }}>
                      <span style={{ color: 'var(--text-muted)' }}>生效截止基准日 (可选):</span>
                      <input
                        type="date"
                        className="field-input mono"
                        style={{ width: 'auto', padding: '3px 8px', fontSize: 12 }}
                        value={asOfDate}
                        onChange={(e) => setAsOfDate(e.target.value)}
                        disabled={!writable}
                      />
                    </div>
                  </div>

                  <textarea
                    rows={3}
                    required
                    disabled={!writable}
                    className="field-textarea"
                    placeholder="描述需要对比的接口、参数、兼容性条件或需要证伪的假设…"
                    value={goal}
                    onChange={(e) => setGoal(e.target.value)}
                  />

                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                    {GOAL_TEMPLATES.map((tpl, idx) => (
                      <button
                        key={idx}
                        type="button"
                        disabled={!writable}
                        className="btn btn-sm btn-ghost"
                        onClick={() => setGoal(tpl)}
                      >
                        模板 {idx + 1}
                      </button>
                    ))}
                  </div>
                </div>

                {/* Explicit Outbound Authorization Boundaries */}
                <div className="surface-card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                  <div style={{ fontWeight: 600, fontSize: 13 }}>
                    数据出站授权（默认零外发纯本地字面比对）
                  </div>

                  <label
                    style={{
                      display: 'flex',
                      alignItems: 'flex-start',
                      gap: 10,
                      padding: '10px 12px',
                      borderRadius: 'var(--radius-sm)',
                      background: allowCloud ? 'var(--accent-primary-soft)' : 'var(--bg-inset)',
                      border: `1px solid ${allowCloud ? 'var(--accent-primary-border)' : 'var(--border-subtle)'}`,
                      cursor: writable ? 'pointer' : 'not-allowed',
                    }}
                  >
                    <input
                      type="checkbox"
                      disabled={!writable}
                      checked={allowCloud}
                      onChange={(e) => setAllowCloud(e.target.checked)}
                      style={{ marginTop: 3 }}
                    />
                    <div style={{ flex: 1 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
                        <Cloud size={14} style={{ color: 'var(--accent-primary)' }} />
                        <span>授权使用云端模型 (DeepSeek-Flash) 执行语义核验与独立复审</span>
                      </div>
                      <div style={{ fontSize: 12, color: 'var(--text-secondary)', marginTop: 2 }}>
                        开启后将把命中的相关段落发往 DeepSeek-Flash 完成草拟、ReAct 补证与反向边界审计；不勾选则完全在本机进行结构化字面比对（0 云请求）。
                      </div>
                    </div>
                  </label>

                  <div
                    style={{
                      padding: '10px 12px',
                      borderRadius: 'var(--radius-sm)',
                      background: enableOfficialWeb ? 'var(--role-web-bg)' : 'var(--bg-inset)',
                      border: '1px solid var(--border-subtle)',
                    }}
                  >
                    <label
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 10,
                        cursor: writable ? 'pointer' : 'not-allowed',
                      }}
                    >
                      <input
                        type="checkbox"
                        disabled={!writable}
                        checked={enableOfficialWeb}
                        onChange={(e) => setEnableOfficialWeb(e.target.checked)}
                      />
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
                        <Globe size={14} style={{ color: 'var(--role-web)' }} />
                        <span>授权读取官方网站发布说明 / 在线文档进行交叉验证</span>
                      </div>
                    </label>

                    {enableOfficialWeb && (
                      <div
                        style={{
                          marginTop: 10,
                          display: 'flex',
                          flexDirection: 'column',
                          gap: 8,
                        }}
                      >
                        <div>
                          <label style={{ display: 'block', fontSize: 11.8, marginBottom: 3 }}>
                            指定官方页面 URL（每行一个，最多 6 个 HTTP/HTTPS 链接，抓取后自动保存冻结快照）
                          </label>
                          <textarea
                            rows={2}
                            className="field-textarea mono"
                            placeholder="https://docs.python.org/3.12/whatsnew/3.12.html"
                            value={officialUrlsText}
                            onChange={(e) => setOfficialUrlsText(e.target.value)}
                          />
                        </div>

                        <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12 }}>
                          <input
                            type="checkbox"
                            checked={allowWebSearch}
                            onChange={(e) => setAllowWebSearch(e.target.checked)}
                          />
                          <span>允许在获准官网域名内用公开词搜索（绝不将私有原文拼入搜索词）</span>
                        </label>

                        {allowWebSearch && (
                          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
                            <input
                              type="text"
                              className="field-input"
                              placeholder="公开搜索词（逗号分隔，如 sqlite3 autocommit）"
                              value={publicTermsText}
                              onChange={(e) => setPublicTermsText(e.target.value)}
                            />
                            <input
                              type="text"
                              className="field-input mono"
                              placeholder="允许域名（逗号分隔，如 docs.python.org）"
                              value={allowedDomainsText}
                              onChange={(e) => setAllowedDomainsText(e.target.value)}
                            />
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                </div>

                {formError && (
                  <div
                    style={{
                      padding: '9px 12px',
                      borderRadius: 'var(--radius-sm)',
                      background: 'var(--status-conflict-bg)',
                      border: '1px solid var(--status-conflict-border)',
                      color: 'var(--status-conflict)',
                      fontSize: 12.5,
                    }}
                  >
                    {formError}
                  </div>
                )}

                <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
                  <button
                    type="submit"
                    className="btn btn-primary"
                    style={{ padding: '9px 20px' }}
                    disabled={!writable || submittingRun}
                  >
                    {submittingRun ? (
                      <Loader2 size={14} className="spin" />
                    ) : (
                      <Play size={14} fill="currentColor" />
                    )}
                    <span>提交后台核验任务</span>
                  </button>
                </div>
              </form>
            )}
          </div>
        </div>
      </div>
    );
  }

  /* ========================================================================
     Render Mode B: Active / Completed Verification Run & Audit Matrix
     ======================================================================== */
  const isRunning = run?.status === 'queued' || run?.status === 'running';
  const progressStage = run?.progress?.stage
    ? STAGE_LABELS[run.progress.stage] || run.progress.stage
    : '处理中';

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 }}>
      {/* Stage Top Bar */}
      <header className="stage-header">
        <div className="stage-title-group">
          <FileCheck2 size={16} style={{ color: 'var(--accent-primary)', flexShrink: 0 }} />
          {editMode && report ? (
            <input
              type="text"
              className="field-input"
              style={{ width: 340, padding: '4px 8px' }}
              value={editedTitle}
              onChange={(e) => setEditedTitle(e.target.value)}
            />
          ) : (
            <h2 className="stage-title">
              {report?.title || run?.inputs?.goal || '资料核验报告'}
            </h2>
          )}

          {report && (
            <>
              <span className="badge mono">Rev {report.revision}</span>
              <span
                className={`badge ${
                  report.quality === 'verified' ? 'badge-supported' : 'badge-unverified'
                }`}
              >
                {report.quality === 'verified' ? '全部核实' : '部分核实'}
              </span>
            </>
          )}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
          {report && report.current_revision > 1 && (
            <select
              aria-label="切换报告修订版本"
              className="field-select mono"
              style={{ width: 'auto', padding: '4px 8px', fontSize: 12 }}
              value={report.revision}
              onChange={(e) => void loadArtifact(report.artifact_id, Number(e.target.value))}
            >
              {Array.from({ length: report.current_revision }, (_, i) => i + 1).map((rev) => (
                <option key={rev} value={rev}>
                  第 {rev} 修订 {rev === report.current_revision ? '(当前)' : ''}
                </option>
              ))}
            </select>
          )}

          {report && (
            <>
              <button
                type="button"
                className="btn btn-sm"
                disabled={exportingFormat !== null}
                onClick={() => void handleExport('md')}
              >
                {exportingFormat === 'md' ? (
                  <Loader2 size={12} className="spin" />
                ) : (
                  <Download size={12} />
                )}
                <span>{t('exportMd')}</span>
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={exportingFormat !== null}
                onClick={() => void handleExport('csv')}
              >
                {exportingFormat === 'csv' ? (
                  <Loader2 size={12} className="spin" />
                ) : (
                  <FileSpreadsheet size={12} />
                )}
                <span>{t('exportCsv')}</span>
              </button>
            </>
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
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          {loadingRun && !run && (
            <div style={{ padding: 24, display: 'flex', alignItems: 'center', gap: 8 }}>
              <Loader2 size={16} className="spin" />
              <span>正在恢复核验任务快照与事件流…</span>
            </div>
          )}

          {runError && (
            <div
              className="surface-card"
              style={{
                borderColor: 'var(--status-conflict-border)',
                background: 'var(--status-conflict-bg)',
                color: 'var(--status-conflict)',
              }}
            >
              {runError}
            </div>
          )}

          {/* Live Run Progress or Terminal Failure Banner */}
          {run && isRunning && (
            <div
              className="surface-card"
              style={{
                borderColor: 'var(--accent-primary-border)',
                background: 'var(--accent-primary-soft)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 16,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                <Loader2 size={18} className="spin" style={{ color: 'var(--accent-primary)' }} />
                <div>
                  <div style={{ fontWeight: 600, fontSize: 13.5 }}>
                    后台正在执行核验：{progressStage}
                    {run.progress?.total ? (
                      <span className="mono" style={{ marginLeft: 8 }}>
                        ({run.progress.completed}/{run.progress.total})
                      </span>
                    ) : null}
                  </div>
                  <div style={{ fontSize: 12, color: 'var(--text-secondary)', marginTop: 2 }}>
                    即使切换到其他查阅会话或将窗口最小化至托盘，任务仍会继续运行并实时保存检查点。
                  </div>
                </div>
              </div>
              <button type="button" className="btn btn-danger btn-sm" onClick={handleStopRun}>
                <Square size={12} fill="currentColor" />
                <span>停止核验</span>
              </button>
            </div>
          )}

          {run && (run.status === 'failed' || run.status === 'cancelled') && !report && (
            <div
              className="surface-card"
              style={{
                borderColor: 'var(--status-unverified-border)',
                background: 'var(--status-unverified-bg)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 12,
              }}
            >
              <div>
                <div style={{ fontWeight: 600 }}>
                  {run.status === 'cancelled' ? '该核验任务已被取消' : '核验任务未能完成'}
                </div>
                <div className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                  原因: {run.stop_reason || 'unknown'}{' '}
                  {run.error_code ? `· 错误码: ${run.error_code}` : ''}
                </div>
              </div>
              <button
                type="button"
                className="btn btn-primary btn-sm"
                onClick={() => onSelectRunId(null)}
              >
                新建核验任务
              </button>
            </div>
          )}

          {report?.kind === 'paper_comparison' && (
            <>
              {revisionFeedback && <div role="status" className="paper-soft">{revisionFeedback}</div>}
              <PaperReport
                key={report.artifact_id + ':' + report.revision}
                partitionId={partitionId} report={report} writable={writable}
                cloud={run?.inputs.allow_cloud ?? false}
                highlight={initialArtifactRef?.highlightRowId}
                onInspect={handleEvidenceClick}
                onRevision={(next) => {
                  setReport(next);
                  setRevisionFeedback('已保存为第 ' + next.revision + ' 修订。');
                  if (run) onRunCreatedOrUpdated({ ...run, quality: next.quality === 'verified' ? 'verified' : 'partial',
                    artifact: { id: next.artifact_id, revision: next.revision } });
                }}
                onRecheck={(created) => {
                  onRunCreatedOrUpdated(created);
                  onSelectRunId(created.id);
                }}
              />
            </>
          )}
          {/* Report Metadata, Telemetry & Unresolved Callouts */}
          {report && report.kind !== 'paper_comparison' && (
            <>
              <div
                className="surface-card"
                style={{
                  padding: '12px 16px',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 10,
                }}
              >
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    flexWrap: 'wrap',
                    gap: 10,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
                    <span className="role-tag old">
                      OLD: {report.version_labels?.old || '旧版'}
                    </span>
                    <ArrowRight size={13} style={{ color: 'var(--text-muted)' }} />
                    <span className="role-tag new">
                      NEW: {report.version_labels?.new || '新版'}
                    </span>
                    {report.as_of && (
                      <span className="badge mono">基准日: {report.as_of}</span>
                    )}
                    {run?.budget && (
                      <button
                        type="button"
                        className="btn btn-ghost btn-sm mono"
                        onClick={() => setShowBudgetDetail((v) => !v)}
                      >
                        账本: 模型 {run.budget.used.model ?? 0} 次 · 输入{' '}
                        {(run.budget.used.input_tokens ?? 0).toLocaleString()} tok · 官网{' '}
                        {run.budget.used.web_open ?? 0} 次
                      </button>
                    )}
                  </div>

                  {/* Revision & Re-verify Actions */}
                  {writable && (
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      {selectedRowIds.size > 0 && (
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={handleDeriveReverify}
                        >
                          <RefreshCw size={12} />
                          <span>
                            {t('reverifySelected')} ({selectedRowIds.size})
                          </span>
                        </button>
                      )}

                      {editMode ? (
                        <>
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={() => {
                              setEditMode(false);
                              setRowEdits({});
                              setEditedTitle(report.title);
                            }}
                          >
                            取消修改
                          </button>
                          <button
                            type="button"
                            className="btn btn-primary btn-sm"
                            disabled={savingRevision}
                            onClick={handleSaveRevision}
                          >
                            {savingRevision ? (
                              <Loader2 size={12} className="spin" />
                            ) : (
                              <Save size={12} />
                            )}
                            <span>{t('saveRevision')}</span>
                          </button>
                        </>
                      ) : (
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => setEditMode(true)}
                        >
                          <Edit3 size={12} />
                          <span>修订报告与备注</span>
                        </button>
                      )}
                    </div>
                  )}
                </div>

                {report.goal && (
                  <div style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
                    <strong>核验目标：</strong>
                    {report.goal}
                  </div>
                )}

                <RetrievalDetails title="旧版补查" rounds={report.coverage?.old?.search_rounds} />
                <RetrievalDetails title="新版补查" rounds={report.coverage?.new?.search_rounds} />
                {showBudgetDetail && run?.budget && (
                  <div
                    className="mono"
                    style={{
                      padding: '8px 10px',
                      borderRadius: 'var(--radius-xs)',
                      background: 'var(--bg-inset)',
                      fontSize: 11.5,
                      color: 'var(--text-secondary)',
                      display: 'flex',
                      flexWrap: 'wrap',
                      gap: 14,
                    }}
                  >
                    <span>
                      模型调用: {run.budget.used.model}/{run.budget.limits.model}
                    </span>
                    <span>
                      输入 Tokens: {(run.budget.used.input_tokens ?? 0).toLocaleString()}/
                      {(run.budget.limits.input_tokens ?? 0).toLocaleString()}
                    </span>
                    <span>
                      输出 Tokens: {(run.budget.used.output_tokens ?? 0).toLocaleString()}/
                      {(run.budget.limits.output_tokens ?? 0).toLocaleString()}
                    </span>
                    <span>
                      官网打开: {run.budget.used.web_open}/{run.budget.limits.web_open}
                    </span>
                    <span>
                      活跃耗时: {Math.round(run.budget.used.active_seconds ?? 0)}s
                    </span>
                    {run.budget.unknown_external_calls > 0 && (
                      <span style={{ color: 'var(--status-unverified)' }}>
                        结果未知外部请求: {run.budget.unknown_external_calls}
                      </span>
                    )}
                  </div>
                )}

                {editMode && (
                  <div
                    style={{
                      fontSize: 11.8,
                      color: 'var(--accent-amber)',
                      background: 'var(--accent-amber-soft)',
                      padding: '6px 10px',
                      borderRadius: 'var(--radius-xs)',
                    }}
                  >
                    提示：修改「迁移建议」或「复核备注」会保留原有核实状态；直接手工改动「旧版值 / 新版值 / 适用条件」会将该条目标为「待核实」以保证证据严谨性。
                  </div>
                )}

                {revisionFeedback && (
                  <div style={{ fontSize: 12.5, color: 'var(--accent-primary)' }}>
                    {revisionFeedback}
                  </div>
                )}
              </div>

              {/* Unresolved / Gaps Callout */}
              {report.unresolved && report.unresolved.length > 0 && (
                <div
                  className="surface-card"
                  style={{
                    padding: '10px 14px',
                    borderColor: 'var(--status-unverified-border)',
                    background: 'var(--status-unverified-bg)',
                  }}
                >
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 6,
                      fontWeight: 600,
                      fontSize: 12.5,
                      color: 'var(--status-unverified)',
                      marginBottom: 4,
                    }}
                  >
                    <AlertTriangle size={14} />
                    <span>待人工复核或未覆盖边界 ({report.unresolved.length})</span>
                  </div>
                  <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12.2, color: 'var(--text-primary)' }}>
                    {report.unresolved.map((u, idx) => (
                      <li key={idx}>{u}</li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Filter Bar */}
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  flexWrap: 'wrap',
                  gap: 10,
                }}
              >
                <div className="segmented-group">
                  {(
                    [
                      { id: 'all', label: `全部 (${report.rows.length})` },
                      {
                        id: 'supported',
                        label: `有支持 (${report.rows.filter((r) => r.status === 'supported').length})`,
                      },
                      {
                        id: 'conflict',
                        label: `冲突 (${report.rows.filter((r) => r.status === 'conflict').length})`,
                      },
                      {
                        id: 'unverified',
                        label: `待核实 (${report.rows.filter((r) => r.status === 'unverified').length})`,
                      },
                    ] as const
                  ).map((f) => (
                    <button
                      key={f.id}
                      type="button"
                      className={`segmented-btn ${statusFilter === f.id ? 'active' : ''}`}
                      onClick={() => setStatusFilter(f.id)}
                    >
                      {f.label}
                    </button>
                  ))}
                </div>

                <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 240 }}>
                  <Filter size={13} style={{ color: 'var(--text-muted)' }} />
                  <input
                    type="text"
                    className="field-input"
                    style={{ padding: '4px 9px', fontSize: 12 }}
                    placeholder="按接口名、参数或结论筛选行…"
                    value={rowSearch}
                    onChange={(e) => setRowSearch(e.target.value)}
                  />
                </div>
              </div>

              {/* Audit Comparison Matrix */}
              {loadingReport ? (
                <div style={{ padding: 24, display: 'flex', alignItems: 'center', gap: 8 }}>
                  <Loader2 size={15} className="spin" />
                  <span>正在加载报告修订明细…</span>
                </div>
              ) : (
                <div className="audit-table-wrap version-audit">
                  <table className="audit-table">
                    <thead>
                      <tr>
                        {writable && <th style={{ width: 34 }} title="勾选复查" />}
                        <th style={{ width: 104 }}>状态</th>
                        <th style={{ minWidth: 190 }}>变更项与适用条件</th>
                        <th style={{ minWidth: 180 }}>旧版原文值</th>
                        <th style={{ minWidth: 180 }}>新版原文值</th>
                        <th style={{ minWidth: 200 }}>影响、迁移建议与备注</th>
                        <th style={{ minWidth: 145 }}>冻结原文定位</th>
                      </tr>
                    </thead>
                    <tbody>
                      {filteredRows.length === 0 ? (
                        <tr>
                          <td
                            colSpan={writable ? 7 : 6}
                            style={{
                              padding: 28,
                              textAlign: 'center',
                              color: 'var(--text-muted)',
                            }}
                          >
                            当前筛选条件下没有匹配的核验条目
                          </td>
                        </tr>
                      ) : (
                        filteredRows.map((row) => {
                          const draftRow = rowEdits[row.id];
                          const isSelected =
                            selectedRowIds.has(row.id) ||
                            initialArtifactRef?.highlightRowId === row.id;
                          return (
                            <tr
                              key={row.id}
                              className={`audit-row ${isSelected ? 'selected' : ''}`}
                            >
                              {writable && (
                                <td className="audit-select">
                                  <input
                                    type="checkbox"
                                    aria-label={`勾选复查 ${row.change}`}
                                    checked={selectedRowIds.has(row.id)}
                                    onChange={(e) => {
                                      setSelectedRowIds((prev) => {
                                        const next = new Set(prev);
                                        if (e.target.checked) next.add(row.id);
                                        else next.delete(row.id);
                                        return next;
                                      });
                                    }}
                                  />
                                </td>
                              )}

                              <td className="audit-status">
                                <div style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
                                  {renderStatusBadge(row.status)}
                                  {row.manual_facts && (
                                    <span
                                      className="mono"
                                      style={{ fontSize: 10, color: 'var(--text-muted)' }}
                                    >
                                      人工修订事实
                                    </span>
                                  )}
                                </div>
                              </td>

                              <td className="audit-subject">
                                <div style={{ fontWeight: 600, fontSize: 13 }}>{row.change}</div>
                                {editMode ? (
                                  <input
                                    type="text"
                                    className="field-input"
                                    style={{ marginTop: 6, padding: '4px 7px', fontSize: 12 }}
                                    placeholder="适用条件"
                                    value={draftRow?.conditions ?? row.conditions ?? ''}
                                    onChange={(e) =>
                                      updateRowDraft(row, 'conditions', e.target.value)
                                    }
                                  />
                                ) : (
                                  row.conditions && (
                                    <div
                                      style={{
                                        marginTop: 4,
                                        fontSize: 11.8,
                                        color: 'var(--text-secondary)',
                                      }}
                                    >
                                      条件：{row.conditions}
                                    </div>
                                  )
                                )}
                              </td>

                              <td className="audit-before">
                                {editMode ? (
                                  <textarea
                                    rows={3}
                                    className="field-textarea mono"
                                    style={{ fontSize: 11.8 }}
                                    aria-label={`旧版原文值 ${row.change}`}
                                    value={draftRow?.old_value ?? row.old_value ?? ''}
                                    onChange={(e) =>
                                      updateRowDraft(row, 'old_value', e.target.value)
                                    }
                                  />
                                ) : (
                                  <div className="diff-cell">
                                    {row.old_value || (
                                      <span style={{ color: 'var(--text-muted)' }}>—</span>
                                    )}
                                  </div>
                                )}
                              </td>

                              <td className="audit-after">
                                {editMode ? (
                                  <textarea
                                    rows={3}
                                    className="field-textarea mono"
                                    style={{ fontSize: 11.8 }}
                                    aria-label={`新版原文值 ${row.change}`}
                                    value={draftRow?.new_value ?? row.new_value ?? ''}
                                    onChange={(e) =>
                                      updateRowDraft(row, 'new_value', e.target.value)
                                    }
                                  />
                                ) : (
                                  <div className="diff-cell">
                                    {row.new_value || (
                                      <span style={{ color: 'var(--text-muted)' }}>—</span>
                                    )}
                                  </div>
                                )}
                              </td>

                              <td className="audit-impact">
                                {row.impact && (
                                  <div style={{ fontSize: 12.2, marginBottom: 5 }}>
                                    <span style={{ color: 'var(--text-muted)' }}>影响：</span>
                                    {row.impact}
                                  </div>
                                )}
                                {editMode ? (
                                  <div style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
                                    <input
                                      type="text"
                                      className="field-input"
                                      style={{ padding: '4px 7px', fontSize: 12 }}
                                      placeholder="迁移建议"
                                      value={draftRow?.recommendation ?? row.recommendation ?? ''}
                                      onChange={(e) =>
                                        updateRowDraft(row, 'recommendation', e.target.value)
                                      }
                                    />
                                    <input
                                      type="text"
                                      className="field-input"
                                      style={{ padding: '4px 7px', fontSize: 12 }}
                                      placeholder="人工复核备注"
                                      value={draftRow?.notes ?? row.notes ?? ''}
                                      onChange={(e) => updateRowDraft(row, 'notes', e.target.value)}
                                    />
                                  </div>
                                ) : (
                                  <>
                                    {row.recommendation && (
                                      <div
                                        style={{
                                          fontSize: 12.2,
                                          color: 'var(--accent-primary)',
                                          marginBottom: 4,
                                        }}
                                      >
                                        建议：{row.recommendation}
                                      </div>
                                    )}
                                    {row.notes && (
                                      <div
                                        style={{
                                          fontSize: 11.8,
                                          color: 'var(--accent-amber)',
                                        }}
                                      >
                                        备注：{row.notes}
                                      </div>
                                    )}
                                  </>
                                )}
                              </td>

                              <td className="audit-sources">
                                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5 }}>
                                  {row.evidence && row.evidence.length > 0 ? (
                                    row.evidence.map((ev, eIdx) => (
                                      <button
                                        key={`${ev.span_id}-${eIdx}`}
                                        type="button"
                                        className={`role-tag ${ev.role}`}
                                        style={{ border: '1px solid currentColor' }}
                                        title={ev.excerpt}
                                        onClick={() => handleEvidenceClick(ev, row.change)}
                                      >
                                        {ev.role === 'old'
                                          ? 'OLD 原文'
                                          : ev.role === 'new'
                                            ? 'NEW 原文'
                                            : 'WEB 官网'}
                                      </button>
                                    ))
                                  ) : (
                                    <span
                                      style={{ fontSize: 11.5, color: 'var(--text-muted)' }}
                                    >
                                      无关联引文
                                    </span>
                                  )}
                                </div>
                              </td>
                            </tr>
                          );
                        })
                      )}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
};
