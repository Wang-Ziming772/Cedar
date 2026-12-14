import React, { useEffect, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  Eye,
  EyeOff,
  Loader2,
  Moon,
  RefreshCw,
  ShieldCheck,
  Sun,
  Terminal,
} from 'lucide-react';
import { CedarMark, DualManualIllustration } from './CedarMark';
import { indexLabel } from './RuntimeStatus';
import { ApiError, cedarApi } from '../lib/api';
import { createTranslator, LOCALE_OPTIONS, type LocaleCode } from '../lib/i18n';
import type { WorkspaceHealth } from '../lib/types';

interface LoginScreenProps {
  locale: LocaleCode;
  onChangeLocale: (loc: LocaleCode) => void;
  theme: 'dark' | 'light';
  onToggleTheme: () => void;
  onAuthenticated: () => void;
}

export const LoginScreen: React.FC<LoginScreenProps> = ({
  locale,
  onChangeLocale,
  theme,
  onToggleTheme,
  onAuthenticated,
}) => {
  const t = createTranslator(locale);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showAdminGuide, setShowAdminGuide] = useState(false);

  const [health, setHealth] = useState<WorkspaceHealth | null>(null);
  const [checkingHealth, setCheckingHealth] = useState(true);
  const [healthError, setHealthError] = useState<string | null>(null);

  const probeHealth = async () => {
    setCheckingHealth(true);
    setHealthError(null);
    try {
      const report = await cedarApi.getWorkspaceHealth();
      setHealth(report);
    } catch {
      setHealth(null);
      setHealthError('无法连接本机 Cedar 服务 (127.0.0.1)，请确认后台 API 与 Qdrant 已启动。');
    } finally {
      setCheckingHealth(false);
    }
  };

  useEffect(() => {
    void probeHealth();
  }, []);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!username.trim() || !password) return;
    setSubmitting(true);
    setError(null);
    try {
      await cedarApi.login(username.trim(), password);
      onAuthenticated();
    } catch (err) {
      if (err instanceof ApiError) {
        setError(err.message);
      } else {
        setError('网络请求失败，请检查本机服务状态后重试。');
      }
    } finally {
      setSubmitting(false);
    }
  };

  const isReady = health?.status === 'ok';
  const verMode = health?.verification?.mode;

  return (
    <div className="auth-screen">
      {/* Left Architectural Showcase */}
      <aside className="auth-showcase">
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <CedarMark size={28} />
            <div>
              <div style={{ fontWeight: 700, fontSize: 16, letterSpacing: '-0.02em' }}>
                Cedar Desktop
              </div>
              <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>
                {t('appSubtitle')}{health?.version && ' · v' + health.version}
              </div>
            </div>
          </div>

          <div style={{ marginTop: 52 }}>
            <DualManualIllustration size={60} />
            <h1
              style={{
                margin: '20px 0 12px',
                fontSize: 26,
                fontWeight: 650,
                lineHeight: 1.3,
                letterSpacing: '-0.025em',
              }}
            >
              读懂实验结果，回到原文核对。
            </h1>
            <p
              style={{
                margin: 0,
                fontSize: 14,
                lineHeight: 1.7,
                color: 'var(--text-secondary)',
                maxWidth: 460,
              }}
            >
              指定论文追问一个数字，或把几篇论文的结果放到一起，核对数据划分和评测条件。遇到新版技术手册，也可以逐条复查默认值和生效版本。
            </p>
          </div>

          <div
            style={{
              marginTop: 32,
              display: 'grid',
              gridTemplateColumns: '1fr 1fr',
              gap: 10,
              maxWidth: 480,
            }}
          >
            <div className="surface-card" style={{ padding: '12px 14px' }}>
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  fontSize: 12,
                  fontWeight: 600,
                  color: 'var(--accent-primary)',
                }}
              >
                <ShieldCheck size={14} />
                <span>查看证据</span>
              </div>
              <div style={{ marginTop: 4, fontSize: 12, color: 'var(--text-secondary)' }}>
                从回答或对照表打开引用，查看保存的原文摘录和页码。
              </div>
            </div>
            <div className="surface-card" style={{ padding: '12px 14px' }}>
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  fontSize: 12,
                  fontWeight: 600,
                  color: 'var(--accent-amber)',
                }}
              >
                <Terminal size={14} />
                <span>继续研究</span>
              </div>
              <div style={{ marginTop: 4, fontSize: 12, color: 'var(--text-secondary)' }}>
                保留修订与备注，只复查有疑问的行，再导出 Markdown 或 CSV。
              </div>
            </div>
          </div>
        </div>

        {/* Local Runtime Health Card */}
        <div className="surface-card" style={{ maxWidth: 480 }}>
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 8,
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12.5 }}>
              {checkingHealth ? (
                <Loader2 size={14} className="spin" style={{ color: 'var(--accent-amber)' }} />
              ) : isReady ? (
                <CheckCircle2 size={14} style={{ color: 'var(--status-supported)' }} />
              ) : (
                <AlertCircle size={14} style={{ color: 'var(--status-unverified)' }} />
              )}
              <span style={{ fontWeight: 600 }}>
                {checkingHealth
                  ? '正在检查本机运行服务…'
                  : isReady
                    ? t('workbenchReady')
                    : healthError
                      ? '本机服务未响应'
                      : '服务处于降级或只读状态'}
              </span>
            </div>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={probeHealth}
              disabled={checkingHealth}
            >
              <RefreshCw size={12} className={checkingHealth ? 'spin' : ''} />
              <span>重新检查</span>
            </button>
          </div>
          {healthError ? (
            <div style={{ marginTop: 6, fontSize: 12, color: 'var(--status-conflict)' }}>
              {healthError}
            </div>
          ) : (
            health && (
              <div
                className="mono"
                style={{
                  marginTop: 7,
                  display: 'flex',
                  flexWrap: 'wrap',
                  gap: 10,
                  fontSize: 11,
                  color: 'var(--text-muted)',
                }}
              >
                <span>{verMode === 'read_only' ? '报告只读' : '研究台'}</span>
                <span>·</span>
                <span>{indexLabel(health)}</span>
              </div>
            )
          )}
        </div>
      </aside>

      {/* Right Login Pane */}
      <main className="auth-form-pane">
        <div
          style={{
            width: '100%',
            maxWidth: 380,
            display: 'flex',
            flexDirection: 'column',
            gap: 20,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <CedarMark size={24} />
              <span style={{ fontWeight: 650, fontSize: 15 }}>{t('signIn')}</span>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <select
                aria-label="界面语言"
                className="field-select"
                style={{ width: 'auto', padding: '4px 8px', fontSize: 12 }}
                value={locale}
                onChange={(e) => onChangeLocale(e.target.value as LocaleCode)}
              >
                {LOCALE_OPTIONS.map((opt) => (
                  <option key={opt.code} value={opt.code}>
                    {opt.label}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="icon-btn"
                onClick={onToggleTheme}
                title={theme === 'dark' ? t('themeLight') : t('themeDark')}
              >
                {theme === 'dark' ? <Sun size={15} /> : <Moon size={15} />}
              </button>
            </div>
          </div>

          <form
            onSubmit={handleSubmit}
            className="surface-card"
            style={{ display: 'flex', flexDirection: 'column', gap: 14, padding: '22px 20px' }}
          >
            <div>
              <label
                htmlFor="cedar-username"
                style={{
                  display: 'block',
                  fontSize: 12,
                  fontWeight: 500,
                  color: 'var(--text-secondary)',
                  marginBottom: 5,
                }}
              >
                {t('username')}
              </label>
              <input
                id="cedar-username"
                type="text"
                autoComplete="username"
                autoFocus
                className="field-input"
                placeholder="例如 admin"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
              />
            </div>

            <div>
              <label
                htmlFor="cedar-password"
                style={{
                  display: 'block',
                  fontSize: 12,
                  fontWeight: 500,
                  color: 'var(--text-secondary)',
                  marginBottom: 5,
                }}
              >
                {t('password')}
              </label>
              <div style={{ position: 'relative' }}>
                <input
                  id="cedar-password"
                  type={showPassword ? 'text' : 'password'}
                  autoComplete="current-password"
                  className="field-input"
                  style={{ paddingRight: 34 }}
                  placeholder="输入本机账户密码"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                />
                <button
                  type="button"
                  className="icon-btn"
                  style={{ position: 'absolute', right: 4, top: 3, width: 26, height: 26 }}
                  onClick={() => setShowPassword((v) => !v)}
                  tabIndex={-1}
                >
                  {showPassword ? <EyeOff size={14} /> : <Eye size={14} />}
                </button>
              </div>
            </div>

            {error && (
              <div
                style={{
                  padding: '8px 10px',
                  borderRadius: 'var(--radius-sm)',
                  background: 'var(--status-conflict-bg)',
                  border: '1px solid var(--status-conflict-border)',
                  color: 'var(--status-conflict)',
                  fontSize: 12.5,
                  display: 'flex',
                  alignItems: 'flex-start',
                  gap: 7,
                }}
              >
                <AlertCircle size={14} style={{ marginTop: 2, flexShrink: 0 }} />
                <span>{error}</span>
              </div>
            )}

            <button
              type="submit"
              className="btn btn-primary"
              style={{ width: '100%', padding: '9px 14px', marginTop: 2 }}
              disabled={submitting || !username.trim() || !password}
            >
              {submitting && <Loader2 size={14} className="spin" />}
              <span>{submitting ? '正在验证会话…' : '进入工作台'}</span>
            </button>
          </form>

          <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              style={{ padding: '3px 6px' }}
              onClick={() => setShowAdminGuide((v) => !v)}
            >
              首次安装尚未创建账户？查看初始化命令
            </button>
            {showAdminGuide && (
              <div
                className="surface-card mono"
                style={{
                  marginTop: 8,
                  padding: '10px 12px',
                  fontSize: 11.5,
                  color: 'var(--text-secondary)',
                }}
              >
                <div style={{ marginBottom: 4, color: 'var(--text-muted)' }}>
                  安装版在首次启动时创建管理员。源码版可在项目目录执行
                </div>
                <div style={{ color: 'var(--accent-primary)', userSelect: 'all' }}>
                  uv run --frozen python scripts/create_admin.py
                </div>
              </div>
            )}
          </div>
        </div>
      </main>
    </div>
  );
};
