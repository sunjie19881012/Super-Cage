using System.Diagnostics;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;

namespace Cage.Wsl;

internal sealed record BootstrapStage(int Number, string Title, string Detail);
internal sealed record WorkbenchEntry(Uri Url, string Connection);
internal sealed record WslLaunchPaths(string Gateway, string Config, string Distro, bool Bundled)
{
    internal const string GatewayName = "cage-windows-amd64.exe";
    internal static WslLaunchPaths Resolve(string directory, Func<string, string?> environment, Func<string, bool> exists)
    {
        const string defaultHome = @"E:\AI\workSpace\OpenCode\runtime-data\super-cage";
        var legacy = PathOverride("CAGE_WSL_LAUNCHER_HOME") ?? defaultHome;
        var bundled = Path.Combine(directory, "resources", GatewayName);
        var gateway = PathOverride("CAGE_WSL_GATEWAY") ?? (exists(bundled) ? bundled : Path.Combine(legacy, GatewayName));
        var config = PathOverride("CAGE_WSL_CLIENT_CONFIG") ?? Path.Combine(legacy, "windows-client", "config.json");
        if (!exists(gateway)) throw new BootstrapException("找不到 Windows 网关。请检查安装目录的 resources，或设置 CAGE_WSL_GATEWAY。");
        if (!exists(config)) throw new BootstrapException("找不到原 Windows 客户端配置。请设置 CAGE_WSL_CLIENT_CONFIG 指向现有 config.json。");
        var distro = environment("CAGE_WSL_DISTRO")?.Trim();
        return new(gateway, config, string.IsNullOrEmpty(distro) ? "Ubuntu-26.04" : distro,
            string.Equals(gateway, bundled, StringComparison.OrdinalIgnoreCase));

        string? PathOverride(string name)
        {
            var value = environment(name)?.Trim();
            if (string.IsNullOrEmpty(value)) return null;
            if (!Path.IsPathFullyQualified(value) || value.StartsWith("\\\\", StringComparison.Ordinal))
                throw new BootstrapException($"{name} 须指向本机上的绝对路径。");
            return Path.GetFullPath(value);
        }
    }
}

internal sealed class BootstrapException(string message) : Exception(message);

internal sealed class WslBootstrapper(WslLaunchPaths paths, WslLaunchRuntime runtime)
{
    internal const int WindowsSshPort = 22022;
    internal const string WindowsSshHost = "127.0.0.1";
    private const string WslConfig = "/home/jay/.claude-cage-wsl/config.json";
    private const string InitializationFailure = "无法初始化新容器账户";
    private static readonly TimeSpan SshDelay = TimeSpan.FromMilliseconds(350);
    private static readonly TimeSpan StatusDelay = TimeSpan.FromSeconds(1);

    internal static bool AppliesTo(Uri address) => address.Host == "localhost" && address.Port == 17777
        && address.PathAndQuery == "/" && address.Fragment.Length == 0;

    internal async Task<WorkbenchEntry> Open(Uri address, Action<BootstrapStage> progress, Action<string> report,
        CancellationToken cancellation)
    {
        report(paths.Bundled ? "bundled_gateway" : "external_gateway");
        progress(new(1, "启动 WSL", "正在检查已有连接。"));
        if (await runtime.Health(address, cancellation))
        {
            // Validate the saved and selected host before taking the hot path.
            var context = await Agent("client.context", "desktop", cancellation, timeout: 3);
            if (context.Completed)
            {
                string hostId = await SavedHost(cancellation);
                if (IsSelected(context.Data, hostId))
                {
                    progress(new(2, "本机工作台已在线", "正在复用 Windows 网关。"));
                    progress(new(3, "本机 WSL Cage 已连接", "正在复用已保存的 SSH 连接。"));
                    var entry = await Ticket(address, context.Data, progress, cancellation);
                    report("hot_connection");
                    // The lock is nonblocking. Reopening the desktop cannot duplicate it.
                    try { runtime.KeepAlive(paths.Distro); }
                    catch (System.ComponentModel.Win32Exception) { report("keepalive_unavailable"); }
                    return entry;
                }
            }
        }

        progress(new(1, "启动 WSL", $"正在唤醒 {paths.Distro}。冷启动可能需要多等一会儿。"));
        runtime.KeepAlive(paths.Distro);
        if (!await runtime.Wake(paths.Distro, cancellation)) throw new BootstrapException("WSL 未能启动。请检查指定发行版后重试。");
        report("wsl_awake");
        progress(new(2, "启动本机工作台服务", "正在准备 Windows 上的 Cage 网关。"));
        var launch = await runtime.Run(paths, ["desktop", "--json"], null, TimeSpan.FromSeconds(25), cancellation);
        if (launch.Exit != 0) throw new BootstrapException("Windows Cage 网关未能启动。请检查网关日志后重试。");
        var current = await Desktop("client.context", cancellation);
        string savedHost = await SavedHost(cancellation);
        progress(new(3, "连接本机 WSL Cage", "正在核对已保存的 SSH 连接。"));
        if (!IsSelected(current, savedHost)) current = await Connect(current, savedHost, progress, cancellation);
        if (!IsSelected(current, savedHost)) throw new BootstrapException("无法确认本机 WSL Cage 已连接，请重试启动。");
        report("ssh_connected");
        return await Ticket(address, current, progress, cancellation);
    }

    internal async Task Finish(string connection, Action<BootstrapStage> progress, CancellationToken cancellation)
    {
        progress(new(5, "检查 Cage 账户", "如工作台要求解锁，请使用原 Cage 账户。"));
        AgentReply status;
        do
        {
            status = await Status(connection, cancellation);
            if (status.Code == "account_locked") await runtime.Delay(TimeSpan.FromMilliseconds(1500), cancellation);
        } while (status.Code == "account_locked");

        progress(new(6, "检查 Cage 环境", "正在确认现有容器的状态。"));
        var deadline = runtime.Clock() + TimeSpan.FromMinutes(3);
        while (JobRunning(status))
        {
            if (runtime.Clock() >= deadline)
                throw new BootstrapException("Cage 后台操作仍在运行，请在工作台查看操作详情。");
            await runtime.Delay(StatusDelay, cancellation);
            status = await Status(connection, cancellation);
        }
        if (status.Code == "account_locked") throw new BootstrapException("Cage 账户已重新锁定。请在工作台解锁，再刷新克小姐。");

        if (!status.Data.Flag("ready"))
        {
            progress(new(6, "启动 Cage 容器", "正在启动原有环境并检查指定代理出口。"));
            var start = await Start(connection, cancellation);
            if (start.Code == "job_failed" && ErrorLog(start))
            {
                status = await Status(connection, cancellation);
                if (MayRetry(status))
                {
                    progress(new(6, "等待容器 SSH 就绪", "容器账户初始化未完成，稍后自动重试一次。"));
                    await runtime.Delay(TimeSpan.FromMilliseconds(2500), cancellation);
                    status = await Status(connection, cancellation);
                    if (MayRetry(status)) start = await Start(connection, cancellation);
                    else if (status.Data.Flag("ready")) start = status;
                }
            }
            if (!start.Completed)
                throw new BootstrapException(start.Code switch
                {
                    "wait_timeout" => "Cage 启动仍在后台进行，请在工作台查看操作详情。",
                    "account_locked" => "Cage 账户已锁定，请在工作台解锁。",
                    _ when ErrorLog(start) => "容器账户初始化失败，请在工作台查看操作详情。",
                    _ => "Cage 环境启动失败，请在工作台查看操作详情。" + SafeCode(start.Code)
                });
        }

        progress(new(6, "确认 Cage 已就绪", "正在核对容器和浏览器状态。"));
        status = await Status(connection, cancellation);
        deadline = runtime.Clock() + TimeSpan.FromSeconds(20);
        while (status.Data.Flag("vm_running") && !status.Data.Flag("ready") && runtime.Clock() < deadline)
        {
            await runtime.Delay(StatusDelay, cancellation);
            status = await Status(connection, cancellation);
        }
        if (!status.Data.Flag("ready")) throw new BootstrapException("Cage 环境尚未就绪，请在工作台查看当前状态。");

        static bool JobRunning(AgentReply reply) => reply.Data.Field("job").Flag("running");
        static bool ErrorLog(AgentReply reply) => reply.Data.Str("log")?.Contains(InitializationFailure, StringComparison.Ordinal) == true;
        static bool MayRetry(AgentReply reply) => reply.Completed && reply.Data.Flag("vm_running")
            && !reply.Data.Flag("ready") && !JobRunning(reply);
    }

    private async Task<JsonElement> Connect(JsonElement context, string host, Action<BootstrapStage> progress, CancellationToken cancellation)
    {
        string connection = context.Str("connection_id") ?? throw new BootstrapException("Windows 网关未返回当前连接标识。");
        if (context.Field("candidate") is { ValueKind: JsonValueKind.Object } previous)
        {
            var other = previous.Field("connection");
            if (previous.Str("mode") != "remote" || other.Str("host_id") != host
                || other.Str("state") is not ("failed" or "disconnected") || previous.Str("id") is not { } previousId)
                throw new BootstrapException("工作台中已有另一项连接操作，请结束后重试。");
            await Cancel(connection, previousId, cancellation);
        }

        progress(new(3, "等待 SSH 端口", "正在等待 Windows 转发 WSL 的 22022 端口。"));
        var deadline = runtime.Clock() + TimeSpan.FromSeconds(15);
        while (!await runtime.ProbeSsh(cancellation))
        {
            if (runtime.Clock() >= deadline) throw new BootstrapException("本机 WSL Cage 的 SSH 端口尚未就绪，请重试。");
            await runtime.Delay(SshDelay, cancellation);
        }

        progress(new(3, "连接本机 WSL Cage", "正在建立 SSH 连接。"));
        var created = await Desktop("client.candidate", cancellation, new { connection_id = connection, mode = "remote", host_id = host });
        string candidate = created.Str("id") ?? throw new BootstrapException("Windows 网关未返回新连接标识。");
        deadline = runtime.Clock() + TimeSpan.FromSeconds(25);
        while (true)
        {
            context = await Desktop("client.context", cancellation);
            var pending = context.Field("candidate");
            if (context.Str("connection_id") != connection || pending.Str("id") != candidate)
                throw new BootstrapException("工作台连接已切换，请重试启动。");
            var state = pending.Field("connection");
            if (state.Str("state") == "connected")
                return await Desktop("client.commit", cancellation, new { connection_id = connection, candidate_id = candidate, local_action = "keep" });
            bool failed = state.Str("state") is "failed" or "disconnected";
            if (failed || runtime.Clock() >= deadline)
            {
                await Cancel(connection, candidate, cancellation);
                throw new BootstrapException(failed ? "本机 WSL Cage 的 SSH 连接失败。" + SafeCode(state.Str("error_code"))
                    : "等待本机 WSL Cage 的 SSH 连接超时。");
            }
            await runtime.Delay(SshDelay, cancellation);
        }
    }

    private async Task<WorkbenchEntry> Ticket(Uri address, JsonElement context, Action<BootstrapStage> progress, CancellationToken cancellation)
    {
        progress(new(4, "打开 Super Cage 工作台", "正在为当前连接获取一次性打开凭据。"));
        var result = await runtime.Run(paths, ["desktop", "--existing", "--json"], null, TimeSpan.FromSeconds(10), cancellation);
        var url = result.Exit == 0 && result.Json != null ? WslEntry.FromGatewayReply(address, result.Json) : null;
        return url is not null && context.Str("connection_id") is { Length: > 0 } connection
            ? new(url, connection) : throw new BootstrapException("无法获取本机工作台的打开链接，请重试。");
    }

    private async Task<string> SavedHost(CancellationToken cancellation)
    {
        var hosts = (await Desktop("client.hosts", cancellation)).Field("hosts");
        if (hosts.ValueKind == JsonValueKind.Array)
        {
            var saved = hosts.EnumerateArray().Where(host => host.Str("host") == WindowsSshHost
                && host.Field("port").ValueKind == JsonValueKind.Number && host.Field("port").TryGetInt32(out int port)
                && port == WindowsSshPort && host.Str("config_path") == WslConfig).Take(2).ToArray();
            if (saved.Length == 1 && saved[0].Str("id") is { Length: > 0 } id) return id;
        }
        throw new BootstrapException("无法唯一识别已保存的本机 WSL Cage 连接。");
    }

    private static bool IsSelected(JsonElement context, string host) => context.Str("mode") == "remote"
        && context.Str("connection_id") is { Length: > 0 } && context.Field("connection").Str("host_id") == host
        && context.Field("connection").Str("state") == "connected";

    private Task<JsonElement> Cancel(string connection, string candidate, CancellationToken cancellation) =>
        Desktop("client.cancel", cancellation, new { connection_id = connection, candidate_id = candidate });

    private async Task<JsonElement> Desktop(string operation, CancellationToken cancellation, object? body = null)
    {
        var reply = await Agent(operation, "desktop", cancellation, body);
        if (!reply.Completed) throw new BootstrapException("无法读取或更新 Windows 网关连接。" + SafeCode(reply.Code));
        return reply.Data;
    }

    private async Task<AgentReply> Status(string connection, CancellationToken cancellation)
    {
        var reply = await Agent("status", "selected", cancellation, connection: connection);
        if (!reply.Completed && reply.Code != "account_locked")
            throw new BootstrapException("读取 Cage 环境状态失败。" + SafeCode(reply.Code));
        return reply;
    }

    private Task<AgentReply> Start(string connection, CancellationToken cancellation) =>
        Agent("environment.start", "selected", cancellation, connection: connection, wait: "90s", timeout: 98);

    private async Task<AgentReply> Agent(string operation, string scope, CancellationToken cancellation, object? body = null,
        string? connection = null, string? wait = null, int timeout = 8)
    {
        var args = new List<string> { "agent", "call", operation, "--scope", scope };
        if (connection != null) args.AddRange(["--connection", connection]);
        if (wait != null) args.AddRange(["--wait", wait]);
        if (body != null) args.AddRange(["--input", "-"]);
        var result = await runtime.Run(paths, args, body == null ? null : JsonSerializer.Serialize(body), TimeSpan.FromSeconds(timeout), cancellation);
        if (result.Json == null) return new(false, result.Exit == -1 ? "request_timeout" : "gateway_unavailable", default);
        try
        {
            using var parsed = JsonDocument.Parse(result.Json);
            var root = parsed.RootElement;
            var data = root.Field("data");
            return new(result.Exit == 0 && root.Str("status") == "completed", root.Field("error").Str("code"),
                data.ValueKind == JsonValueKind.Undefined ? default : data.Clone());
        }
        catch (JsonException) { return new(false, "invalid_gateway_response", default); }
    }

    private static string SafeCode(string? code) => code is { Length: > 0 and <= 60 }
        && code.All(character => char.IsAsciiLetterOrDigit(character) || character is '_' or '-') ? $"（{code}）" : "";

    private sealed record AgentReply(bool Completed, string? Code, JsonElement Data);
}

internal static class LaunchJson
{
    internal static JsonElement Field(this JsonElement value, string name) =>
        value.ValueKind == JsonValueKind.Object && value.TryGetProperty(name, out var property) ? property : default;
    internal static string? Str(this JsonElement value, string name) =>
        value.Field(name) is { ValueKind: JsonValueKind.String } property ? property.GetString() : null;
    internal static bool Flag(this JsonElement value, string name) => value.Field(name).ValueKind == JsonValueKind.True;
}

internal sealed record LaunchReply(int Exit, string? Json);

internal sealed class WslLaunchRuntime
{
    private static readonly HttpClient Http = new(new SocketsHttpHandler { UseProxy = false, AllowAutoRedirect = false });
    internal Func<Uri, CancellationToken, Task<bool>> Health { get; init; } = CheckHealth;
    internal Func<CancellationToken, Task<bool>> ProbeSsh { get; init; } = CheckSsh;
    internal Action<string> KeepAlive { get; init; } = StartKeepAlive;
    internal Func<string, CancellationToken, Task<bool>> Wake { get; init; } = WakeWsl;
    internal Func<WslLaunchPaths, IReadOnlyList<string>, string?, TimeSpan, CancellationToken, Task<LaunchReply>> Run { get; init; } = RunGateway;
    internal Func<TimeSpan, CancellationToken, Task> Delay { get; init; } = Task.Delay;
    internal Func<TimeSpan> Clock { get; init; } = () => Stopwatch.GetElapsedTime(0);

    private static async Task<bool> CheckHealth(Uri address, CancellationToken cancellation)
    {
        using var limit = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
        limit.CancelAfter(850);
        try
        {
            using var reply = await Http.GetAsync(new Uri(address, "/healthz"), HttpCompletionOption.ResponseHeadersRead, limit.Token);
            return reply.IsSuccessStatusCode;
        }
        catch (OperationCanceledException) when (!cancellation.IsCancellationRequested) { return false; }
        catch (HttpRequestException) { return false; }
    }

    private static async Task<bool> CheckSsh(CancellationToken cancellation)
    {
        using var limit = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
        limit.CancelAfter(500);
        using var socket = new TcpClient();
        try { await socket.ConnectAsync(WslBootstrapper.WindowsSshHost, WslBootstrapper.WindowsSshPort, limit.Token); return socket.Connected; }
        catch (OperationCanceledException) when (!cancellation.IsCancellationRequested) { return false; }
        catch (SocketException) { return false; }
    }

    private static void StartKeepAlive(string distro)
    {
        using var process = Process.Start(Wsl(distro, "/usr/bin/flock", "-n", "-F",
            "/home/jay/.claude-cage-wsl/launcher-keepalive.lock", "/usr/bin/sleep", "infinity"));
    }

    private static async Task<bool> WakeWsl(string distro, CancellationToken cancellation) =>
        (await Execute(Wsl(distro, "/usr/bin/true"), null, TimeSpan.FromSeconds(70), cancellation)).Exit == 0;

    private static ProcessStartInfo Wsl(string distro, params string[] command) =>
        ProcessInfo(Path.Combine(Environment.SystemDirectory, "wsl.exe"), ["-d", distro, "-e", .. command]);

    private static Task<LaunchReply> RunGateway(WslLaunchPaths paths, IReadOnlyList<string> arguments, string? body,
        TimeSpan timeout, CancellationToken cancellation)
    {
        var start = ProcessInfo(paths.Gateway, arguments);
        start.Environment["CLAUDE_CAGE_CONFIG"] = paths.Config;
        // This gateway is shared by the launcher and saved workbench, not owned by a WebView window.
        start.Environment.Remove("CAGE_DESKTOP_OWNER_PID");
        return Execute(start, body, timeout, cancellation);
    }

    private static ProcessStartInfo ProcessInfo(string executable, IEnumerable<string> arguments)
    {
        var start = new ProcessStartInfo(executable) { UseShellExecute = false, CreateNoWindow = true };
        foreach (string argument in arguments) start.ArgumentList.Add(argument);
        return start;
    }

    private static async Task<LaunchReply> Execute(ProcessStartInfo start, string? body, TimeSpan timeout, CancellationToken cancellation)
    {
        cancellation.ThrowIfCancellationRequested();
        using var limit = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
        limit.CancelAfter(timeout);
        start.RedirectStandardOutput = start.RedirectStandardError = true;
        start.StandardOutputEncoding = Encoding.UTF8;
        start.RedirectStandardInput = body != null;
        if (body != null) start.StandardInputEncoding = new UTF8Encoding(false);
        using var process = Process.Start(start) ?? throw new BootstrapException("无法启动本机辅助进程。");
        try
        {
            var stdout = process.StandardOutput.ReadToEndAsync(limit.Token);
            var stderr = process.StandardError.ReadToEndAsync(limit.Token);
            if (body != null)
            {
                await process.StandardInput.WriteAsync(body.AsMemory(), limit.Token);
                process.StandardInput.Close();
            }
            await Task.WhenAll(stdout, stderr, process.WaitForExitAsync(limit.Token));
            return new(process.ExitCode, stdout.Result.Length <= 524_288 ? WslEntry.SingleJsonReply(stdout.Result) : null);
        }
        catch (OperationCanceledException) when (!cancellation.IsCancellationRequested) { return new(-1, null); }
    }
}
