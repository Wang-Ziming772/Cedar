using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Threading;
using Cedar.Desktop;
using Cedar.Launcher;
using Microsoft.Win32;

namespace Cedar.Setup
{
    internal sealed class SetupEngine
    {
        private readonly SetupOptions _options;
        private readonly string _root;
        private readonly string _program;
        private readonly string _previous;
        private const string UninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\CedarDesktop";
        private const string WebViewRuntimeKey = @"Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}";

        public SetupEngine(SetupOptions options)
        {
            _options = options;
            _root = Canonical(options.InstallRoot);
            _program = Path.Combine(_root, "program");
            _previous = Path.Combine(_root, "previous");
            string profile = Canonical(options.ProfileRoot);
            if (string.Equals(_root, profile, StringComparison.OrdinalIgnoreCase) ||
                IsChild(_root, profile) || IsChild(profile, _root))
            {
                throw new IOException("程序目录和工作区目录必须分别位于独立位置。");
            }
        }

        public string ApplicationPath { get { return Path.Combine(_program, "Cedar.exe"); } }

        public string ApplicationArguments
        {
            get { return "--project-root " + ProcessRunner.QuoteArgument(_program)
                + " --profile-root " + ProcessRunner.QuoteArgument(_options.ProfileRoot); }
        }

        public void Execute(Action<string> progress)
        {
            Directory.CreateDirectory(_root);
            RequireRealDirectory(_root);
            string linked = Path.Combine(_options.ProfileRoot, ".cedar-linked-workspace");
            string workspace = File.Exists(linked) ? File.ReadAllText(linked).Trim() : _options.ProfileRoot;
            bool available;
            using (Mutex mutex = new Mutex(true, DesktopInstance.Name(workspace), out available))
            using (FileStream installLock = File.Open(Path.Combine(_root, ".cedar-install.lock"), FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None))
            {
                if (!available) throw new IOException("请先从托盘退出 Cedar，再运行维护操作。");
                if (_options.Shortcuts && !_options.Uninstall) ValidateRegistration();
                ValidateProgramDirectory(_program);
                ValidateProgramDirectory(_previous);
                if (_options.Uninstall)
                {
                    DeleteProgram(_program);
                    DeleteProgram(_previous);
                    if (_options.Shortcuts) RemoveRegistration();
                    return;
                }
                if (_options.Rollback)
                {
                    if (!Directory.Exists(_previous)) throw new IOException("没有上一个版本可供恢复。");
                    string swap = Path.Combine(_root, "cedar-swap-" + Guid.NewGuid().ToString("N"));
                    if (Directory.Exists(_program)) MoveProgramDirectory(_program, swap);
                    try { MoveProgramDirectory(_previous, _program); }
                    catch
                    {
                        if (Directory.Exists(swap)) MoveProgramDirectory(swap, _program);
                        throw;
                    }
                    if (Directory.Exists(swap)) MoveProgramDirectory(swap, _previous);
                    return;
                }

                Install(progress);
            }
        }

        private void Install(Action<string> progress)
        {
            string stage = Path.Combine(_root, "cedar-stage-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(stage);
            try
            {
                string setup = Assembly.GetExecutingAssembly().Location;
                progress("正在解包 Cedar 与本机 Python 运行环境…");
                using (ZipArchive archive = ZipFile.OpenRead(setup))
                {
                    ZipArchiveEntry stubLength = archive.GetEntry("installer-stub-length");
                    if (stubLength == null) throw new IOException("缺少 Cedar 安装数据。");
                    int length;
                    using (StreamReader reader = new StreamReader(stubLength.Open()))
                    {
                        if (!int.TryParse(reader.ReadToEnd(), out length) || length < 1 || length > 1048576)
                            throw new IOException("Cedar 安装包的文件头无效。");
                    }
                    foreach (ZipArchiveEntry entry in archive.Entries)
                    {
                        if (entry == stubLength) continue;
                        Unpack(entry, stage);
                    }
                    if (!Directory.Exists(stage) || !File.Exists(Path.Combine(stage, "release-manifest.json")))
                        throw new IOException("安装数据未包含 Cedar 程序清单。");
                    EnsureWebView(stage, progress);
                    progress("正在安装 Cedar…");
                    if (_options.Shortcuts) WriteMaintenanceCopy(setup, length);
                    ActivateRelease(stage);
                    if (_options.Shortcuts) Register();
                }
            }
            finally
            {
                if (Directory.Exists(stage)) DeleteStagingDirectory(stage);
            }
        }

        // A just-closed WebView or another Windows file handle can briefly keep
        // the directory busy after the application has released its mutex.
        // Retry only the atomic rename, never extraction, tracing or user data.
        private void MoveProgramDirectory(string source, string destination)
        {
            if (!String.Equals(Path.GetDirectoryName(Canonical(source)), _root, StringComparison.OrdinalIgnoreCase) ||
                !String.Equals(Path.GetDirectoryName(Canonical(destination)), _root, StringComparison.OrdinalIgnoreCase))
                throw new IOException("版本目录必须位于安装目录中。");
            Stopwatch elapsed = Stopwatch.StartNew();
            int delay = 100;
            while (true)
            {
                RequireRealDirectory(source);
                try
                {
                    Directory.Move(source, destination);
                    return;
                }
                catch (IOException ex)
                {
                    int code = ex.HResult & 0xFFFF;
                    if (code != 5 && code != 32 && code != 33) throw;
                    if (Directory.Exists(destination) || File.Exists(destination)) throw;
                    if (elapsed.ElapsedMilliseconds >= 5000)
                        throw new IOException("系统暂时无法切换 Cedar 版本。请关闭正在使用程序目录的窗口，检查目录权限后再试。", ex);
                }
                catch (UnauthorizedAccessException)
                {
                    if (elapsed.ElapsedMilliseconds >= 5000 || Directory.Exists(destination) ||
                        File.Exists(destination)) throw;
                }
                Thread.Sleep(delay);
                delay = Math.Min(delay * 2, 500);
            }
        }

        private void ActivateRelease(string stage)
        {
            string oldPrevious = Path.Combine(_root, "cedar-old-" + Guid.NewGuid().ToString("N"));
            if (Directory.Exists(_previous)) MoveProgramDirectory(_previous, oldPrevious);
            try
            {
                if (Directory.Exists(_program)) MoveProgramDirectory(_program, _previous);
                try { MoveProgramDirectory(stage, _program); }
                catch
                {
                    if (Directory.Exists(_previous)) MoveProgramDirectory(_previous, _program);
                    throw;
                }
            }
            catch
            {
                if (Directory.Exists(oldPrevious)) MoveProgramDirectory(oldPrevious, _previous);
                throw;
            }
            if (Directory.Exists(oldPrevious)) DeleteStagingDirectory(oldPrevious);
        }

        private static void Unpack(ZipArchiveEntry entry, string stage)
        {
            const string prefix = "program/";
            if (!entry.FullName.StartsWith(prefix, StringComparison.Ordinal))
                throw new IOException("安装包包含未知的条目。");
            string relative = entry.FullName.Substring(prefix.Length).Replace('/', Path.DirectorySeparatorChar);
            string path = Path.GetFullPath(Path.Combine(stage, relative));
            if (!IsChild(stage, path) || entry.Name.Length == 0 || relative.Contains(":"))
                throw new IOException("安装包包含无效的文件路径。");
            string extendedPath = ExtendedPath(path);
            Directory.CreateDirectory(Path.GetDirectoryName(extendedPath));
            entry.ExtractToFile(extendedPath);
        }

        private static void EnsureWebView(string stage, Action<string> progress)
        {
            if (HasWebView()) return;
            progress("正在安装 Microsoft Edge WebView2 Runtime…");
            using (Process process = Process.Start(new ProcessStartInfo(
                Path.Combine(stage, "MicrosoftEdgeWebview2Setup.exe"), "/silent /install")
                { UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = stage }))
            {
                process.WaitForExit();
                if (!HasWebView()) throw new IOException("WebView2 安装未完成。请检查网络，然后重试。");
            }
        }

        private static bool HasWebView()
        {
            foreach (RegistryHive hive in new[] { RegistryHive.LocalMachine, RegistryHive.CurrentUser })
            {
                foreach (RegistryView view in new[] { RegistryView.Registry32, RegistryView.Registry64 })
                {
                    using (RegistryKey root = RegistryKey.OpenBaseKey(hive, view))
                    using (RegistryKey key = root.OpenSubKey(WebViewRuntimeKey))
                    {
                        Version version;
                        if (key != null && Version.TryParse(key.GetValue("pv") as string, out version) && version.Major > 0)
                            return true;
                    }
                }
            }
            return false;
        }

        private string MaintenancePath { get { return Path.Combine(_root, "Cedar Maintenance.exe"); } }

        private void WriteMaintenanceCopy(string setup, int length)
        {
            byte[] stub = new byte[length];
            using (BinaryReader reader = new BinaryReader(File.OpenRead(setup)))
            {
                if (reader.Read(stub, 0, length) != length) throw new IOException("无法读取 Cedar 安装文件头。");
            }
            File.WriteAllBytes(MaintenancePath, stub);
        }

        private void Register()
        {
            CreateShortcut(Environment.SpecialFolder.DesktopDirectory);
            CreateShortcut(Environment.SpecialFolder.Programs);
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallKey))
            {
                key.SetValue("DisplayName", "Cedar Desktop");
                key.SetValue("DisplayIcon", ApplicationPath);
                key.SetValue("InstallLocation", _root);
                key.SetValue("UninstallString", ProcessRunner.QuoteArgument(MaintenancePath) +
                    " --uninstall --install-root " + ProcessRunner.QuoteArgument(_root) +
                    " --profile-root " + ProcessRunner.QuoteArgument(_options.ProfileRoot));
                key.SetValue("NoModify", 1);
                key.SetValue("NoRepair", 1);
            }
        }

        private void RemoveRegistration()
        {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(UninstallKey))
            {
                if (key == null || !string.Equals(key.GetValue("InstallLocation") as string, _root, StringComparison.OrdinalIgnoreCase))
                    return;
            }
            foreach (Environment.SpecialFolder folder in new[] { Environment.SpecialFolder.DesktopDirectory, Environment.SpecialFolder.Programs })
            {
                File.Delete(ShortcutPath(folder));
            }
            Registry.CurrentUser.DeleteSubKeyTree(UninstallKey, false);
        }

        private void ValidateRegistration()
        {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(UninstallKey))
            {
                string registered = key == null ? null : key.GetValue("InstallLocation") as string;
                if (registered != null && !string.Equals(registered, _root, StringComparison.OrdinalIgnoreCase))
                    throw new IOException("当前用户已安装 Cedar，请选择原安装位置：" + registered);
            }
        }

        private void CreateShortcut(Environment.SpecialFolder folder)
        {
            string path = ShortcutPath(folder);
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
            dynamic shortcut = shell.CreateShortcut(path);
            shortcut.TargetPath = ApplicationPath;
            shortcut.Arguments = ApplicationArguments;
            shortcut.WorkingDirectory = _program;
            shortcut.IconLocation = ApplicationPath + ",0";
            shortcut.Description = "Cedar 本机工作台";
            shortcut.Save();
        }

        private static string ShortcutPath(Environment.SpecialFolder folder)
        {
            return Path.Combine(Environment.GetFolderPath(folder), "Cedar Desktop.lnk");
        }

        private void DeleteProgram(string path)
        {
            if (!Directory.Exists(path)) return;
            ValidateProgramDirectory(path);
            DeleteStagingDirectory(path);
        }

        private void DeleteStagingDirectory(string path)
        {
            if (!IsChild(_root, Canonical(path))) throw new IOException("安装文件目录超出了指定位置。");
            RequireRealDirectory(path);
            Directory.Delete(ExtendedPath(path), true);
        }

        private static void ValidateProgramDirectory(string path)
        {
            if (!Directory.Exists(path)) return;
            RequireRealDirectory(path);
            if (!File.Exists(Path.Combine(path, "release-manifest.json")) ||
                !File.Exists(Path.Combine(path, "Cedar.exe")))
            {
                throw new IOException("安装位置已包含其他程序文件：" + path);
            }
        }

        private static void RequireRealDirectory(string path)
        {
            if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("安装程序需要普通目录：" + path);
        }

        private static string Canonical(string path)
        {
            string full = Path.GetFullPath(path);
            if (full == Path.GetPathRoot(full)) throw new IOException("请选择磁盘中的子目录。");
            return full.TrimEnd(Path.DirectorySeparatorChar);
        }

        private static string ExtendedPath(string path)
        {
            return path.StartsWith(@"\\", StringComparison.Ordinal)
                ? @"\\?\UNC\" + path.Substring(2) : @"\\?\" + path;
        }

        private static bool IsChild(string parent, string path)
        {
            return path.StartsWith(parent + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase);
        }
    }
}
