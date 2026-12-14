using System;
using System.IO;
using System.Threading;
using System.Threading.Tasks;

namespace Cedar.Launcher
{
    public sealed class ShutdownResult
    {
        private ShutdownResult(bool success, string error, string logPath, bool busy = false)
        {
            Success = success;
            Error = error;
            LogPath = logPath;
            Busy = busy;
        }

        public bool Success { get; private set; }
        public string Error { get; private set; }
        public string LogPath { get; private set; }
        public bool Busy { get; private set; }

        public static ShutdownResult Ok(string logPath)
        {
            return new ShutdownResult(true, null, logPath);
        }

        public static ShutdownResult Failed(string error, string logPath)
        {
            return new ShutdownResult(false, error, logPath);
        }

        public static ShutdownResult WorkPending(string logPath)
        {
            return new ShutdownResult(false, "问答、核验或索引任务仍在运行。任务完成后可再次退出 Cedar。", logPath, true);
        }
    }

    public sealed class ShutdownCoordinator
    {
        private readonly ProjectLayout _layout;
        private readonly SessionLog _log;
        private readonly string _ownerId;

        public ShutdownCoordinator(ProjectLayout layout, SessionLog log, string ownerId = null)
        {
            _layout = layout;
            _log = log;
            _ownerId = ownerId;
        }

        public static ProcessSpec BuildStopSpec(ProjectLayout layout)
        {
            return new ProcessSpec(
                FindWindowsPowerShell(),
                layout.Root,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                layout.StopScriptPath
            );
        }

        public async Task<ShutdownResult> RunAsync(
            Action<string> onOutput,
            CancellationToken cancellationToken
        )
        {
            try
            {
                ProcessSpec stop = BuildStopSpec(_layout);
                _layout.AddProfileArgument(stop);
                if (_ownerId != null)
                {
                    stop.Arguments.Add("-OwnerId");
                    stop.Arguments.Add(_ownerId);
                }
                ProcessResult result = await ProcessRunner.RunAsync(
                    stop,
                    delegate(string line)
                    {
                        _log.WriteLine(line);
                        if (onOutput != null)
                        {
                            onOutput(line);
                        }
                    },
                    cancellationToken
                ).ConfigureAwait(false);
                if (_ownerId != null && result.ExitCode == 3)
                {
                    return ShutdownResult.WorkPending(_log.Path);
                }
                if (result.ExitCode != 0)
                {
                    return ShutdownResult.Failed(
                        "Cedar 未能完全关闭，请查看日志。",
                        _log.Path
                    );
                }
                return ShutdownResult.Ok(_log.Path);
            }
            catch (Exception exception)
            {
                _log.WriteLine("[ERROR] " + exception);
                return ShutdownResult.Failed(
                    "关闭 Cedar 时发生错误：" + exception.Message,
                    _log.Path
                );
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
