using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Forms;
using Cedar.Launcher;

namespace Cedar.Desktop
{
    internal sealed class FirstRunDialog : Form
    {
        private readonly ProjectLayout _layout;
        private readonly TextBox _username;
        private readonly TextBox _password;
        private readonly TextBox _apiKey;

        public FirstRunDialog(ProjectLayout layout)
        {
            _layout = layout;
            SuspendLayout();
            Text = "配置 Cedar";
            Font = new Font("Microsoft YaHei UI", 10);
            AutoScaleDimensions = new SizeF(96f, 96f);
            AutoScaleMode = AutoScaleMode.Dpi;
            ClientSize = new Size(555, 390);
            FormBorderStyle = FormBorderStyle.FixedDialog;
            StartPosition = FormStartPosition.CenterParent;
            MaximizeBox = false;
            MinimizeBox = false;
            ShowInTaskbar = false;

            FlowLayoutPanel stack = new FlowLayoutPanel
            {
                Dock = DockStyle.Fill,
                Padding = new Padding(24),
                FlowDirection = FlowDirection.TopDown,
                WrapContents = false,
                AutoScroll = true,
            };
            Controls.Add(stack);
            stack.Controls.Add(new Label { Text = "初始化本机工作区", AutoSize = true, Font = new Font(Font.FontFamily, 17, FontStyle.Bold) });
            _username = AddInput(stack, "管理员用户名", false);
            _username.Text = "admin";
            _password = AddInput(stack, "管理员密码（至少 12 位）", true);
            _apiKey = AddInput(stack, "DeepSeek API Key", true);
            _apiKey.ReadOnly = File.Exists(layout.EnvPath);
            if (_apiKey.ReadOnly) _apiKey.Text = "已保存";
            stack.Controls.Add(new Label {
                Text = "默认使用 SQLite 全文检索。可在 .env 中配置向量化和重排接口。",
                AutoSize = true, MaximumSize = new Size(430, 0), Margin = new Padding(3, 12, 3, 0)
            });

            FlowLayoutPanel actions = new FlowLayoutPanel { Width = 490, Height = 52, Padding = new Padding(0, 9, 0, 0) };
            stack.Controls.Add(actions);
            Button save = new Button { Text = "创建并启动", AutoSize = true };
            save.Click += Save;
            actions.Controls.Add(save);
            AcceptButton = save;
            Button existing = new Button { Text = "打开现有工作区", AutoSize = true };
            existing.Click += OpenExistingWorkspace;
            actions.Controls.Add(existing);
            Button cancel = new Button { Text = "取消", DialogResult = DialogResult.Cancel, AutoSize = true };
            actions.Controls.Add(cancel);
            CancelButton = cancel;
            ResumeLayout(false);
        }

        public string Username { get; private set; }
        public string Password { get; private set; }
        public bool OpenedExistingWorkspace { get; private set; }

        private static string PendingPath(ProjectLayout layout)
        {
            return Path.Combine(layout.ProfileRoot, ".cedar-setup-pending");
        }

        public static bool NeedsSetup(ProjectLayout layout)
        {
            return !File.Exists(layout.EnvPath) || File.Exists(PendingPath(layout));
        }

        public static void FinishSetup(ProjectLayout layout)
        {
            File.Delete(PendingPath(layout));
        }

        private static TextBox AddInput(Control parent, string label, bool password)
        {
            parent.Controls.Add(new Label { Text = label, AutoSize = true, Margin = new Padding(3, 10, 3, 0) });
            TextBox input = new TextBox { Width = 430, AccessibleName = label, UseSystemPasswordChar = password };
            parent.Controls.Add(input);
            return input;
        }

        private void OpenExistingWorkspace(object sender, EventArgs e)
        {
            using (FolderBrowserDialog picker = new FolderBrowserDialog())
            {
                picker.Description = "选择包含 .env、scripts 和 desktop/dist 的 Cedar 工作区目录。";
                picker.ShowNewFolderButton = false;
                if (picker.ShowDialog(this) != DialogResult.OK) return;
                ProjectLayout existing = ProjectLayout.Load(picker.SelectedPath);
                if (existing.Validate().Count != 0 || !File.Exists(Path.Combine(existing.Root, "desktop", "dist", "index.html")))
                {
                    MessageBox.Show(this, "此目录缺少 Cedar 配置、运行脚本或已构建的桌面界面。", "Cedar");
                    return;
                }
                if (string.Equals(existing.ProfileRoot, _layout.ProfileRoot, StringComparison.OrdinalIgnoreCase))
                {
                    MessageBox.Show(this, "此工作区已有未完成的配置。请在此完成初始化。", "Cedar");
                    return;
                }
                try
                {
                    Directory.CreateDirectory(_layout.ProfileRoot);
                    File.WriteAllText(Path.Combine(_layout.ProfileRoot, ".cedar-linked-workspace"), existing.Root);
                    Process.Start(new ProcessStartInfo(Application.ExecutablePath)
                    {
                        Arguments = "--project-root " + ProcessRunner.QuoteArgument(existing.Root),
                        WorkingDirectory = existing.Root,
                        UseShellExecute = false,
                        CreateNoWindow = true,
                    });
                    OpenedExistingWorkspace = true;
                    DialogResult = DialogResult.Cancel;
                }
                catch (Exception error)
                {
                    MessageBox.Show(this, ProcessRunner.Redact(error.Message), "Cedar");
                }
            }
        }

        private void Save(object sender, EventArgs e)
        {
            string username = _username.Text.Trim().ToLowerInvariant();
            string apiKey = _apiKey.Text.Trim();
            if (!Regex.IsMatch(username, @"^[a-z0-9._-]{1,64}$"))
            {
                MessageBox.Show(this, "用户名可用字母、数字、点、下划线或连字符。", "Cedar");
                return;
            }
            if (_password.Text.Length < 12 || (!_apiKey.ReadOnly && !Regex.IsMatch(apiKey, @"^[a-zA-Z0-9_-]{8,}$")))
            {
                MessageBox.Show(this, "请输入至少 12 位的密码及有效的 DeepSeek API Key。", "Cedar");
                return;
            }
            try
            {
                if (!File.Exists(_layout.EnvPath))
                {
                    Directory.CreateDirectory(_layout.ProfileRoot);
                    File.WriteAllText(PendingPath(_layout), "");
                    WriteEnvironment(apiKey);
                }
                Username = username;
                Password = _password.Text;
                DialogResult = DialogResult.OK;
            }
            catch (Exception error)
            {
                MessageBox.Show(this, "无法保存本机设置。" + Environment.NewLine + ProcessRunner.Redact(error.Message), "Cedar");
            }
        }

        private void WriteEnvironment(string apiKey)
        {
            int apiPort;
            int vectorPort;
            TcpListener api = new TcpListener(IPAddress.Loopback, 0);
            TcpListener vector = new TcpListener(IPAddress.Loopback, 0);
            try
            {
                api.Start();
                vector.Start();
                apiPort = ((IPEndPoint)api.LocalEndpoint).Port;
                vectorPort = ((IPEndPoint)vector.LocalEndpoint).Port;
            }
            finally
            {
                vector.Stop();
                api.Stop();
            }

            byte[] random = new byte[32];
            using (RandomNumberGenerator generator = RandomNumberGenerator.Create()) generator.GetBytes(random);
            string origin = "http://127.0.0.1:" + apiPort;
            string[] configuration = new[]
            {
                "PROXY_HTTP_PORT=" + apiPort,
                "PUBLIC_ORIGIN=" + origin,
                "TRUSTED_ORIGINS=" + origin,
                "QDRANT_URL=http://127.0.0.1:" + vectorPort,
                "AUTH_TOKEN_PEPPER=" + Convert.ToBase64String(random),
                "DEEPSEEK_API_KEY=" + apiKey,
                "DEEPSEEK_MODEL=deepseek-flash",
                "EMBEDDING_PROVIDER=none",
                "EMBEDDING_BASE_URL=",
                "EMBEDDING_API_KEY=",
                "RERANKER_PROVIDER=none",
                "RERANKER_BASE_URL=",
                "RERANKER_API_KEY=",
                "OLLAMA_INTENT_ROUTER_ENABLED=false",
                "WEB_SEARCH_ENABLED=false",
            };
            string staged = _layout.EnvPath + ".tmp";
            File.WriteAllLines(staged, configuration, new UTF8Encoding(false));
            File.Move(staged, _layout.EnvPath);
        }
    }
}
