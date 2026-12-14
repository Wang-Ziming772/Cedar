import React, { useEffect, useState } from 'react';
import { Loader2, Shield, Trash2, UserPlus, Users, X } from 'lucide-react';
import { ApiError, cedarApi } from '../lib/api';
import type {
  EgressPolicy,
  KnowledgeBaseItem,
  MemberItem,
  PartitionDetail,
  PartitionSummary,
  UserInfo,
} from '../lib/types';

function slugifyName(name: string): string {
  const ascii = name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  if (ascii.length >= 2) return ascii.slice(0, 48);
  return `ws-${Date.now().toString(36)}`;
}

/* ── Create Workspace Modal ────────────────────────────────────────── */

export const CreateWorkspaceModal: React.FC<{
  open: boolean;
  onClose: () => void;
  onCreated: (partition: PartitionDetail) => void;
}> = ({ open, onClose, onCreated }) => {
  const [name, setName] = useState('');
  const [slug, setSlug] = useState('');
  const [slugTouched, setSlugTouched] = useState(false);
  const [description, setDescription] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) {
      setName('');
      setSlug('');
      setSlugTouched(false);
      setDescription('');
      setError(null);
    }
  }, [open]);

  if (!open) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const finalSlug = (slug || slugifyName(name)).trim();
    if (!name.trim() || !finalSlug) return;
    setSaving(true);
    setError(null);
    try {
      const created = await cedarApi.createPartition({
        name: name.trim(),
        slug: finalSlug,
        description: description.trim() || undefined,
      });
      onCreated(created);
      onClose();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : '创建工作区失败');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="modal-backdrop" onMouseDown={onClose}>
      <form
        className="modal-panel"
        style={{ maxWidth: 460 }}
        onMouseDown={(e) => e.stopPropagation()}
        onSubmit={handleSubmit}
      >
        <div className="modal-header">
          <span style={{ fontWeight: 600, fontSize: 14 }}>新建工作区 (Partition)</span>
          <button type="button" className="icon-btn" onClick={onClose}>
            <X size={15} />
          </button>
        </div>
        <div className="modal-body">
          <div>
            <label style={{ display: 'block', fontSize: 12, marginBottom: 4 }}>工作区名称</label>
            <input
              type="text"
              autoFocus
              required
              className="field-input"
              placeholder="例如：数据库引擎规范 v3 / 设备固件手册组"
              value={name}
              onChange={(e) => {
                setName(e.target.value);
                if (!slugTouched) setSlug(slugifyName(e.target.value));
              }}
            />
          </div>
          <div>
            <label style={{ display: 'block', fontSize: 12, marginBottom: 4 }}>
              唯一标识 (Slug，仅限字母、数字、连字符)
            </label>
            <input
              type="text"
              required
              pattern="^[a-zA-Z0-9\-_]+$"
              className="field-input mono"
              value={slug}
              onChange={(e) => {
                setSlugTouched(true);
                setSlug(e.target.value);
              }}
            />
          </div>
          <div>
            <label style={{ display: 'block', fontSize: 12, marginBottom: 4 }}>用途备注（可选）</label>
            <textarea
              rows={2}
              className="field-textarea"
              placeholder="描述该工作区归档的技术资料范围"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </div>
          {error && (
            <div style={{ fontSize: 12.5, color: 'var(--status-conflict)' }}>{error}</div>
          )}
        </div>
        <div className="modal-footer">
          <button type="button" className="btn" onClick={onClose}>
            取消
          </button>
          <button type="submit" className="btn btn-primary" disabled={saving || !name.trim()}>
            {saving && <Loader2 size={13} className="spin" />}
            <span>创建工作区</span>
          </button>
        </div>
      </form>
    </div>
  );
};

/* ── Workspace Governance Modal (Members + Egress Policy + Local Users) ── */

export const WorkspaceGovernanceModal: React.FC<{
  open: boolean;
  user: UserInfo;
  partition: PartitionSummary | null;
  knowledgeBases: KnowledgeBaseItem[];
  onClose: () => void;
}> = ({ open, user, partition, knowledgeBases, onClose }) => {
  const [tab, setTab] = useState<'policy' | 'members' | 'admin'>('policy');

  // Policy state
  const [policy, setPolicy] = useState<EgressPolicy>({
    allow_cloud: true,
    allow_web: true,
    allowed_domains: [],
    allowed_knowledge_base_ids: null,
  });
  const [domainsInput, setDomainsInput] = useState('');
  const [policyLoading, setPolicyLoading] = useState(false);
  const [policySaving, setPolicySaving] = useState(false);
  const [policyFeedback, setPolicyFeedback] = useState<string | null>(null);

  // Members state
  const [members, setMembers] = useState<MemberItem[]>([]);
  const [newMemberUser, setNewMemberUser] = useState('');
  const [newMemberRole, setNewMemberRole] = useState<'editor' | 'viewer'>('editor');
  const [memberSaving, setMemberSaving] = useState(false);
  const [memberError, setMemberError] = useState<string | null>(null);

  // System Admin create user state
  const [newUsername, setNewUsername] = useState('');
  const [newDisplayName, setNewDisplayName] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [userCreatedMsg, setUserCreatedMsg] = useState<string | null>(null);

  const isOwner = partition?.role === 'owner';

  useEffect(() => {
    if (!open || !partition) return;
    setPolicyFeedback(null);
    setMemberError(null);
    setUserCreatedMsg(null);
    setPolicyLoading(true);

    Promise.all([
      cedarApi.getVerificationPolicy(partition.id),
      cedarApi.listMembers(partition.id),
    ])
      .then(([pol, mems]) => {
        setPolicy(pol);
        setDomainsInput(pol.allowed_domains.join(', '));
        setMembers(mems);
      })
      .catch(() => {})
      .finally(() => setPolicyLoading(false));
  }, [open, partition]);

  if (!open || !partition) return null;

  const handleSavePolicy = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!isOwner) return;
    setPolicySaving(true);
    setPolicyFeedback(null);
    try {
      const domains = domainsInput
        .split(/[,，\s\n]+/)
        .map((s) => s.trim())
        .filter(Boolean);
      const saved = await cedarApi.saveVerificationPolicy(partition.id, {
        ...policy,
        allowed_domains: domains,
      });
      setPolicy(saved);
      setDomainsInput(saved.allowed_domains.join(', '));
      setPolicyFeedback('出站边界策略已更新并立即生效。');
    } catch (err) {
      setPolicyFeedback(err instanceof ApiError ? err.message : '保存策略失败');
    } finally {
      setPolicySaving(false);
    }
  };

  const handleAddMember = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newMemberUser.trim()) return;
    setMemberSaving(true);
    setMemberError(null);
    try {
      const added = await cedarApi.addMember(partition.id, newMemberUser.trim(), newMemberRole);
      setMembers((prev) => [...prev.filter((m) => m.user_id !== added.user_id), added]);
      setNewMemberUser('');
    } catch (err) {
      setMemberError(err instanceof ApiError ? err.message : '添加成员失败');
    } finally {
      setMemberSaving(false);
    }
  };

  const handleRemoveMember = async (userId: string) => {
    try {
      await cedarApi.removeMember(partition.id, userId);
      setMembers((prev) => prev.filter((m) => m.user_id !== userId));
    } catch (err) {
      setMemberError(err instanceof ApiError ? err.message : '移除成员失败');
    }
  };

  const handleCreateLocalUser = async (e: React.FormEvent) => {
    e.preventDefault();
    setUserCreatedMsg(null);
    try {
      const created = await cedarApi.createUser({
        username: newUsername.trim(),
        display_name: newDisplayName.trim(),
        password: newPassword,
      });
      setUserCreatedMsg(`已创建本机账户 @${created.username}，可在「工作区成员」中将其加入当前分区。`);
      setNewUsername('');
      setNewDisplayName('');
      setNewPassword('');
    } catch (err) {
      setUserCreatedMsg(err instanceof ApiError ? err.message : '创建用户失败');
    }
  };

  return (
    <div className="modal-backdrop" onMouseDown={onClose}>
      <div
        className="modal-panel"
        style={{ maxWidth: 600 }}
        onMouseDown={(e) => e.stopPropagation()}
      >
        <div className="modal-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <Shield size={16} style={{ color: 'var(--accent-primary)' }} />
            <span style={{ fontWeight: 600, fontSize: 14 }}>
              {partition.name} · 权限与出站边界
            </span>
            <span className="badge mono">{partition.role}</span>
          </div>
          <button type="button" className="icon-btn" onClick={onClose}>
            <X size={15} />
          </button>
        </div>

        <div
          style={{
            display: 'flex',
            gap: 4,
            padding: '8px 16px 0',
            borderBottom: '1px solid var(--border-subtle)',
          }}
        >
          <button
            type="button"
            className={`btn btn-sm ${tab === 'policy' ? 'btn-primary' : 'btn-ghost'}`}
            style={{ borderBottomLeftRadius: 0, borderBottomRightRadius: 0 }}
            onClick={() => setTab('policy')}
          >
            <Shield size={13} />
            <span>云端与官网出站边界</span>
          </button>
          <button
            type="button"
            className={`btn btn-sm ${tab === 'members' ? 'btn-primary' : 'btn-ghost'}`}
            style={{ borderBottomLeftRadius: 0, borderBottomRightRadius: 0 }}
            onClick={() => setTab('members')}
          >
            <Users size={13} />
            <span>工作区成员 ({members.length})</span>
          </button>
          {user.is_system_admin && (
            <button
              type="button"
              className={`btn btn-sm ${tab === 'admin' ? 'btn-primary' : 'btn-ghost'}`}
              style={{ borderBottomLeftRadius: 0, borderBottomRightRadius: 0 }}
              onClick={() => setTab('admin')}
            >
              <UserPlus size={13} />
              <span>新建本机账户</span>
            </button>
          )}
        </div>

        <div className="modal-body">
          {policyLoading ? (
            <div style={{ padding: 20, display: 'flex', alignItems: 'center', gap: 8 }}>
              <Loader2 size={15} className="spin" />
              <span>正在加载工作区配置…</span>
            </div>
          ) : tab === 'policy' ? (
            <form
              onSubmit={handleSavePolicy}
              style={{ display: 'flex', flexDirection: 'column', gap: 12 }}
            >
              <div style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
                控制当前工作区是否允许将资料片段发送至 DeepSeek 云模型，以及核验任务可访问的官方网站域名白名单。
              </div>

              <label
                className="surface-card"
                style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}
              >
                <div>
                  <div style={{ fontWeight: 600, fontSize: 13 }}>允许调用云端大模型 (DeepSeek-Flash)</div>
                  <div style={{ fontSize: 11.8, color: 'var(--text-muted)' }}>
                    关闭后，即时问答将被禁止外发，资料核验仅执行零外发的本地原文对比。
                  </div>
                </div>
                <input
                  type="checkbox"
                  disabled={!isOwner}
                  checked={policy.allow_cloud}
                  onChange={(e) => setPolicy((p) => ({ ...p, allow_cloud: e.target.checked }))}
                />
              </label>

              <label
                className="surface-card"
                style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}
              >
                <div>
                  <div style={{ fontWeight: 600, fontSize: 13 }}>允许官网页面抓取与公开检索</div>
                  <div style={{ fontSize: 11.8, color: 'var(--text-muted)' }}>
                    允许在用户显式开启官网复核时读取获准域名下的公开公告或发布说明。
                  </div>
                </div>
                <input
                  type="checkbox"
                  disabled={!isOwner}
                  checked={policy.allow_web}
                  onChange={(e) => setPolicy((p) => ({ ...p, allow_web: e.target.checked }))}
                />
              </label>

              <div>
                <label style={{ display: 'block', fontSize: 12, marginBottom: 4 }}>
                  官网域名白名单（逗号分隔，留空表示不限制特定公网域名）
                </label>
                <input
                  type="text"
                  disabled={!isOwner}
                  className="field-input mono"
                  placeholder="例如 docs.python.org, go.dev, docs.pingcap.com"
                  value={domainsInput}
                  onChange={(e) => setDomainsInput(e.target.value)}
                />
              </div>

              {knowledgeBases.length > 0 && (
                <div>
                  <div style={{ fontSize: 12, marginBottom: 4 }}>
                    允许外发云端的知识库范围（默认不限；勾选限制后仅所选库可发送至云模型）
                  </div>
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                    <button
                      type="button"
                      disabled={!isOwner}
                      className={`btn btn-sm ${policy.allowed_knowledge_base_ids === null ? 'btn-primary' : ''}`}
                      onClick={() =>
                        setPolicy((p) => ({ ...p, allowed_knowledge_base_ids: null }))
                      }
                    >
                      全部知识库均可授权
                    </button>
                    {knowledgeBases.map((kb) => {
                      const restricted = policy.allowed_knowledge_base_ids !== null;
                      const checked =
                        restricted && policy.allowed_knowledge_base_ids?.includes(kb.id);
                      return (
                        <button
                          key={kb.id}
                          type="button"
                          disabled={!isOwner}
                          className={`btn btn-sm ${checked ? 'btn-primary' : ''}`}
                          onClick={() => {
                            setPolicy((prev) => {
                              const base = new Set(prev.allowed_knowledge_base_ids ?? []);
                              if (base.has(kb.id)) base.delete(kb.id);
                              else base.add(kb.id);
                              return {
                                ...prev,
                                allowed_knowledge_base_ids: Array.from(base),
                              };
                            });
                          }}
                        >
                          {kb.name}
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}

              {policyFeedback && (
                <div style={{ fontSize: 12.5, color: 'var(--accent-primary)' }}>
                  {policyFeedback}
                </div>
              )}

              {isOwner && (
                <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                  <button type="submit" className="btn btn-primary" disabled={policySaving}>
                    {policySaving && <Loader2 size={13} className="spin" />}
                    <span>保存出站策略</span>
                  </button>
                </div>
              )}
            </form>
          ) : tab === 'members' ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              {isOwner && (
                <form
                  onSubmit={handleAddMember}
                  style={{ display: 'flex', gap: 8, alignItems: 'center' }}
                >
                  <input
                    type="text"
                    className="field-input"
                    placeholder="输入已存在的用户名，如 alice"
                    value={newMemberUser}
                    onChange={(e) => setNewMemberUser(e.target.value)}
                  />
                  <select
                    className="field-select"
                    style={{ width: 130 }}
                    value={newMemberRole}
                    onChange={(e) => setNewMemberRole(e.target.value as 'editor' | 'viewer')}
                  >
                    <option value="editor">编辑者 (editor)</option>
                    <option value="viewer">只读成员 (viewer)</option>
                  </select>
                  <button type="submit" className="btn btn-primary" disabled={memberSaving}>
                    添加
                  </button>
                </form>
              )}
              {memberError && (
                <div style={{ fontSize: 12, color: 'var(--status-conflict)' }}>{memberError}</div>
              )}
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {members.map((m) => (
                  <div
                    key={m.user_id}
                    className="surface-card"
                    style={{
                      padding: '8px 12px',
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                    }}
                  >
                    <div>
                      <span style={{ fontWeight: 600 }}>{m.display_name}</span>
                      <span
                        className="mono"
                        style={{ marginLeft: 8, fontSize: 11.5, color: 'var(--text-muted)' }}
                      >
                        @{m.username}
                      </span>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <span className="badge mono">{m.role}</span>
                      {isOwner && !m.is_current_user && (
                        <button
                          type="button"
                          className="icon-btn"
                          onClick={() => handleRemoveMember(m.user_id)}
                          title="移除成员"
                        >
                          <Trash2 size={13} />
                        </button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <form
              onSubmit={handleCreateLocalUser}
              style={{ display: 'flex', flexDirection: 'column', gap: 10 }}
            >
              <div style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
                系统管理员可在此直接创建本机协作账户（密码需至少 12 个字符）。
              </div>
              <input
                type="text"
                required
                className="field-input mono"
                placeholder="登录用户名（字母/数字/下划线）"
                value={newUsername}
                onChange={(e) => setNewUsername(e.target.value)}
              />
              <input
                type="text"
                required
                className="field-input"
                placeholder="显示姓名，例如 张工"
                value={newDisplayName}
                onChange={(e) => setNewDisplayName(e.target.value)}
              />
              <input
                type="password"
                required
                minLength={12}
                className="field-input"
                placeholder="初始密码（至少 12 位）"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
              />
              {userCreatedMsg && (
                <div style={{ fontSize: 12.5, color: 'var(--accent-primary)' }}>
                  {userCreatedMsg}
                </div>
              )}
              <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                <button type="submit" className="btn btn-primary">
                  创建本机账户
                </button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  );
};
