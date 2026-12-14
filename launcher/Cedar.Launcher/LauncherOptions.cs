using System;
using System.IO;

namespace Cedar.Launcher
{
    public sealed class LauncherOptions
    {
        private LauncherOptions(string projectRoot, bool diagnose, bool cpuOnly, string profileRoot)
        {
            ProjectRoot = projectRoot;
            Diagnose = diagnose;
            CpuOnly = cpuOnly;
            ProfileRoot = profileRoot;
        }

        public string ProjectRoot { get; private set; }

        public bool Diagnose { get; private set; }

        public bool CpuOnly { get; private set; }
        public string ProfileRoot { get; private set; }

        public static LauncherOptions Parse(string[] args)
        {
            string projectRoot = Environment.CurrentDirectory;
            string profileRoot = null;
            bool diagnose = false;
            bool cpuOnly = false;

            for (int index = 0; index < args.Length; index++)
            {
                string argument = args[index];
                if (string.Equals(argument, "--cpu-only", StringComparison.OrdinalIgnoreCase))
                {
                    cpuOnly = true;
                    continue;
                }
                if (string.Equals(argument, "--diagnose", StringComparison.OrdinalIgnoreCase))
                {
                    diagnose = true;
                    continue;
                }
                if (string.Equals(argument, "--profile-root", StringComparison.OrdinalIgnoreCase))
                {
                    if (++index >= args.Length || string.IsNullOrWhiteSpace(args[index]))
                    {
                        throw new ArgumentException("--profile-root 缺少目录参数。");
                    }
                    profileRoot = Path.GetFullPath(args[index]);
                    continue;
                }

                if (string.Equals(
                    argument,
                    "--project-root",
                    StringComparison.OrdinalIgnoreCase
                ))
                {
                    if (index + 1 >= args.Length || string.IsNullOrWhiteSpace(args[index + 1]))
                    {
                        throw new ArgumentException("--project-root 缺少目录参数。");
                    }

                    projectRoot = args[++index];
                    continue;
                }

                throw new ArgumentException("未知启动参数：" + argument);
            }

            return new LauncherOptions(Path.GetFullPath(projectRoot), diagnose, cpuOnly, profileRoot);
        }
    }
}
