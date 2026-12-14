using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace Cedar.Launcher
{
    public sealed class LauncherProgress
    {
        public LauncherProgress(string message, bool warning)
        {
            Message = message;
            Warning = warning;
        }

        public string Message { get; private set; }
        public bool Warning { get; private set; }
    }

    public sealed class StartupResult
    {
        private StartupResult(bool success, Uri appUrl, string error, string logPath)
        {
            Success = success;
            AppUrl = appUrl;
            Error = error;
            LogPath = logPath;
        }

        public bool Success { get; private set; }
        public Uri AppUrl { get; private set; }
        public string Error { get; private set; }
        public string LogPath { get; private set; }

        public static StartupResult Ok(Uri appUrl, string logPath)
        {
            return new StartupResult(true, appUrl, null, logPath);
        }

        public static StartupResult Failed(string error, string logPath)
        {
            return new StartupResult(false, null, error, logPath);
        }
    }

    public sealed class DiagnosticReport
    {
        public DiagnosticReport(IList<string> errors, IList<string> warnings, string logPath)
        {
            Errors = errors;
            Warnings = warnings;
            LogPath = logPath;
        }

        public IList<string> Errors { get; private set; }
        public IList<string> Warnings { get; private set; }
        public string LogPath { get; private set; }
        public bool Success { get { return Errors.Count == 0; } }
    }

    public sealed class StartupCoordinator
    {
        private readonly ProjectLayout _layout;
        private readonly SessionLog _log;
        private readonly string _ownerId;

        public StartupCoordinator(ProjectLayout layout, SessionLog log, string ownerId = null)
        {
            _layout = layout;
            _log = log;
            _ownerId = ownerId;
        }

        public static Uri BuildHealthUrl(int port)
        {
            return new Uri(string.Format("http://127.0.0.1:{0}/api/v1/health/workspace", port));
        }

        public static Uri BuildAppUrl(int port)
        {
            return new Uri(string.Format("http://127.0.0.1:{0}/", port));
        }

        public Task<DiagnosticReport> DiagnoseAsync(CancellationToken cancellationToken)
        {
            List<string> errors = new List<string>();
            List<string> warnings = new List<string>();
            AddAll(errors, _layout.Validate());
            AddAll(errors, _layout.ValidateRequiredSettings());
            AddAll(errors, _layout.ValidateNativeRuntime());
            foreach (string error in errors)
            {
                _log.WriteLine("[ERROR] " + error);
            }
            return Task.FromResult(new DiagnosticReport(errors, warnings, _log.Path));
        }

        public async Task<StartupResult> RunAsync(
            IProgress<LauncherProgress> progress,
            CancellationToken cancellationToken,
            string initialUsername = null,
            string initialPassword = null
        )
        {
            try
            {
                Report(progress, "Checking Cedar project and native Windows runtime...", false);
                List<string> errors = new List<string>();
                AddAll(errors, _layout.Validate());
                AddAll(errors, _layout.ValidateRequiredSettings());
                if (errors.Count > 0)
                {
                    return Fail(string.Join(Environment.NewLine, errors.ToArray()));
                }

                int port = _layout.ReadHttpPort();
                Uri healthUrl = BuildHealthUrl(port);
                Uri appUrl = BuildAppUrl(port);
                Report(progress, "Starting native Qdrant, Cedar API, and frontend...", false);
                ProcessSpec start = new ProcessSpec(
                    FindWindowsPowerShell(),
                    _layout.Root,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    _layout.StartScriptPath,
                    "-SkipPreflight"
                );
                if (_ownerId == null)
                {
                    start.Arguments.Add("-NoWait");
                }
                else
                {
                    start.Arguments.Add("-OwnerId");
                    start.Arguments.Add(_ownerId);
                }
                _layout.AddProfileArgument(start);
                if (initialUsername != null && initialPassword != null)
                {
                    start.EnvironmentVariables["INITIAL_ADMIN_USERNAME"] = initialUsername;
                    start.EnvironmentVariables["INITIAL_ADMIN_PASSWORD"] = initialPassword;
                }
                ProcessResult startResult = await ProcessRunner.RunAsync(
                    start,
                    delegate(string line)
                    {
                        Report(progress, line, line.StartsWith("[WARN]"));
                    },
                    // Once the native start script begins, let it finish
                    // writing process identity records.  The form awaits this
                    // task before shutdown, avoiding an unowned child process.
                    CancellationToken.None
                ).ConfigureAwait(false);
                if (startResult.ExitCode != 0)
                {
                    return Fail("Cedar 本机服务启动失败。请打开日志查看出错的步骤。");
                }

                if (_ownerId == null && !await WaitForReadyAsync(
                    healthUrl,
                    progress,
                    cancellationToken
                ).ConfigureAwait(false))
                {
                    return Fail("Cedar did not become ready within 10 minutes. Open the log for details.");
                }

                Report(progress, _ownerId == null
                    ? "Cedar is ready; opening the browser..."
                    : "Cedar is ready; opening the workspace window.", false);
                return StartupResult.Ok(appUrl, _log.Path);
            }
            catch (OperationCanceledException)
            {
                return Fail("Startup cancelled. Running native processes and data were not deleted.");
            }
            catch (Exception exception)
            {
                _log.WriteLine("[ERROR] " + exception);
                return Fail("Launcher error: " + exception.Message);
            }
        }

        public static async Task<bool> IsReadyAsync(Uri healthUrl, CancellationToken cancellationToken)
        {
            return await Task.Run(
                delegate
                {
                    cancellationToken.ThrowIfCancellationRequested();
                    HttpWebRequest request = (HttpWebRequest)WebRequest.Create(healthUrl);
                    request.Method = "GET";
                    request.Timeout = 1000;
                    request.ReadWriteTimeout = 1000;
                    request.Proxy = null;
                    try
                    {
                        using (HttpWebResponse response = (HttpWebResponse)request.GetResponse())
                        using (Stream stream = response.GetResponseStream())
                        using (StreamReader reader = new StreamReader(stream))
                        {
                            return Regex.IsMatch(
                                reader.ReadToEnd(),
                                "\\\"status\\\"\\s*:\\s*\\\"ok\\\"",
                                RegexOptions.IgnoreCase
                            );
                        }
                    }
                    catch (WebException)
                    {
                        return false;
                    }
                },
                cancellationToken
            ).ConfigureAwait(false);
        }

        private async Task<bool> WaitForReadyAsync(
            Uri healthUrl,
            IProgress<LauncherProgress> progress,
            CancellationToken cancellationToken
        )
        {
            for (int attempt = 1; attempt <= 300; attempt++)
            {
                cancellationToken.ThrowIfCancellationRequested();
                if (await IsReadyAsync(healthUrl, cancellationToken).ConfigureAwait(false))
                {
                    return true;
                }

                Report(
                    progress,
                    string.Format("Waiting for Cedar readiness ({0}/300)...", attempt),
                    false
                );
                await Task.Delay(500, cancellationToken).ConfigureAwait(false);
            }

            return false;
        }

        private StartupResult Fail(string message)
        {
            _log.WriteLine("[ERROR] " + message);
            return StartupResult.Failed(message, _log.Path);
        }

        private void Report(IProgress<LauncherProgress> progress, string message, bool warning)
        {
            _log.WriteLine((warning ? "[WARN] " : "[INFO] ") + message);
            if (progress != null)
            {
                progress.Report(new LauncherProgress(message, warning));
            }
        }

        private static void AddAll(List<string> target, IList<string> source)
        {
            foreach (string item in source)
            {
                target.Add(item);
            }
        }

        private static string FindWindowsPowerShell()
        {
            string candidate = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.System),
                "WindowsPowerShell",
                "v1.0",
                "powershell.exe"
            );
            return File.Exists(candidate) ? candidate : "powershell.exe";
        }
    }
}
