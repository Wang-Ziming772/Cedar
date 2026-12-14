import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  ChevronDown,
  Database,
  FileCheck2,
  FolderPlus,
  Loader2,
  LogOut,
  MessageSquare,
  Moon,
  PanelLeft,
  Plus,
  Search,
  Shield,
  Sun,
  Trash2,
} from 'lucide-react';
import { CedarMark } from './components/CedarMark';
import { CommandPalette } from './components/CommandPalette';
import { EvidenceInspector } from './components/EvidenceInspector';
import { LoginScreen } from './components/LoginScreen';
import { RuntimeStatus } from './components/RuntimeStatus';
import {
  CreateWorkspaceModal,
  WorkspaceGovernanceModal,
} from './components/WorkspaceModals';
import { ApiError, cedarApi } from './lib/api';
import { chatRunStore, useChatRuns } from './lib/chatRunStore';
import { createTranslator, LOCALE_OPTIONS, type LocaleCode } from './lib/i18n';
import type {
  ConversationItem,
  InspectorTarget,
  KnowledgeBaseItem,
  MeResponse,
  PrimarySection,
  SourceVersionItem,
  VerificationRunSnapshot,
} from './lib/types';
import { AskStage } from './views/AskStage';
import { CorpusStage } from './views/CorpusStage';
import { VerificationStage } from './views/VerificationStage';

function readInitialTheme(): 'dark' | 'light' {
  const attr = document.documentElement.getAttribute('data-theme');
  return attr === 'light' ? 'light' : 'dark';
}

function readInitialLocale(): LocaleCode {
  try {
    const saved = localStorage.getItem('cedar.desktop.locale') as LocaleCode | null;
    if (saved && ['zh-CN', 'en', 'ja', 'fr'].includes(saved)) return saved;
  } catch {
    // ignore
  }
  return 'zh-CN';
}

interface ParsedHashRoute {
  section: PrimarySection;
  partitionId?: string;
  itemId?: string;
  artifactId?: string;
  revision?: number;
  highlightRowId?: string;
}

function parseLocationHash(hash: string): ParsedHashRoute | null {
  const raw = hash.replace(/^#\/?/, '');
  if (!raw) return null;
  const [pathPart, queryPart] = raw.split('?');
  const segs = pathPart.split('/').filter(Boolean);
  const params = new URLSearchParams(queryPart || '');

  if (segs[0] === 'verification') {
    return {
      section: 'verify',
      partitionId: segs[1],
      itemId: segs[2],
      artifactId: params.get('artifact') || undefined,
      revision: params.get('revision') ? Number(params.get('revision')) : undefined,
      highlightRowId: params.get('row') || undefined,
    };
  }
  if (segs[0] === 'ask') {
    return { section: 'ask', partitionId: segs[1], itemId: segs[2] };
  }
  if (segs[0] === 'corpus') {
    return { section: 'corpus', partitionId: segs[1], itemId: segs[2] };
  }
  return null;
}

export const App: React.FC = () => {
  const [theme, setTheme] = useState<'dark' | 'light'>(readInitialTheme);
  const [locale, setLocale] = useState<LocaleCode>(readInitialLocale);
  const t = useMemo(() => createTranslator(locale), [locale]);

  /* ── Session & Workspace State ── */
  const [bootstrapping, setBootstrapping] = useState(true);
  const [me, setMe] = useState<MeResponse | null>(null);
  const [activePartitionId, setActivePartitionId] = useState<string | null>(() => {
    try {
      return localStorage.getItem('cedar.desktop.partitionId');
    } catch {
      return null;
    }
  });

  /* ── Navigation & Shell Panes ── */
  const [section, setSection] = useState<PrimarySection>('ask');
  const [railCollapsed, setRailCollapsed] = useState(false);
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [inspectorTarget, setInspectorTarget] = useState<InspectorTarget | null>(null);

  const [wsMenuOpen, setWsMenuOpen] = useState(false);
  const [commandOpen, setCommandOpen] = useState(false);
  const [createWsOpen, setCreateWsOpen] = useState(false);
  const [governanceOpen, setGovernanceOpen] = useState(false);

  /* ── Partition Data ── */
  const [loadedKnowledgeBases, setKnowledgeBases] = useState<KnowledgeBaseItem[]>([]);
  const [loadedConversations, setConversations] = useState<ConversationItem[]>([]);
  const [loadedVerificationRuns, setVerificationRuns] = useState<VerificationRunSnapshot[]>([]);
  const [loadedVerificationWritable, setVerificationWritable] = useState(true);
  const [loadedSourceVersions, setSourceVersions] = useState<SourceVersionItem[]>([]);
  const [loadedWorkspaceKey, setLoadedWorkspaceKey] = useState<string | null>(null);
  const [failedWorkspaceKey, setFailedWorkspaceKey] = useState<string | null>(null);
  const collectionsRequest = useRef<AbortController | null>(null);
  const activePartition = me?.partitions.find((p) => p.id === activePartitionId)
    ?? me?.partitions[0] ?? null;
  const partitionId = activePartition?.id;
  const workspaceKey = me && partitionId ? `${me.user.id}/${partitionId}` : null;
  const activeWorkspace = useRef(workspaceKey);
  useLayoutEffect(() => {
    activeWorkspace.current = workspaceKey;
  }, [workspaceKey]);
  const collectionsReady = Boolean(workspaceKey && loadedWorkspaceKey === workspaceKey);
  const knowledgeBases = collectionsReady ? loadedKnowledgeBases : [];
  const conversations = collectionsReady ? loadedConversations : [];
  const verificationRuns = collectionsReady ? loadedVerificationRuns : [];
  const verificationWritable = collectionsReady && loadedVerificationWritable;
  const sourceVersions = collectionsReady ? loadedSourceVersions : [];

  const [activeConversationId, setActiveConversationId] = useState<string | null>(null);
  const [activeVerificationRunId, setActiveVerificationRunId] = useState<string | null>(null);
  const [initialArtifactRef, setInitialArtifactRef] = useState<{
    artifactId?: string;
    revision?: number;
    highlightRowId?: string;
  } | null>(null);
  const [activeKbId, setActiveKbId] = useState<string | null>(null);
  const [preselectedPair, setPreselectedPair] = useState<{
    oldId?: string;
    newId?: string;
  } | null>(null);

  const chatRuns = useChatRuns();

  const toggleTheme = useCallback(() => {
    setTheme((prev) => {
      const next = prev === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', next);
      try {
        localStorage.setItem('cedar.desktop.theme', next);
      } catch {
        // ignore
      }
      return next;
    });
  }, []);

  const handleChangeLocale = useCallback((loc: LocaleCode) => {
    setLocale(loc);
    try {
      localStorage.setItem('cedar.desktop.locale', loc);
    } catch {
      // ignore
    }
  }, []);

  /* ── Bootstrap Auth Session ── */
  const refreshSession = useCallback(async () => {
    setBootstrapping(true);
    try {
      const session = await cedarApi.getMe();
      setMe(session);

      const hashRoute = parseLocationHash(window.location.hash);
      if (hashRoute) {
        setSection(hashRoute.section);
        if (hashRoute.section === 'verify' && hashRoute.itemId) {
          setActiveVerificationRunId(hashRoute.itemId);
          setInitialArtifactRef({
            artifactId: hashRoute.artifactId,
            revision: hashRoute.revision,
            highlightRowId: hashRoute.highlightRowId,
          });
        } else if (hashRoute.section === 'ask' && hashRoute.itemId) {
          setActiveConversationId(hashRoute.itemId);
        } else if (hashRoute.section === 'corpus' && hashRoute.itemId) {
          setActiveKbId(hashRoute.itemId);
        }
      }

      if (session.partitions.length > 0) {
        setActivePartitionId((prev) => {
          if (
            hashRoute?.partitionId &&
            session.partitions.some((p) => p.id === hashRoute.partitionId)
          ) {
            return hashRoute.partitionId;
          }
          if (prev && session.partitions.some((p) => p.id === prev)) {
            return prev;
          }
          return session.partitions[0].id;
        });
      } else {
        setActivePartitionId(null);
      }
    } catch {
      setMe(null);
    } finally {
      setBootstrapping(false);
    }
  }, []);

  useEffect(() => {
    void refreshSession();
  }, [refreshSession]);

  /* ── Load Partition Scoped Collections ── */
  const loadPartitionCollections = useCallback(async (pid: string) => {
    const scope = activeWorkspace.current;
    if (!scope?.endsWith(`/${pid}`)) return;
    collectionsRequest.current?.abort();
    const request = new AbortController();
    const { signal } = request;
    collectionsRequest.current = request;
    setFailedWorkspaceKey(null);
    const timer = window.setTimeout(() => {
      if (!signal.aborted && collectionsRequest.current === request && activeWorkspace.current === scope) {
        request.abort();
        setFailedWorkspaceKey(scope);
      }
    }, 20000);
    try {
      const [kbs, convs, verRes, versions] = await Promise.all([
        cedarApi.listKnowledgeBases(pid, signal),
        cedarApi.listConversations(pid, signal),
        cedarApi.listVerificationRuns(pid, signal),
        cedarApi.listSourceVersions(pid, undefined, signal),
      ]);
      if (signal.aborted || activeWorkspace.current !== scope) return;
      setKnowledgeBases(kbs);
      setConversations(convs);
      setVerificationRuns(verRes.items);
      setVerificationWritable(verRes.writable);
      setSourceVersions(versions);
      setActiveKbId((prev) => (prev && kbs.some((k) => k.id === prev) ? prev : kbs[0]?.id ?? null));
      setLoadedWorkspaceKey(scope);
    } catch (err) {
      if (signal.aborted || activeWorkspace.current !== scope) return;
      if (err instanceof ApiError && err.status === 401) {
        chatRunStore.reset();
        setLoadedWorkspaceKey(null);
        setMe(null);
      } else {
        setFailedWorkspaceKey(scope);
      }
    } finally {
      window.clearTimeout(timer);
      if (collectionsRequest.current === request) collectionsRequest.current = null;
    }
  }, []);

  useEffect(() => {
    if (!me || !partitionId) return;
    try {
      localStorage.setItem('cedar.desktop.partitionId', partitionId);
    } catch {
      // ignore
    }
    void loadPartitionCollections(partitionId);
    return () => collectionsRequest.current?.abort();
  }, [me, partitionId, loadPartitionCollections]);

  /* ── Sync Hash Links (including exported Markdown/CSV report links) ── */
  useEffect(() => {
    const onHashChange = () => {
      const route = parseLocationHash(window.location.hash);
      if (!route) return;
      if (route.partitionId) setActivePartitionId(route.partitionId);
      setSection(route.section);
      if (route.section === 'verify' && route.itemId) {
        setActiveVerificationRunId(route.itemId);
        setInitialArtifactRef({
          artifactId: route.artifactId,
          revision: route.revision,
          highlightRowId: route.highlightRowId,
        });
      }
    };
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  /* ── Global Desktop Keyboard Shortcuts ── */
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      if (mod && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setCommandOpen((v) => !v);
      } else if (mod && e.key.toLowerCase() === 'b') {
        e.preventDefault();
        setRailCollapsed((v) => !v);
      } else if (mod && e.key === '\\') {
        e.preventDefault();
        setInspectorOpen((v) => !v);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const handleInspect = useCallback((target: InspectorTarget) => {
    setInspectorTarget(target);
    setInspectorOpen(true);
  }, []);

  const handleLogout = async () => {
    try {
      await cedarApi.logout();
    } catch {
      // ignore
    }
    collectionsRequest.current?.abort();
    chatRunStore.reset();
    setLoadedWorkspaceKey(null);
    setMe(null);
  };

  const handleDeleteConversation = async (e: React.MouseEvent, convId: string) => {
    e.stopPropagation();
    if (!activePartitionId) return;
    try {
      await cedarApi.deleteConversation(activePartitionId, convId);
      setConversations((prev) => prev.filter((c) => c.id !== convId));
      if (activeConversationId === convId) {
        setActiveConversationId(null);
      }
    } catch {
      // ignore
    }
  };

  /* ── Startup Loading Splash ── */
  if (bootstrapping) {
    return (
      <div
        style={{
          height: '100vh',
          width: '100vw',
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          gap: 14,
          background: 'var(--bg-frame)',
        }}
      >
        <CedarMark size={38} />
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, color: 'var(--text-secondary)' }}>
          <Loader2 size={15} className="spin" />
          <span>正在连接本机 Cedar 工作台服务…</span>
        </div>
      </div>
    );
  }

  /* ── Unauthenticated Login & Readiness Screen ── */
  if (!me) {
    return (
      <LoginScreen
        locale={locale}
        onChangeLocale={handleChangeLocale}
        theme={theme}
        onToggleTheme={toggleTheme}
        onAuthenticated={() => void refreshSession()}
      />
    );
  }

  const activeConversation =
    conversations.find((c) => c.id === activeConversationId) ?? null;

  const runningChatCount = Object.values(chatRuns).filter(
    (r) => r.status === 'streaming',
  ).length;
  const runningVerifyCount = verificationRuns.filter(
    (r) => r.status === 'queued' || r.status === 'running',
  ).length;
  const totalBackgroundActive = runningChatCount + runningVerifyCount;

  return (
    <div className="cedar-shell">
      {/* ── Top Desktop Window Chrome / Command Bar ── */}
      <header className="cedar-topbar">
        <div className="topbar-left">
          <button
            type="button"
            className="icon-btn"
            onClick={() => setRailCollapsed((v) => !v)}
            title="切换侧边导航栏 (Ctrl+B)"
          >
            <PanelLeft size={15} />
          </button>

          <div className="topbar-brand">
            <CedarMark size={20} />
            <span>{t('appTitle')}</span>
          </div>

          <div className="topbar-divider" />

          {/* Workspace Switcher Dropdown */}
          <div style={{ position: 'relative' }}>
            <button
              type="button"
              className="workspace-pill"
              onClick={() => setWsMenuOpen((v) => !v)}
            >
              <span
                style={{
                  maxWidth: 170,
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}
              >
                {activePartition ? activePartition.name : '新建首个工作区'}
              </span>
              <ChevronDown size={13} style={{ color: 'var(--text-muted)' }} />
            </button>

            {wsMenuOpen && (
              <div
                className="surface-card"
                style={{
                  position: 'absolute',
                  top: 'calc(100% + 6px)',
                  left: 0,
                  width: 250,
                  zIndex: 60,
                  padding: 6,
                  boxShadow: 'var(--shadow-lg)',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 2,
                }}
              >
                <div
                  style={{
                    padding: '4px 8px',
                    fontSize: 10.5,
                    fontWeight: 600,
                    color: 'var(--text-muted)',
                    textTransform: 'uppercase',
                  }}
                >
                  {t('workspaceSwitch')}
                </div>
                {me.partitions.map((p) => (
                  <button
                    key={p.id}
                    type="button"
                    onClick={() => {
                      setActivePartitionId(p.id);
                      setActiveConversationId(null);
                      setActiveVerificationRunId(null);
                      setInspectorTarget(null);
                      setWsMenuOpen(false);
                    }}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      padding: '7px 9px',
                      border: 'none',
                      borderRadius: 'var(--radius-xs)',
                      background:
                        p.id === activePartition?.id ? 'var(--accent-primary-soft)' : 'transparent',
                      color: 'var(--text-primary)',
                      fontSize: 12.5,
                      textAlign: 'left',
                    }}
                  >
                    <span
                      style={{
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {p.name}
                    </span>
                    <span className="mono" style={{ fontSize: 10.5, color: 'var(--text-muted)' }}>
                      {p.role}
                    </span>
                  </button>
                ))}

                <div
                  style={{
                    height: 1,
                    background: 'var(--border-subtle)',
                    margin: '4px 0',
                  }}
                />
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  style={{ justifyContent: 'flex-start' }}
                  onClick={() => {
                    setWsMenuOpen(false);
                    setCreateWsOpen(true);
                  }}
                >
                  <FolderPlus size={13} />
                  <span>{t('createWorkspace')}</span>
                </button>
                {activePartition && (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    style={{ justifyContent: 'flex-start' }}
                    onClick={() => {
                      setWsMenuOpen(false);
                      setGovernanceOpen(true);
                    }}
                  >
                    <Shield size={13} />
                    <span>{t('manageWorkspace')}</span>
                  </button>
                )}
              </div>
            )}
          </div>
        </div>

        {/* Center Command Bar */}
        <button
          type="button"
          className="command-trigger"
          onClick={() => setCommandOpen(true)}
        >
          <span
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 7,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            <Search size={13} />
            <span>{t('commandPlaceholder')}</span>
          </span>
          <span className="kbd-hint">Ctrl K</span>
        </button>

        {/* Right Telemetry, Locale & Theme Controls */}
        <div className="topbar-right">
          <RuntimeStatus />
          {totalBackgroundActive > 0 && (
            <span className="badge badge-supported mono" title="后台正在运行的问答或资料核验任务">
              <Activity size={11} />
              <span>运行中 {totalBackgroundActive}</span>
            </span>
          )}

          {activePartition && (
            <button
              type="button"
              className="icon-btn"
              onClick={() => setGovernanceOpen(true)}
              title={t('manageWorkspace')}
            >
              <Shield size={14} />
            </button>
          )}

          <select
            aria-label="界面语言"
            className="field-select"
            style={{ width: 'auto', padding: '2px 7px', fontSize: 11.5, height: 26 }}
            value={locale}
            onChange={(e) => handleChangeLocale(e.target.value as LocaleCode)}
          >
            {LOCALE_OPTIONS.map((opt) => (
              <option key={opt.code} value={opt.code}>
                {opt.shortLabel} · {opt.label}
              </option>
            ))}
          </select>

          <button
            type="button"
            className="icon-btn"
            onClick={toggleTheme}
            title={theme === 'dark' ? t('themeLight') : t('themeDark')}
          >
            {theme === 'dark' ? <Sun size={14} /> : <Moon size={14} />}
          </button>
        </div>
      </header>

      {/* ── Main Tri-Pane Body ── */}
      <div className="cedar-body">
        {/* Left Navigation & Thread/Task Rail */}
        <nav className={`cedar-rail ${railCollapsed ? 'collapsed' : ''}`} aria-label="主导航">
          <div className="rail-nav-tabs">
            <button
              type="button"
              className={`rail-nav-tab ${section === 'ask' ? 'active' : ''}`}
              onClick={() => setSection('ask')}
            >
              <MessageSquare size={13} />
              <span>{t('navAsk')}</span>
            </button>
            <button
              type="button"
              className={`rail-nav-tab ${section === 'verify' ? 'active' : ''}`}
              onClick={() => setSection('verify')}
            >
              <FileCheck2 size={13} />
              <span>{t('navVerify')}</span>
            </button>
            <button
              type="button"
              className={`rail-nav-tab ${section === 'corpus' ? 'active' : ''}`}
              onClick={() => setSection('corpus')}
            >
              <Database size={13} />
              <span>{t('navCorpus')}</span>
            </button>
          </div>

          {activePartition && (
            <div className="rail-action-row">
              {section === 'ask' && (
                <button
                  type="button"
                  className="rail-primary-btn"
                  onClick={() => setActiveConversationId(null)}
                >
                  <Plus size={14} />
                  <span>{t('newChat')}</span>
                </button>
              )}
              {section === 'verify' && (
                <button
                  type="button"
                  className="rail-primary-btn"
                  onClick={() => {
                    setPreselectedPair(null);
                    setInitialArtifactRef(null);
                    setActiveVerificationRunId(null);
                  }}
                >
                  <Plus size={14} />
                  <span>{t('newVerification')}</span>
                </button>
              )}
              {section === 'corpus' && (
                <button
                  type="button"
                  className="rail-primary-btn"
                  onClick={() => setSection('verify')}
                >
                  <FileCheck2 size={14} />
                  <span>前往研究台</span>
                </button>
              )}
            </div>
          )}

          {/* Contextual List */}
          <div className="rail-list">
            {section === 'ask' && (
              <>
                <div className="rail-section-label">
                  <span>最近查阅会话</span>
                  <span className="mono">{conversations.length}</span>
                </div>
                {conversations.length === 0 ? (
                  <div style={{ padding: '14px 10px', fontSize: 12, color: 'var(--text-muted)' }}>
                    尚无历史会话，直接在右侧提问即可自动保存。
                  </div>
                ) : (
                  conversations.map((conv) => {
                    const runState = chatRuns[conv.id];
                    const streaming = runState?.status === 'streaming';
                    return (
                      <div
                        key={conv.id}
                        role="button"
                        tabIndex={0}
                        className={`rail-item ${activeConversationId === conv.id ? 'active' : ''}`}
                        onClick={() => setActiveConversationId(conv.id)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') setActiveConversationId(conv.id);
                        }}
                      >
                        <div className="rail-item-title-row">
                          <span className="rail-item-title">{conv.title || '新会话'}</span>
                          {streaming ? (
                            <Loader2
                              size={12}
                              className="spin"
                              style={{ color: 'var(--accent-primary)', flexShrink: 0 }}
                            />
                          ) : (
                            <button
                              type="button"
                              className="rail-item-delete"
                              onClick={(e) => void handleDeleteConversation(e, conv.id)}
                              title="删除会话"
                            >
                              <Trash2 size={12} />
                            </button>
                          )}
                        </div>
                        <div className="rail-item-meta">
                          <span className="mono">{conv.retrieval_mode}</span>
                          <span>·</span>
                          <span>
                            {streaming ? runState.stageLabel : `${runState?.messageCount ?? conv.message_count} 条消息`}
                          </span>
                        </div>
                      </div>
                    );
                  })
                )}
              </>
            )}

            {section === 'verify' && (
              <>
                <div className="rail-section-label">
                  <span>研究任务与报告</span>
                  <span className="mono">{verificationRuns.length}</span>
                </div>
                {verificationRuns.length === 0 ? (
                  <div style={{ padding: '14px 10px', fontSize: 12, color: 'var(--text-muted)' }}>
                    在研究台对比论文实验，或核对两版技术资料。
                  </div>
                ) : (
                  verificationRuns.map((vr) => {
                    const running = vr.status === 'queued' || vr.status === 'running';
                    return (
                      <button
                        key={vr.id}
                        type="button"
                        className={`rail-item ${activeVerificationRunId === vr.id ? 'active' : ''}`}
                        onClick={() => {
                          setInitialArtifactRef(null);
                          setActiveVerificationRunId(vr.id);
                        }}
                      >
                        <div className="rail-item-title-row">
                          <span className="rail-item-title">
                            {vr.inputs?.old_label && vr.inputs?.new_label
                              ? `${vr.inputs.old_label} → ${vr.inputs.new_label}`
                              : vr.inputs?.goal || '版本核验'}
                          </span>
                          {running && (
                            <Loader2
                              size={12}
                              className="spin"
                              style={{ color: 'var(--accent-primary)', flexShrink: 0 }}
                            />
                          )}
                        </div>
                        <div className="rail-item-meta">
                          {vr.inputs.task_type === 'paper_comparison' && <span>论文 · {vr.inputs.paper_source_version_ids?.length} 篇</span>}
                          <span className="mono">
                            {vr.status === 'completed'
                              ? vr.quality === 'verified'
                                ? '已核实'
                                : '部分核实'
                              : vr.status}
                          </span>
                          {vr.artifact && (
                            <>
                              <span>·</span>
                              <span className="mono">Rev {vr.artifact.revision}</span>
                            </>
                          )}
                        </div>
                      </button>
                    );
                  })
                )}
              </>
            )}

            {section === 'corpus' && (
              <>
                <div className="rail-section-label">
                  <span>分区知识库</span>
                  <span className="mono">{knowledgeBases.length}</span>
                </div>
                {knowledgeBases.map((kb) => (
                  <button
                    key={kb.id}
                    type="button"
                    className={`rail-item ${activeKbId === kb.id ? 'active' : ''}`}
                    onClick={() => setActiveKbId(kb.id)}
                  >
                    <div className="rail-item-title-row">
                      <span className="rail-item-title">{kb.name}</span>
                    </div>
                    <div className="rail-item-meta mono">
                      <span>
                        {kb.ready_document_count}/{kb.document_count} 篇
                      </span>
                      <span>·</span>
                      <span>{kb.chunk_count} 块</span>
                    </div>
                  </button>
                ))}
              </>
            )}
          </div>

          {/* Rail User Footer */}
          <div className="rail-footer">
            <div style={{ minWidth: 0 }}>
              <div
                style={{
                  fontSize: 12.5,
                  fontWeight: 600,
                  whiteSpace: 'nowrap',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                }}
              >
                {me.user.display_name}
              </div>
              <div className="mono" style={{ fontSize: 10.5, color: 'var(--text-muted)' }}>
                @{me.user.username} {activePartition ? `· ${activePartition.role}` : ''}
              </div>
            </div>
            <button
              type="button"
              className="icon-btn"
              onClick={handleLogout}
              title={t('logout')}
            >
              <LogOut size={14} />
            </button>
          </div>
        </nav>

        {/* Center Workbench Stage */}
        <main className="cedar-stage">
          {!activePartition ? (
            <div
              style={{
                flex: 1,
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                justifyContent: 'center',
                padding: 32,
                textAlign: 'center',
              }}
            >
              <CedarMark size={44} />
              <h2 style={{ margin: '16px 0 8px', fontSize: 20 }}>创建你的第一个研究工作区</h2>
              <p
                style={{
                  margin: '0 0 20px',
                  maxWidth: 440,
                  color: 'var(--text-secondary)',
                  fontSize: 13.5,
                }}
              >
                在这里保存论文、对话和研究报告。创建后，可以添加公开论文链接，也可以上传本地文件。
              </p>
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => setCreateWsOpen(true)}
              >
                <FolderPlus size={15} />
                <span>新建首个工作区</span>
              </button>
            </div>
          ) : !collectionsReady ? (
            <div role="status" style={{
              height: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center',
              gap: 12, padding: 24, color: 'var(--text-secondary)', flexWrap: 'wrap',
            }}>
              {failedWorkspaceKey === workspaceKey ? (
                <>
                  <span>{t('scopeFailure')}</span>
                  <button type="button" className="btn btn-sm"
                    onClick={() => void loadPartitionCollections(activePartition.id)}>
                    {t('scopeRetry')}
                  </button>
                </>
              ) : (
                <><Loader2 size={15} className="spin" /> {t('scopeLoading')}</>
              )}
            </div>
          ) : section === 'ask' ? (
            <AskStage
              versions={sourceVersions}
              key={`${workspaceKey}/${activeConversation?.id ?? 'new'}`}
              partitionId={activePartition.id}
              locale={locale}
              conversation={activeConversation}
              knowledgeBases={knowledgeBases}
              defaultEffort={me.default_reasoning_effort}
              webSearchEnabled={me.web_search_enabled !== false}
              inspectorOpen={inspectorOpen}
              onToggleInspector={() => setInspectorOpen((v) => !v)}
              onInspect={handleInspect}
              onConversationCreated={(conv) => {
                if (activeWorkspace.current !== workspaceKey) return;
                setConversations((prev) => [conv, ...prev.filter((c) => c.id !== conv.id)]);
                setActiveConversationId((prev) => prev ?? conv.id);
              }}
              onConversationUpdated={(conv) => {
                if (activeWorkspace.current !== workspaceKey) return;
                setConversations((prev) =>
                  prev.map((c) => (c.id === conv.id ? { ...c, ...conv } : c)),
                );
              }}
              onGoToCorpus={() => setSection('corpus')}
              onGoToVerify={() => setSection('verify')}
            />
          ) : section === 'verify' ? (
            <VerificationStage
              key={[workspaceKey, activeVerificationRunId, initialArtifactRef?.revision].join('/')}
              partitionId={activePartition.id}
              locale={locale}
              activeRunId={activeVerificationRunId}
              initialArtifactRef={initialArtifactRef}
              writable={verificationWritable}
              sourceVersions={sourceVersions}
              preselectedPair={preselectedPair}
              inspectorOpen={inspectorOpen}
              onToggleInspector={() => setInspectorOpen((v) => !v)}
              onInspect={handleInspect}
              onRunCreatedOrUpdated={(updatedRun) => {
                if (activeWorkspace.current !== workspaceKey) return;
                setVerificationRuns((prev) => {
                  const exists = prev.some((r) => r.id === updatedRun.id);
                  if (!exists) return [updatedRun, ...prev];
                  return prev.map((r) => (r.id === updatedRun.id ? updatedRun : r));
                });
              }}
              onSelectRunId={(runId) => {
                setInitialArtifactRef(null);
                setActiveVerificationRunId(runId);
              }}
              onGoToCorpus={() => setSection('corpus')}
            />
          ) : (
            <CorpusStage
              partitionId={activePartition.id}
              role={activePartition.role}
              knowledgeBases={knowledgeBases}
              activeKbId={activeKbId}
              sourceVersions={sourceVersions}
              inspectorOpen={inspectorOpen}
              onToggleInspector={() => setInspectorOpen((v) => !v)}
              onInspect={handleInspect}
              onSelectKbId={setActiveKbId}
              onRefreshCorpus={() => loadPartitionCollections(activePartition.id)}
              onCompareVersions={(oldId, newId) => {
                setPreselectedPair({ oldId, newId });
                setActiveVerificationRunId(null);
                setSection('verify');
              }}
            />
          )}
        </main>

        {/* Right Contextual Evidence & Frozen Original Inspector */}
        {inspectorOpen && (
          <EvidenceInspector
            target={inspectorTarget}
            title={t('inspectorTitle')}
            emptyHint={t('inspectorEmpty')}
            onClose={() => setInspectorOpen(false)}
          />
        )}
      </div>

      {/* Global Command Palette & Modals */}
      <CommandPalette
        open={commandOpen}
        partitionId={activePartition?.id ?? null}
        placeholder={t('commandPlaceholder')}
        theme={theme}
        onClose={() => setCommandOpen(false)}
        onNavigateSection={setSection}
        onNewConversation={() => {
          setSection('ask');
          setActiveConversationId(null);
        }}
        onNewVerification={() => {
          setSection('verify');
          setActiveVerificationRunId(null);
        }}
        onOpenConversation={(convId) => {
          setSection('ask');
          setActiveConversationId(convId);
        }}
        onOpenKnowledgeBase={(kbId) => {
          setSection('corpus');
          setActiveKbId(kbId);
        }}
        onOpenDocumentId={(docId) => {
          if (!activePartition) return;
          cedarApi
            .listDocuments(activePartition.id)
            .then((docs) => {
              const found = docs.find((d) => d.id === docId);
              if (found) {
                handleInspect({
                  kind: 'document',
                  partitionId: activePartition.id,
                  document: found,
                });
              }
            })
            .catch(() => {});
        }}
        onOpenCreateWorkspace={() => setCreateWsOpen(true)}
        onOpenGovernance={() => setGovernanceOpen(true)}
        onToggleTheme={toggleTheme}
      />

      <CreateWorkspaceModal
        open={createWsOpen}
        onClose={() => setCreateWsOpen(false)}
        onCreated={async (created) => {
          await refreshSession();
          setActivePartitionId(created.id);
          setSection('corpus');
        }}
      />

      <WorkspaceGovernanceModal
        open={governanceOpen}
        user={me.user}
        partition={activePartition}
        knowledgeBases={knowledgeBases}
        onClose={() => setGovernanceOpen(false)}
      />
    </div>
  );
};
