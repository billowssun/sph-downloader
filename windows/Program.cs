using System.Diagnostics;
using System.Net.Sockets;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace SphDl;

internal static class Program
{
    [STAThread]
    private static void Main()
    {
        ApplicationConfiguration.Initialize();
        Application.Run(new MainForm());
    }
}

internal sealed class MainForm : Form
{
    private const int Port = 8765;
    private readonly WebView2 _web = new() { Dock = DockStyle.Fill };
    private readonly string _saveDir;
    private Process? _server;
    private bool _ownsServer;

    internal MainForm()
    {
        Text = "视频号下载";
        Width = 1100;
        Height = 760;
        MinimumSize = new Size(880, 640);
        StartPosition = FormStartPosition.CenterScreen;
        Controls.Add(_web);
        var videos = Environment.GetFolderPath(Environment.SpecialFolder.MyVideos);
        if (string.IsNullOrWhiteSpace(videos))
        {
            videos = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "Videos");
        }
        _saveDir = Path.Combine(videos, "视频号下载");
        Directory.CreateDirectory(_saveDir);
    }

    protected override async void OnShown(EventArgs e)
    {
        base.OnShown(e);
        try
        {
            StartServer();
            if (!await WaitForPort())
            {
                throw new InvalidOperationException("页面一直没有响应。启动记录在本机的 sph-dl.log。");
            }
            var profile = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "sph-dl",
                "webview"
            );
            Directory.CreateDirectory(profile);
            var environment = await CoreWebView2Environment.CreateAsync(null, profile);
            await _web.EnsureCoreWebView2Async(environment);
            _web.CoreWebView2.DownloadStarting += OnDownload;
            _web.Source = new Uri($"http://127.0.0.1:{Port}/");
        }
        catch (Exception ex)
        {
            MessageBox.Show(
                "需要本机已安装 Python 3、Google Chrome，以及 Microsoft Edge WebView2。\n\n" + ex.Message,
                "视频号下载"
            );
            Close();
        }
    }

    protected override void OnFormClosed(FormClosedEventArgs e)
    {
        if (_ownsServer && _server is { HasExited: false })
        {
            try
            {
                _server.Kill(entireProcessTree: true);
            }
            catch (Exception)
            {
                // 窗口已经关掉，进程树由系统回收。
            }
        }
        base.OnFormClosed(e);
    }

    private void StartServer()
    {
        if (PortOpen())
        {
            return;
        }
        var python = FindPython() ?? throw new InvalidOperationException("没有找到 Python 3。请先从 python.org 安装，并勾选 Add python.exe to PATH。");
        var root = AppContext.BaseDirectory;
        var logDir = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "sph-dl"
        );
        Directory.CreateDirectory(logDir);
        var logPath = Path.Combine(logDir, "sph-dl.log");
        var log = new StreamWriter(new FileStream(logPath, FileMode.Append, FileAccess.Write, FileShare.Read))
        {
            AutoFlush = true,
        };
        var start = new ProcessStartInfo
        {
            FileName = python,
            WorkingDirectory = root,
            CreateNoWindow = true,
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        start.ArgumentList.Add("-u");
        start.ArgumentList.Add("sph.py");
        start.ArgumentList.Add("serve");
        start.ArgumentList.Add("--port");
        start.ArgumentList.Add(Port.ToString());
        start.ArgumentList.Add("--dir");
        start.ArgumentList.Add(_saveDir);
        var proc = new Process { StartInfo = start };
        proc.Start();
        Pump(proc.StandardOutput, log);
        Pump(proc.StandardError, log);
        _server = proc;
        _ownsServer = true;
    }

    private async Task<bool> WaitForPort()
    {
        for (var i = 0; i < 40; i++)
        {
            if (PortOpen())
            {
                return true;
            }
            if (_server is { HasExited: true })
            {
                return false;
            }
            await Task.Delay(200);
        }
        return PortOpen();
    }

    private void OnDownload(object? sender, CoreWebView2DownloadStartingEventArgs e)
    {
        var suggested = Path.GetFileName(string.IsNullOrWhiteSpace(e.ResultFilePath) ? "download" : e.ResultFilePath);
        using var dialog = new SaveFileDialog
        {
            FileName = suggested,
            InitialDirectory = _saveDir,
            Filter = "所有文件|*.*",
            Title = "保存到",
        };
        if (dialog.ShowDialog(this) == DialogResult.OK)
        {
            e.ResultFilePath = dialog.FileName;
        }
        else
        {
            e.Cancel = true;
        }
    }

    private static void Pump(StreamReader reader, StreamWriter log)
    {
        _ = Task.Run(async () =>
        {
            while (true)
            {
                var line = await reader.ReadLineAsync();
                if (line == null)
                {
                    return;
                }
                lock (log)
                {
                    log.WriteLine(line);
                }
            }
        });
    }

    private static bool PortOpen()
    {
        try
        {
            using var client = new TcpClient();
            var task = client.ConnectAsync("127.0.0.1", Port);
            return task.Wait(300) && client.Connected;
        }
        catch (Exception)
        {
            return false;
        }
    }

    private static string? FindPython()
    {
        var path = Environment.GetEnvironmentVariable("PATH") ?? "";
        foreach (var dir in path.Split(';', StringSplitOptions.RemoveEmptyEntries))
        {
            if (dir.Contains("WindowsApps", StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }
            foreach (var name in new[] { "python.exe", "python3.exe" })
            {
                var full = Path.Combine(dir.Trim(), name);
                if (File.Exists(full))
                {
                    return full;
                }
            }
        }
        var local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        var root = Path.Combine(local, "Programs", "Python");
        if (!Directory.Exists(root))
        {
            return null;
        }
        return Directory.EnumerateFiles(root, "python.exe", SearchOption.AllDirectories)
            .OrderByDescending(path => path, StringComparer.OrdinalIgnoreCase)
            .FirstOrDefault();
    }
}
