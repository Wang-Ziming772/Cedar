import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  BookOpen,
  Brain,
  Check,
  ChevronDown,
  ChevronRight,
  Database,
  Edit3,
  Globe,
  History,
  Layers,
  Loader2,
  PanelRightOpen,
  RotateCcw,
  Sparkles,
  Square,
} from 'lucide-react';
import { MarkdownView, type CitationItem } from '../components/MarkdownView';
import { ChatEvidence } from '../components/ChatEvidence';
import { FileScope } from '../components/FileScope';
import '../styles/research.css';
import { ApiError, cedarApi } from '../lib/api';
import { chatRunStore, useChatRuns } from '../lib/chatRunStore';
import { createTranslator, LOCALE_OPTIONS, type LocaleCode } from '../lib/i18n';
import { useFollowLatest } from '../lib/useFollowLatest';
import type {
  AgentRunSnapshot,
  ConversationItem,
  InspectorTarget,
  KnowledgeBaseItem,
  MessageItem,
  ReasoningEffort,
  RetrievalMode,
  SourceVersionItem,
} from '../lib/types';

interface AskStageProps {
  partitionId: string;
  locale: LocaleCode;
  conversation: ConversationItem | null;
  knowledgeBases: KnowledgeBaseItem[];
  versions: SourceVersionItem[];
  defaultEffort: ReasoningEffort;
  webSearchEnabled: boolean;
  inspectorOpen: boolean;
  onToggleInspector: () => void;
  onInspect: (target: InspectorTarget) => void;
  onConversationCreated: (conv: ConversationItem) => void;
  onConversationUpdated: (conv: ConversationItem) => void;
  onGoToCorpus: () => void;
  onGoToVerify: () => void;
}

const STARTER_PROMPTS = [
  '这篇论文的核心实验验证了什么？请分开说明原文事实、作者解释和证据不足之处。',
  '找出实验结果表中的主要指标，标明模型、数据集划分、分数和原文页码。',
  '梳理这份手册中的接口参数、默认值和生效条件，标明原文出处。',
];

const PUBLIC_RESEARCH_PROMPTS = [
  '查找并梳理这个主题的代表性论文，比较它们的方法与局限',
  '阅读这篇论文，说明研究问题、主要方法和实验结论',
];

function ThoughtBody({ text, live, latestLabel }: { text: string; live: boolean; latestLabel: string }) {
  const scroll = useFollowLatest(live);
  return (
    <div className="thought-scroll-wrap">
      <div className="thought-body" ref={scroll.viewportRef} tabIndex={0}>
        <div ref={scroll.contentRef}><MarkdownView content={text} /></div>
      </div>
      {scroll.awayFromBottom && (
        <button type="button" className="btn jump-latest" onClick={scroll.jumpToLatest}>
          <ArrowDown size={13} aria-hidden="true" />{latestLabel}
        </button>
      )}
    </div>
  );
}

const ThoughtBlock = React.memo(function ThoughtBlock({ text, isStreaming, isReasoning, title, latestLabel }: {
  text: string;
  isStreaming?: boolean;
  isReasoning?: boolean;
  title: string;
  latestLabel: string;
}) {
  const [expanded, setExpanded] = useState(Boolean(isStreaming));

  useEffect(() => {
    if (isStreaming) {
      setExpanded(true);
    }
  }, [isStreaming]);

  if (!text.trim()) return null;

  return (
    <div className="thought-card">
      <button
        type="button"
        className="thought-toggle"
        aria-expanded={expanded}
        onClick={() => setExpanded((prev) => !prev)}
      >
        {expanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
        <Brain size={13} />
        <span>{title}</span>
        {isReasoning && (
          <span className="mono" style={{ fontWeight: 400, opacity: 0.85 }}>
            · 实时推演中…
          </span>
        )}
      </button>
      {expanded && <ThoughtBody text={text} live={Boolean(isStreaming)} latestLabel={latestLabel} />}
    </div>
  );
});

export const AskStage: React.FC<AskStageProps> = ({
  partitionId,
  locale,
  conversation,
  knowledgeBases,
  versions,
  defaultEffort,
  webSearchEnabled,
  inspectorOpen,
  onToggleInspector,
  onInspect,
  onConversationCreated,
  onConversationUpdated,
  onGoToCorpus,
  onGoToVerify,
}) => {
  const t = createTranslator(locale);
  const allRuns = useChatRuns();
  const activeRun = conversation ? allRuns[conversation.id] : undefined;

  const [messages, setMessages] = useState<MessageItem[]>([]);
  // The latest user message owns the file restriction. A failed first read must
  // not silently turn a scoped follow-up into a query over the whole library.
  const [historyState, setHistoryState] = useState<'loading' | 'ready' | 'failed'>(
    conversation && !activeRun ? 'loading' : 'ready',
  );
  const [historyAttempt, setHistoryAttempt] = useState(0);
  const loadingMessages = historyState === 'loading';
  const [submitting, setSubmitting] = useState(false);
  const submissionPending = useRef(false);
  const canSubmit = !submitting && historyState === 'ready';
  const [hasMoreOlder, setHasMoreOlder] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);

  // Composer state
  const [draft, setDraft] = useState('');
  // App mounts a fresh composer with a loaded workspace for each conversation.
  // The very first render, including a cached turn, must have a coherent scope.
  const publicDraft = !conversation && webSearchEnabled && !knowledgeBases.some((kb) => kb.ready_document_count > 0);
  const [selectedKbIds, setSelectedKbIds] = useState<string[]>(() =>
    conversation?.knowledge_base_ids ?? (publicDraft ? [] : knowledgeBases.map((kb) => kb.id)),
  );
  const [fileIds, setFileIds] = useState<string[]>(activeRun?.documentIds ?? []);
  const [fileLabels, setFileLabels] = useState<Record<string, string>>({});
  const scopeTouched = useRef(false);
  const scopeMenu = useRef<HTMLDivElement>(null);
  const [mode, setMode] = useState<RetrievalMode>(
    webSearchEnabled ? conversation?.retrieval_mode ?? (publicDraft ? 'hybrid' : 'fallback') : 'documents',
  );
  const [effort, setEffort] = useState<ReasoningEffort>(defaultEffort);
  const [responseLang, setResponseLang] = useState<LocaleCode>(locale);
  const [kbMenuOpen, setKbMenuOpen] = useState(false);
  const [composerError, setComposerError] = useState<string | null>(null);

  // Title editing
  const [editingTitle, setEditingTitle] = useState(false);
  const [titleInput, setTitleInput] = useState(conversation?.title ?? '');

  const isComposingRef = useRef(false);
  const chatScroll = useFollowLatest();
  const olderRequest = useRef<AbortController | null>(null);
  const initialHistoryLoaded = useRef(false);
  const completedRequestId = activeRun?.status === 'completed' ? activeRun.clientRequestId : null;
  const conversationId = conversation?.id;
  const lastTurn = messages[messages.length - 1];
  const retryCandidate = activeRun
    ? (['cancelled', 'interrupted', 'error'].includes(activeRun.status) ? activeRun.runId : null)
    : (lastTurn?.role === 'user' ? lastTurn.run_id : null);
  const [recoverable, setRecoverable] = useState<AgentRunSnapshot | null>(null);

  useEffect(() => {
    setRecoverable(null);
    if (!retryCandidate) return;
    const request = new AbortController();
    let pending: ReturnType<typeof setTimeout> | undefined;
    const inspect = async (attempt: number) => {
      try {
        const run = await cedarApi.getAgentRun(partitionId, retryCandidate, request.signal);
        if (request.signal.aborted || run.conversation_id !== conversationId) return;
        if (run.can_retry_evidence) setRecoverable(run);
        else if (run.status === 'running' && attempt < 3) {
          pending = setTimeout(() => void inspect(attempt + 1), 400);
        }
      } catch {
        // No replay without a confirmed server-side receipt.
      }
    };
    void inspect(0);
    return () => { request.abort(); clearTimeout(pending); };
  }, [partitionId, conversationId, retryCandidate]);

  useEffect(() => {
    setEffort(defaultEffort);
  }, [defaultEffort]);

  useEffect(() => {
    setResponseLang(locale);
  }, [locale]);

  useEffect(() => {
    if (!webSearchEnabled) setMode('documents');
  }, [webSearchEnabled]);

  useEffect(() => {
    if (!kbMenuOpen) return;
    const closeOutside = (e: PointerEvent) => {
      if (!scopeMenu.current?.contains(e.target as Node)) setKbMenuOpen(false);
    };
    const escape = (e: KeyboardEvent) => { if (e.key === 'Escape') setKbMenuOpen(false); };
    document.addEventListener('pointerdown', closeOutside);
    document.addEventListener('keydown', escape);
    return () => {
      document.removeEventListener('pointerdown', closeOutside);
      document.removeEventListener('keydown', escape);
    };
  }, [kbMenuOpen]);

  useEffect(() => {
    if (!conversationId || (!completedRequestId && initialHistoryLoaded.current)) return;
    const request = new AbortController();
    const needsScope = !initialHistoryLoaded.current && !activeRun;
    if (needsScope) setHistoryState('loading');
    const timer = window.setTimeout(() => {
      request.abort();
      if (needsScope) setHistoryState('failed');
    }, 20000);
    void cedarApi
      .getMessages(partitionId, conversationId, {
        limit: 50,
        direction: 'latest',
        signal: request.signal,
      })
      .then((items) => {
        if (request.signal.aborted) return;
        if (!scopeTouched.current && !initialHistoryLoaded.current) {
          const last = [...items].reverse().find((msg) => msg.role === 'user');
          setFileIds(activeRun?.documentIds ?? last?.document_ids ?? []);
        }
        initialHistoryLoaded.current = true;
        setHistoryState('ready');
        if (completedRequestId) {
          const refreshedIds = new Set(items.map((m) => m.id));
          setMessages((prev) => [...prev.filter((m) => !refreshedIds.has(m.id)), ...items]);
        } else {
          setMessages(items);
        }
        setHasMoreOlder((prev) => Boolean(completedRequestId && prev) || items.length >= 50);
      })
      .catch(() => {
        // A failed refresh with a known scope can still use the received stream.
        if (!request.signal.aborted && needsScope) setHistoryState('failed');
      })
      .finally(() => window.clearTimeout(timer));
    return () => {
      window.clearTimeout(timer);
      request.abort();
    };
  }, [partitionId, conversationId, completedRequestId, historyAttempt]);

  useEffect(() => () => olderRequest.current?.abort(), []);

  const handleLoadOlder = async () => {
    if (!conversation || messages.length === 0 || olderRequest.current) return;
    const request = new AbortController();
    olderRequest.current = request;
    setLoadingOlder(true);
    try {
      const oldestId = messages[0].id;
      const older = await cedarApi.getMessages(partitionId, conversation.id, {
        cursor: oldestId,
        limit: 50,
        direction: 'before',
        signal: request.signal,
      });
      if (request.signal.aborted) return;
      if (older.length < 50) {
        setHasMoreOlder(false);
      }
      if (older.length > 0) {
        setMessages((prev) => {
          const existingIds = new Set(prev.map((m) => m.id));
          return [...older.filter((m) => !existingIds.has(m.id)), ...prev];
        });
      }
    } catch {
      // Keep history that was already loaded.
    } finally {
      olderRequest.current = null;
      if (!request.signal.aborted) setLoadingOlder(false);
    }
  };

  const handleSaveTitle = async () => {
    if (!conversation || !titleInput.trim()) {
      setEditingTitle(false);
      return;
    }
    try {
      const updated = await cedarApi.updateConversation(partitionId, conversation.id, {
        title: titleInput.trim(),
      });
      onConversationUpdated(updated);
    } catch {
      // ignore
    } finally {
      setEditingTitle(false);
    }
  };

  const submitPrompt = async (
    textToSend: string,
    opts?: { allowSupplement?: boolean; continuationOfRunId?: string; retryFromRunId?: string },
  ) => {
    const content = textToSend.trim();
    if (!content || !canSubmit || submissionPending.current || activeRun?.status === 'streaming') return;
    if (fileIds.length > 0 && !selectedKbIds.length) {
      setComposerError('请重新选中这些文件所在的知识库，或清除文件限定。');
      return;
    }
    const sessionGeneration = chatRunStore.getSessionGeneration();
    if (selectedKbIds.length === 0 && mode !== 'hybrid') {
      setComposerError('请至少选择一个知识库后再发送提问。');
      return;
    }

    // The stream store cannot reject a second Enter before creation has
    // returned a conversation ID. Lock this composer across that gap.
    submissionPending.current = true;
    setSubmitting(true);
    setComposerError(null);
    let targetConv = conversation;

    try {
      if (!targetConv) {
        targetConv = await cedarApi.createConversation(partitionId, {
          knowledge_base_ids: selectedKbIds,
          retrieval_mode: mode,
        });
        onConversationCreated(targetConv);
      } else if (
        targetConv.retrieval_mode !== mode ||
        targetConv.knowledge_base_ids.join(',') !== selectedKbIds.join(',')
      ) {
        try {
          targetConv = await cedarApi.updateConversation(partitionId, targetConv.id, {
            retrieval_mode: mode,
            knowledge_base_ids: selectedKbIds,
          });
          onConversationUpdated(targetConv);
        } catch {
          // Proceed with message-level overrides
        }
      }

      const convId = targetConv.id;
      chatScroll.jumpToLatest();
      setKbMenuOpen(false);
      if (!opts?.retryFromRunId) setDraft('');

      void chatRunStore.startStream({
        sessionGeneration,
        partitionId,
        conversationId: convId,
        content,
        knowledgeBaseIds: selectedKbIds,
        documentIds: fileIds,
        retrievalMode: mode,
        reasoningEffort: effort,
        responseLanguage: responseLang,
        allowSupplement: opts?.allowSupplement,
        continuationOfRunId: opts?.continuationOfRunId,
        retryFromRunId: opts?.retryFromRunId,
        onConversationTitle: (cid, newTitle) => {
          if (targetConv && targetConv.id === cid) {
            onConversationUpdated({ ...targetConv, title: newTitle });
          }
        },
      });
    } catch (err) {
      setComposerError(err instanceof ApiError ? err.message : '无法创建或发送会话请求。');
    } finally {
      submissionPending.current = false;
      setSubmitting(false);
    }
  };

  const handleComposerKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (isComposingRef.current || e.nativeEvent.isComposing || e.keyCode === 229) {
      return;
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (activeRun?.status !== 'streaming') {
        void submitPrompt(draft);
      }
    }
  };

  const toggleKbId = (kbId: string) => {
    setComposerError(null);
    setSelectedKbIds((prev) => {
      if (prev.includes(kbId)) {
        return prev.length > 1 || mode === 'hybrid' ? prev.filter((id) => id !== kbId) : prev;
      }
      return [...prev, kbId];
    });
  };

  const handleCitationSelect = useCallback((cit: CitationItem) => {
    onInspect({
      kind: 'citation',
      partitionId,
      citation: cit,
    });
  }, [onInspect, partitionId]);

  // Deduplicate optimistic user prompt if already persisted in messages
  const showStreamingTurn =
    activeRun &&
    !messages.some(
      (m) =>
        (activeRun.assistantMessageId && m.id === activeRun.assistantMessageId) ||
        (activeRun.runId && m.run_id === activeRun.runId && m.role === 'assistant'),
    );

  const userMessagePersisted =
    activeRun &&
    activeRun.userMessageId &&
    messages.some((m) => m.id === activeRun.userMessageId);

  const retryFiles = activeRun?.documentIds ?? lastTurn?.document_ids ?? [];
  const sameFiles = retryFiles.length === fileIds.length && fileIds.every((id) => retryFiles.includes(id));
  const canReuse = recoverable && recoverable.id === retryCandidate
    && sameFiles && mode === recoverable.retrieval_mode
    && selectedKbIds.length === recoverable.knowledge_base_ids.length
    && selectedKbIds.every((id) => recoverable.knowledge_base_ids.includes(id));
  const retryControl = canReuse && retryCandidate && (
    <button type="button" className="btn btn-sm btn-primary" disabled={!canSubmit}
      title="仅复用上次已选的本地证据，先校验范围和原文，再生成完整回答"
      onClick={() => void submitPrompt(activeRun?.userPrompt ?? lastTurn.content, { retryFromRunId: retryCandidate })}>
      <RotateCcw size={13} /> 用原证据重新回答
    </button>
  );

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 }}>
      {/* Stage Top Bar */}
      <header className="stage-header">
        <div className="stage-title-group">
          {conversation ? (
            editingTitle ? (
              <input
                type="text"
                autoFocus
                className="field-input"
                style={{ width: 280, padding: '3px 8px' }}
                value={titleInput}
                onChange={(e) => setTitleInput(e.target.value)}
                onBlur={handleSaveTitle}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.nativeEvent.isComposing) void handleSaveTitle();
                  if (e.key === 'Escape') setEditingTitle(false);
                }}
              />
            ) : (
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                <h2 className="stage-title">{conversation.title || '未命名会话'}</h2>
                <button
                  type="button"
                  className="icon-btn"
                  style={{ width: 24, height: 24 }}
                  onClick={() => { setTitleInput(conversation.title); setEditingTitle(true); }}
                  title="重命名会话"
                >
                  <Edit3 size={12} />
                </button>
              </div>
            )
          ) : (
            <h2 className="stage-title">{t('navAsk')}</h2>
          )}

          <span className="badge mono">
            {mode === 'documents'
              ? t('modeDocuments')
              : mode === 'hybrid'
                ? t('modeHybrid')
                : t('modeFallback')}
          </span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <button
            type="button"
            className="btn btn-sm btn-ghost"
            onClick={onGoToVerify}
            title="对照论文实验或核验两版资料"
          >
            <Layers size={13} />
            <span>打开研究台</span>
          </button>
          {!inspectorOpen && (
            <button
              type="button"
              className="btn btn-sm"
              onClick={onToggleInspector}
              title="打开原文与证据核对抽屉"
            >
              <PanelRightOpen size={13} />
              <span>原文抽屉</span>
            </button>
          )}
        </div>
      </header>

      {/* Main Scroll Canvas */}
      <div className="chat-scroll" ref={chatScroll.viewportRef} tabIndex={0}>
        {!conversation && !activeRun ? (
          /* Operational Launchpad */
          <div
            style={{
              maxWidth: 740,
              margin: '28px auto 12px',
              display: 'flex',
              flexDirection: 'column',
              gap: 20,
            }}
          >
            <div>
              <div
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 6,
                  fontSize: 11.5,
                  fontWeight: 600,
                  color: 'var(--accent-primary)',
                  marginBottom: 6,
                }}
              >
                <Sparkles size={13} />
                <span>查阅论文与技术文档</span>
              </div>
              <h1
                style={{
                  margin: '0 0 6px',
                  fontSize: 22,
                  fontWeight: 650,
                  letterSpacing: '-0.02em',
                }}
              >
                {webSearchEnabled && !knowledgeBases.some((kb) => kb.ready_document_count > 0)
                  ? '想研究什么问题，或阅读哪篇论文？'
                  : '你想核对哪个结论或数字？'}
              </h1>
              <p style={{ margin: 0, color: 'var(--text-secondary)', fontSize: 13.5 }}>
                {webSearchEnabled && !knowledgeBases.some((kb) => kb.ready_document_count > 0)
                  ? '输入问题或论文链接，即可从公开来源开始研究。也可以在资料库添加本地文档。'
                  : knowledgeBases.length === 0
                    ? '当前仅支持文档查阅，请先到资料库创建知识库并上传文档。'
                    : '可以在下方限定查阅文件。对比多篇论文的实验或核对两版手册，请打开研究台。'}
              </p>
            </div>

            {/* Retrieval Mode Cards */}
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))',
                gap: 10,
              }}
            >
              {(
                [
                  {
                    id: 'documents' as RetrievalMode,
                    title: t('modeDocuments'),
                    desc: t('modeDocumentsDesc'),
                    icon: <BookOpen size={14} />,
                  },
                  {
                    id: 'fallback' as RetrievalMode,
                    title: t('modeFallback'),
                    desc: t('modeFallbackDesc'),
                    icon: <Sparkles size={14} />,
                  },
                  {
                    id: 'hybrid' as RetrievalMode,
                    title: t('modeHybrid'),
                    desc: t('modeHybridDesc'),
                    icon: <Globe size={14} />,
                  },
                ] as const
              ).filter((card) => webSearchEnabled || card.id === 'documents').map((card) => {
                const active = mode === card.id;
                return (
                  <button
                    key={card.id}
                    type="button"
                    onClick={() => setMode(card.id)}
                    className="surface-card"
                    style={{
                      textAlign: 'left',
                      borderColor: active ? 'var(--accent-primary)' : undefined,
                      background: active ? 'var(--accent-primary-soft)' : undefined,
                    }}
                  >
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        fontWeight: 600,
                        fontSize: 13,
                        color: active ? 'var(--accent-primary)' : 'var(--text-primary)',
                      }}
                    >
                      <span style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                        {card.icon}
                        {card.title}
                      </span>
                      {active && <Check size={13} />}
                    </div>
                    <div
                      style={{
                        marginTop: 5,
                        fontSize: 11.8,
                        color: 'var(--text-secondary)',
                        lineHeight: 1.45,
                      }}
                    >
                      {card.desc}
                    </div>
                  </button>
                );
              })}
            </div>

            {/* Starter Prompts */}
            <div style={{ display: 'flex', flexDirection: 'column', gap: 7 }}>
              <div
                style={{
                  fontSize: 11.5,
                  fontWeight: 600,
                  color: 'var(--text-muted)',
                }}
              >
                常用查阅指令示例
              </div>
              {(webSearchEnabled && !knowledgeBases.some((kb) => kb.ready_document_count > 0)
                ? PUBLIC_RESEARCH_PROMPTS : STARTER_PROMPTS).map((sp, idx) => (
                <button
                  key={idx}
                  type="button"
                  className="surface-card"
                  style={{
                    padding: '9px 13px',
                    textAlign: 'left',
                    fontSize: 12.8,
                    color: 'var(--text-secondary)',
                  }}
                  onClick={() => setDraft(sp)}
                >
                  {sp}
                </button>
              ))}
            </div>
          </div>
        ) : (
          /* Conversation Thread */
          <div className="chat-thread" ref={chatScroll.contentRef}>
            {hasMoreOlder && (
              <div style={{ display: 'flex', justifyContent: 'center' }}>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={handleLoadOlder}
                  disabled={loadingOlder}
                >
                  {loadingOlder ? <Loader2 size={12} className="spin" /> : <History size={12} />}
                  <span>加载更早历史消息</span>
                </button>
              </div>
            )}

            {loadingMessages && messages.length === 0 && (
              <div
                style={{
                  padding: 24,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  gap: 8,
                  color: 'var(--text-muted)',
                }}
              >
                <Loader2 size={15} className="spin" />
                <span>正在读取会话历史与思考记录…</span>
              </div>
            )}

            {messages.map((msg) =>
              msg.role === 'user' ? (
                <div key={msg.id} className="turn-user">
                  {msg.content}
                </div>
              ) : (
                <div key={msg.id} className="turn-assistant">
                  {msg.reasoning_content && (
                    <ThoughtBlock text={msg.reasoning_content} title={t('reasoningTitle')} latestLabel={t('latestThought')} />
                  )}

                  <MarkdownView
                    content={msg.content}
                    citations={msg.citations}
                    onSelectCitation={handleCitationSelect}
                  />

                  <ChatEvidence partitionId={partitionId} citations={msg.citations}
                    checks={msg.fact_checks} path={msg.evidence_path} onInspect={onInspect} />

                  {msg.citations && msg.citations.length > 0 && (
                    <div className="citation-strip">
                      {msg.citations.map((cit) => (
                        <button
                          key={`${msg.id}-${cit.source_id}`}
                          type="button"
                          className="citation-card-chip"
                          onClick={() => handleCitationSelect(cit)}
                        >
                          <span className="mono" style={{ color: 'var(--accent-primary)', fontWeight: 600 }}>
                            {cit.source_id}
                          </span>
                          <span
                            style={{
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                              whiteSpace: 'nowrap',
                            }}
                          >
                            {cit.title}
                          </span>
                          {cit.page && <span className="mono">P.{cit.page}</span>}
                        </button>
                      ))}
                    </div>
                  )}

                  {msg.supplement && typeof msg.supplement.prompt === 'string' && msg.run_id && (
                    <div
                      className="surface-card"
                      style={{
                        marginTop: 6,
                        padding: '9px 12px',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 10,
                      }}
                    >
                      <span style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
                        {String(msg.supplement.prompt)}
                      </span>
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        onClick={() =>
                          submitPrompt('请继续补充检索并完善上述回答', {
                            allowSupplement: true,
                            continuationOfRunId: msg.run_id ?? undefined,
                          })
                        }
                      >
                        继续补充核查
                      </button>
                    </div>
                  )}
                </div>
              ),
            )}

            {/* Active / Interrupted / Cancelled / Error Stream Turn */}
            {!activeRun && retryControl && (
              <div className="paper-actions">
                <small>上次未完成，已保存本地证据位置。</small>
                {retryControl}
              </div>
            )}
            {showStreamingTurn && activeRun && (
              <>
                {!userMessagePersisted && (
                  <div className="turn-user">{activeRun.userPrompt}</div>
                )}
                <div className="turn-assistant">
                  {activeRun.status === 'streaming' && (
                    <div className="live-status-bar">
                      <span className="pulse-dot" />
                      <span style={{ fontWeight: 600 }}>{activeRun.stageLabel}</span>
                      {activeRun.stageDetail && activeRun.stageDetail !== activeRun.stageLabel && (
                        <span style={{ opacity: 0.85 }}>· {activeRun.stageDetail}</span>
                      )}
                    </div>
                  )}

                  {activeRun.reasoningText && (
                    <ThoughtBlock
                      key={activeRun.clientRequestId}
                      text={activeRun.reasoningText}
                      isStreaming={activeRun.status === 'streaming'}
                      isReasoning={activeRun.status === 'streaming' && !activeRun.answerText}
                      title={t('reasoningTitle')}
                      latestLabel={t('latestThought')}
                    />
                  )}

                  {activeRun.answerText && (
                    <MarkdownView
                      content={activeRun.answerText}
                      citations={activeRun.citations}
                      onSelectCitation={handleCitationSelect}
                    />
                  )}

                  {activeRun.status === 'completed' && (
                    <ChatEvidence partitionId={partitionId} citations={activeRun.citations}
                      checks={activeRun.factChecks} path={activeRun.evidencePath} onInspect={onInspect} />
                  )}
                  {activeRun.citations.length > 0 && (
                    <div className="citation-strip">
                      {activeRun.citations.map((cit) => (
                        <button
                          key={`live-${cit.source_id}`}
                          type="button"
                          className="citation-card-chip"
                          onClick={() => handleCitationSelect(cit)}
                        >
                          <span className="mono" style={{ color: 'var(--accent-primary)', fontWeight: 600 }}>
                            {cit.source_id}
                          </span>
                          <span
                            style={{
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                              whiteSpace: 'nowrap',
                            }}
                          >
                            {cit.title}
                          </span>
                        </button>
                      ))}
                    </div>
                  )}

                  {(activeRun.status === 'cancelled' ||
                    activeRun.status === 'interrupted' ||
                    activeRun.status === 'error') && (
                    <div
                      className="surface-card"
                      style={{
                        borderColor:
                          activeRun.status === 'cancelled'
                            ? 'var(--border-default)'
                            : 'var(--status-unverified-border)',
                        background:
                          activeRun.status === 'cancelled'
                            ? 'var(--bg-surface)'
                            : 'var(--status-unverified-bg)',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 12,
                        padding: '10px 14px',
                      }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12.5 }}>
                        <AlertTriangle size={15} style={{ color: 'var(--status-unverified)' }} />
                        <span>
                          {activeRun.status === 'cancelled'
                            ? '已停止本次生成，上方保留了已接收到的内容。'
                            : activeRun.errorMessage || '流响应中断，请确认状态后重试。'}
                        </span>
                      </div>
                      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                        {retryControl}
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => chatRunStore.clearRun(activeRun.conversationId)}
                        >
                          关闭提示
                        </button>
                        <button
                          type="button"
                          className={'btn btn-sm' + (canReuse ? '' : ' btn-primary')}
                          onClick={() => {
                            const promptToRetry = activeRun.userPrompt;
                            chatRunStore.clearRun(activeRun.conversationId);
                            void submitPrompt(promptToRetry);
                          }}
                        >
                          <RotateCcw size={12} />
                          <span>{canReuse ? '重新检索' : '重新提交'}</span>
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              </>
            )}
          </div>
        )}
      </div>

      {chatScroll.awayFromBottom && (
        <div className="chat-jump-anchor">
          <button type="button" className="btn jump-latest" onClick={chatScroll.jumpToLatest}>
            <ArrowDown size={14} aria-hidden="true" />{t('backToBottom')}
          </button>
        </div>
      )}

      {/* Docked Composer */}
        <div className="composer-dock">
          <div className="composer-box">
            {historyState === 'failed' && (
              <div className="history-recovery" role="alert">
                <span>{t('historyScopeFailure')}</span>
                <button type="button" className="btn btn-sm"
                  onClick={() => setHistoryAttempt((attempt) => attempt + 1)}>
                  <RotateCcw size={13} /> {t('historyRetry')}
                </button>
              </div>
            )}
            {composerError && (
              <div
                style={{
                  padding: '6px 12px',
                  fontSize: 12,
                  color: 'var(--status-conflict)',
                  borderBottom: '1px solid var(--border-subtle)',
                }}
              >
                {composerError}
              </div>
            )}

            {fileIds.length > 0 && (
              <div className="scope-choices">
                {fileIds.map((id) => {
                  const name = fileLabels[id] || versions.find((v) => v.document_id === id)?.original_name || '所选文件 ' + id.slice(0, 6);
                  return <button type="button" key={id} title={'移除范围限定 · ' + name}
                    onClick={() => { scopeTouched.current = true; setFileIds((prev) => prev.filter((v) => v !== id)); setComposerError(null); }}>
                    <span>{name}</span> ×
                  </button>;
                })}
              </div>
            )}
            <textarea
              className="composer-textarea"
              rows={2}
              placeholder={t('composerPlaceholder')}
              value={draft}
              readOnly={submitting}
              aria-busy={submitting}
              onChange={(e) => setDraft(e.target.value)}
              onCompositionStart={() => {
                isComposingRef.current = true;
              }}
              onCompositionEnd={() => {
                isComposingRef.current = false;
              }}
              onKeyDown={handleComposerKeyDown}
            />

            <div className="composer-toolbar">
              <div className="composer-controls-left">
                {/* Knowledge Base Scope Selector */}
                <div ref={scopeMenu} style={{ position: 'relative' }}>
                  <button
                    type="button"
                    className="btn btn-sm"
                    aria-expanded={kbMenuOpen}
                    onClick={() => setKbMenuOpen((v) => !v)}
                  >
                    <Database size={12} style={{ color: 'var(--accent-primary)' }} />
                    <span>
                      {mode === 'hybrid' && selectedKbIds.length === 0
                        ? t('publicSources')
                        : `知识库 (${selectedKbIds.length}/${knowledgeBases.length})`}
                    </span>
                    <ChevronDown size={11} />
                  </button>

                  {kbMenuOpen && (
                    <div
                      className="surface-card"
                      style={{
                        position: 'absolute',
                        bottom: 'calc(100% + 6px)',
                        left: 0,
                        width: 'min(360px, 68vw)',
                        maxHeight: 'min(65vh, 540px)',
                        overflowY: 'auto',
                        zIndex: 40,
                        boxShadow: 'var(--shadow-lg)',
                        padding: '8px',
                        display: 'flex',
                        flexDirection: 'column',
                        gap: 4,
                      }}
                    >
                      <div
                        style={{
                          fontSize: 11,
                          fontWeight: 600,
                          color: 'var(--text-muted)',
                          padding: '2px 6px',
                        }}
                      >
                        限定本次查阅的知识库范围
                      </div>
                      {knowledgeBases.length === 0 && (
                        <button type="button" className="btn btn-sm btn-ghost" onClick={onGoToCorpus}>
                          前往资料库添加文档
                        </button>
                      )}
                      {knowledgeBases.map((kb) => {
                        const checked = selectedKbIds.includes(kb.id);
                        return (
                          <button
                            key={kb.id}
                            type="button"
                            onClick={() => toggleKbId(kb.id)}
                            style={{
                              display: 'flex',
                              alignItems: 'center',
                              justifyContent: 'space-between',
                              gap: 8,
                              padding: '6px 8px',
                              border: 'none',
                              borderRadius: 'var(--radius-xs)',
                              background: checked ? 'var(--accent-primary-soft)' : 'transparent',
                              color: 'var(--text-primary)',
                              fontSize: 12.2,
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
                              {kb.name}
                            </span>
                            <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                              {kb.ready_document_count} 篇 {checked ? '✓' : ''}
                            </span>
                          </button>
                        );
                      })}
                      <FileScope partitionId={partitionId} ids={fileIds}
                        libraries={knowledgeBases.filter((kb) => selectedKbIds.includes(kb.id))}
                        onChange={(ids, item) => {
                          scopeTouched.current = true;
                          setFileIds(ids);
                          if (item) setFileLabels((prev) => ({ ...prev, [item.id]: item.label }));
                          setComposerError(null);
                        }} />
                    </div>
                  )}
                </div>

                {/* Retrieval Mode Segmented Control */}
                <div className="segmented-group" role="group" aria-label="检索模式">
                  {(
                    [
                      { id: 'documents', label: t('modeDocuments') },
                      { id: 'fallback', label: t('modeFallback') },
                      { id: 'hybrid', label: t('modeHybrid') },
                    ] as const
                  ).filter((m) => webSearchEnabled || m.id === 'documents').map((m) => (
                    <button
                      key={m.id}
                      type="button"
                      className={`segmented-btn ${mode === m.id ? 'active' : ''}`}
                      onClick={() => setMode(m.id)}
                    >
                      {m.label}
                    </button>
                  ))}
                </div>

                {/* Reasoning Effort: low / high / max */}
                <div className="segmented-group" role="group" aria-label="思考强度">
                  {(['low', 'high', 'max'] as ReasoningEffort[]).map((level) => (
                    <button
                      key={level}
                      type="button"
                      className={`segmented-btn mono ${effort === level ? 'effort-active' : ''}`}
                      onClick={() => setEffort(level)}
                      title={`DeepSeek 思考档位: ${level}`}
                    >
                      {level === 'low'
                        ? t('effortLow')
                        : level === 'high'
                          ? t('effortHigh')
                          : t('effortMax')}
                    </button>
                  ))}
                </div>
              </div>

              <div className="composer-controls-right">
                <select
                  aria-label="回答语言"
                  className="field-select"
                  style={{ width: 'auto', padding: '3px 7px', fontSize: 11.5 }}
                  value={responseLang}
                  onChange={(e) => setResponseLang(e.target.value as LocaleCode)}
                  title="模型回复语言"
                >
                  {LOCALE_OPTIONS.map((opt) => (
                    <option key={opt.code} value={opt.code}>
                      回复: {opt.shortLabel}
                    </option>
                  ))}
                </select>

                {activeRun?.status === 'streaming' ? (
                  <button
                    type="button"
                    className="btn btn-danger btn-sm"
                    onClick={() => conversation && void chatRunStore.stopRun(conversation.id)}
                  >
                    <Square size={12} fill="currentColor" />
                    <span>{t('stop')}</span>
                  </button>
                ) : (
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    disabled={!draft.trim() || !canSubmit}
                    onClick={() => void submitPrompt(draft)}
                  >
                    {submitting ? <Loader2 size={13} className="spin" /> : <ArrowUp size={13} />}
                    <span>{t('send')}</span>
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>
    </div>
  );
};
