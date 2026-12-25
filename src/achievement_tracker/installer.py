"""Native Windows ``.exe`` launcher, uninstaller, and single-file Setup Wizard builder.

Why built-in Windows .NET Framework ``csc.exe`` instead of third-party packagers:
* Every Windows 10/11 PC ships with .NET Framework 4.x (``csc.exe`` + WinForms +
  ``System.IO.Compression``) — zero third-party build tools, zero PyInstaller
  unpack-delay or false-positive bloat, and tiny ~15 KB native ``.exe`` binaries.
* ``AchievementTracker.exe`` launches the embedded Python tray/dashboard with
  zero console window and opens the existing dashboard window immediately if
  the tracker is already running.
* ``AchievementTracker-Setup.exe`` is a self-contained single-file Windows GUI
  Setup Wizard (~11 MB) that installs to ``%LOCALAPPDATA%\\Programs\\AchievementTracker``
  (zero admin/UAC prompt required), creates Desktop & Start Menu shortcuts with
  the trophy icon, registers a proper Windows Apps & Features Uninstaller, and
  upgrades existing installs in-place while preserving all user data.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .portable import PortableBuildError, _extract_embed_python, _package_source_dir, _sha256_file
from .tray import build_tray_ico_bytes


class InstallerBuildError(RuntimeError):
    """Building the native Windows launcher or Setup.exe installer failed."""


@dataclass(frozen=True)
class InstallerBuildSummary:
    installer_exe: Path
    size_bytes: int
    sha256: str
    version: str
    embedded_python: bool


def find_csc_exe() -> Path:
    """Locate Windows' built-in .NET Framework 4.x C# compiler (``csc.exe``)."""
    if sys.platform != "win32":
        raise InstallerBuildError("Windows installer builds require Windows (win32)")
    win_dir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    for rel in (
        r"Microsoft.NET\Framework64\v4.0.30319\csc.exe",
        r"Microsoft.NET\Framework\v4.0.30319\csc.exe",
    ):
        cand = win_dir / rel
        if cand.is_file():
            return cand
    raise InstallerBuildError(
        "Could not find Windows .NET Framework 4.x csc.exe under C:\\Windows\\Microsoft.NET"
    )


def _find_net_ref_dir(csc_exe: Path) -> Path:
    return csc_exe.parent


def _run_csc(
    csc_exe: Path,
    *,
    source_cs: Path,
    output_exe: Path,
    icon_path: Path | None = None,
    references: tuple[str, ...] = (),
    resources: tuple[tuple[Path, str], ...] = (),
) -> Path:
    output_exe.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(csc_exe),
        "/nologo",
        "/optimize+",
        "/target:winexe",
        "/platform:anycpu",
        f"/out:{output_exe}",
    ]
    if icon_path is not None and icon_path.is_file():
        cmd.append(f"/win32icon:{icon_path}")
    ref_dir = _find_net_ref_dir(csc_exe)
    for ref in references:
        ref_path = ref_dir / ref
        cmd.append(f"/reference:{ref_path if ref_path.is_file() else ref}")
    for res_path, res_name in resources:
        cmd.append(f"/resource:{res_path},{res_name}")
    cmd.append(str(source_cs))

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not output_exe.is_file():
        details = (proc.stdout + "\n" + proc.stderr).strip()
        raise InstallerBuildError(f"csc.exe failed compiling {output_exe.name}:\n{details}")
    return output_exe


# -- Native AchievementTracker.exe launcher source ----------------------------

_LAUNCHER_CS = r"""
using System;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Windows.Forms;

internal static class Program
{
    private const int DefaultPort = 8765;

    [STAThread]
    private static int Main(string[] args)
    {
        string root = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');
        bool noBrowser = false;
        bool browserTab = false;
        int port = DefaultPort;

        for (int i = 0; i < args.Length; i++)
        {
            string a = (args[i] ?? "").Trim();
            if (a.Equals("--tray", StringComparison.OrdinalIgnoreCase) ||
                a.Equals("--no-browser", StringComparison.OrdinalIgnoreCase) ||
                a.Equals("--silent", StringComparison.OrdinalIgnoreCase))
            {
                noBrowser = true;
            }
            else if (a.Equals("--browser-tab", StringComparison.OrdinalIgnoreCase))
            {
                browserTab = true;
            }
            else if (a.Equals("--port", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
            {
                int parsed;
                if (int.TryParse(args[i + 1], out parsed) && parsed >= 1024 && parsed <= 65535)
                {
                    port = parsed;
                }
                i++;
            }
        }

        string url = "http://127.0.0.1:" + port + "/";
        // If tracker is already running on this port, simply open the dashboard window cleanly
        if (IsAlreadyRunning(port))
        {
            if (!noBrowser)
            {
                OpenDashboardWindow(url, browserTab);
            }
            return 0;
        }

        string pythonw = Path.Combine(root, "runtime", "pythonw.exe");
        string python = Path.Combine(root, "runtime", "python.exe");
        string exe = File.Exists(pythonw) ? pythonw : (File.Exists(python) ? python : "pythonw.exe");

        string pyArgs = "-m achievement_tracker tray --with-connector --port " + port;
        if (noBrowser) pyArgs += " --no-browser";
        if (browserTab) pyArgs += " --browser-tab";

        try
        {
            var psi = new ProcessStartInfo
            {
                FileName = exe,
                Arguments = pyArgs,
                WorkingDirectory = root,
                UseShellExecute = false,
                CreateNoWindow = true,
            };
            psi.EnvironmentVariables["ACHIEVEMENT_TRACKER_APP_DIR"] = root;
            string appDir = Path.Combine(root, "app");
            if (Directory.Exists(appDir))
            {
                psi.EnvironmentVariables["PYTHONPATH"] = appDir;
            }
            Process.Start(psi);
            return 0;
        }
        catch (Exception ex)
        {
            MessageBox.Show(
                "Could not launch Achievement Tracker:\n\n" + ex.Message,
                "Achievement Tracker",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return 1;
        }
    }

    private static bool IsAlreadyRunning(int port)
    {
        try
        {
            var req = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:" + port + "/api/v1/health");
            req.Timeout = 450;
            req.ReadWriteTimeout = 450;
            req.Proxy = null;
            using (var resp = (HttpWebResponse)req.GetResponse())
            {
                return resp.StatusCode == HttpStatusCode.OK;
            }
        }
        catch
        {
            return false;
        }
    }

    private static void OpenDashboardWindow(string url, bool browserTab)
    {
        if (!browserTab)
        {
            string[] browsers = new[]
            {
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), @"Google\Chrome\Application\chrome.exe"),
            };
            foreach (string b in browsers)
            {
                if (File.Exists(b))
                {
                    try
                    {
                        Process.Start(new ProcessStartInfo
                        {
                            FileName = b,
                            Arguments = "--app=" + url + " --window-size=1280,820",
                            UseShellExecute = false,
                        });
                        return;
                    }
                    catch { }
                }
            }
        }
        try
        {
            Process.Start(new ProcessStartInfo { FileName = url, UseShellExecute = true });
        }
        catch { }
    }
}
"""


# -- Native Uninstall.exe source ----------------------------------------------

_UNINSTALL_CS = r"""
using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Windows.Forms;
using Microsoft.Win32;

internal static class Program
{
    private const string UninstallRegKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\AchievementTracker";
    private const string RunRegKey = @"Software\Microsoft\Windows\CurrentVersion\Run";

    [STAThread]
    private static int Main(string[] args)
    {
        bool silent = false;
        bool deleteData = false;
        bool skipReg = false;
        for (int i = 0; i < args.Length; i++)
        {
            string a = (args[i] ?? "").Trim();
            if (a.Equals("/S", StringComparison.OrdinalIgnoreCase) || a.Equals("--silent", StringComparison.OrdinalIgnoreCase))
                silent = true;
            else if (a.Equals("--delete-data", StringComparison.OrdinalIgnoreCase))
                deleteData = true;
            else if (a.Equals("--no-register", StringComparison.OrdinalIgnoreCase))
                skipReg = true;
        }

        string installDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');

        if (!silent)
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            using (var dlg = new UninstallForm(installDir))
            {
                if (dlg.ShowDialog() != DialogResult.OK)
                    return 0;
                deleteData = dlg.DeleteUserData;
            }
        }

        try
        {
            StopInstalledProcesses(installDir);
            RemoveShortcuts();
            if (!skipReg)
            {
                RemoveRegistryKeys();
            }
            if (deleteData)
            {
                string dataDir = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                    "AchievementTracker"
                );
                if (Directory.Exists(dataDir))
                {
                    try { Directory.Delete(dataDir, true); } catch { }
                }
            }
            ScheduleSelfDelete(installDir);
            if (!silent)
            {
                MessageBox.Show(
                    deleteData
                        ? "Achievement Tracker and all saved data have been removed."
                        : "Achievement Tracker has been uninstalled.\n\nYour saved games and achievement history were kept safely in %LOCALAPPDATA%\\AchievementTracker.",
                    "Uninstall Complete",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information
                );
            }
            return 0;
        }
        catch (Exception ex)
        {
            if (!silent)
            {
                MessageBox.Show("Uninstall encountered an error:\n\n" + ex.Message, "Uninstall Error", MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
            return 1;
        }
    }

    private static void StopInstalledProcesses(string installDir)
    {
        if (!Directory.Exists(installDir)) return;
        string prefix = Path.GetFullPath(installDir).TrimEnd('\\') + "\\";
        int selfPid = Process.GetCurrentProcess().Id;
        string[] targetNames = new[] { "pythonw", "python", "AchievementTracker" };
        foreach (string procName in targetNames)
        {
            Process[] procs;
            try { procs = Process.GetProcessesByName(procName); }
            catch { continue; }
            foreach (var proc in procs)
            {
                try
                {
                    if (proc.Id == selfPid) continue;
                    string fn = proc.MainModule != null ? proc.MainModule.FileName : null;
                    if (!string.IsNullOrEmpty(fn) && fn.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                    {
                        proc.Kill();
                        proc.WaitForExit(3000);
                    }
                }
                catch { }
            }
        }
    }

    private static void RemoveShortcuts()
    {
        string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
        string desktopLnk = Path.Combine(desktop, "Achievement Tracker.lnk");
        try { if (File.Exists(desktopLnk)) File.Delete(desktopLnk); } catch { }

        string startDir = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.Programs),
            "Achievement Tracker"
        );
        try { if (Directory.Exists(startDir)) Directory.Delete(startDir, true); } catch { }
    }

    private static void RemoveRegistryKeys()
    {
        try
        {
            using (var rk = Registry.CurrentUser.OpenSubKey(RunRegKey, true))
            {
                if (rk != null) rk.DeleteValue("AchievementTracker", false);
            }
        }
        catch { }
        try
        {
            Registry.CurrentUser.DeleteSubKeyTree(UninstallRegKey, false);
        }
        catch { }
    }

    private static void ScheduleSelfDelete(string installDir)
    {
        // Safety: NEVER run "rmdir /s /q" on installDir directly in case the user installed
        // into an existing shared folder (e.g. D:\New folder). Remove ONLY our own app files
        // and folders, then remove installDir only if it is completely empty.
        string clean = installDir.Replace("\"", "").TrimEnd('\\');
        string cmd =
            "/c ping 127.0.0.1 -n 3 >nul" +
            " & rmdir /s /q \"" + clean + "\\app\" 2>nul" +
            " & rmdir /s /q \"" + clean + "\\runtime\" 2>nul" +
            " & del /f /q \"" + clean + "\\AchievementTracker.exe\" \"" + clean + "\\trophy.ico\" \"" + clean + "\\Uninstall.exe\" 2>nul" +
            " & rmdir \"" + clean + "\" 2>nul";
        try
        {
            Process.Start(new ProcessStartInfo
            {
                FileName = "cmd.exe",
                Arguments = cmd,
                WorkingDirectory = Path.GetTempPath(),
                UseShellExecute = false,
                CreateNoWindow = true,
            });
        }
        catch { }
    }
}

internal sealed class UninstallForm : Form
{
    private readonly CheckBox _chkDeleteData;
    public bool DeleteUserData { get { return _chkDeleteData.Checked; } }

    public UninstallForm(string installDir)
    {
        Text = "Uninstall Achievement Tracker";
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        MinimizeBox = false;
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(440, 210);
        BackColor = Color.FromArgb(18, 22, 32);
        ForeColor = Color.FromArgb(236, 240, 248);
        Font = new Font("Segoe UI", 9.5f);

        var title = new Label
        {
            Text = "Uninstall Achievement Tracker",
            Font = new Font("Segoe UI", 13f, FontStyle.Bold),
            ForeColor = Color.FromArgb(245, 197, 66),
            Location = new Point(20, 18),
            AutoSize = true,
        };
        var body = new Label
        {
            Text = "Remove Achievement Tracker from:\n" + installDir,
            Location = new Point(20, 52),
            Size = new Size(400, 44),
            ForeColor = Color.FromArgb(190, 200, 220),
        };
        _chkDeleteData = new CheckBox
        {
            Text = "Also delete my saved games, achievements, and settings",
            Location = new Point(20, 108),
            AutoSize = true,
            Checked = false,
            ForeColor = Color.FromArgb(236, 240, 248),
        };
        var btnUninstall = new Button
        {
            Text = "Uninstall",
            Location = new Point(236, 156),
            Size = new Size(92, 34),
            BackColor = Color.FromArgb(185, 45, 45),
            ForeColor = Color.White,
            FlatStyle = FlatStyle.Flat,
            DialogResult = DialogResult.OK,
        };
        btnUninstall.FlatAppearance.BorderSize = 0;
        var btnCancel = new Button
        {
            Text = "Cancel",
            Location = new Point(336, 156),
            Size = new Size(84, 34),
            BackColor = Color.FromArgb(40, 48, 66),
            ForeColor = Color.White,
            FlatStyle = FlatStyle.Flat,
            DialogResult = DialogResult.Cancel,
        };
        btnCancel.FlatAppearance.BorderSize = 0;

        Controls.AddRange(new Control[] { title, body, _chkDeleteData, btnUninstall, btnCancel });
        AcceptButton = btnUninstall;
        CancelButton = btnCancel;
    }
}
"""


# -- Single-file Windows GUI Setup Wizard (AchievementTracker-Setup.exe) ------

_SETUP_CS_TEMPLATE = r"""
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Windows.Forms;
using Microsoft.Win32;

internal static class Program
{
    internal const string AppName = "Achievement Tracker";
    internal const string AppVersion = "__APP_VERSION__";
    internal const string PayloadResource = "AchievementTracker.payload.zip";
    internal const string UninstallRegKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\AchievementTracker";
    internal const string RunRegKey = @"Software\Microsoft\Windows\CurrentVersion\Run";

    internal static string DefaultInstallDir()
    {
        try
        {
            using (var key = Registry.CurrentUser.OpenSubKey(UninstallRegKey, false))
            {
                if (key != null)
                {
                    string existing = key.GetValue("InstallLocation") as string;
                    if (!string.IsNullOrWhiteSpace(existing) && Directory.Exists(existing))
                    {
                        return existing;
                    }
                }
            }
        }
        catch { }
        return Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "Programs",
            "AchievementTracker"
        );
    }

    [STAThread]
    private static int Main(string[] args)
    {
        bool silent = false;
        string targetDir = DefaultInstallDir();
        bool makeDesktop = true;
        bool makeStartMenu = true;
        bool autoStart = false;
        bool launchAfter = true;
        bool skipRegister = false;

        for (int i = 0; i < args.Length; i++)
        {
            string a = (args[i] ?? "").Trim();
            if (a.Equals("/S", StringComparison.OrdinalIgnoreCase) || a.Equals("--silent", StringComparison.OrdinalIgnoreCase))
                silent = true;
            else if (a.Equals("--dir", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                targetDir = args[++i];
            else if (a.Equals("--no-shortcuts", StringComparison.OrdinalIgnoreCase))
            {
                makeDesktop = false;
                makeStartMenu = false;
            }
            else if (a.Equals("--no-startup", StringComparison.OrdinalIgnoreCase))
                autoStart = false;
            else if (a.Equals("--startup", StringComparison.OrdinalIgnoreCase))
                autoStart = true;
            else if (a.Equals("--no-launch", StringComparison.OrdinalIgnoreCase))
                launchAfter = false;
            else if (a.Equals("--no-register", StringComparison.OrdinalIgnoreCase))
                skipRegister = true;
        }

        if (silent)
        {
            try
            {
                InstallerEngine.Install(
                    targetDir,
                    makeDesktop,
                    makeStartMenu,
                    autoStart,
                    !skipRegister,
                    null
                );
                if (launchAfter)
                {
                    InstallerEngine.LaunchInstalledApp(targetDir);
                }
                return 0;
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine(ex.Message);
                return 1;
            }
        }

        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
        Application.ThreadException += (s, e) =>
        {
            MessageBox.Show(
                "Setup encountered an unexpected error:\n\n" + e.Exception.Message,
                Program.AppName + " Setup",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
        };
        Application.Run(new SetupWizardForm(targetDir));
        return 0;
    }
}

internal static class InstallerEngine
{
    public static void Install(
        string installDir,
        bool createDesktopShortcut,
        bool createStartMenuShortcut,
        bool enableAutoStart,
        bool registerInWindows,
        Action<int, string> reportProgress)
    {
        if (string.IsNullOrWhiteSpace(installDir))
            throw new InvalidOperationException("Please choose a valid install folder.");

        string fullDir = Path.GetFullPath(installDir.Trim());
        if (reportProgress != null) reportProgress(5, "Checking for running instances...");
        StopInstalledProcesses(fullDir);

        Directory.CreateDirectory(fullDir);
        string fullDirNorm = fullDir.TrimEnd('\\') + "\\";

        // Clean old app/ files on upgrade so stale .py files don't linger (user data lives in %LOCALAPPDATA%\AchievementTracker)
        string oldAppDir = Path.Combine(fullDir, "app");
        if (Directory.Exists(oldAppDir))
        {
            if (reportProgress != null) reportProgress(10, "Cleaning previous application files...");
            try { Directory.Delete(oldAppDir, true); } catch { }
        }

        Assembly asm = Assembly.GetExecutingAssembly();
        using (Stream resStream = asm.GetManifestResourceStream(Program.PayloadResource))
        {
            if (resStream == null)
                throw new InvalidOperationException("Installer payload is missing or corrupted.");

            using (var archive = new ZipArchive(resStream, ZipArchiveMode.Read))
            {
                int total = Math.Max(1, archive.Entries.Count);
                int idx = 0;
                foreach (ZipArchiveEntry entry in archive.Entries)
                {
                    idx++;
                    string rel = entry.FullName.Replace('/', '\\');
                    string destPath = Path.GetFullPath(Path.Combine(fullDir, rel));
                    if (!destPath.StartsWith(fullDirNorm, StringComparison.OrdinalIgnoreCase))
                        throw new InvalidOperationException("Unsafe archive path: " + entry.FullName);

                    if (entry.FullName.EndsWith("/") || entry.FullName.EndsWith("\\"))
                    {
                        Directory.CreateDirectory(destPath);
                    }
                    else
                    {
                        string parent = Path.GetDirectoryName(destPath);
                        if (!string.IsNullOrEmpty(parent))
                            Directory.CreateDirectory(parent);
                        using (Stream entryStream = entry.Open())
                        using (FileStream outStream = new FileStream(destPath, FileMode.Create, FileAccess.Write, FileShare.None))
                        {
                            entryStream.CopyTo(outStream);
                        }
                    }

                    if (reportProgress != null && (idx % 4 == 0 || idx == total))
                    {
                        int pct = 12 + (int)((idx * 75L) / total);
                        reportProgress(pct, "Installing files (" + idx + " / " + total + ")...");
                    }
                }
            }
        }

        string appExe = Path.Combine(fullDir, "AchievementTracker.exe");
        string uninstallExe = Path.Combine(fullDir, "Uninstall.exe");
        string iconPath = Path.Combine(fullDir, "trophy.ico");
        if (!File.Exists(iconPath)) iconPath = appExe;

        if (reportProgress != null) reportProgress(90, "Creating shortcuts...");
        if (createDesktopShortcut)
        {
            string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
            CreateShortcut(
                Path.Combine(desktop, Program.AppName + ".lnk"),
                appExe,
                "",
                fullDir,
                iconPath,
                "Universal Portable Achievement Tracker"
            );
        }
        if (createStartMenuShortcut)
        {
            string startDir = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.Programs),
                Program.AppName
            );
            Directory.CreateDirectory(startDir);
            CreateShortcut(
                Path.Combine(startDir, Program.AppName + ".lnk"),
                appExe,
                "",
                fullDir,
                iconPath,
                "Launch Achievement Tracker"
            );
            if (File.Exists(uninstallExe))
            {
                CreateShortcut(
                    Path.Combine(startDir, "Uninstall " + Program.AppName + ".lnk"),
                    uninstallExe,
                    "",
                    fullDir,
                    iconPath,
                    "Uninstall Achievement Tracker"
                );
            }
        }

        if (registerInWindows)
        {
            if (reportProgress != null) reportProgress(95, "Registering application with Windows...");
            RegisterUninstallEntry(fullDir, appExe, uninstallExe, iconPath);
            if (enableAutoStart)
            {
                using (var rk = Registry.CurrentUser.CreateSubKey(Program.RunRegKey))
                {
                    if (rk != null) rk.SetValue("AchievementTracker", "\"" + appExe + "\" --tray");
                }
            }
        }

        if (reportProgress != null) reportProgress(100, "Installation complete!");
    }

    public static void LaunchInstalledApp(string installDir)
    {
        string appExe = Path.Combine(installDir, "AchievementTracker.exe");
        if (File.Exists(appExe))
        {
            Process.Start(new ProcessStartInfo
            {
                FileName = appExe,
                WorkingDirectory = installDir,
                UseShellExecute = true,
            });
        }
    }

    private static void StopInstalledProcesses(string installDir)
    {
        if (!Directory.Exists(installDir)) return;
        string prefix = Path.GetFullPath(installDir).TrimEnd('\\') + "\\";
        int selfPid = Process.GetCurrentProcess().Id;
        string[] targetNames = new[] { "pythonw", "python", "AchievementTracker" };
        foreach (string procName in targetNames)
        {
            Process[] procs;
            try { procs = Process.GetProcessesByName(procName); }
            catch { continue; }
            foreach (var proc in procs)
            {
                try
                {
                    if (proc.Id == selfPid) continue;
                    string fn = proc.MainModule != null ? proc.MainModule.FileName : null;
                    if (!string.IsNullOrEmpty(fn) && fn.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                    {
                        proc.Kill();
                        proc.WaitForExit(3000);
                    }
                }
                catch { }
            }
        }
    }

    private static void CreateShortcut(string lnkPath, string targetPath, string args, string workDir, string iconPath, string desc)
    {
        Type shellType = Type.GetTypeFromProgID("WScript.Shell");
        if (shellType == null) return;
        object shell = Activator.CreateInstance(shellType);
        object shortcut = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { lnkPath });
        Type scType = shortcut.GetType();
        scType.InvokeMember("TargetPath", BindingFlags.SetProperty, null, shortcut, new object[] { targetPath });
        scType.InvokeMember("Arguments", BindingFlags.SetProperty, null, shortcut, new object[] { args });
        scType.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, shortcut, new object[] { workDir });
        scType.InvokeMember("IconLocation", BindingFlags.SetProperty, null, shortcut, new object[] { iconPath + ",0" });
        scType.InvokeMember("Description", BindingFlags.SetProperty, null, shortcut, new object[] { desc });
        scType.InvokeMember("Save", BindingFlags.InvokeMethod, null, shortcut, null);
    }

    private static void RegisterUninstallEntry(string installDir, string appExe, string uninstallExe, string iconPath)
    {
        long totalBytes = 0;
        try
        {
            foreach (string f in Directory.GetFiles(installDir, "*", SearchOption.AllDirectories))
            {
                try { totalBytes += new FileInfo(f).Length; } catch { }
            }
        }
        catch { }

        using (var key = Registry.CurrentUser.CreateSubKey(Program.UninstallRegKey))
        {
            if (key == null) return;
            key.SetValue("DisplayName", Program.AppName);
            key.SetValue("DisplayVersion", Program.AppVersion);
            key.SetValue("Publisher", "Achievement Tracker");
            key.SetValue("InstallLocation", installDir);
            key.SetValue("DisplayIcon", iconPath);
            key.SetValue("UninstallString", "\"" + uninstallExe + "\"");
            key.SetValue("QuietUninstallString", "\"" + uninstallExe + "\" --silent");
            key.SetValue("EstimatedSize", (int)Math.Max(1024, totalBytes / 1024), RegistryValueKind.DWord);
            key.SetValue("NoModify", 1, RegistryValueKind.DWord);
            key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
        }
    }
}

internal sealed class SetupWizardForm : Form
{
    private readonly TextBox _txtDir;
    private readonly Button _btnBrowse;
    private readonly CheckBox _chkDesktop;
    private readonly CheckBox _chkStartMenu;
    private readonly CheckBox _chkStartup;
    private readonly CheckBox _chkLaunch;
    private readonly ProgressBar _progress;
    private readonly Label _lblStatus;
    private readonly Button _btnInstall;
    private readonly Button _btnCancel;
    private bool _finished;

    public SetupWizardForm(string initialDir)
    {
        bool isUpdate = File.Exists(Path.Combine(initialDir, "AchievementTracker.exe"));
        Text = Program.AppName + " Setup (v" + Program.AppVersion + ")";
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(520, 390);
        BackColor = Color.FromArgb(15, 20, 32);
        ForeColor = Color.FromArgb(236, 240, 248);
        Font = new Font("Segoe UI", 9.5f);

        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }

        var header = new Panel
        {
            Dock = DockStyle.Top,
            Height = 84,
            BackColor = Color.FromArgb(24, 38, 68),
        };
        var lblTitle = new Label
        {
            Text = Program.AppName,
            Font = new Font("Segoe UI", 16f, FontStyle.Bold),
            ForeColor = Color.FromArgb(245, 197, 66),
            Location = new Point(22, 14),
            AutoSize = true,
        };
        var lblSub = new Label
        {
            Text = isUpdate
                ? "Existing installation detected — upgrading safely (your saved games & trophies will be kept)."
                : "Track Steam, PlayStation, RetroAchievements, emulators & PC saves in one local app.",
            ForeColor = Color.FromArgb(200, 214, 240),
            Location = new Point(24, 48),
            Size = new Size(472, 30),
        };
        header.Controls.AddRange(new Control[] { lblTitle, lblSub });

        var lblDir = new Label
        {
            Text = "Install location (no administrator password required):",
            Location = new Point(22, 100),
            AutoSize = true,
            ForeColor = Color.FromArgb(190, 202, 222),
        };
        _txtDir = new TextBox
        {
            Text = initialDir,
            Location = new Point(22, 122),
            Size = new Size(384, 26),
            BackColor = Color.FromArgb(24, 30, 44),
            ForeColor = Color.White,
            BorderStyle = BorderStyle.FixedSingle,
        };
        _btnBrowse = new Button
        {
            Text = "Browse...",
            Location = new Point(414, 120),
            Size = new Size(84, 28),
            BackColor = Color.FromArgb(40, 50, 74),
            ForeColor = Color.White,
            FlatStyle = FlatStyle.Flat,
        };
        _btnBrowse.FlatAppearance.BorderSize = 0;
        _btnBrowse.Click += (s, e) =>
        {
            using (var fbd = new FolderBrowserDialog())
            {
                fbd.Description = "Choose where to install Achievement Tracker";
                fbd.SelectedPath = _txtDir.Text;
                if (fbd.ShowDialog(this) == DialogResult.OK && !string.IsNullOrWhiteSpace(fbd.SelectedPath))
                {
                    string chosen = fbd.SelectedPath.TrimEnd('\\', '/');
                    // If the user picks a shared existing folder (e.g. D:\New folder), place the app
                    // in its own AchievementTracker subfolder unless it is already an install folder.
                    if (!Path.GetFileName(chosen).Equals("AchievementTracker", StringComparison.OrdinalIgnoreCase) &&
                        !File.Exists(Path.Combine(chosen, "AchievementTracker.exe")))
                    {
                        chosen = Path.Combine(chosen, "AchievementTracker");
                    }
                    _txtDir.Text = chosen;
                }
            }
        };

        _chkDesktop = new CheckBox { Text = "Create Desktop shortcut", Location = new Point(24, 162), AutoSize = true, Checked = true };
        _chkStartMenu = new CheckBox { Text = "Create Start Menu shortcut", Location = new Point(24, 188), AutoSize = true, Checked = true };
        _chkStartup = new CheckBox { Text = "Start automatically with Windows (System Tray)", Location = new Point(24, 214), AutoSize = true, Checked = false };
        _chkLaunch = new CheckBox { Text = "Launch Achievement Tracker when finished", Location = new Point(24, 240), AutoSize = true, Checked = true };

        _progress = new ProgressBar
        {
            Location = new Point(22, 278),
            Size = new Size(476, 18),
            Style = ProgressBarStyle.Continuous,
            Minimum = 0,
            Maximum = 100,
        };
        _lblStatus = new Label
        {
            Text = isUpdate ? "Ready to update." : "Ready to install.",
            Location = new Point(22, 302),
            Size = new Size(476, 22),
            ForeColor = Color.FromArgb(168, 184, 212),
        };

        _btnInstall = new Button
        {
            Text = isUpdate ? "Update Now" : "Install",
            Location = new Point(296, 336),
            Size = new Size(106, 36),
            BackColor = Color.FromArgb(37, 99, 235),
            ForeColor = Color.White,
            Font = new Font("Segoe UI", 9.5f, FontStyle.Bold),
            FlatStyle = FlatStyle.Flat,
        };
        _btnInstall.FlatAppearance.BorderSize = 0;
        _btnInstall.Click += OnInstallClick;

        _btnCancel = new Button
        {
            Text = "Cancel",
            Location = new Point(410, 336),
            Size = new Size(88, 36),
            BackColor = Color.FromArgb(40, 50, 74),
            ForeColor = Color.White,
            FlatStyle = FlatStyle.Flat,
        };
        _btnCancel.FlatAppearance.BorderSize = 0;
        _btnCancel.Click += (s, e) => Close();

        Controls.AddRange(new Control[]
        {
            header, lblDir, _txtDir, _btnBrowse,
            _chkDesktop, _chkStartMenu, _chkStartup, _chkLaunch,
            _progress, _lblStatus, _btnInstall, _btnCancel
        });
        AcceptButton = _btnInstall;
        CancelButton = _btnCancel;
    }

    private void OnInstallClick(object sender, EventArgs e)
    {
        if (_finished)
        {
            if (_chkLaunch.Checked)
            {
                try { InstallerEngine.LaunchInstalledApp(_txtDir.Text.Trim()); } catch { }
            }
            Close();
            return;
        }

        string targetDir = _txtDir.Text.Trim();
        bool desk = _chkDesktop.Checked;
        bool start = _chkStartMenu.Checked;
        bool startup = _chkStartup.Checked;

        _txtDir.Enabled = false;
        _btnBrowse.Enabled = false;
        _chkDesktop.Enabled = false;
        _chkStartMenu.Enabled = false;
        _chkStartup.Enabled = false;
        _btnInstall.Enabled = false;
        _btnInstall.Text = "Installing...";
        _btnCancel.Enabled = false;
        _progress.Value = 2;
        _lblStatus.Text = "Starting installation into " + targetDir + "...";
        Application.DoEvents();

        var worker = new BackgroundWorker { WorkerReportsProgress = true };
        worker.DoWork += (s, args) =>
        {
            InstallerEngine.Install(
                targetDir,
                desk,
                start,
                startup,
                true,
                (pct, msg) => worker.ReportProgress(pct, msg)
            );
        };
        worker.ProgressChanged += (s, args) =>
        {
            _progress.Value = Math.Max(0, Math.Min(100, args.ProgressPercentage));
            string msg = args.UserState as string;
            if (msg != null) _lblStatus.Text = msg;
        };
        worker.RunWorkerCompleted += (s, args) =>
        {
            if (args.Error != null)
            {
                try
                {
                    File.WriteAllText(
                        Path.Combine(Path.GetTempPath(), "AchievementTracker-Setup-error.log"),
                        args.Error.ToString()
                    );
                }
                catch { }
                _lblStatus.Text = "Installation failed: " + args.Error.Message;
                _txtDir.Enabled = true;
                _btnBrowse.Enabled = true;
                _chkDesktop.Enabled = true;
                _chkStartMenu.Enabled = true;
                _chkStartup.Enabled = true;
                _btnInstall.Text = "Install";
                _btnInstall.Enabled = true;
                _btnCancel.Enabled = true;
                MessageBox.Show(
                    "Installation failed:\n\n" + args.Error.Message,
                    Program.AppName + " Setup",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return;
            }
            _finished = true;
            _progress.Value = 100;
            _lblStatus.Text = "Installed to " + targetDir + "! Click Finish to launch.";
            _btnInstall.Text = "Finish";
            _btnInstall.Enabled = true;
            _btnCancel.Visible = false;
        };
        worker.RunWorkerAsync();
    }
}
"""


def compile_launcher_exe(output_exe: Path, *, icon_path: Path | None = None) -> Path:
    """Compile the native Windows ``AchievementTracker.exe`` launcher (zero console window)."""
    csc = find_csc_exe()
    with tempfile.TemporaryDirectory(prefix="at_launcher_") as td:
        tmp = Path(td)
        ico = icon_path
        if ico is None:
            ico = tmp / "trophy.ico"
            ico.write_bytes(build_tray_ico_bytes())
        cs_file = tmp / "launcher.cs"
        cs_file.write_text(_LAUNCHER_CS, encoding="utf-8")
        return _run_csc(
            csc,
            source_cs=cs_file,
            output_exe=output_exe,
            icon_path=ico,
            references=("System.dll", "System.Windows.Forms.dll"),
        )


def compile_uninstaller_exe(output_exe: Path, *, icon_path: Path | None = None) -> Path:
    """Compile the native Windows ``Uninstall.exe`` GUI uninstaller."""
    csc = find_csc_exe()
    with tempfile.TemporaryDirectory(prefix="at_uninstall_") as td:
        tmp = Path(td)
        ico = icon_path
        if ico is None:
            ico = tmp / "trophy.ico"
            ico.write_bytes(build_tray_ico_bytes())
        cs_file = tmp / "uninstall.cs"
        cs_file.write_text(_UNINSTALL_CS, encoding="utf-8")
        return _run_csc(
            csc,
            source_cs=cs_file,
            output_exe=output_exe,
            icon_path=ico,
            references=("System.dll", "System.Drawing.dll", "System.Windows.Forms.dll"),
        )


def _zip_directory(src_dir: Path, zip_path: Path) -> Path:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(src_dir.rglob("*")):
            if path.is_file():
                arcname = path.relative_to(src_dir).as_posix()
                zf.write(path, arcname)
    return zip_path


def build_windows_installer(
    output_exe: str | Path,
    *,
    python_embed_zip: str | Path,
    python_embed_sha256: str | None = None,
    overwrite: bool = False,
) -> InstallerBuildSummary:
    """Build a self-contained single-file Windows GUI installer (``AchievementTracker-Setup.exe``)."""
    csc = find_csc_exe()
    out_path = Path(output_exe).expanduser().resolve()
    if out_path.exists() and not overwrite:
        raise InstallerBuildError(
            f"output installer already exists: {out_path} (pass --overwrite to replace)"
        )
    embed_zip = Path(python_embed_zip).expanduser().resolve()
    if not embed_zip.is_file():
        raise InstallerBuildError(f"embeddable Python zip not found: {embed_zip}")

    with tempfile.TemporaryDirectory(prefix="at_setup_build_") as td:
        tmp = Path(td)
        stage = tmp / "stage"
        stage.mkdir(parents=True, exist_ok=True)

        # 1. Copy clean achievement_tracker package (zero __pycache__, zero user data)
        pkg_src = _package_source_dir()
        pkg_dst = stage / "app" / "achievement_tracker"
        shutil.copytree(
            pkg_src,
            pkg_dst,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
        )

        # 2. Extract official Windows embeddable Python into stage/runtime/
        try:
            _extract_embed_python(
                embed_zip,
                stage / "runtime",
                expected_sha256=python_embed_sha256,
            )
        except PortableBuildError as exc:
            raise InstallerBuildError(str(exc)) from exc

        # 3. Write trophy.ico + compile native AchievementTracker.exe and Uninstall.exe
        ico_path = stage / "trophy.ico"
        ico_path.write_bytes(build_tray_ico_bytes())
        compile_launcher_exe(stage / "AchievementTracker.exe", icon_path=ico_path)
        compile_uninstaller_exe(stage / "Uninstall.exe", icon_path=ico_path)

        # 4. Pack staged payload into payload.zip
        payload_zip = tmp / "payload.zip"
        _zip_directory(stage, payload_zip)

        # 5. Compile single-file Setup Wizard EXE embedding payload.zip as a managed resource
        setup_cs = tmp / "setup.cs"
        setup_cs.write_text(
            _SETUP_CS_TEMPLATE.replace("__APP_VERSION__", __version__),
            encoding="utf-8",
        )
        _run_csc(
            csc,
            source_cs=setup_cs,
            output_exe=out_path,
            icon_path=ico_path,
            references=(
                "System.dll",
                "System.Drawing.dll",
                "System.Windows.Forms.dll",
                "System.IO.Compression.dll",
                "System.IO.Compression.FileSystem.dll",
            ),
            resources=((payload_zip, "AchievementTracker.payload.zip"),),
        )

    sha = _sha256_file(out_path)
    out_path.with_name(out_path.name + ".sha256").write_text(
        f"{sha}  {out_path.name}\n", encoding="utf-8"
    )
    return InstallerBuildSummary(
        installer_exe=out_path,
        size_bytes=out_path.stat().st_size,
        sha256=sha,
        version=__version__,
        embedded_python=True,
    )
