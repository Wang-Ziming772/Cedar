using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace Cedar.Setup
{
    internal sealed class SetupOptions
    {
        public string InstallRoot = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "Cedar");
        public string ProfileRoot = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Cedar");
        public bool Quiet;
        public bool Shortcuts = true;
        public bool Uninstall;
        public bool Rollback;

        public static SetupOptions Parse(string[] args)
        {
            SetupOptions options = new SetupOptions();
            for (int i = 0; i < args.Length; i++)
            {
                switch (args[i])
                {
                    case "--quiet": options.Quiet = true; break;
                    case "--no-shortcuts": options.Shortcuts = false; break;
                    case "--uninstall": options.Uninstall = true; break;
                    case "--rollback": options.Rollback = true; break;
                    case "--install-root": options.InstallRoot = Path.GetFullPath(ReadPath(args, ref i)); break;
                    case "--profile-root": options.ProfileRoot = Path.GetFullPath(ReadPath(args, ref i)); break;
                    default: throw new ArgumentException("未知安装参数：" + args[i]);
                }
            }
            if (options.Uninstall && options.Rollback) throw new ArgumentException("请只选择一个维护操作。");
            return options;
        }

        private static string ReadPath(string[] args, ref int i)
        {
            if (++i >= args.Length || string.IsNullOrWhiteSpace(args[i])) throw new ArgumentException("缺少目录参数。");
            return args[i];
        }
    }

    internal static class Program
    {
        [STAThread]
        private static int Main(string[] args)
        {
            AppContext.SetSwitch("Switch.System.IO.UseLegacyPathHandling", false);
            AppContext.SetSwitch("Switch.System.IO.BlockLongPaths", false);
            try
            {
                SetupOptions options = SetupOptions.Parse(args);
                if (options.Quiet)
                {
                    new SetupEngine(options).Execute(delegate(string text) { Console.WriteLine(text); });
                    return 0;
                }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                if (options.Uninstall || options.Rollback)
                {
                    string action = options.Uninstall ? "卸载 Cedar 程序" : "恢复上一个程序版本";
                    if (MessageBox.Show(action + "？工作区数据保存在 " + options.ProfileRoot,
                        "Cedar", MessageBoxButtons.OKCancel, MessageBoxIcon.Question) != DialogResult.OK) return 0;
                    new SetupEngine(options).Execute(delegate { });
                    MessageBox.Show("操作已完成。", "Cedar");
                    return 0;
                }
                using (SetupWindow window = new SetupWindow(options))
                {
                    Application.Run(window);
                    return window.Succeeded ? 0 : 1;
                }
            }
            catch (Exception error)
            {
                if (Array.IndexOf(args, "--quiet") < 0)
                    MessageBox.Show(error.Message, "Cedar", MessageBoxButtons.OK, MessageBoxIcon.Error);
                else
                    Console.Error.WriteLine(error);
                return 1;
            }
        }
    }

    internal sealed class SetupWindow : Form
    {
        private readonly SetupOptions _options;
        private readonly Label _status;
        private readonly TextBox _destination;
        private readonly Button _install;
        private readonly Button _choose;
        private SetupEngine _engine;
        private bool _working;

        public SetupWindow(SetupOptions options)
        {
            _options = options;
            Text = "Cedar 安装程序";
            Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            Font = new Font("Microsoft YaHei UI", 10);
            AutoScaleMode = AutoScaleMode.Dpi;
            StartPosition = FormStartPosition.CenterScreen;
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            ClientSize = new Size(584, 300);

            FlowLayoutPanel stack = new FlowLayoutPanel
            {
                Dock = DockStyle.Fill, Padding = new Padding(24), FlowDirection = FlowDirection.TopDown, WrapContents = false
            };
            Controls.Add(stack);
            stack.Controls.Add(new Label { Text = "安装 Cedar", AutoSize = true, Font = new Font(Font.FontFamily, 20, FontStyle.Bold) });
            stack.Controls.Add(new Label { Text = "程序安装位置", AutoSize = true, Margin = new Padding(3, 12, 3, 0) });
            _destination = new TextBox { Width = 485, Text = options.InstallRoot, AccessibleName = "程序安装位置" };
            stack.Controls.Add(_destination);
            _choose = new Button { Text = "选择文件夹…", AutoSize = true };
            _choose.Click += Choose;
            stack.Controls.Add(_choose);
            _status = new Label { Text = "工作区数据保存在 " + options.ProfileRoot, AutoSize = true, MaximumSize = new Size(495, 0), Margin = new Padding(3, 8, 3, 8) };
            stack.Controls.Add(_status);
            _install = new Button { Text = "安装", AutoSize = true };
            _install.Click += Install;
            stack.Controls.Add(_install);
            AcceptButton = _install;
        }

        public bool Succeeded { get; private set; }

        private void Choose(object sender, EventArgs e)
        {
            using (FolderBrowserDialog picker = new FolderBrowserDialog())
            {
                picker.Description = "选择 Cedar 程序的安装位置。";
                if (picker.ShowDialog(this) == DialogResult.OK) _destination.Text = picker.SelectedPath;
            }
        }

        private async void Install(object sender, EventArgs e)
        {
            if (Succeeded)
            {
                Process.Start(new ProcessStartInfo(_engine.ApplicationPath, _engine.ApplicationArguments)
                { UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = Path.GetDirectoryName(_engine.ApplicationPath) });
                Close();
                return;
            }

            _working = true;
            _destination.Enabled = false;
            _choose.Enabled = false;
            _install.Enabled = false;
            Progress<string> progress = new Progress<string>(message => { _status.Text = message; });
            try
            {
                _options.InstallRoot = Path.GetFullPath(_destination.Text);
                _engine = new SetupEngine(_options);
                await Task.Run(() => _engine.Execute(((IProgress<string>)progress).Report));
                Succeeded = true;
                _status.Text = "安装完成。";
                _install.Text = "打开 Cedar";
            }
            catch (Exception error)
            {
                _status.Text = error.Message;
            }
            finally
            {
                _working = false;
                _destination.Enabled = !Succeeded;
                _choose.Enabled = !Succeeded;
                _install.Enabled = true;
            }
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (_working) e.Cancel = true;
            base.OnFormClosing(e);
        }
    }
}
