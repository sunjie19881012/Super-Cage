using System.Text.RegularExpressions;

namespace Cage.Wsl;

internal sealed record WslOptions(Uri Cage, Uri Dashboard, bool NoSidebar, string? SmokeOutput, string? Screenshot)
{
    private const string DefaultCage = "http://localhost:17777";
    private const string DefaultDashboard = "http://127.0.0.1:17788/?dashboard=1";

    internal static WslOptions Parse(string[] args, Func<string, string?> getEnvironment)
    {
        string cage = EnvironmentValue("CAGE_WSL_URL", DefaultCage);
        string dashboard = EnvironmentValue("AGENT_BRIDGE_DASHBOARD_URL", DefaultDashboard);
        string? smoke = null, screenshot = null;
        bool collapsed = false;
        for (int index = 0; index < args.Length; index++)
        {
            switch (args[index])
            {
                case "--no-sidebar": collapsed = true; break;
                case "--cage-url": cage = Value(); break;
                case "--dashboard-url": dashboard = Value(); break;
                case "--smoke-test": smoke = OutputPath(Value()); break;
                case "--screenshot": screenshot = OutputPath(Value()); break;
                default: throw new ArgumentException("无法识别的启动参数。");
            }
            string Value() => index + 1 < args.Length && !args[index + 1].StartsWith("--", StringComparison.Ordinal)
                ? args[++index] : throw new ArgumentException("启动参数缺少值。");
        }
        if (screenshot != null && smoke == null) throw new ArgumentException("截图路径需要配合 --smoke-test 使用。");
        return new(ParseLoopback(cage), ParseLoopback(dashboard), collapsed, smoke, screenshot);

        string EnvironmentValue(string name, string fallback) =>
            getEnvironment(name) is { Length: > 0 } value && !string.IsNullOrWhiteSpace(value) ? value : fallback;
    }

    private static string OutputPath(string value) => Path.IsPathFullyQualified(value)
        ? Path.GetFullPath(value) : throw new ArgumentException("验收输出需要使用绝对路径。");

    internal static Uri ParseLoopback(string value)
    {
        if (!Regex.IsMatch(value, @"\Ahttp://(?:localhost|127\.0\.0\.1):[1-9][0-9]{0,4}(?:[/?#]|\z)",
                RegexOptions.IgnoreCase | RegexOptions.CultureInvariant)
            || !TryWebUrl(value, out Uri? url) || url!.Port <= 0)
            throw new ArgumentException("工作台地址须为带端口的 http://localhost 或 http://127.0.0.1。");
        return url;
    }

    internal static bool InOrigin(Uri origin, string? candidate) =>
        TryWebUrl(candidate, out Uri? url) && url!.Scheme == origin.Scheme && url.Port == origin.Port
        && string.Equals(url.Host, origin.Host, StringComparison.OrdinalIgnoreCase);

    internal static bool TryWebUrl(string? value, out Uri? url)
    {
        url = null;
        if (string.IsNullOrEmpty(value) || value.Contains('\\') || value.Any(char.IsControl)
            || !Uri.TryCreate(value, UriKind.Absolute, out Uri? parsed) || !parsed.IsWellFormedOriginalString()
            || parsed.Scheme is not ("http" or "https") || parsed.UserInfo.Length != 0 || parsed.Host.Length == 0) return false;
        url = parsed;
        return true;
    }
}
