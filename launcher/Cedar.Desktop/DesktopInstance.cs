using System;
using System.IO;
using System.Security.Cryptography;
using System.Text;

namespace Cedar.Desktop
{
    internal static class DesktopInstance
    {
        public static string Name(string profileRoot)
        {
            using (SHA256 hash = SHA256.Create())
            {
                string path = Path.GetFullPath(profileRoot).TrimEnd(Path.DirectorySeparatorChar).ToUpperInvariant();
                return @"Local\CedarDesktop-" + BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(path))).Replace("-", "");
            }
        }
    }
}
