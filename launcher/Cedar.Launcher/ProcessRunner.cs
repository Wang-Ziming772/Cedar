using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace Cedar.Launcher
{
    public sealed class ProcessSpec
    {
        public ProcessSpec(string fileName, string workingDirectory, params string[] arguments)
        {
            FileName = fileName;
            WorkingDirectory = workingDirectory;
            Arguments = new List<string>(arguments ?? new string[0]);
            EnvironmentVariables = new Dictionary<string, string>(
                StringComparer.OrdinalIgnoreCase
            );
        }

        public string FileName { get; private set; }

        public string WorkingDirectory { get; private set; }

        public IList<string> Arguments { get; private set; }

        public IDictionary<string, string> EnvironmentVariables { get; private set; }
    }

    public sealed class ProcessResult
    {
        public ProcessResult(int exitCode, IList<string> output)
        {
            ExitCode = exitCode;
            Output = output;
        }

        public int ExitCode { get; private set; }

        public IList<string> Output { get; private set; }
    }

    public static class ProcessRunner
    {
        private static readonly Regex SecretAssignment = new Regex(
            @"^(\s*[^=]*(?:API_KEY|TOKEN|PASSWORD|PEPPER)[^=]*\s*)=(.*)$",
            RegexOptions.IgnoreCase | RegexOptions.CultureInvariant
        );

        public static async Task<ProcessResult> RunAsync(
            ProcessSpec spec,
            Action<string> onOutput,
            CancellationToken cancellationToken
        )
        {
            List<string> output = new List<string>();
            object sync = new object();

            using (Process process = new Process())
            {
                process.StartInfo = new ProcessStartInfo
                {
                    FileName = spec.FileName,
                    WorkingDirectory = spec.WorkingDirectory,
                    Arguments = string.Join(
                        " ",
                        spec.Arguments.Select(QuoteArgument).ToArray()
                    ),
                    UseShellExecute = false,
                    CreateNoWindow = true,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    StandardOutputEncoding = Encoding.UTF8,
                    StandardErrorEncoding = Encoding.UTF8,
                };

                foreach (
                    KeyValuePair<string, string> item in spec.EnvironmentVariables
                )
                {
                    process.StartInfo.EnvironmentVariables[item.Key] = item.Value;
                }

                DataReceivedEventHandler receive = delegate(
                    object sender,
                    DataReceivedEventArgs eventArgs
                )
                {
                    if (eventArgs.Data == null)
                    {
                        return;
                    }

                    string sanitized = Redact(eventArgs.Data);
                    lock (sync)
                    {
                        output.Add(sanitized);
                    }

                    if (onOutput != null)
                    {
                        onOutput(sanitized);
                    }
                };

                process.OutputDataReceived += receive;
                process.ErrorDataReceived += receive;

                if (!process.Start())
                {
                    throw new InvalidOperationException(
                        "无法启动进程：" + spec.FileName
                    );
                }

                process.BeginOutputReadLine();
                process.BeginErrorReadLine();
                using (
                    cancellationToken.Register(
                        delegate
                        {
                            try
                            {
                                if (!process.HasExited)
                                {
                                    process.Kill();
                                }
                            }
                            catch (InvalidOperationException) { }
                        }
                    )
                )
                {
                    int exitCode = await Task.Run(
                        delegate
                        {
                            while (!process.WaitForExit(200))
                            {
                                cancellationToken.ThrowIfCancellationRequested();
                            }
                            return process.ExitCode;
                        },
                        cancellationToken
                    ).ConfigureAwait(false);
                    cancellationToken.ThrowIfCancellationRequested();
                    lock (sync)
                    {
                        return new ProcessResult(
                            exitCode,
                            new List<string>(output)
                        );
                    }
                }
            }
        }

        public static string Redact(string line)
        {
            if (line == null)
            {
                return string.Empty;
            }

            Match match = SecretAssignment.Match(line);
            if (!match.Success)
            {
                return line;
            }

            return match.Groups[1].Value.TrimEnd() + "=[REDACTED]";
        }

        public static string QuoteArgument(string argument)
        {
            if (argument == null)
            {
                throw new ArgumentNullException("argument");
            }

            if (argument.Length == 0)
            {
                return "\"\"";
            }

            if (
                argument.IndexOfAny(new[] { ' ', '\t', '\n', '\v', '"' }) < 0
            )
            {
                return argument;
            }

            StringBuilder result = new StringBuilder();
            result.Append('"');
            int backslashes = 0;
            foreach (char character in argument)
            {
                if (character == '\\')
                {
                    backslashes++;
                    continue;
                }

                if (character == '"')
                {
                    result.Append('\\', backslashes * 2 + 1);
                    result.Append('"');
                    backslashes = 0;
                    continue;
                }

                result.Append('\\', backslashes);
                backslashes = 0;
                result.Append(character);
            }

            result.Append('\\', backslashes * 2);
            result.Append('"');
            return result.ToString();
        }
    }
}
