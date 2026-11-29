// Single-file distribution: unpack the payload into a private, reusable cache.
// Uses .NET Framework 4.x, included in supported Windows 10/11 versions.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Windows.Forms;

internal static class MoonLyricsLauncher
{
    private static string applicationDirectory;
    private const string CachePrefix = "cache-";
    private const string CacheKey = MoonLyricsBuildInfo.CacheKey;
    private const string ReadyFile = ".ready";
    private const string ExtractionLock = ".extracting";

    [STAThread]
    private static int Main(string[] arguments)
    {
        string runtime = null;
        FileStream lease = null;
        try
        {
            applicationDirectory = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
            var failures = new List<string>();
            foreach (string root in CandidateRoots())
            {
                try
                {
                    lease = PrepareRuntime(root, out runtime);
                    CleanupStale(root);
                    break;
                }
                catch (Exception error)
                {
                    if (!(error is IOException || error is UnauthorizedAccessException || error is System.Security.SecurityException))
                        throw;
                    failures.Add(root + ": " + error.Message);
                }
            }
            if (lease == null)
                throw new IOException("No writable application folder was found.\r\n" + string.Join("\r\n", failures));

            var start = new ProcessStartInfo(Path.Combine(runtime, "MoonLyrics.exe"));
            start.UseShellExecute = false;
            start.CreateNoWindow = true;
            start.WorkingDirectory = applicationDirectory;
            start.Arguments = JoinArguments(arguments);
            // Keep settings beside the outer EXE if AppData is not writable.
            start.EnvironmentVariables["MOONLYRICS_LAUNCHER_DIRECTORY"] = applicationDirectory;
            using (var child = Process.Start(start))
            {
                if (child == null) throw new IOException("Windows could not start MoonLyrics.");
                child.WaitForExit();
                return child.ExitCode;
            }
        }
        catch (Exception error)
        {
            bool probe = Array.IndexOf(arguments, "--startup-probe") >= 0 || Array.IndexOf(arguments, "--self-test") >= 0;
            if (probe)
                Console.Error.WriteLine(error.ToString());
            else
                MessageBox.Show("MoonLyrics 无法启动。请把 exe 放到可以写入的普通文件夹后重试。\r\n\r\n" +
                    "MoonLyrics could not start. Move the EXE to a writable folder and try again.\r\n\r\n" + error.Message,
                    "MoonLyrics", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        finally
        {
            if (lease != null) lease.Dispose();
        }
    }

    private static FileStream PrepareRuntime(string root, out string runtime)
    {
        runtime = Path.Combine(root, CachePrefix + CacheKey);
        using (var mutex = CacheMutex(CacheKey))
        {
            EnterMutex(mutex, Timeout.Infinite);
            try
            {
                Directory.CreateDirectory(root);
                if (Directory.Exists(runtime))
                {
                    if (IsReparsePoint(runtime))
                        throw new IOException("The application cache is a reparse point.");
                    string ready = Path.Combine(runtime, ReadyFile);
                    if (HasApplication(runtime) && File.Exists(ready) && File.ReadAllText(ready) == CacheKey)
                        return OpenLease(runtime);
                    DeleteUnusedCache(runtime);
                }

                string staging = Path.Combine(root, "staging-" + Guid.NewGuid().ToString("N"));
                try
                {
                    CreatePrivateDirectory(staging);
                    string extractionLock = Path.Combine(staging, ExtractionLock);
                    using (new FileStream(extractionLock, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                    {
                        ExtractPayload(staging);
                        if (!HasApplication(staging))
                            throw new InvalidDataException("The bundled application is incomplete.");
                        File.WriteAllText(Path.Combine(staging, ReadyFile), CacheKey);
                        // Refresh the grace period before releasing the extraction lock.
                        Directory.SetLastWriteTimeUtc(staging, DateTime.UtcNow);
                    }
                    File.Delete(extractionLock);
                    Directory.Move(staging, runtime);
                    return OpenLease(runtime);
                }
                finally { TryDelete(staging); }
            }
            finally { mutex.ReleaseMutex(); }
        }
    }

    private static void CreatePrivateDirectory(string directory)
    {
        var security = new DirectorySecurity();
        security.SetAccessRuleProtection(true, false);
        var inheritance = InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit;
        security.AddAccessRule(new FileSystemAccessRule(WindowsIdentity.GetCurrent().User,
            FileSystemRights.FullControl, inheritance, PropagationFlags.None, AccessControlType.Allow));
        security.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null),
            FileSystemRights.FullControl, inheritance, PropagationFlags.None, AccessControlType.Allow));
        Directory.CreateDirectory(directory, security);
    }

    private static bool HasApplication(string directory)
    {
        return File.Exists(Path.Combine(directory, "MoonLyrics.exe"))
            && File.Exists(Path.Combine(directory, "_internal", "VERSION"));
    }

    private static Mutex CacheMutex(string key)
    {
        return new Mutex(false, @"Local\MoonLyrics-Cache-" + key);
    }

    private static bool EnterMutex(Mutex mutex, int timeout)
    {
        try { return mutex.WaitOne(timeout); }
        catch (AbandonedMutexException) { return true; }
    }

    private static FileStream OpenLease(string directory)
    {
        // A shared sentinel handle protects the entire runtime while the child runs.
        return new FileStream(Path.Combine(directory, ReadyFile), FileMode.Open, FileAccess.Read, FileShare.Read);
    }

    private static IEnumerable<string> CandidateRoots()
    {
        var roots = new List<string>();
        string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        // Honor per-process redirection used by managed or portable environments.
        string configured = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        if (!string.IsNullOrWhiteSpace(configured) && Path.IsPathRooted(configured)) local = configured;
        if (!string.IsNullOrEmpty(local)) roots.Add(Path.Combine(local, "MoonLyrics", "runtime"));
        try { roots.Add(Path.Combine(Path.GetTempPath(), "MoonLyrics-runtime")); }
        catch (Exception error)
        {
            if (!(error is IOException || error is UnauthorizedAccessException || error is ArgumentException)) throw;
        }
        roots.Add(Path.Combine(applicationDirectory, "MoonLyrics-data", "runtime"));
        var unique = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (string root in roots)
        {
            string full = Path.GetFullPath(root);
            if (unique.Add(full)) yield return full;
        }
    }

    private static void ExtractPayload(string destination)
    {
        string prefix = Path.GetFullPath(destination).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
        using (Stream resource = Assembly.GetExecutingAssembly().GetManifestResourceStream("MoonLyrics.Payload"))
        {
            if (resource == null) throw new InvalidDataException("The bundled application is missing.");
            using (var archive = new ZipArchive(resource, ZipArchiveMode.Read, false))
            {
                foreach (ZipArchiveEntry entry in archive.Entries)
                {
                    // Payloads are generated by our build, but reject paths that
                    // could escape the private directory even in a damaged ZIP.
                    string target = Path.GetFullPath(Path.Combine(destination, entry.FullName.Replace('/', Path.DirectorySeparatorChar)));
                    if (!target.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                        throw new InvalidDataException("Invalid bundled application path.");
                    if (entry.FullName.EndsWith("/"))
                    {
                        Directory.CreateDirectory(target);
                        continue;
                    }
                    Directory.CreateDirectory(Path.GetDirectoryName(target));
                    using (Stream input = entry.Open())
                    using (var output = new FileStream(target, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                        input.CopyTo(output);
                }
            }
        }
    }

    // Windows command-line quoting, including embedded quotes and trailing slashes.
    private static string JoinArguments(string[] arguments)
    {
        var command = new StringBuilder();
        foreach (string argument in arguments)
        {
            if (command.Length > 0) command.Append(' ');
            command.Append('"');
            int slashes = 0;
            foreach (char character in argument)
            {
                if (character == '\\') { slashes++; continue; }
                command.Append('\\', character == '"' ? slashes * 2 + 1 : slashes);
                command.Append(character);
                slashes = 0;
            }
            command.Append('\\', slashes * 2);
            command.Append('"');
        }
        return command.ToString();
    }

    private static bool IsReparsePoint(string directory)
    {
        return (File.GetAttributes(directory) & FileAttributes.ReparsePoint) != 0;
    }

    private static void CheckUnlocked(string path, FileAccess access = FileAccess.Read)
    {
        if (File.Exists(path))
            using (new FileStream(path, FileMode.Open, access, FileShare.None)) { }
    }

    private static void CheckApplicationExited(string directory)
    {
        // Windows permits read handles to mapped EXEs. A write handle also
        // checks the image mapping when an older launcher has no sentinel lease.
        CheckUnlocked(Path.Combine(directory, "MoonLyrics.exe"), FileAccess.Write);
    }

    private static void DeleteUnusedCache(string directory)
    {
        // The cache-key mutex bars new launches between this check and deletion.
        CheckUnlocked(Path.Combine(directory, ReadyFile));
        CheckApplicationExited(directory);
        Directory.Delete(directory, true);
    }

    private static void TryDelete(string directory)
    {
        try { Directory.Delete(directory, true); }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    private static void CleanupStale(string root)
    {
        try
        {
            var staleBefore = DateTime.UtcNow.AddMinutes(-5);
            foreach (string directory in Directory.EnumerateDirectories(root))
            {
                try
                {
                    if (IsReparsePoint(directory)) continue;
                    string name = Path.GetFileName(directory);
                    if (name.StartsWith(CachePrefix, StringComparison.OrdinalIgnoreCase))
                    {
                        string key = name.Substring(CachePrefix.Length);
                        if (string.Equals(key, CacheKey, StringComparison.OrdinalIgnoreCase)) continue;
                        using (var mutex = CacheMutex(key))
                        {
                            if (!EnterMutex(mutex, 0)) continue;
                            try { DeleteUnusedCache(directory); }
                            finally { mutex.ReleaseMutex(); }
                        }
                    }
                    else if (name.StartsWith("run-", StringComparison.OrdinalIgnoreCase))
                    {
                        CheckApplicationExited(directory);
                        TryDelete(directory);
                    }
                    else if (name.StartsWith("staging-", StringComparison.OrdinalIgnoreCase)
                        && Directory.GetLastWriteTimeUtc(directory) < staleBefore)
                    {
                        CheckUnlocked(Path.Combine(directory, ExtractionLock));
                        if (Directory.GetLastWriteTimeUtc(directory) < staleBefore) TryDelete(directory);
                    }
                }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
                catch (System.Security.SecurityException) { }
                catch (ArgumentException) { } // Unexpected directory name exceeds mutex name limits.
            }
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
        catch (System.Security.SecurityException) { }
    }
}
