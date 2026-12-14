using System;
using System.IO;
using System.Runtime.Versioning;
using System.Threading;
using System.Windows.Forms;
using Cedar.Launcher;
using Microsoft.Web.WebView2.Core;

[assembly: TargetFramework(".NETFramework,Version=v4.8")]

namespace Cedar.Desktop
{
    internal static class Program
    {
        [STAThread]
        public static int Main(string[] args)
        {
            try
            {
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                bool requestExit = Array.IndexOf(args, "--quit") >= 0;
                LauncherOptions options = LauncherOptions.Parse(Array.FindAll(args, value => value != "--quit"));
                string root = options.ProjectRoot;
                string profile = options.ProfileRoot;
                string binaryRoot = AppDomain.CurrentDomain.BaseDirectory;
                if (File.Exists(Path.Combine(binaryRoot, "release-manifest.json")) &&
                    Array.IndexOf(args, "--project-root") < 0)
                {
                    root = binaryRoot;
                    profile = profile ?? Path.Combine(
                        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Cedar");
                }
                else if (Array.IndexOf(args, "--project-root") < 0)
                {
                    string source = Path.GetFullPath(Path.Combine(binaryRoot, "..", "..", ".."));
                    if (File.Exists(Path.Combine(source, "scripts", "start.ps1")))
                        root = source;
                }
                ProjectLayout layout = ProjectLayout.Load(root, profile);
                string linked = Path.Combine(layout.ProfileRoot, ".cedar-linked-workspace");
                if (File.Exists(linked))
                {
                    layout = ProjectLayout.Load(File.ReadAllText(linked).Trim());
                }
                if (options.CpuOnly)
                {
                    Environment.SetEnvironmentVariable("OLLAMA_INTENT_ROUTER_ENABLED", "false");
                }

                if (options.Diagnose)
                {
                    using (SessionLog log = SessionLog.Create(layout))
                    {
                        CoreWebView2Environment.GetAvailableBrowserVersionString();
                        bool ready = new StartupCoordinator(layout, log)
                            .DiagnoseAsync(CancellationToken.None).GetAwaiter().GetResult().Success;
                        return ready && File.Exists(Path.Combine(layout.Root, "desktop", "dist", "index.html")) ? 0 : 1;
                    }
                }

                string instance = DesktopInstance.Name(layout.ProfileRoot);
                bool first;
                using (Mutex mutex = new Mutex(true, instance, out first))
                using (EventWaitHandle focus = new EventWaitHandle(false, EventResetMode.AutoReset, instance + "-focus"))
                using (EventWaitHandle exit = new EventWaitHandle(false, EventResetMode.AutoReset, instance + "-exit"))
                {
                    if (requestExit)
                    {
                        if (!first) exit.Set();
                        return 0;
                    }
                    if (!first)
                    {
                        focus.Set();
                        return 0;
                    }
                    using (SessionLog log = SessionLog.Create(layout))
                    using (DesktopWindow window = new DesktopWindow(layout, log, focus, exit, options.CpuOnly))
                    {
                        Application.Run(window);
                    }
                }
                return 0;
            }
            catch (Exception error)
            {
                if (Array.IndexOf(args, "--diagnose") < 0)
                {
                    MessageBox.Show(ProcessRunner.Redact(error.Message), "Cedar", MessageBoxButtons.OK, MessageBoxIcon.Error);
                }
                return 1;
            }
        }

    }
}
