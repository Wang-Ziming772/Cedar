import type {
  AgentRunSnapshot,
  ArtifactRevisionSnapshot,
  ConversationItem,
  DashboardStats,
  DocumentContentResponse,
  DocumentItem,
  DocumentUploadResponse,
  EgressPolicy,
  EvidenceDetailResponse,
  KnowledgeBaseItem,
  MemberItem,
  MeResponse,
  MessageItem,
  PartitionDetail,
  RetrievalMode,
  RevisionEditRequest,
  SearchHit,
  SourcePreviewResponse,
  SourceVersionItem,
  UserInfo,
  VerificationRunCreate,
  VerificationRunSnapshot,
  WorkspaceHealth,
} from './types';

export class ApiError extends Error {
  status: number;
  code: string;
  details?: unknown;

  constructor(status: number, code: string, message: string, details?: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

const CSRF_COOKIE_NAME = 'folio_csrf';

export function readCsrfToken(): string {
  if (typeof document === 'undefined') return '';
  const cookies = document.cookie ? document.cookie.split(';') : [];
  for (const entry of cookies) {
    const [rawKey, ...rest] = entry.trim().split('=');
    if (rawKey === CSRF_COOKIE_NAME) {
      return decodeURIComponent(rest.join('='));
    }
  }
  return '';
}

export function createRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  // Strict 36-char UUID v4 fallback
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (ch) => {
    const r = (Math.random() * 16) | 0;
    const v = ch === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

export function buildMutatingHeaders(extra?: Record<string, string>): Record<string, string> {
  const headers: Record<string, string> = { ...extra };
  const csrf = readCsrfToken();
  if (csrf) {
    headers['X-CSRF-Token'] = csrf;
  }
  return headers;
}

async function parseErrorResponse(res: Response): Promise<ApiError> {
  let code = `HTTP_${res.status}`;
  let message = res.statusText || `请求失败 (${res.status})`;
  let details: unknown;

  try {
    const data = await res.json();
    if (data?.error) {
      code = data.error.code || code;
      message = data.error.message || message;
      details = data.error.details;
    } else if (typeof data?.detail === 'string') {
      message = data.detail;
    } else if (Array.isArray(data?.detail) && data.detail[0]?.msg) {
      message = data.detail.map((d: { msg: string }) => d.msg).join('；');
    }
  } catch {
    // Non-JSON error body
  }
  return new ApiError(res.status, code, message, details);
}

async function requestJson<T>(
  path: string,
  options: RequestInit = {},
): Promise<{ data: T; headers: Headers }> {
  const method = (options.method || 'GET').toUpperCase();
  const isMutating = method !== 'GET' && method !== 'HEAD';
  const headers = new Headers(options.headers || {});

  if (isMutating && path !== '/api/v1/auth/login') {
    const csrf = readCsrfToken();
    if (csrf) {
      headers.set('X-CSRF-Token', csrf);
    }
  }
  if (options.body && !(options.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  const res = await fetch(path, {
    ...options,
    method,
    headers,
    credentials: 'same-origin',
  });

  if (!res.ok) {
    throw await parseErrorResponse(res);
  }

  const data = (await res.json()) as T;
  return { data, headers: res.headers };
}

export const cedarApi = {
  /* ── Health & Diagnostics ── */
  async getWorkspaceHealth(signal?: AbortSignal): Promise<WorkspaceHealth> {
    const res = await fetch('/api/v1/health/workspace', { credentials: 'same-origin', signal, cache: 'no-store' });
    const json = (await res.json()) as WorkspaceHealth;
    return json;
  },

  /* ── Authentication & Users ── */
  async login(username: string, password: string): Promise<{ user: UserInfo; expires_at: string }> {
    const { data } = await requestJson<{ user: UserInfo; expires_at: string }>(
      '/api/v1/auth/login',
      {
        method: 'POST',
        body: JSON.stringify({ username, password }),
      },
    );
    return data;
  },

  async logout(): Promise<void> {
    await requestJson('/api/v1/auth/logout', { method: 'POST' });
  },

  async getMe(): Promise<MeResponse> {
    const { data } = await requestJson<MeResponse>('/api/v1/auth/me');
    return data;
  },

  async createUser(body: {
    username: string;
    display_name: string;
    password: string;
    is_system_admin?: boolean;
  }): Promise<UserInfo> {
    const { data } = await requestJson<UserInfo>('/api/v1/users', {
      method: 'POST',
      body: JSON.stringify(body),
    });
    return data;
  },

  /* ── Partitions & Members ── */
  async listPartitions(): Promise<PartitionDetail[]> {
    const { data } = await requestJson<PartitionDetail[]>('/api/v1/partitions');
    return data;
  },

  async createPartition(body: {
    name: string;
    slug: string;
    description?: string;
  }): Promise<PartitionDetail> {
    const { data } = await requestJson<PartitionDetail>('/api/v1/partitions', {
      method: 'POST',
      body: JSON.stringify(body),
    });
    return data;
  },

  async listMembers(partitionId: string): Promise<MemberItem[]> {
    const { data } = await requestJson<MemberItem[]>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/members`,
    );
    return data;
  },

  async addMember(
    partitionId: string,
    username: string,
    role: 'editor' | 'viewer',
  ): Promise<MemberItem> {
    const { data } = await requestJson<MemberItem>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/members`,
      {
        method: 'POST',
        body: JSON.stringify({ username, role }),
      },
    );
    return data;
  },

  async removeMember(partitionId: string, userId: string): Promise<void> {
    await requestJson(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/members/${encodeURIComponent(userId)}`,
      { method: 'DELETE' },
    );
  },

  /* ── Dashboard & Global Search ── */
  async getDashboard(partitionId: string): Promise<DashboardStats> {
    const { data } = await requestJson<DashboardStats>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/dashboard`,
    );
    return data;
  },

  async searchPartition(partitionId: string, query: string): Promise<SearchHit[]> {
    const params = new URLSearchParams({ q: query });
    const { data } = await requestJson<SearchHit[]>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/search?${params.toString()}`,
    );
    return data;
  },

  /* ── Knowledge Bases & Documents ── */
  async listKnowledgeBases(partitionId: string, signal?: AbortSignal): Promise<KnowledgeBaseItem[]> {
    const { data } = await requestJson<KnowledgeBaseItem[]>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/knowledge-bases?limit=200`,
      { signal },
    );
    return data;
  },

  async createKnowledgeBase(
    partitionId: string,
    body: { name: string; description?: string },
  ): Promise<KnowledgeBaseItem> {
    const { data } = await requestJson<KnowledgeBaseItem>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/knowledge-bases`,
      {
        method: 'POST',
        body: JSON.stringify(body),
      },
    );
    return data;
  },

  async updateKnowledgeBase(
    partitionId: string,
    kbId: string,
    body: { name?: string; description?: string },
  ): Promise<KnowledgeBaseItem> {
    const { data } = await requestJson<KnowledgeBaseItem>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/knowledge-bases/${encodeURIComponent(kbId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(body),
      },
    );
    return data;
  },

  async deleteKnowledgeBase(partitionId: string, kbId: string): Promise<void> {
    await requestJson(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/knowledge-bases/${encodeURIComponent(kbId)}`,
      { method: 'DELETE' },
    );
  },

  async readyDocuments(partitionId: string, kbId: string, query: string, cursor?: string, signal?: AbortSignal): Promise<DocumentItem[]> {
    const search = new URLSearchParams({ kb_id: kbId, status: 'ready', q: query.trim(), limit: '50' });
    if (cursor) search.set('cursor', cursor);
    const { data } = await requestJson<DocumentItem[]>(
      '/api/v1/partitions/' + encodeURIComponent(partitionId) + '/documents?' + search, { signal },
    );
    return data;
  },

  async listDocuments(partitionId: string, kbId?: string): Promise<DocumentItem[]> {
    const url = kbId
      ? `/api/v1/partitions/${encodeURIComponent(partitionId)}/knowledge-bases/${encodeURIComponent(kbId)}/documents?limit=200`
      : `/api/v1/partitions/${encodeURIComponent(partitionId)}/documents?limit=200`;
    const { data } = await requestJson<DocumentItem[]>(url);
    return data;
  },

  async uploadDocument(
    partitionId: string,
    kbId: string,
    file: File,
  ): Promise<DocumentUploadResponse> {
    const form = new FormData();
    form.append('file', file);
    const { data } = await requestJson<DocumentUploadResponse>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/knowledge-bases/${encodeURIComponent(kbId)}/documents`,
      {
        method: 'POST',
        body: form,
      },
    );
    return data;
  },

  async getDocumentContent(
    partitionId: string,
    documentId: string,
    chunkId?: string | null,
  ): Promise<DocumentContentResponse> {
    const qs = chunkId ? `?chunk_id=${encodeURIComponent(chunkId)}` : '';
    const { data } = await requestJson<DocumentContentResponse>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/documents/${encodeURIComponent(documentId)}/content${qs}`,
    );
    return data;
  },

  async reindexDocument(partitionId: string, documentId: string): Promise<void> {
    await requestJson(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/documents/${encodeURIComponent(documentId)}/reindex`,
      { method: 'POST' },
    );
  },

  async deleteDocument(partitionId: string, documentId: string): Promise<void> {
    await requestJson(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/documents/${encodeURIComponent(documentId)}`,
      { method: 'DELETE' },
    );
  },

  /* ── Frozen Sources & Evidence Spans ── */
  async listSourceVersions(partitionId: string, kbId?: string, signal?: AbortSignal): Promise<SourceVersionItem[]> {
    const params = new URLSearchParams({ limit: '300' });
    if (kbId) params.set('kb_id', kbId);
    const { data } = await requestJson<SourceVersionItem[]>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/source-versions?${params.toString()}`,
      { signal },
    );
    return data;
  },

  async publicPapers(partitionId: string, signal?: AbortSignal): Promise<SourceVersionItem[]> {
    const { data } = await requestJson<SourceVersionItem[]>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/source-versions?public_pdfs_only=true&limit=100`,
      { signal },
    );
    return data.filter((item) => item.kind === 'web' && item.mime_type === 'application/pdf');
  },

  async addPublicPaper(partitionId: string, url: string, signal?: AbortSignal): Promise<SourceVersionItem> {
    const { data } = await requestJson<SourceVersionItem>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/source-versions/public-pdf`,
      { method: 'POST', body: JSON.stringify({ url }), signal },
    );
    return data;
  },

  async attachSourceVersion(
    partitionId: string,
    sourceId: string,
    body: {
      document_id: string;
      label: string;
      published_at?: string | null;
      effective_at?: string | null;
      date_provenance?: string | null;
    },
  ): Promise<SourceVersionItem> {
    const { data } = await requestJson<SourceVersionItem>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/sources/${encodeURIComponent(sourceId)}/versions`,
      {
        method: 'POST',
        body: JSON.stringify(body),
      },
    );
    return data;
  },

  async previewSourceVersion(
    partitionId: string,
    versionId: string,
    offset = 0,
    limit = 120,
    buildId?: string | null,
  ): Promise<SourcePreviewResponse> {
    const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
    if (buildId) params.set('build_id', buildId);
    const { data } = await requestJson<SourcePreviewResponse>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/source-versions/${encodeURIComponent(versionId)}/preview?${params.toString()}`,
    );
    return data;
  },

  async getEvidenceSpan(partitionId: string, spanId: string): Promise<EvidenceDetailResponse> {
    const { data } = await requestJson<EvidenceDetailResponse>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/evidence/${encodeURIComponent(spanId)}`,
    );
    return data;
  },

  /* ── Conversations & Agent Runs ── */
  async listConversations(partitionId: string, signal?: AbortSignal): Promise<ConversationItem[]> {
    const { data } = await requestJson<ConversationItem[]>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/conversations?limit=80`,
      { signal },
    );
    return data;
  },

  async createConversation(
    partitionId: string,
    body: {
      title?: string;
      knowledge_base_ids: string[];
      retrieval_mode: RetrievalMode;
    },
  ): Promise<ConversationItem> {
    const { data } = await requestJson<ConversationItem>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/conversations`,
      {
        method: 'POST',
        signal: AbortSignal.timeout(20_000),
        body: JSON.stringify(body),
      },
    );
    return data;
  },

  async updateConversation(
    partitionId: string,
    conversationId: string,
    body: {
      title?: string;
      retrieval_mode?: RetrievalMode;
      knowledge_base_ids?: string[];
    },
  ): Promise<ConversationItem> {
    const { data } = await requestJson<ConversationItem>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/conversations/${encodeURIComponent(conversationId)}`,
      {
        method: 'PATCH',
        signal: AbortSignal.timeout(20_000),
        body: JSON.stringify(body),
      },
    );
    return data;
  },

  async deleteConversation(partitionId: string, conversationId: string): Promise<void> {
    await requestJson(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/conversations/${encodeURIComponent(conversationId)}`,
      { method: 'DELETE' },
    );
  },

  async getMessages(
    partitionId: string,
    conversationId: string,
    options?: {
      cursor?: string;
      limit?: number;
      direction?: 'after' | 'latest' | 'before';
      signal?: AbortSignal;
    },
  ): Promise<MessageItem[]> {
    const params = new URLSearchParams({
      limit: String(options?.limit ?? 60),
      direction: options?.direction ?? 'latest',
    });
    if (options?.cursor) {
      params.set('cursor', options.cursor);
    }
    const { data } = await requestJson<MessageItem[]>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/conversations/${encodeURIComponent(conversationId)}/messages?${params.toString()}`,
      { signal: options?.signal },
    );
    return data;
  },

  async getAgentRun(partitionId: string, runId: string, signal?: AbortSignal): Promise<AgentRunSnapshot> {
    const { data } = await requestJson<AgentRunSnapshot>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/runs/${encodeURIComponent(runId)}`,
      { signal },
    );
    return data;
  },

  async cancelAgentRun(partitionId: string, runId: string): Promise<void> {
    await requestJson(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/runs/${encodeURIComponent(runId)}/cancel`,
      { method: 'POST' },
    );
  },

  /* ── Verification Runs, Revisions & Policy ── */
  async getVerificationPolicy(partitionId: string): Promise<EgressPolicy> {
    const { data } = await requestJson<EgressPolicy>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/verification-policy`,
    );
    return data;
  },

  async saveVerificationPolicy(partitionId: string, policy: EgressPolicy): Promise<EgressPolicy> {
    const { data } = await requestJson<EgressPolicy>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/verification-policy`,
      {
        method: 'PUT',
        body: JSON.stringify(policy),
      },
    );
    return data;
  },

  async listVerificationRuns(
    partitionId: string,
    signal?: AbortSignal,
  ): Promise<{ items: VerificationRunSnapshot[]; writable: boolean }> {
    const { data, headers } = await requestJson<VerificationRunSnapshot[]>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/verification-runs?limit=60`,
      { signal },
    );
    const writableHeader = headers.get('X-Cedar-Verification-Writable');
    return {
      items: data,
      writable: writableHeader ? writableHeader.toLowerCase() === 'true' : true,
    };
  },

  async getVerificationRun(
    partitionId: string,
    runId: string,
  ): Promise<VerificationRunSnapshot> {
    const { data } = await requestJson<VerificationRunSnapshot>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/verification-runs/${encodeURIComponent(runId)}`,
    );
    return data;
  },

  async startVerificationRun(
    partitionId: string,
    body: VerificationRunCreate,
  ): Promise<VerificationRunSnapshot> {
    const { data } = await requestJson<VerificationRunSnapshot>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/verification-runs`,
      {
        method: 'POST',
        body: JSON.stringify(body),
      },
    );
    return data;
  },

  async cancelVerificationRun(
    partitionId: string,
    runId: string,
  ): Promise<VerificationRunSnapshot> {
    const { data } = await requestJson<VerificationRunSnapshot>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/verification-runs/${encodeURIComponent(runId)}/cancel`,
      { method: 'POST' },
    );
    return data;
  },

  async getArtifactRevision(
    partitionId: string,
    artifactId: string,
    revision: number,
  ): Promise<ArtifactRevisionSnapshot> {
    const { data } = await requestJson<ArtifactRevisionSnapshot>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/artifacts/${encodeURIComponent(artifactId)}/revisions/${revision}`,
    );
    return data;
  },

  async saveArtifactRevision(
    partitionId: string,
    artifactId: string,
    body: RevisionEditRequest,
  ): Promise<ArtifactRevisionSnapshot> {
    const { data } = await requestJson<ArtifactRevisionSnapshot>(
      `/api/v1/partitions/${encodeURIComponent(partitionId)}/artifacts/${encodeURIComponent(artifactId)}/revisions`,
      {
        method: 'POST',
        body: JSON.stringify(body),
      },
    );
    return data;
  },

  async downloadArtifactExport(
    partitionId: string,
    artifactId: string,
    revision: number,
    format: 'md' | 'csv',
  ): Promise<void> {
    const url = `/api/v1/partitions/${encodeURIComponent(partitionId)}/artifacts/${encodeURIComponent(artifactId)}/revisions/${revision}/export?format=${format}`;
    const res = await fetch(url, { credentials: 'same-origin' });
    if (!res.ok) {
      throw await parseErrorResponse(res);
    }
    const blob = await res.blob();
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = blobUrl;
    a.download = `cedar-verification-r${revision}.${format}`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(blobUrl), 2000);
  },
};
