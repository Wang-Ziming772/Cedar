using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Cedar.Launcher;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace Cedar.Desktop
{
    internal sealed class DesktopWindow : Form
    {
        private readonly ProjectLayout _layout;
        private readonly SessionLog _log;
        private readonly EventWaitHandle _focus;
        private readonly EventWaitHandle _exit;
        private readonly StartupCoordinator _startup;
        private readonly ShutdownCoordinator _shutdown;
        private readonly System.Windows.Forms.Timer _commands;
        private readonly NotifyIcon _tray;
        private readonly ContextMenuStrip _trayMenu;
        private readonly Panel _statusPanel;
        private readonly Label _status;
        private readonly Button _retry;
        private readonly bool _cpuOnly;
        private WebView2 _view;
        private CoreWebView2Environment _environment;
        private Uri _server;
        private Task _startTask;
        private bool _exiting;
        private bool _allowClose;
        private bool _servicesRequested;

        public DesktopWindow(ProjectLayout layout, SessionLog log, EventWaitHandle focus, EventWaitHandle exit, bool cpuOnly)
        {
            _layout = layout;
            _log = log;
            _focus = focus;
            _exit = exit;
            _cpuOnly = cpuOnly;
            string ownerId = Guid.NewGuid().ToString("N");
            _startup = new StartupCoordinator(layout, log, ownerId);
            _shutdown = new ShutdownCoordinator(layout, log, ownerId);

            SuspendLayout();
            Text = "Cedar";
            Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            Size = new Size(1360, 880);
            MinimumSize = new Size(760, 560);
            StartPosition = FormStartPosition.CenterScreen;
            AutoScaleDimensions = new SizeF(96f, 96f);
            AutoScaleMode = AutoScaleMode.Dpi;
            Font = new Font("Microsoft YaHei UI", 10);

            _statusPanel = new Panel { Dock = DockStyle.Fill, BackColor = Color.FromArgb(245, 248, 248) };
            Controls.Add(_statusPanel);
            FlowLayoutPanel stack = new FlowLayoutPanel
            {
                Dock = DockStyle.Top,
                Height = 320,
                Padding = new Padding(32),
                FlowDirection = FlowDirection.TopDown,
                WrapContents = false,
            };
            _statusPanel.Controls.Add(stack);
            stack.Controls.Add(new Label { Text = "Cedar", AutoSize = true, Font = new Font(Font.FontFamily, 24, FontStyle.Bold) });
            _status = new Label { AutoSize = true, MaximumSize = new Size(640, 0), Margin = new Padding(3, 12, 3, 16) };
            stack.Controls.Add(_status);
            _retry = new Button { Text = "重试", AutoSize = true };
            _retry.Click += delegate { StartWorkspace(); };
            stack.Controls.Add(_retry);
            Button logs = new Button { Text = "打开启动日志", AutoSize = true };
            logs.Click += delegate { OpenShell(_log.Path); };
            stack.Controls.Add(logs);
            Button quit = new Button { Text = "退出 Cedar", AutoSize = true };
            quit.Click += async delegate { await ExitAsync(); };
            stack.Controls.Add(quit);

            _trayMenu = new ContextMenuStrip();
            _trayMenu.Items.Add("打开 Cedar", null, delegate { RestoreWindow(); });
            _trayMenu.Items.Add("打开启动日志", null, delegate { OpenShell(_log.Path); });
            _trayMenu.Items.Add("退出 Cedar", null, async delegate { await ExitAsync(); });
            _tray = new NotifyIcon { Text = "Cedar", Icon = Icon, ContextMenuStrip = _trayMenu, Visible = true };
            _tray.DoubleClick += delegate { RestoreWindow(); };
            _commands = new System.Windows.Forms.Timer { Interval = 350 };
            _commands.Tick += async delegate
            {
                if (_focus.WaitOne(0)) RestoreWindow();
                if (_exit.WaitOne(0)) await ExitAsync();
            };
            _commands.Start();

            Shown += delegate { StartWorkspace(); };
            ResumeLayout(false);
        }

        private void StartWorkspace()
        {
            if (_exiting || (_startTask != null && !_startTask.IsCompleted)) return;
            _startTask = StartWorkspaceAsync();
        }

        private async Task StartWorkspaceAsync()
        {
            _retry.Enabled = false;
            ShowStatus("正在检查本机环境…");
            try
            {
                if (!File.Exists(Path.Combine(_layout.Root, "desktop", "dist", "index.html")))
                {
                    ShowStatus("缺少桌面界面的构建产物。请修复安装后重试。");
                    return;
                }
                CoreWebView2Environment.GetAvailableBrowserVersionString();
                string initialUsername = null;
                string initialPassword = null;
                if (FirstRunDialog.NeedsSetup(_layout))
                {
                    using (FirstRunDialog setup = new FirstRunDialog(_layout))
                    {
                        if (setup.ShowDialog(this) != DialogResult.OK)
                        {
                            if (setup.OpenedExistingWorkspace)
                            {
                                BeginInvoke(new Action(async () => await ExitAsync()));
                                return;
                            }
                            ShowStatus("完成首次配置后即可启动 Cedar。");
                            return;
                        }
                        initialUsername = setup.Username;
                        initialPassword = setup.Password;
                    }
                }
                if (_exiting) return;

                _servicesRequested = true;
                Progress<LauncherProgress> progress = new Progress<LauncherProgress>(DisplayProgress);
                StartupResult result = await _startup.RunAsync(progress, CancellationToken.None, initialUsername, initialPassword);
                if (result.Success && initialUsername != null) FirstRunDialog.FinishSetup(_layout);
                if (_exiting) return;
                if (!result.Success)
                {
                    ShowStatus(result.Error);
                    return;
                }

                _server = result.AppUrl;
                ShowStatus("本机服务已就绪，正在打开工作台…");
                if (_view != null) _view.Dispose();
                _view = new WebView2 { Dock = DockStyle.Fill };
                Controls.Add(_view);
                _statusPanel.BringToFront();
                if (_environment == null)
                {
                    CoreWebView2EnvironmentOptions options = _cpuOnly
                        ? new CoreWebView2EnvironmentOptions("--disable-gpu") : null;
                    _environment = await CoreWebView2Environment.CreateAsync(
                        null, Path.Combine(_layout.ProfileRoot, "WebView2"), options);
                }
                await _view.EnsureCoreWebView2Async(_environment);
                if (_exiting) return;
                ConfigureView(_view.CoreWebView2);
                _view.CoreWebView2.NavigationStarting += delegate(object sender, CoreWebView2NavigationStartingEventArgs e)
                {
                    Uri target;
                    if (Uri.TryCreate(e.Uri, UriKind.Absolute, out target) &&
                        IsLocal(target) && target.AbsolutePath.StartsWith("/desktop/", StringComparison.Ordinal)) return;
                    e.Cancel = true;
                    if (e.IsUserInitiated) OpenExternal(e.Uri);
                };
                _view.CoreWebView2.NewWindowRequested += OpenNewWindow;
                _view.CoreWebView2.ProcessFailed += delegate(object sender, CoreWebView2ProcessFailedEventArgs e)
                {
                    _log.WriteLine("WebView2 process failure: " + e.ProcessFailedKind);
                    if (e.ProcessFailedKind == CoreWebView2ProcessFailedKind.BrowserProcessExited ||
                        e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessExited)
                    {
                        ShowStatus("工作台窗口已断开。可以重试连接本机服务。");
                    }
                };
                _view.CoreWebView2.NavigationCompleted += delegate(object sender, CoreWebView2NavigationCompletedEventArgs e)
                {
                    if (_exiting || e.WebErrorStatus == CoreWebView2WebErrorStatus.OperationCanceled) return;
                    if (e.IsSuccess)
                    {
                        _view.BringToFront();
                        _view.Focus();
                    }
                    else
                    {
                        _log.WriteLine("Workspace navigation failed: " + e.WebErrorStatus);
                        ShowStatus("无法加载本机工作台。请重试或查看日志。");
                    }
                };
                _view.CoreWebView2.Navigate(new Uri(_server, "desktop/").AbsoluteUri);
            }
            catch (WebView2RuntimeNotFoundException)
            {
                ShowStatus("缺少 Microsoft Edge WebView2 Runtime。请重新运行 Cedar 安装程序。");
            }
            catch (Exception error)
            {
                _log.WriteLine(error.ToString());
                ShowStatus("无法打开 Cedar。请查看启动日志后重试。");
            }
            finally
            {
                _retry.Enabled = true;
            }
        }

        private void DisplayProgress(LauncherProgress progress)
        {
            if (_exiting) return;
            string message = progress.Message;
            if (message.StartsWith("[2/5]")) ShowStatus("正在启动本机向量索引服务…");
            if (message.StartsWith("[3/5]")) ShowStatus("正在检查并迁移本机数据库…");
            if (message.StartsWith("[4/5]")) ShowStatus("正在启动 Cedar 服务…");
            if (message.StartsWith("[5/5]")) ShowStatus("正在等待工作台就绪…");
        }

        private static void ConfigureView(CoreWebView2 view)
        {
            view.Settings.AreHostObjectsAllowed = false;
            view.Settings.IsWebMessageEnabled = false;
            view.Settings.AreDevToolsEnabled = false;
            view.Settings.IsStatusBarEnabled = false;
            view.Settings.IsBuiltInErrorPageEnabled = false;
            view.PermissionRequested += delegate(object sender, CoreWebView2PermissionRequestedEventArgs e)
            {
                e.State = CoreWebView2PermissionState.Deny;
            };
        }

        private bool IsLocal(Uri target)
        {
            return _server != null && target.Scheme == _server.Scheme &&
                target.Host == _server.Host && target.Port == _server.Port && target.UserInfo.Length == 0;
        }

        private async void OpenNewWindow(object sender, CoreWebView2NewWindowRequestedEventArgs args)
        {
            args.Handled = true;
            if (!args.IsUserInitiated) return;
            Uri target;
            if (!Uri.TryCreate(args.Uri, UriKind.Absolute, out target)) return;
            if (!IsLocal(target))
            {
                OpenExternal(args.Uri);
                return;
            }
            if (!Regex.IsMatch(target.AbsolutePath, @"^/api/v1/partitions/[^/]+/source-versions/[^/]+/original$")) return;

            using (CoreWebView2Deferral deferred = args.GetDeferral())
            {
                Form preview = new Form
                {
                    Text = "Cedar · 原件",
                    Icon = Icon,
                    Size = new Size(960, 720),
                    StartPosition = FormStartPosition.CenterParent,
                    AutoScaleDimensions = new SizeF(96f, 96f),
                    AutoScaleMode = AutoScaleMode.Dpi,
                };
                try
                {
                    WebView2 view = new WebView2 { Dock = DockStyle.Fill };
                    preview.Controls.Add(view);
                    preview.Show(this);
                    await view.EnsureCoreWebView2Async(_environment);
                    ConfigureView(view.CoreWebView2);
                    view.CoreWebView2.NavigationStarting += delegate(object unused, CoreWebView2NavigationStartingEventArgs e)
                    {
                        e.Cancel = e.Uri != target.AbsoluteUri;
                    };
                    view.CoreWebView2.NewWindowRequested += delegate(object unused, CoreWebView2NewWindowRequestedEventArgs e)
                    {
                        e.Handled = true;
                    };
                    args.NewWindow = view.CoreWebView2;
                }
                catch (Exception error)
                {
                    preview.Close();
                    _log.WriteLine(error.ToString());
                    MessageBox.Show(this, "无法打开冻结原件。请查看启动日志。", "Cedar");
                }
            }
        }

        private void OpenExternal(string value)
        {
            Uri target;
            if (Uri.TryCreate(value, UriKind.Absolute, out target) && !IsLocal(target) &&
                (target.Scheme == Uri.UriSchemeHttp || target.Scheme == Uri.UriSchemeHttps))
            {
                OpenShell(target.AbsoluteUri);
            }
        }

        private void OpenShell(string path)
        {
            try { Process.Start(new ProcessStartInfo(path) { UseShellExecute = true }); }
            catch (Exception error) { _log.WriteLine(error.ToString()); }
        }

        private void ShowStatus(string message)
        {
            _status.Text = message;
            _statusPanel.BringToFront();
        }

        private void RestoreWindow()
        {
            Show();
            if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
            Activate();
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            // WinForms can classify a direct WM_CLOSE as TaskManagerClosing.
            if (!_allowClose && (e.CloseReason == CloseReason.UserClosing ||
                e.CloseReason == CloseReason.TaskManagerClosing))
            {
                e.Cancel = true;
                if (!_exiting) BeginInvoke(new Action(async () => await ExitAsync()));
            }
            base.OnFormClosing(e);
        }

        private async Task ExitAsync()
        {
            if (_exiting) return;
            _exiting = true;
            _retry.Enabled = false;
            try
            {
                if (_startTask != null) await _startTask;
                if (_servicesRequested)
                {
                    ShutdownResult result = await _shutdown.RunAsync(null, CancellationToken.None);
                    if (!result.Success)
                    {
                        if (!result.Busy) RestoreWindow();
                        if (Visible) MessageBox.Show(this, result.Error, "Cedar", MessageBoxButtons.OK, MessageBoxIcon.Information);
                        else _tray.ShowBalloonTip(5000, "Cedar", result.Error, ToolTipIcon.Info);
                        return;
                    }
                }
                _allowClose = true;
                Close();
            }
            finally
            {
                if (!_allowClose)
                {
                    _exiting = false;
                    _retry.Enabled = true;
                }
            }
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing)
            {
                _commands.Dispose();
                _tray.Dispose();
                _trayMenu.Dispose();
            }
            base.Dispose(disposing);
        }
    }
}
