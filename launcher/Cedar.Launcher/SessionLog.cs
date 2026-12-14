using System;
using System.IO;
using System.Linq;
using System.Text;

namespace Cedar.Launcher
{
    public sealed class SessionLog : IDisposable
    {
        private readonly StreamWriter _writer;
        private readonly object _sync = new object();

        private SessionLog(string path)
        {
            Path = path;
            _writer = new StreamWriter(
                path,
                false,
                new UTF8Encoding(false)
            );
            _writer.AutoFlush = true;
        }

        public string Path { get; private set; }

        public static SessionLog Create(ProjectLayout layout)
        {
            string directory = System.IO.Path.Combine(
                layout.DataPath,
                "logs"
            );
            Directory.CreateDirectory(directory);
            string path = System.IO.Path.Combine(
                directory,
                "cedar-launcher-"
                    + DateTime.Now.ToString("yyyyMMdd-HHmmss-fff")
                    + ".log"
            );
            SessionLog log = new SessionLog(path);
            Prune(directory);
            return log;
        }

        public void WriteLine(string line)
        {
            string sanitized = ProcessRunner.Redact(line);
            lock (_sync)
            {
                _writer.WriteLine(
                    "[{0:yyyy-MM-dd HH:mm:ss}] {1}",
                    DateTime.Now,
                    sanitized
                );
            }
        }

        public void Dispose()
        {
            lock (_sync)
            {
                _writer.Dispose();
            }
        }

        private static void Prune(string directory)
        {
            FileInfo[] files = new DirectoryInfo(directory)
                .GetFiles("cedar-launcher-*.log")
                .OrderByDescending(file => file.LastWriteTimeUtc)
                .ToArray();
            foreach (FileInfo file in files.Skip(10))
            {
                try
                {
                    file.Delete();
                }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
            }
        }
    }
}
