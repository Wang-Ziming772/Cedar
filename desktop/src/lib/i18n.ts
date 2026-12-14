export type LocaleCode = 'zh-CN' | 'en' | 'ja' | 'fr';

export interface LocaleOption {
  code: LocaleCode;
  label: string;
  shortLabel: string;
}

export const LOCALE_OPTIONS: LocaleOption[] = [
  { code: 'zh-CN', label: '简体中文', shortLabel: '中' },
  { code: 'en', label: 'English', shortLabel: 'EN' },
  { code: 'ja', label: '日本語', shortLabel: '日' },
  { code: 'fr', label: 'Français', shortLabel: 'FR' },
];

type DictKey =
  | 'appTitle'
  | 'appSubtitle'
  | 'navAsk'
  | 'navVerify'
  | 'navCorpus'
  | 'newChat'
  | 'newVerification'
  | 'newKnowledgeBase'
  | 'commandPlaceholder'
  | 'workspaceSwitch'
  | 'createWorkspace'
  | 'manageWorkspace'
  | 'modeDocuments'
  | 'modeFallback'
  | 'modeHybrid'
  | 'modeDocumentsDesc'
  | 'modeFallbackDesc'
  | 'modeHybridDesc'
  | 'publicSources'
  | 'effortLow'
  | 'effortHigh'
  | 'effortMax'
  | 'send'
  | 'stop'
  | 'composerPlaceholder'
  | 'scopeLoading'
  | 'scopeFailure'
  | 'scopeRetry'
  | 'historyScopeFailure'
  | 'historyRetry'
  | 'reasoningTitle'
  | 'latestThought'
  | 'backToBottom'
  | 'inspectorTitle'
  | 'inspectorEmpty'
  | 'exportMd'
  | 'exportCsv'
  | 'saveRevision'
  | 'reverifySelected'
  | 'readOnlyMode'
  | 'workbenchReady'
  | 'logout'
  | 'signIn'
  | 'username'
  | 'password'
  | 'themeDark'
  | 'themeLight';

const DICTIONARIES: Record<LocaleCode, Record<DictKey, string>> = {
  'zh-CN': {
    appTitle: 'Cedar',
    appSubtitle: '论文与技术文档研究工作台',
    navAsk: '即时查阅',
    navVerify: '研究台',
    navCorpus: '资料库',
    newChat: '新建查阅会话',
    newVerification: '新建研究任务',
    newKnowledgeBase: '新建知识库',
    commandPlaceholder: '搜索会话、论文、研究报告或执行命令…',
    workspaceSwitch: '切换工作区',
    createWorkspace: '新建工作区',
    manageWorkspace: '成员与出站策略',
    modeDocuments: '仅文档',
    modeFallback: '智能增强',
    modeHybrid: '研究模式',
    modeDocumentsDesc: '仅查阅所选资料，标出原文出处与证据缺口',
    modeFallbackDesc: '优先查阅相关本地资料，按需补充公开来源或通用知识',
    modeHybridDesc: '多步研究公开来源，也可结合所选本地资料',
    publicSources: '公开来源',
    effortLow: '轻量 low',
    effortHigh: '均衡 high',
    effortMax: '深度 max',
    send: '发送',
    stop: '停止',
    composerPlaceholder: '输入问题、论文链接或资料核查目标…（Enter 发送，Shift+Enter 换行）',
    scopeLoading: '正在读取工作区与查阅范围…',
    scopeFailure: '工作区暂时无法读取。',
    scopeRetry: '重新加载工作区',
    historyScopeFailure: '暂时无法恢复上次查阅范围，已保留草稿。重新加载后即可发送。',
    historyRetry: '重新加载历史',
    reasoningTitle: '思考与取证链路',
    latestThought: '回到最新思考',
    backToBottom: '回到底部',
    inspectorTitle: '原文与证据核对',
    inspectorEmpty: '点击回答中的引用编号（如 S1）或核验表中的证据标签，在此对照冻结原文与上下文。',
    exportMd: '导出 Markdown',
    exportCsv: '导出 CSV 对照表',
    saveRevision: '保存新修订',
    reverifySelected: '派生复查所选行',
    readOnlyMode: '只读核验模式',
    workbenchReady: '本机引擎就绪',
    logout: '退出登录',
    signIn: '登录本机工作台',
    username: '用户名',
    password: '密码',
    themeDark: '黑曜松木',
    themeLight: '暖宣纸白',
  },
  en: {
    appTitle: 'Cedar',
    appSubtitle: 'Technical Verification Workbench',
    navAsk: 'Ask',
    navVerify: 'Research',
    navCorpus: 'Corpus',
    newChat: 'New Thread',
    newVerification: 'New research task',
    newKnowledgeBase: 'New Knowledge Base',
    commandPlaceholder: 'Search threads, manuals, reports, or run actions…',
    workspaceSwitch: 'Workspace',
    createWorkspace: 'New Workspace',
    manageWorkspace: 'Members & Egress Policy',
    modeDocuments: 'Docs Only',
    modeFallback: 'Smart Fallback',
    modeHybrid: 'Deep Research',
    modeDocumentsDesc: 'Strictly grounded in selected knowledge bases with citations',
    modeFallbackDesc: 'Model knowledge augmented by local docs or web on demand',
    modeHybridDesc: 'Research public sources and optionally combine local documents',
    publicSources: 'Public sources',
    effortLow: 'Low',
    effortHigh: 'High',
    effortMax: 'Max',
    send: 'Send',
    stop: 'Stop',
    composerPlaceholder: 'Ask a question, paste a paper link, or compare documents… (Enter to send, Shift+Enter newline)',
    scopeLoading: 'Loading workspace and search scope…',
    scopeFailure: 'Unable to load this workspace.',
    scopeRetry: 'Reload workspace',
    historyScopeFailure: 'Your draft is saved in the composer. Reload the previous search scope before sending.',
    historyRetry: 'Reload history',
    reasoningTitle: 'Reasoning & Retrieval Trace',
    latestThought: 'Latest thought',
    backToBottom: 'Back to bottom',
    inspectorTitle: 'Evidence & Frozen Source',
    inspectorEmpty: 'Select any inline citation [S1] or verification evidence badge to inspect the verbatim source.',
    exportMd: 'Export Markdown',
    exportCsv: 'Export CSV',
    saveRevision: 'Save Revision',
    reverifySelected: 'Re-verify Selected Rows',
    readOnlyMode: 'Read-Only Mode',
    workbenchReady: 'Local Engine Ready',
    logout: 'Sign Out',
    signIn: 'Sign In to Cedar',
    username: 'Username',
    password: 'Password',
    themeDark: 'Obsidian',
    themeLight: 'Parchment',
  },
  ja: {
    appTitle: 'Cedar',
    appSubtitle: '技術資料検証ワークベンチ',
    navAsk: '即時照会',
    navVerify: '研究',
    navCorpus: '資料ライブラリ',
    newChat: '新規スレッド',
    newVerification: '新規研究タスク',
    newKnowledgeBase: '新規ナレッジベース',
    commandPlaceholder: 'スレッド、資料、検証レポートを検索…',
    workspaceSwitch: 'ワークスペース',
    createWorkspace: '新規ワークスペース',
    manageWorkspace: 'メンバーと送信ポリシー',
    modeDocuments: '資料のみ',
    modeFallback: 'スマート補完',
    modeHybrid: 'リサーチ',
    modeDocumentsDesc: '選択したナレッジベースの原文のみに基づいて回答',
    modeFallbackDesc: '必要に応じてローカル資料とWeb検索を併用',
    modeHybridDesc: 'ReActによる複数ソースの交差検証',
    publicSources: '公開情報',
    effortLow: 'Low',
    effortHigh: 'High',
    effortMax: 'Max',
    send: '送信',
    stop: '停止',
    composerPlaceholder: '技術的な質問や仕様比較を入力… (Enterで送信、Shift+Enterで改行)',
    scopeLoading: 'ワークスペースと検索範囲を読み込んでいます…',
    scopeFailure: 'ワークスペースを読み込めませんでした。',
    scopeRetry: 'ワークスペースを再読み込み',
    historyScopeFailure: '前回の検索範囲を復元できませんでした。入力内容は保持されています。再読み込み後に送信できます。',
    historyRetry: '履歴を再読み込み',
    reasoningTitle: '推論プロセス',
    latestThought: '最新の思考へ',
    backToBottom: '一番下へ',
    inspectorTitle: '証拠と凍結原文',
    inspectorEmpty: '引用バッジ [S1] または検証行をクリックして原文を確認します。',
    exportMd: 'Markdown出力',
    exportCsv: 'CSV出力',
    saveRevision: '改訂を保存',
    reverifySelected: '選択行を再検証',
    readOnlyMode: '読み取り専用',
    workbenchReady: 'ローカル準備完了',
    logout: 'ログアウト',
    signIn: 'ワークベンチにログイン',
    username: 'ユーザー名',
    password: 'パスワード',
    themeDark: 'オブシディアン',
    themeLight: 'パーチメント',
  },
  fr: {
    appTitle: 'Cedar',
    appSubtitle: 'Atelier de Vérification Technique',
    navAsk: 'Consulter',
    navVerify: 'Étudier',
    navCorpus: 'Corpus',
    newChat: 'Nouvelle session',
    newVerification: 'Nouvelle étude',
    newKnowledgeBase: 'Nouvelle base',
    commandPlaceholder: 'Rechercher sessions, documents, rapports…',
    workspaceSwitch: 'Espace',
    createWorkspace: 'Nouvel espace',
    manageWorkspace: 'Membres et politique sortante',
    modeDocuments: 'Docs seuls',
    modeFallback: ' Hybride auto',
    modeHybrid: 'Recherche',
    modeDocumentsDesc: 'Réponses strictement fondées sur les documents sélectionnés',
    modeFallbackDesc: 'Connaissances enrichies par les documents ou le web',
    modeHybridDesc: 'Vérification croisée multi-étapes ReAct',
    publicSources: 'Sources publiques',
    effortLow: 'Low',
    effortHigh: 'High',
    effortMax: 'Max',
    send: 'Envoyer',
    stop: 'Arrêter',
    composerPlaceholder: 'Posez une question technique ou comparez deux versions…',
    scopeLoading: 'Chargement de l’espace de travail et du périmètre de recherche…',
    scopeFailure: 'Impossible de charger cet espace de travail.',
    scopeRetry: 'Recharger l’espace',
    historyScopeFailure: 'Le brouillon est conservé. Rechargez le périmètre de recherche précédent avant l’envoi.',
    historyRetry: 'Recharger l’historique',
    reasoningTitle: 'Raisonnement et collecte',
    latestThought: 'Dernière réflexion',
    backToBottom: 'Revenir en bas',
    inspectorTitle: 'Preuves et source figée',
    inspectorEmpty: 'Cliquez sur une citation [S1] ou une preuve pour lire la source originale.',
    exportMd: 'Exporter Markdown',
    exportCsv: 'Exporter CSV',
    saveRevision: 'Enregistrer révision',
    reverifySelected: 'Revérifier la sélection',
    readOnlyMode: 'Lecture seule',
    workbenchReady: 'Moteur local prêt',
    logout: 'Déconnexion',
    signIn: 'Connexion locale',
    username: 'Identifiant',
    password: 'Mot de passe',
    themeDark: 'Obsidienne',
    themeLight: 'Parchemin',
  },
};

export function createTranslator(locale: LocaleCode) {
  const dict = DICTIONARIES[locale] ?? DICTIONARIES['zh-CN'];
  return (key: DictKey): string => dict[key] ?? DICTIONARIES['zh-CN'][key];
}
