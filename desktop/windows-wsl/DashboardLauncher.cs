using System.Diagnostics;
using System.Text.Json;

namespace Cage.Wsl;

internal readonly record struct DashboardStart(bool Ready, string? Error = null);

internal sealed class DashboardLauncher(
    Func<Uri, CancellationToken, Task<bool>> health,
    Func<string?> entry,
    Func<string, int, DashboardChild> start,
    TimeSpan startupLimit,
    TimeSpan probeInterval)
{
    private static readonly HttpClient Http = new(new SocketsHttpHandler { AllowAutoRedirect = false, UseProxy = false })
    {
        Timeout = Timeout.InfiniteTimeSpan
    };

    internal static DashboardLauncher Create() => new(
        (url, token) => IsHealthy(Http, url, token),
        () => FindEntry(Environment.GetEnvironmentVariable("AGENT_NATIVE_BRIDGE_DASHBOARD"),
            Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), File.Exists),
        DashboardChild.Start, TimeSpan.FromSeconds(12), TimeSpan.FromMilliseconds(220));

    internal async Task<DashboardStart> Ensure(Uri url, bool canLaunch, CancellationToken cancellation)
    {
        if (await health(url, cancellation)) return new(true);
        if (!canLaunch) return new(false, "验收时需要 Agent指挥中心已在线。");
        if (entry() is not { } path) return new(false, "找不到 Agent指挥中心的 dashboard.mjs。");
        try
        {
            using DashboardChild child = start(path, url.Port);
            var elapsed = Stopwatch.StartNew();
            while (elapsed.Elapsed < startupLimit)
            {
                await Task.Delay(probeInterval, cancellation);
                if (await health(url, cancellation)) return new(true);
                if (child.ExitCode() is { } code)
                {
                    return new(false, code == 0
                        ? "现有 Agent指挥中心尚未绑定此端口。请重载 Antigravity 插件后重试。"
                        : "Agent指挥中心启动失败（退出码 " + code + "）。请检查插件和所选端口。");
                }
            }
            return new(false, "等待 Agent指挥中心启动超时。");
        }
        catch (Exception error) when (error is System.ComponentModel.Win32Exception or InvalidOperationException)
        {
            return new(false, "无法运行 node.exe。请检查 Node.js 和 PATH。");
        }
    }

    internal static string? FindEntry(string? configured, string profile, Func<string, bool> exists)
    {
        string?[] entries = [
            configured,
            Path.Combine(profile, ".gemini", "config", "plugins", "agent-native-bridge", "bin", "dashboard.mjs"),
            @"E:\AI\workSpace\OpenCode\projects\agent-native-bridge\bin\dashboard.mjs"
        ];
        return entries.FirstOrDefault(path => !string.IsNullOrWhiteSpace(path) && Path.IsPathFullyQualified(path)
            && !path.StartsWith(@"\\", StringComparison.Ordinal) && exists(path));
    }

    internal static async Task<bool> IsHealthy(HttpClient client, Uri dashboard, CancellationToken cancellation)
    {
        using var budget = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
        budget.CancelAfter(TimeSpan.FromMilliseconds(850));
        try
        {
            Uri endpoint = new(dashboard, "/api/health");
            using var response = await client.GetAsync(endpoint, HttpCompletionOption.ResponseHeadersRead, budget.Token);
            if (response.StatusCode != System.Net.HttpStatusCode.OK) return false;
            using var input = await response.Content.ReadAsStreamAsync(budget.Token);
            byte[] data = new byte[8192];
            int count = await input.ReadAtLeastAsync(data, data.Length, false, budget.Token);
            if (count == data.Length) return false;
            using var json = JsonDocument.Parse(data.AsMemory(0, count));
            var root = json.RootElement;
            return root.ValueKind == JsonValueKind.Object
                && root.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.True
                && root.TryGetProperty("mode", out var mode) && mode.ValueKind == JsonValueKind.String
                && mode.GetString() is "standalone" or "antigravity"
                && (IsPort("dashboardPort") || IsPort("port"));
            bool IsPort(string property) => root.TryGetProperty(property, out var value)
                && value.ValueKind == JsonValueKind.Number && value.TryGetInt32(out int port) && port == dashboard.Port;
        }
        catch (OperationCanceledException) when (!cancellation.IsCancellationRequested) { return false; }
        catch (Exception error) when (error is HttpRequestException or IOException or JsonException) { return false; }
    }
}

internal sealed class DashboardChild(Func<int?> exitCode, IDisposable? handle = null) : IDisposable
{
    internal int? ExitCode() => exitCode();
    public void Dispose() => handle?.Dispose();

    internal static DashboardChild Start(string entry, int port)
    {
        var info = new ProcessStartInfo("node.exe") { UseShellExecute = false, CreateNoWindow = true };
        info.ArgumentList.Add(entry);
        info.ArgumentList.Add("--port");
        info.ArgumentList.Add(port.ToString(System.Globalization.CultureInfo.InvariantCulture));
        var process = Process.Start(info) ?? throw new InvalidOperationException("node.exe did not start.");
        return new(() => process.HasExited ? process.ExitCode : null, process);
    }
}
