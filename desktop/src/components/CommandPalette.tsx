import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  Database,
  FileCheck2,
  FileText,
  FolderPlus,
  Loader2,
  MessageSquarePlus,
  Moon,
  Search,
  Shield,
  Sun,
} from 'lucide-react';
import { cedarApi } from '../lib/api';
import type { PrimarySection, SearchHit } from '../lib/types';

interface CommandPaletteProps {
  open: boolean;
  partitionId: string | null;
  placeholder: string;
  theme: 'dark' | 'light';
  onClose: () => void;
  onNavigateSection: (section: PrimarySection) => void;
  onNewConversation: () => void;
  onNewVerification: () => void;
  onOpenConversation: (conversationId: string) => void;
  onOpenKnowledgeBase: (kbId: string) => void;
  onOpenDocumentId: (docId: string) => void;
  onOpenCreateWorkspace: () => void;
  onOpenGovernance: () => void;
  onToggleTheme: () => void;
}

interface PaletteEntry {
  id: string;
  group: string;
  title: string;
  subtitle?: string;
  icon: React.ReactNode;
  run: () => void;
}

export const CommandPalette: React.FC<CommandPaletteProps> = ({
  open,
  partitionId,
  placeholder,
  theme,
  onClose,
  onNavigateSection,
  onNewConversation,
  onNewVerification,
  onOpenConversation,
  onOpenKnowledgeBase,
  onOpenDocumentId,
  onOpenCreateWorkspace,
  onOpenGovernance,
  onToggleTheme,
}) => {
  const [query, setQuery] = useState('');
  const [hits, setHits] = useState<SearchHit[]>([]);
  const [searching, setSearching] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const composingRef = useRef(false);

  useEffect(() => {
    if (!open) {
      setQuery('');
      setHits([]);
      setActiveIndex(0);
    }
  }, [open]);

  useEffect(() => {
    if (!open || !partitionId || query.trim().length < 2) {
      setHits([]);
      setSearching(false);
      return;
    }
    let cancelled = false;
    setSearching(true);
    const timer = setTimeout(async () => {
      try {
        const res = await cedarApi.searchPartition(partitionId, query.trim());
        if (!cancelled) {
          setHits(res);
          setActiveIndex(0);
        }
      } catch {
        if (!cancelled) setHits([]);
      } finally {
        if (!cancelled) setSearching(false);
      }
    }, 180);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [open, partitionId, query]);

  const entries = useMemo<PaletteEntry[]>(() => {
    const actions: PaletteEntry[] = [
      {
        id: 'act-new-chat',
        group: '快捷操作',
        title: '新建即时查阅会话',
        subtitle: '基于当前工作区知识库发起多轮技术问答',
        icon: <MessageSquarePlus size={15} />,
        run: () => {
          onNewConversation();
          onClose();
        },
      },
      {
        id: 'act-new-verify',
        group: '快捷操作',
        title: '新建两版技术资料核验任务',
        subtitle: '对比旧版与新版原件，生成可编辑的迁移清单',
        icon: <FileCheck2 size={15} />,
        run: () => {
          onNewVerification();
          onClose();
        },
      },
      {
        id: 'act-corpus',
        group: '快捷操作',
        title: '管理知识库与上传资料',
        subtitle: '上传 PDF / Word / Markdown，管理冻结来源版本',
        icon: <Database size={15} />,
        run: () => {
          onNavigateSection('corpus');
          onClose();
        },
      },
      {
        id: 'act-governance',
        group: '工作区与安全',
        title: '成员权限与云端/官网出站策略',
        subtitle: '配置工作区成员角色、允许的官网域名及云模型授权',
        icon: <Shield size={15} />,
        run: () => {
          onOpenGovernance();
          onClose();
        },
      },
      {
        id: 'act-new-ws',
        group: '工作区与安全',
        title: '新建独立工作区 (Partition)',
        subtitle: '隔离不同产品线或客户项目的资料与成员权限',
        icon: <FolderPlus size={15} />,
        run: () => {
          onOpenCreateWorkspace();
          onClose();
        },
      },
      {
        id: 'act-theme',
        group: '界面偏好',
        title: theme === 'dark' ? '切换至「暖宣纸白」浅色主题' : '切换至「黑曜松木」深色主题',
        subtitle: '适配长文档阅读或暗光桌面环境',
        icon: theme === 'dark' ? <Sun size={15} /> : <Moon size={15} />,
        run: () => {
          onToggleTheme();
          onClose();
        },
      },
    ];

    const qLower = query.trim().toLowerCase();
    const filteredActions = qLower
      ? actions.filter(
          (a) =>
            a.title.toLowerCase().includes(qLower) ||
            (a.subtitle && a.subtitle.toLowerCase().includes(qLower)),
        )
      : actions;

    const searchEntries: PaletteEntry[] = hits.map((hit) => ({
      id: `hit-${hit.type}-${hit.id}`,
      group:
        hit.type === 'conversation'
          ? '匹配会话'
          : hit.type === 'knowledge_base'
            ? '匹配知识库'
            : '匹配文档',
      title: hit.title,
      subtitle: hit.subtitle || undefined,
      icon:
        hit.type === 'conversation' ? (
          <MessageSquarePlus size={15} />
        ) : hit.type === 'knowledge_base' ? (
          <Database size={15} />
        ) : (
          <FileText size={15} />
        ),
      run: () => {
        if (hit.type === 'conversation') {
          onOpenConversation(hit.id);
        } else if (hit.type === 'knowledge_base') {
          onOpenKnowledgeBase(hit.id);
        } else {
          onOpenDocumentId(hit.id);
        }
        onClose();
      },
    }));

    return [...searchEntries, ...filteredActions];
  }, [
    hits,
    query,
    theme,
    onClose,
    onNavigateSection,
    onNewConversation,
    onNewVerification,
    onOpenConversation,
    onOpenCreateWorkspace,
    onOpenDocumentId,
    onOpenGovernance,
    onOpenKnowledgeBase,
    onToggleTheme,
  ]);

  if (!open) return null;

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (composingRef.current || e.nativeEvent.isComposing) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      onClose();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      setActiveIndex((prev) => (entries.length ? (prev + 1) % entries.length : 0));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setActiveIndex((prev) =>
        entries.length ? (prev - 1 + entries.length) % entries.length : 0,
      );
    } else if (e.key === 'Enter' && entries[activeIndex]) {
      e.preventDefault();
      entries[activeIndex].run();
    }
  };

  return (
    <div className="modal-backdrop" onMouseDown={onClose}>
      <div
        className="modal-panel"
        style={{ maxWidth: 580 }}
        onMouseDown={(e) => e.stopPropagation()}
        onKeyDown={handleKeyDown}
      >
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 10,
            padding: '12px 15px',
            borderBottom: '1px solid var(--border-subtle)',
          }}
        >
          <Search size={16} style={{ color: 'var(--accent-primary)', flexShrink: 0 }} />
          <input
            type="text"
            autoFocus
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setActiveIndex(0);
            }}
            onCompositionStart={() => {
              composingRef.current = true;
            }}
            onCompositionEnd={() => {
              composingRef.current = false;
            }}
            placeholder={placeholder}
            style={{
              flex: 1,
              border: 'none',
              background: 'transparent',
              outline: 'none',
              fontSize: 14,
              color: 'var(--text-primary)',
            }}
          />
          {searching && <Loader2 size={14} className="spin" />}
          <span className="kbd-hint">ESC</span>
        </div>

        <div style={{ maxHeight: '56vh', overflowY: 'auto', padding: '8px' }}>
          {entries.length === 0 ? (
            <div
              style={{
                padding: '24px 12px',
                textAlign: 'center',
                color: 'var(--text-muted)',
                fontSize: 12.5,
              }}
            >
              没有找到匹配的会话、资料或命令
            </div>
          ) : (
            entries.map((entry, idx) => {
              const selected = idx === activeIndex;
              const prevGroup = idx > 0 ? entries[idx - 1].group : null;
              return (
                <React.Fragment key={entry.id}>
                  {entry.group !== prevGroup && (
                    <div
                      style={{
                        padding: '7px 10px 4px',
                        fontSize: 10.5,
                        fontWeight: 600,
                        color: 'var(--text-muted)',
                        textTransform: 'uppercase',
                        letterSpacing: '0.04em',
                      }}
                    >
                      {entry.group}
                    </div>
                  )}
                  <button
                    type="button"
                    onMouseEnter={() => setActiveIndex(idx)}
                    onClick={entry.run}
                    style={{
                      width: '100%',
                      display: 'flex',
                      alignItems: 'center',
                      gap: 10,
                      padding: '8px 10px',
                      border: 'none',
                      borderRadius: 'var(--radius-sm)',
                      background: selected ? 'var(--accent-primary-soft)' : 'transparent',
                      color: selected ? 'var(--text-primary)' : 'var(--text-secondary)',
                      textAlign: 'left',
                    }}
                  >
                    <span
                      style={{
                        color: selected ? 'var(--accent-primary)' : 'var(--text-muted)',
                        display: 'flex',
                      }}
                    >
                      {entry.icon}
                    </span>
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div
                        style={{
                          fontSize: 13,
                          fontWeight: 500,
                          color: 'var(--text-primary)',
                          whiteSpace: 'nowrap',
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                        }}
                      >
                        {entry.title}
                      </div>
                      {entry.subtitle && (
                        <div
                          style={{
                            fontSize: 11.5,
                            color: 'var(--text-muted)',
                            whiteSpace: 'nowrap',
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                          }}
                        >
                          {entry.subtitle}
                        </div>
                      )}
                    </div>
                  </button>
                </React.Fragment>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
};
