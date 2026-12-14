using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Threading;
using Cedar.Launcher;

internal static class CedarLauncherCoreTests
{
    private static readonly List<string> Failures = new List<string>();

    private static void Assert(bool condition, string name)
    {
        if (condition)
        {
            Console.WriteLine("PASS " + name);
            return;
        }

        Failures.Add(name);
        Console.Error.WriteLine("FAIL " + name);
    }

    public static int Main(string[] args)
    {
        if (args.Length == 1 && args[0] == "--hold-output")
        {
            Thread.Sleep(5000);
            return 0;
        }

        if (args.Length == 1 && args[0] == "--spawn-holder")
        {
            ProcessStartInfo holderStart = new ProcessStartInfo
            {
                FileName = Process.GetCurrentProcess().MainModule.FileName,
                Arguments = "--hold-output",
                UseShellExecute = false,
                CreateNoWindow = true,
            };
            using (Process holder = Process.Start(holderStart))
            {
                Console.WriteLine("CHILD_PID=" + holder.Id);
            }
            return 0;
        }

        string root = Path.Combine(
            Path.GetTempPath(),
            "cedar-launcher-" + Guid.NewGuid().ToString("N")
        );

        try
        {
            Directory.CreateDirectory(Path.Combine(root, "scripts"));
            Directory.CreateDirectory(Path.Combine(root, "tools", "qdrant"));
            File.WriteAllText(
                Path.Combine(root, ".env"),
                "AUTH_TOKEN_PEPPER=" + new string('x', 32) + "\n"
                    + "DEEPSEEK_API_KEY=test-key\n"
                    + "WEB_SEARCH_ENABLED=false\n"
                    + "PROXY_HTTP_PORT=18080\n"
            );
            File.WriteAllText(
                Path.Combine(root, "tools", "qdrant", "qdrant.exe"),
                ""
            );
            File.WriteAllText(Path.Combine(root, "scripts", "start.ps1"), "");
            File.WriteAllText(Path.Combine(root, "scripts", "stop.ps1"), "");

            LauncherOptions options = LauncherOptions.Parse(
                new[] { "--project-root", root, "--diagnose" }
            );
            Assert(options.ProjectRoot == Path.GetFullPath(root), "normalize project root");
            Assert(options.Diagnose, "enable diagnose mode");

            ProjectLayout layout = ProjectLayout.Load(root);
            Assert(layout.Validate().Count == 0, "valid Cedar project layout");
            Assert(layout.ReadHttpPort() == 18080, "read proxy HTTP port");
            Assert(
                layout.StopScriptPath == Path.Combine(root, "scripts", "stop.ps1"),
                "resolve Cedar stop script"
            );
            Assert(layout.ValidateRequiredSettings().Count == 0, "valid required settings");

            File.Delete(Path.Combine(root, "tools", "qdrant", "qdrant.exe"));
            Assert(
                layout.ValidateNativeRuntime().Any(error => error.Contains("qdrant.exe")),
                "missing native Qdrant is actionable"
            );

            Assert(
                ProcessRunner.Redact("DEEPSEEK_API_KEY=secret")
                    == "DEEPSEEK_API_KEY=[REDACTED]",
                "redact API key log line"
            );
            Assert(
                ProcessRunner.Redact("[OK] Native runtime ready") == "[OK] Native runtime ready",
                "preserve normal log line"
            );
            Assert(
                ProcessRunner.QuoteArgument(@"F:\Cedar App")
                    == "\"F:\\Cedar App\"",
                "quote Windows path with spaces"
            );
            Assert(
                StartupCoordinator.BuildHealthUrl(18080).ToString()
                    == "http://127.0.0.1:18080/api/v1/health/workspace",
                "build local readiness URL"
            );
            ProcessSpec stopSpec = ShutdownCoordinator.BuildStopSpec(layout);
            Assert(
                stopSpec.Arguments.Contains(layout.StopScriptPath),
                "shutdown coordinator invokes project stop script"
            );
            using (SessionLog stopLog = SessionLog.Create(layout))
            {
                ShutdownResult stopResult = new ShutdownCoordinator(layout, stopLog)
                    .RunAsync(null, CancellationToken.None)
                    .GetAwaiter()
                    .GetResult();
                Assert(stopResult.Success, "shutdown coordinator completes stop script");
            }

            TcpListener unusedPort = new TcpListener(IPAddress.Loopback, 0);
            unusedPort.Start();
            int unavailablePort = ((IPEndPoint)unusedPort.LocalEndpoint).Port;
            unusedPort.Stop();
            Stopwatch unavailableTimer = Stopwatch.StartNew();
            bool unavailableReady = StartupCoordinator.IsReadyAsync(
                StartupCoordinator.BuildHealthUrl(unavailablePort),
                CancellationToken.None
            ).GetAwaiter().GetResult();
            unavailableTimer.Stop();
            Assert(
                !unavailableReady && unavailableTimer.Elapsed.TotalSeconds < 1.5,
                "unavailable Cedar readiness check returns quickly"
            );

            Stopwatch processTimer = Stopwatch.StartNew();
            ProcessResult processResult = ProcessRunner.RunAsync(
                new ProcessSpec(
                    Process.GetCurrentProcess().MainModule.FileName,
                    root,
                    "--spawn-holder"
                ),
                null,
                CancellationToken.None
            ).GetAwaiter().GetResult();
            processTimer.Stop();
            Console.WriteLine(
                string.Format(
                    "Process runner probe: exit={0}, elapsed={1:F2}s, output={2}",
                    processResult.ExitCode,
                    processTimer.Elapsed.TotalSeconds,
                    string.Join(" | ", processResult.Output.ToArray())
                )
            );
            Assert(
                processResult.ExitCode == 0 && processTimer.Elapsed.TotalSeconds < 3,
                "process runner returns when script parent exits"
            );

            string childPidLine = processResult.Output.FirstOrDefault(
                line => line.StartsWith("CHILD_PID=")
            );
            int childPid;
            if (
                childPidLine != null
                && int.TryParse(childPidLine.Substring("CHILD_PID=".Length), out childPid)
            )
            {
                try
                {
                    using (Process child = Process.GetProcessById(childPid))
                    {
                        if (!child.HasExited)
                        {
                            child.Kill();
                            child.WaitForExit(2000);
                        }
                    }
                }
                catch (ArgumentException) { }
            }

            string logDirectory = Path.Combine(root, "data", "logs");
            Directory.CreateDirectory(logDirectory);
            for (int index = 0; index < 12; index++)
            {
                string oldLog = Path.Combine(
                    logDirectory,
                    string.Format("cedar-launcher-20000101-0000{0:00}.log", index)
                );
                File.WriteAllText(oldLog, "old");
                File.SetLastWriteTimeUtc(oldLog, DateTime.UtcNow.AddMinutes(-100 + index));
            }

            string sessionLogPath;
            using (SessionLog log = SessionLog.Create(layout))
            {
                sessionLogPath = log.Path;
                log.WriteLine("DEEPSEEK_API_KEY=secret");
            }

            string sessionText = File.ReadAllText(sessionLogPath);
            Assert(!sessionText.Contains("secret"), "session log excludes secret value");
            Assert(sessionText.Contains("[REDACTED]"), "session log records redaction");
            Assert(
                Directory.GetFiles(logDirectory, "cedar-launcher-*.log").Length <= 10,
                "session log retains newest ten files"
            );

            string realStartScript = Path.Combine(
                Environment.CurrentDirectory,
                "scripts",
                "start.ps1"
            );
            Assert(
                File.ReadAllText(realStartScript).Contains("[switch]$SkipPreflight"),
                "start script exposes SkipPreflight"
            );
        }
        finally
        {
            if (Directory.Exists(root))
            {
                Directory.Delete(root, true);
            }
        }

        if (Failures.Count > 0)
        {
            Console.Error.WriteLine(
                string.Format("{0} launcher core assertions failed.", Failures.Count)
            );
            return 1;
        }

        Console.WriteLine("All launcher core assertions passed.");
        return 0;
    }
}
