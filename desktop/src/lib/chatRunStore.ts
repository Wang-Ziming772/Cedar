import { useSyncExternalStore } from 'react';
import type { CitationItem } from '../components/MarkdownView';
import { ApiError, cedarApi, createRequestId } from './api';
import type { LocaleCode } from './i18n';
import { consumeSseStream } from './sse';
import type { EvidencePath, FactCheck, ReasoningEffort, RetrievalMode } from './types';

export type ChatStreamStatus =
  | 'streaming'
  | 'completed'
  | 'cancelled'
  | 'interrupted'
  | 'error';

export interface ActiveChatRun {
  partitionId: string;
  conversationId: string;
  clientRequestId: string;
  runId: string | null;
  userMessageId: string | null;
  assistantMessageId: string | null;
  messageCount?: number;
  userPrompt: string;
  reasoningEffort: ReasoningEffort;
  retrievalMode: RetrievalMode;
  knowledgeBaseIds: string[];
  documentIds: string[];
  evidencePath?: EvidencePath;
  factChecks: FactCheck[];
  responseLanguage: LocaleCode;
  status: ChatStreamStatus;
  stageLabel: string;
  stageDetail: string;
  reasoningText: string;
  answerText: string;
  citations: CitationItem[];
  trace: Array<Record<string, unknown>>;
  supplement: Record<string, unknown> | null;
  errorMessage: string | null;
  errorCode: string | null;
  startedAtMs: number;
}

type Listener = () => void;

class ChatRunStore {
  private runs = new Map<string, ActiveChatRun>();
  private controllers = new Map<string, AbortController>();
  private listeners = new Set<Listener>();
  private snapshotCache: Record<string, ActiveChatRun> = {};
  private sessionGeneration = 0;

  subscribe = (listener: Listener): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  getSnapshot = (): Record<string, ActiveChatRun> => {
    return this.snapshotCache;
  };

  private emit(): void {
    const next: Record<string, ActiveChatRun> = {};
    for (const [cid, state] of this.runs.entries()) {
      next[cid] = state;
    }
    this.snapshotCache = next;
    for (const listener of this.listeners) {
      listener();
    }
  }

  private patch(conversationId: string, updater: (prev: ActiveChatRun) => ActiveChatRun): void {
    const current = this.runs.get(conversationId);
    if (!current) return;
    this.runs.set(conversationId, updater(current));
    this.emit();
  }

  clearRun(conversationId: string): void {
    const existing = this.runs.get(conversationId);
    if (!existing || existing.status === 'streaming') return;
    this.runs.delete(conversationId);
    this.emit();
  }

  reset(): void {
    this.sessionGeneration += 1;
    for (const controller of this.controllers.values()) controller.abort();
    this.controllers.clear();
    this.runs.clear();
    this.emit();
  }

  getSessionGeneration(): number {
    return this.sessionGeneration;
  }

  async stopRun(conversationId: string): Promise<void> {
    const active = this.runs.get(conversationId);
    if (!active || active.status !== 'streaming') return;

    const runId = active.runId;
    const partitionId = active.partitionId;
    const controller = this.controllers.get(conversationId);
    this.controllers.delete(conversationId);
    controller?.abort();

    this.patch(conversationId, (prev) => ({
      ...prev,
      status: 'cancelled',
      stageLabel: '已停止生成',
      stageDetail: '已保留当前接收到的思考与正文内容',
    }));

    if (runId) {
      try {
        await cedarApi.cancelAgentRun(partitionId, runId);
      } catch {
        // The transport is already disconnected.
      }
    }
  }

  async startStream(params: {
    sessionGeneration: number;
    partitionId: string;
    conversationId: string;
    content: string;
    knowledgeBaseIds: string[];
    documentIds?: string[];
    retryFromRunId?: string;
    retrievalMode: RetrievalMode;
    reasoningEffort: ReasoningEffort;
    responseLanguage: LocaleCode;
    allowSupplement?: boolean;
    continuationOfRunId?: string;
    onConversationTitle?: (conversationId: string, title: string) => void;
  }): Promise<void> {
    if (params.sessionGeneration !== this.sessionGeneration) return;
    const { conversationId, partitionId } = params;
    const current = this.runs.get(conversationId);
    if (current?.status === 'streaming') {
      return;
    }

    const clientRequestId = createRequestId();
    const controller = new AbortController();
    this.controllers.set(conversationId, controller);
    const isCurrent = () => this.controllers.get(conversationId) === controller;

    const initial: ActiveChatRun = {
      partitionId,
      conversationId,
      clientRequestId,
      runId: null,
      userMessageId: null,
      assistantMessageId: null,
      userPrompt: params.content,
      reasoningEffort: params.reasoningEffort,
      retrievalMode: params.retrievalMode,
      knowledgeBaseIds: params.knowledgeBaseIds,
      documentIds: params.documentIds ?? [],
      factChecks: [],
      responseLanguage: params.responseLanguage,
      status: 'streaming',
      stageLabel: '正在提交请求',
      stageDetail: '准备知识范围与检索上下文',
      reasoningText: '',
      answerText: '',
      citations: [],
      trace: [],
      supplement: null,
      errorMessage: null,
      errorCode: null,
      startedAtMs: Date.now(),
    };

    this.runs.set(conversationId, initial);
    this.emit();

    let terminalReached = false;

    try {
      await consumeSseStream(
        `/api/v1/partitions/${encodeURIComponent(partitionId)}/conversations/${encodeURIComponent(conversationId)}/messages/stream`,
        {
          method: 'POST',
          signal: controller.signal,
          body: {
            client_request_id: clientRequestId,
            content: params.content,
            knowledge_base_ids: params.knowledgeBaseIds,
            ...(params.documentIds?.length ? { document_ids: params.documentIds } : {}),
            ...(params.retryFromRunId ? { retry_from_run_id: params.retryFromRunId } : {}),
            retrieval_mode: params.retrievalMode,
            response_language: params.responseLanguage,
            reasoning_effort: params.reasoningEffort,
            allow_supplement: Boolean(params.allowSupplement),
            ...(params.continuationOfRunId
              ? { continuation_of_run_id: params.continuationOfRunId }
              : {}),
          },
          onFrame: ({ event, data }) => {
            if (!isCurrent() || terminalReached) return;
            const payload = (data ?? {}) as Record<string, unknown>;

            if (event === 'run') {
              const runId = typeof payload.run_id === 'string' ? payload.run_id : null;
              const userMessageId =
                typeof payload.user_message_id === 'string' ? payload.user_message_id : null;
              const title =
                typeof payload.conversation_title === 'string' ? payload.conversation_title : null;
              this.patch(conversationId, (prev) => ({
                ...prev,
                runId,
                userMessageId,
                messageCount: typeof payload.message_count === 'number' ? payload.message_count : undefined,
              }));
              if (title) {
                params.onConversationTitle?.(conversationId, title);
              }
            } else if (event === 'status') {
              const label = typeof payload.label === 'string' ? payload.label : '正在执行';
              const detail = typeof payload.detail === 'string' ? payload.detail : label;
              this.patch(conversationId, (prev) => ({
                ...prev,
                stageLabel: label,
                stageDetail: detail,
              }));
            } else if (event === 'reasoning') {
              const text = typeof payload.text === 'string' ? payload.text : '';
              if (text) {
                this.patch(conversationId, (prev) => ({
                  ...prev,
                  stageLabel: '模型正在思考',
                  reasoningText: prev.reasoningText + text,
                }));
              }
            } else if (event === 'token') {
              const text = typeof payload.text === 'string' ? payload.text : '';
              if (text) {
                this.patch(conversationId, (prev) => ({
                  ...prev,
                  stageLabel: '正在生成回答',
                  answerText: prev.answerText + text,
                }));
              }
            } else if (event === 'citations') {
              const items = Array.isArray(payload.items) ? (payload.items as CitationItem[]) : [];
              this.patch(conversationId, (prev) => ({
                ...prev,
                citations: items,
              }));
            } else if (event === 'done') {
              terminalReached = true;
              const finalAnswer =
                typeof payload.final_answer === 'string' ? payload.final_answer : null;
              const msgId = typeof payload.message_id === 'string' ? payload.message_id : null;
              const trace = Array.isArray(payload.trace)
                ? (payload.trace as Array<Record<string, unknown>>)
                : [];
              const supplement =
                payload.supplement && typeof payload.supplement === 'object'
                  ? (payload.supplement as Record<string, unknown>)
                  : null;
              this.patch(conversationId, (prev) => ({
                ...prev,
                status: 'completed',
                assistantMessageId: msgId,
                messageCount: typeof payload.message_count === 'number' ? payload.message_count : undefined,
                answerText: finalAnswer !== null ? finalAnswer : prev.answerText,
                evidencePath: payload.evidence_path as EvidencePath | undefined,
                factChecks: Array.isArray(payload.fact_checks) ? (payload.fact_checks as FactCheck[]) : [],
                trace,
                supplement,
                stageLabel: '已完成',
                stageDetail: '',
              }));
            } else if (event === 'cancelled') {
              terminalReached = true;
              this.patch(conversationId, (prev) => ({
                ...prev,
                status: 'cancelled',
                stageLabel: '已停止生成',
                stageDetail: '已保留已接收内容',
              }));
            } else if (event === 'error') {
              terminalReached = true;
              const errObj = (payload.error ?? payload) as Record<string, unknown>;
              const code = typeof errObj.code === 'string' ? errObj.code : 'STREAM_ERROR';
              const msg =
                typeof errObj.message === 'string' ? errObj.message : '执行过程中发生错误';
              this.patch(conversationId, (prev) => ({
                ...prev,
                status: 'error',
                errorCode: code,
                errorMessage: msg,
                stageLabel: '执行失败',
              }));
            }
          },
        },
      );

      // If HTTP stream ended unexpectedly before done/cancelled/error
      const after = this.runs.get(conversationId);
      if (isCurrent() && after?.status === 'streaming' && !terminalReached) {
        await this.reconcileDisconnectedRun(conversationId, controller);
      }
    } catch (err) {
      if (!isCurrent() || terminalReached) {
        return;
      }
      if (err instanceof ApiError) {
        this.patch(conversationId, (prev) => ({
          ...prev,
          status: 'error',
          errorCode: err.code,
          errorMessage: err.message,
          stageLabel: '请求被拒绝',
        }));
      } else {
        await this.reconcileDisconnectedRun(
          conversationId,
          controller,
          err instanceof Error ? err.message : '流式连接已断开',
        );
      }
    } finally {
      if (isCurrent()) this.controllers.delete(conversationId);
    }
  }

  private async reconcileDisconnectedRun(
    conversationId: string,
    controller: AbortController,
    fallbackMessage = '流连接中断，可检查结果或重新发起请求',
  ): Promise<void> {
    const active = this.runs.get(conversationId);
    if (!active) return;

    let serverHint = '';
    if (active.runId) {
      try {
        const runInfo = await cedarApi.getAgentRun(active.partitionId, active.runId, controller.signal);
        if (this.controllers.get(conversationId) !== controller) return;
        serverHint = `（服务端运行状态: ${runInfo.status}）`;
        if (runInfo.status === 'completed') {
          this.patch(conversationId, (prev) => ({
            ...prev,
            status: 'completed',
            assistantMessageId: runInfo.assistant_message_id ?? null,
            stageLabel: '已在后台完成',
          }));
          return;
        }
      } catch {
        // Unable to reach backend while checking run status
      }
    }

    if (this.controllers.get(conversationId) !== controller) return;
    this.patch(conversationId, (prev) => ({
      ...prev,
      status: 'interrupted',
      errorCode: 'STREAM_DISCONNECTED',
      errorMessage: `${fallbackMessage}${serverHint}`,
      stageLabel: '连接中断',
    }));
  }
}

export const chatRunStore = new ChatRunStore();

export function useChatRuns(): Record<string, ActiveChatRun> {
  return useSyncExternalStore(chatRunStore.subscribe, chatRunStore.getSnapshot);
}
