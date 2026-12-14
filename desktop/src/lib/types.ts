import type { CitationItem } from '../components/MarkdownView';
import type { LocaleCode } from './i18n';

export type ReasoningEffort = 'low' | 'high' | 'max';
export type RetrievalMode = 'documents' | 'fallback' | 'hybrid';
export type PrimarySection = 'ask' | 'verify' | 'corpus';

export interface UserInfo {
  id: string;
  username: string;
  display_name: string;
  is_system_admin: boolean;
  status: string;
  created_at: string;
  updated_at: string;
}

export interface PartitionSummary {
  id: string;
  name: string;
  slug: string;
  role: 'owner' | 'editor' | 'viewer' | string;
  member_count: number;
}

export interface MeResponse {
  user: UserInfo;
  partitions: PartitionSummary[];
  default_reasoning_effort: ReasoningEffort;
  web_search_enabled?: boolean;
}

export interface PartitionDetail {
  id: string;
  name: string;
  slug: string;
  description: string | null;
  status: string;
  role?: string | null;
  member_count: number;
  knowledge_base_count: number;
  document_count: number;
  updated_at: string;
  created_at: string;
}

export interface MemberItem {
  user_id: string;
  username: string;
  display_name: string;
  role: 'owner' | 'editor' | 'viewer' | string;
  last_seen_at?: string | null;
  is_current_user: boolean;
}

export interface KnowledgeBaseItem {
  id: string;
  name: string;
  description: string | null;
  embedding_model: string;
  embedding_dimension: number;
  document_count: number;
  ready_document_count: number;
  chunk_count: number;
  created_by: string;
  updated_at: string;
  created_at: string;
}

export interface DocumentItem {
  id: string;
  original_name: string;
  knowledge_base_id: string;
  knowledge_base_name?: string | null;
  size_bytes: number;
  status: 'pending' | 'processing' | 'indexing' | 'ready' | 'failed' | string;
  error_code?: string | null;
  chunk_count: number;
  indexed_at?: string | null;
  updated_at: string;
  created_at: string;
}

export interface DocumentUploadResponse {
  id: string;
  original_name: string;
  status: string;
  size_bytes: number;
  sha256: string;
  created_at: string;
}

export interface DocumentContentResponse {
  content: string;
  page?: number | null;
  chunk_id?: string | null;
  span_id?: string | null;
  source_version_id?: string | null;
  source_name: string;
}

export interface SourceVersionItem {
  id: string;
  source_id: string;
  document_id: string | null;
  knowledge_base_id: string | null;
  kind: 'document' | 'web' | string;
  original_name: string;
  mime_type: string;
  label: string;
  sha256: string;
  status: string;
  coverage: Record<string, unknown>;
  active_build_id: string | null;
  active_generation_id: string | null;
  read_on_demand?: boolean;
  acquired_at: string;
  requested_url: string | null;
  final_url: string | null;
  published_at: string | null;
  effective_at: string | null;
  date_provenance: Record<string, unknown>;
}

export interface EvidenceSpanItem {
  id: string;
  source_version_id: string;
  parse_build_id: string;
  ordinal: number;
  section: string | null;
  locator: Record<string, unknown>;
  text: string;
  sha256: string;
}

export interface EvidenceDetailResponse extends EvidenceSpanItem {
  source: SourceVersionItem;
}

export interface SourcePreviewResponse {
  source: SourceVersionItem;
  parse_build_id: string | null;
  spans: EvidenceSpanItem[];
  original_url: string | null;
  next_offset: number | null;
  coverage: Record<string, unknown>;
}

export interface ConversationItem {
  id: string;
  title: string;
  retrieval_mode: RetrievalMode;
  knowledge_base_ids: string[];
  knowledge_base_names: string[];
  last_message_preview: string | null;
  message_count: number;
  created_at: string;
  updated_at: string;
}

export interface RankReceipt {
  id: string;
  ordinal?: number;
  page?: number | null;
  dense_rank?: number;
  sparse_rank?: number;
  rrf_rank?: number;
  rerank_rank?: number;
  selected_rank?: number;
  grade_rank?: number;
  context?: string;
  cited?: boolean;
  dropped?: string;
}
export interface EvidencePath {
  files?: { requested: number; retrieved: number; included: number; cited: number };
  rounds: Array<{
    status: string;
    candidates: number;
    selected: number;
    dense?: string;
    sparse?: string;
    rerank?: string;
    search_ms?: number;
    rerank_ms?: number;
    rows: RankReceipt[];
    literal_added?: number;
    truncated?: boolean;
  }>;
  grade_fallback?: boolean;
  partial?: boolean;
  generation_ms?: number;
  first_delta_ms?: number;
  first_answer_ms?: number;
  context: string[];
  cited: string[];
}
export interface FactCheck {
  claim: string;
  status: 'supported' | 'conflict' | 'insufficient' | 'unchecked';
  reason: string;
  method: 'rule' | 'model' | 'partial';
  origin?: 'quotation' | 'calculation' | 'inference' | 'paraphrase';
  withdrawn: boolean;
  expanded?: boolean;
  references: Array<CitationItem & { start?: number; end?: number; offset_base?: string; field?: string }>;
}
export interface MessageItem {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  reasoning_content?: string | null;
  citations?: CitationItem[] | null;
  run_id?: string | null;
  supplement?: Record<string, unknown> | null;
  evidence_path?: EvidencePath | null;
  fact_checks?: FactCheck[];
  document_ids?: string[];
  created_at: string;
}

export interface SendMessagePayload {
  client_request_id: string;
  content: string;
  document_ids?: string[];
  retry_from_run_id?: string;
  knowledge_base_ids?: string[];
  retrieval_mode?: RetrievalMode;
  response_language: LocaleCode;
  reasoning_effort?: ReasoningEffort;
  allow_supplement?: boolean;
  continuation_of_run_id?: string;
}

export interface AgentRunSnapshot {
  can_retry_evidence?: boolean;
  id: string;
  status: string;
  conversation_id: string;
  user_message_id: string;
  assistant_message_id?: string | null;
  knowledge_base_ids: string[];
  retrieval_mode: string;
  trace?: Record<string, unknown> | null;
  error_code?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface DashboardStats {
  knowledge_base_count: number;
  document_count: number;
  ready_document_count: number;
  chunk_count: number;
  month_question_count: number;
  storage_bytes: number;
  member_count: number;
}

export interface SearchHit {
  type: 'document' | 'knowledge_base' | 'conversation' | string;
  id: string;
  title: string;
  subtitle?: string | null;
  updated_at: string;
}

export interface EgressPolicy {
  allow_cloud: boolean;
  allow_web: boolean;
  allowed_domains: string[];
  allowed_knowledge_base_ids: string[] | null;
}

export interface RetrievalServiceHealth {
  model?: string | null;
  provider?: string;
  status: 'configured' | 'disabled' | string;
  dimension?: number | null;
}

export interface WorkspaceHealth {
  status: 'ok' | 'degraded' | string;
  version?: string;
  details?: {
    embedding?: RetrievalServiceHealth;
    reranker?: RetrievalServiceHealth;
    config?: { deepseek?: { model?: string } };
  };
  checks?: Record<string, string>;
  verification?: {
    accepting_tasks: boolean;
    mode: 'workbench' | 'read_only' | string;
    active_index_sample: string;
  };
  [key: string]: unknown;
}

/* ── Verification Workbench Contracts ──────────────────────────────── */

export interface VerificationWebPolicy {
  official_urls: string[];
  allow_search: boolean;
  public_terms: string[];
  allowed_domains: string[];
}

export interface VerificationRunCreate {
  client_request_id: string;
  task_type?: 'paper_comparison';
  paper_source_version_ids?: string[];
  metrics?: string[];
  old_source_version_id?: string | null;
  new_source_version_id?: string | null;
  goal?: string | null;
  old_label?: string | null;
  new_label?: string | null;
  as_of?: string | null;
  scope?: { old: string; new: string } | null;
  web_policy?: VerificationWebPolicy | null;
  allow_cloud?: boolean | null;
  parent_revision?: { artifact_id: string; revision: number } | null;
  row_ids?: string[];
}

export interface VerificationProgress {
  stage: string;
  completed: number;
  total: number | null;
}

export interface VerificationBudget {
  limits: Record<string, number>;
  used: Record<string, number>;
  unknown_external_calls: number;
}

export interface VerificationRunSnapshot {
  id: string;
  url: string;
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled' | string;
  inputs: {
    task_type?: 'paper_comparison';
    paper_source_version_ids?: string[];
    metrics?: string[];
    old_source_version_id?: string;
    new_source_version_id?: string;
    old_label?: string;
    new_label?: string;
    goal?: string;
    as_of?: string | null;
    scope?: { old?: string; new?: string };
    web_policy?: VerificationWebPolicy;
    allow_cloud?: boolean;
    parent_revision?: { artifact_id: string; revision: number } | null;
    row_ids?: string[];
  };
  progress: VerificationProgress;
  budget: VerificationBudget;
  quality?: 'verified' | 'partial' | null;
  stop_reason?: string | null;
  error_code?: string | null;
  last_event_id: number;
  artifact?: { id: string; revision: number } | null;
  created_at?: string | null;
  updated_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface VerificationEvidenceRef {
  id?: string;
  parse_build_id?: string;
  start?: number;
  end?: number;
  span_id: string;
  role: 'old' | 'new' | 'official' | string;
  source_version_id: string;
  excerpt: string;
  display_location?: unknown;
  location?: Record<string, unknown>;
}

export interface VerificationReportRow {
  id: string;
  change: string;
  old_value: string;
  new_value: string;
  conditions: string;
  impact: string;
  recommendation: string;
  notes?: string;
  status: 'supported' | 'conflict' | 'unverified' | string;
  evidence: VerificationEvidenceRef[];
  prior_evidence?: VerificationEvidenceRef[];
  assertions?: Array<Record<string, unknown>>;
  gaps?: string[];
  needs_verification?: boolean;
  recommendation_edited?: boolean;
  manual_facts?: Record<string, string>;
}

export interface ManualRevision {
  kind?: 'verification';
  artifact_id: string;
  revision: number;
  parent_revision?: { artifact_id: string; revision: number } | null;
  current_revision: number;
  run_id: string;
  created_at?: string | null;
  quality: 'verified' | 'partial' | string;
  title: string;
  goal?: string;
  as_of?: string | null;
  scope?: { old?: string; new?: string };
  version_labels?: { old?: string; new?: string };
  rows: VerificationReportRow[];
  sources: Array<{
    role: string;
    source_version_id: string;
    label: string;
    sha256: string;
    published_at?: string;
    effective_at?: string;
  }>;
  coverage: Record<string, unknown> & {
    old?: { search_rounds?: EvidencePath['rounds'] };
    new?: { search_rounds?: EvidencePath['rounds'] };
  };
  changes?: {
    added?: string[];
    modified?: string[];
    removed?: string[];
    unverified?: string[];
    title_changed?: boolean;
    conflicts?: { current_revision: number };
  };
  unresolved: string[];
}

export type PaperField = 'model' | 'dataset' | 'language' | 'split' | 'protocol' | 'candidates'
  | 'baseline' | 'metric' | 'k' | 'value' | 'unit' | 'direction' | 'conditions';

export interface PaperCell {
  value: string;
  origin: 'excerpt' | 'inference' | 'manual' | 'unknown';
  status: 'supported' | 'insufficient' | 'unchecked' | 'unverified' | 'conflict';
  reason: string;
  ref_ids: string[];
}

export interface PaperRow {
  id: string;
  source_version_id: string;
  cells: Record<PaperField, PaperCell>;
  evidence: VerificationEvidenceRef[];
  notes: string;
  status: 'supported' | 'unverified';
  gaps: PaperField[];
  recheck?: 'checked' | 'not_found';
  table?: { id: string; caption: string; column: number };
}

export interface PaperPair {
  left: string;
  right: string;
  scope: 'column' | 'protocol';
  status: 'comparable' | 'incomparable' | 'insufficient' | 'conflict' | 'discrepancy' | 'agreement';
  different: PaperField[];
  missing: PaperField[];
  shared_only: PaperField[];
  calculation?: {
    value: string;
    unit: string;
    operands: { row_id: string; value: string; ref_ids: string[] }[];
  };
}

export interface PaperRevision extends Omit<ManualRevision, 'rows' | 'kind' | 'coverage'> {
  kind: 'paper_comparison';
  summary: string;
  metrics: string[];
  rows: PaperRow[];
  columns: Record<PaperField, string>;
  comparisons: PaperPair[];
  comparison_counts: Record<PaperPair['status'], number>;
  coverage: Record<string, {
    selected: number;
    table_hits: number;
    page_count?: number;
    warnings: string[];
    reading_limits?: string[];
    search_rounds?: EvidencePath['rounds'];
    supplement_passes: number;
    stop_reason: string;
  }>;
  external?: Array<{ label: string; source_version_id: string; url?: string; matched?: boolean; page?: number; preview?: VerificationEvidenceRef }>;
  external_gaps?: string[];
}

export type ArtifactRevisionSnapshot = ManualRevision | PaperRevision;

export interface RowEditInput {
  id: string;
  cells?: Partial<Record<PaperField, string>>;
  recommendation?: string;
  notes?: string;
  old_value?: string;
  new_value?: string;
  conditions?: string;
}

export interface RevisionEditRequest {
  base_revision: number;
  title?: string;
  rows: RowEditInput[];
}

export type InspectorTarget =
  | {
      kind: 'citation';
      partitionId: string;
      citation: CitationItem;
    }
  | {
      kind: 'verification-evidence';
      partitionId: string;
      evidence: VerificationEvidenceRef;
      rowChange?: string;
    }
  | {
      kind: 'source-version';
      partitionId: string;
      version: SourceVersionItem;
      highlightSpanId?: string;
      highlightExcerpt?: string;
    }
  | {
      kind: 'document';
      partitionId: string;
      document: DocumentItem;
    };
