using System;
using System.Collections.Generic;
using System.IO;
using System.Text;

namespace Cedar.Launcher
{
    public sealed class ProjectLayout
    {
        private ProjectLayout(string root, string profileRoot)
        {
            Root = Path.GetFullPath(root);
            ProfileRoot = Path.GetFullPath(profileRoot ?? Root);
            EnvPath = Path.Combine(ProfileRoot, ".env");
            QdrantPath = Path.Combine(Root, "tools", "qdrant", "qdrant.exe");
            StartScriptPath = Path.Combine(Root, "scripts", "start.ps1");
            StopScriptPath = Path.Combine(Root, "scripts", "stop.ps1");
        }

        public string Root { get; private set; }
        public string ProfileRoot { get; private set; }
        public string DataPath { get { return Path.Combine(ProfileRoot, "data"); } }

        public string EnvPath { get; private set; }

        public string QdrantPath { get; private set; }

        public string StartScriptPath { get; private set; }

        public string StopScriptPath { get; private set; }

        public static ProjectLayout Load(string root, string profileRoot = null)
        {
            if (string.IsNullOrWhiteSpace(root))
            {
                throw new ArgumentException("项目目录不能为空。", "root");
            }

            return new ProjectLayout(root, profileRoot);
        }

        public void AddProfileArgument(ProcessSpec spec)
        {
            if (string.Equals(Root, ProfileRoot, StringComparison.OrdinalIgnoreCase)) return;
            spec.Arguments.Add("-ProfileRoot");
            spec.Arguments.Add(ProfileRoot);
        }

        public IList<string> Validate()
        {
            List<string> errors = new List<string>();
            if (!Directory.Exists(Root))
            {
                errors.Add("Cedar 项目目录不存在：" + Root);
                return errors;
            }

            RequireFile(errors, EnvPath, ".env");
            RequireFile(errors, StartScriptPath, @"scripts\start.ps1");
            RequireFile(errors, StopScriptPath, @"scripts\stop.ps1");
            return errors;
        }

        public IList<string> ValidateNativeRuntime()
        {
            List<string> errors = new List<string>();
            RequireFile(errors, QdrantPath, @"tools\qdrant\qdrant.exe");
            return errors;
        }

        public int ReadHttpPort()
        {
            Dictionary<string, string> values = ReadEnvironment();
            string text;
            int port;
            if (
                values.TryGetValue("PROXY_HTTP_PORT", out text)
                && int.TryParse(text, out port)
                && port >= 1
                && port <= 65535
            )
            {
                return port;
            }

            return 8080;
        }

        public IList<string> ValidateRequiredSettings()
        {
            List<string> errors = new List<string>();
            if (!File.Exists(EnvPath))
            {
                errors.Add("缺少 .env；请先完成 Cedar 配置。");
                return errors;
            }

            Dictionary<string, string> values = ReadEnvironment();
            string pepper = Get(values, "AUTH_TOKEN_PEPPER");
            if (IsPlaceholder(pepper) || pepper.Length < 32)
            {
                errors.Add("AUTH_TOKEN_PEPPER 必须是至少 32 位的非占位随机字符串。");
            }

            if (IsPlaceholder(Get(values, "DEEPSEEK_API_KEY")))
            {
                errors.Add("DEEPSEEK_API_KEY 尚未填写有效值。");
            }

            bool webEnabled = IsEnabled(Get(values, "WEB_SEARCH_ENABLED"), true);
            if (webEnabled && IsPlaceholder(Get(values, "TAVILY_API_KEY")))
            {
                errors.Add("启用 WEB_SEARCH_ENABLED 时必须填写 TAVILY_API_KEY。");
            }

            string portText = Get(values, "PROXY_HTTP_PORT");
            int port;
            if (
                !string.IsNullOrWhiteSpace(portText)
                && (
                    !int.TryParse(portText, out port)
                    || port < 1
                    || port > 65535
                )
            )
            {
                errors.Add("PROXY_HTTP_PORT 必须是 1 到 65535 的有效端口号。");
            }

            return errors;
        }

        public Dictionary<string, string> ReadEnvironment()
        {
            Dictionary<string, string> values = new Dictionary<string, string>(
                StringComparer.OrdinalIgnoreCase
            );
            if (!File.Exists(EnvPath))
            {
                return values;
            }

            foreach (string rawLine in File.ReadAllLines(EnvPath, Encoding.UTF8))
            {
                string line = rawLine.Trim().TrimStart('\uFEFF');
                if (line.Length == 0 || line.StartsWith("#", StringComparison.Ordinal))
                {
                    continue;
                }

                if (line.StartsWith("export ", StringComparison.OrdinalIgnoreCase))
                {
                    line = line.Substring(7).TrimStart();
                }

                int separator = line.IndexOf('=');
                if (separator <= 0)
                {
                    continue;
                }

                string key = line.Substring(0, separator).Trim();
                string value = line.Substring(separator + 1).Trim();
                if (
                    value.Length >= 2
                    && (
                        (value[0] == '"' && value[value.Length - 1] == '"')
                        || (value[0] == '\'' && value[value.Length - 1] == '\'')
                    )
                )
                {
                    value = value.Substring(1, value.Length - 2);
                }

                values[key] = value;
            }

            return values;
        }

        private static void RequireFile(List<string> errors, string path, string label)
        {
            if (!File.Exists(path))
            {
                errors.Add("缺少 " + label + "：" + path);
            }
        }

        private static string Get(Dictionary<string, string> values, string key)
        {
            string value;
            return values.TryGetValue(key, out value) ? value : string.Empty;
        }

        private static bool IsEnabled(string value, bool defaultValue)
        {
            if (string.IsNullOrWhiteSpace(value))
            {
                return defaultValue;
            }

            string normalized = value.Trim().ToLowerInvariant();
            return normalized != "0"
                && normalized != "false"
                && normalized != "no"
                && normalized != "off";
        }

        private static bool IsPlaceholder(string value)
        {
            string normalized = (value ?? string.Empty).Trim().ToLowerInvariant();
            if (normalized.Length == 0)
            {
                return true;
            }

            if (normalized.StartsWith("<") && normalized.EndsWith(">"))
            {
                return true;
            }

            return normalized.Contains("change-me")
                || normalized.Contains("changeme")
                || normalized.Contains("replace-me")
                || normalized.Contains("your-api-key");
        }
    }
}
