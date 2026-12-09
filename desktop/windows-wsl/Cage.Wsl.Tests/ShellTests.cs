using System.Drawing;
using System.Net;
using Cage.Windows;
using Microsoft.VisualStudio.TestTools.UnitTesting;

namespace Cage.Wsl.Tests;

[TestClass]
public sealed class ShellTests
{
    [TestMethod]
    [DataRow("http://localhost:17777")]
    [DataRow("http://127.0.0.1:17788/?dashboard=1")]
    [DataRow("http://LOCALHOST:80/path")]
    public void AcceptsOnlyExplicitHttpLoopbackEndpoints(string input)
    {
        Uri endpoint = WslOptions.ParseLoopback(input);
        Assert.IsTrue(WslOptions.InOrigin(endpoint, new Uri(endpoint, "/other/path").AbsoluteUri));
        Assert.IsFalse(WslOptions.InOrigin(endpoint, $"http://localhost:{(endpoint.Port == 9 ? 10 : 9)}/"));
    }

    [TestMethod]
    [DataRow("http://localhost")]
    [DataRow("http://127.0.0.1:0/")]
    [DataRow("http://127.0.0.1:65536/")]
    [DataRow("http://localhost.evil.test:17777")]
    [DataRow("http://localhost:17777@evil.test/")]
    [DataRow("http://127.1:17777")]
    [DataRow("http://[::1]:17777")]
    [DataRow("https://localhost:17777")]
    [DataRow("file:///C:/cage")]
    [DataRow("http://localhost:17777\\payload")]
    public void RejectsForeignOriginsAndAmbiguousAddresses(string input) =>
        Assert.ThrowsException<ArgumentException>(() => WslOptions.ParseLoopback(input));

    [TestMethod]
    public void CommandLineOverridesEnvironmentAndPopupsNeedHttp()
    {
        var opts = WslOptions.Parse(["--cage-url", "http://localhost:19999", "--no-sidebar"],
            key => key == "AGENT_BRIDGE_DASHBOARD_URL" ? "http://127.0.0.1:19998/" : "ignored");
        Assert.AreEqual(19999, opts.Cage.Port);
        Assert.AreEqual(19998, opts.Dashboard.Port);
        Assert.IsTrue(opts.NoSidebar);
        Assert.IsTrue(WslOptions.TryWebUrl("https://example.org/a", out _));
        Assert.IsFalse(WslOptions.TryWebUrl("https://user:secret@example.org/a", out _));
        Assert.IsFalse(WslOptions.TryWebUrl("javascript:alert(1)", out _));
    }

    [TestMethod]
    public void WindowStateRoundTripsAndConstrainsDetachedMonitorsAndSidebarWidth()
    {
        string data = Path.Combine(Path.GetTempPath(), "cage-wsl-tests-" + Guid.NewGuid().ToString("N"), "window-state.json");
        Assert.IsTrue(ShellWindowState.Read(data).SidebarOpen);
        var state = new ShellWindowState(new WindowPlacement(-4200, 3200, 1300, 800, 144, true), false, 160);
        state.Write(data);
        var restored = ShellWindowState.Read(data);
        Assert.AreEqual(state.Placement, restored.Placement);
        Assert.IsFalse(restored.SidebarOpen);
        Assert.AreEqual(280, restored.SidebarWidth);
        var screen = new Rectangle(0, 0, 1280, 720);
        Assert.IsTrue(screen.Contains(restored.Bounds(screen, 96)));
        Assert.AreEqual(380, ShellWindowState.SidebarPixels(380, 1300, 5, 96));
        Assert.AreEqual(425, ShellWindowState.SidebarPixels(760, 825, 0, 120));
        Assert.IsTrue(ShellWindowState.SidebarPixels(380, 360, 5, 96) < 355);
        File.WriteAllText(data, "{ invalid");
        Assert.AreEqual(new ShellWindowState(), ShellWindowState.Read(data));
    }

    [TestMethod]
    public void DashboardEntryKeepsTheExplicitInstalledAndWorkspacePriority()
    {
        const string custom = @"C:\tools\dashboard.mjs";
        const string profile = @"C:\Users\Fixture";
        string installed = Path.Combine(profile, ".gemini", "config", "plugins", "agent-native-bridge", "bin", "dashboard.mjs");
        Assert.AreEqual(custom, DashboardLauncher.FindEntry(custom, profile, _ => true));
        Assert.AreEqual(installed, DashboardLauncher.FindEntry(custom, profile, path => path == installed));
        Assert.AreEqual(@"E:\AI\workSpace\OpenCode\projects\agent-native-bridge\bin\dashboard.mjs",
            DashboardLauncher.FindEntry(@"relative\dashboard.mjs", profile, path => path.StartsWith(@"E:\", StringComparison.Ordinal)));
        Assert.IsNull(DashboardLauncher.FindEntry(@"\\unknown\test.mjs", profile, path => path.StartsWith(@"\\", StringComparison.Ordinal)));
    }

    [TestMethod]
    public async Task DashboardHealthRequiresAnAgentModeOnTheConfiguredPort()
    {
        var url = WslOptions.ParseLoopback("http://127.0.0.1:17788/?dashboard=1");
        foreach (var (status, body, expected) in new (HttpStatusCode, string, bool)[]
        {
            (HttpStatusCode.OK, """{"ok":true,"mode":"antigravity","dashboardPort":17788,"port":61291}""", true),
            (HttpStatusCode.OK, """{"ok":true,"mode":"standalone","port":17788}""", true),
            (HttpStatusCode.OK, """{"ok":true,"mode":"unrelated","port":17788}""", false),
            (HttpStatusCode.OK, """{"ok":true,"mode":"standalone","port":61291}""", false),
            (HttpStatusCode.Found, """{"ok":true,"mode":"standalone","port":17788}""", false),
        })
        {
            using var client = new HttpClient(new ResponseHandler(request =>
            {
                Assert.AreEqual("http://127.0.0.1:17788/api/health", request.RequestUri!.AbsoluteUri);
                return new(status) { Content = new StringContent(body) };
            }));
            Assert.AreEqual(expected, await DashboardLauncher.IsHealthy(client, url, default));
        }
    }

    [TestMethod]
    public async Task DashboardReusesTheExistingOwnerOrPollsAfterOneHiddenLaunch()
    {
        var url = WslOptions.ParseLoopback("http://127.0.0.1:17788/?dashboard=1");
        int probes = 0, starts = 0;
        var dashboard = new DashboardLauncher((_, _) => Task.FromResult(++probes >= 3),
            () => @"C:\fixture\dashboard.mjs", (entry, port) =>
            {
                Assert.AreEqual(@"C:\fixture\dashboard.mjs", entry);
                Assert.AreEqual(17788, port);
                starts++;
                return new DashboardChild(() => null);
            }, TimeSpan.FromSeconds(1), TimeSpan.FromMilliseconds(2));
        Assert.IsFalse((await dashboard.Ensure(url, false, default)).Ready);
        Assert.AreEqual(0, starts);
        Assert.IsTrue((await dashboard.Ensure(url, true, default)).Ready);
        Assert.AreEqual(1, starts);
        Assert.IsTrue((await dashboard.Ensure(url, true, default)).Ready);
        Assert.AreEqual(1, starts);
    }

    [TestMethod]
    public async Task ExitedDashboardLaunchExplainsWhenTheIncumbentUsesAnotherPort()
    {
        var dashboard = new DashboardLauncher((_, _) => Task.FromResult(false),
            () => @"C:\fixture\dashboard.mjs", (_, _) => new DashboardChild(() => 0),
            TimeSpan.FromSeconds(1), TimeSpan.FromMilliseconds(2));
        var result = await dashboard.Ensure(WslOptions.ParseLoopback("http://localhost:17788"), true, default);
        Assert.IsFalse(result.Ready);
        StringAssert.Contains(result.Error, "尚未绑定");
    }

    [TestMethod]
    public void AppearanceAcceptsOnlyPaletteFieldsAndKeepsWarmDefaults()
    {
        var style = ChromeStyle.FromWebMessage("""{"kind":"cage-wsl-appearance","chrome":"#1a1918","paper":"#1f1e1d"}""")!;
        Assert.IsTrue(style.Dark);
        Assert.AreEqual(ColorTranslator.FromHtml("#34322e"), style.Line);
        Assert.IsNull(ChromeStyle.FromWebMessage("""{"kind":"unrelated","chrome":"#faf9f5"}"""));
    }

    [TestMethod]
    public void BrowserTicketCanOnlyBeUsedAtTheConfiguredControllerOrigin()
    {
        var address = WslOptions.ParseLoopback("http://localhost:17777");
        string ticket = new('a', 64);
        Assert.AreEqual("#" + ticket, WslEntry.FromGatewayReply(address,
            $$"""{"url":"http://localhost:17777/?launch=fixture#{{ticket}}"}""")!.Fragment);
        Assert.IsNull(WslEntry.FromGatewayReply(address, $$"""{"url":"http://localhost:17778/#{{ticket}}"}"""));
        Assert.IsNull(WslEntry.FromGatewayReply(address, """{"url":"http://localhost:17777/#malformed"}"""));
        Assert.AreEqual("{\"status\":\"completed\"}", WslEntry.SingleJsonReply("console notice\r\n\ufeff{\"status\":\"completed\"}\r\n"));
        Assert.IsNull(WslEntry.SingleJsonReply("{}\n{}"));
    }

    [TestMethod]
    public void DefaultLauncherUsesTheReadyGatewaysFallbackPortOnlyOnLocalhost()
    {
        var address = WslOptions.ParseLoopback("http://localhost:17777");
        string ticket = new('a', 64);
        string Reply(string url, string status = "ready", int protocol = 1, int pid = 42) =>
            $$"""{"status":"{{status}}","controller":{"protocol":{{protocol}},"pid":{{pid}}},"url":"{{url}}#{{ticket}}"}""";

        Assert.AreEqual(17778, WslEntry.FromGatewayReply(address, Reply("http://localhost:17778/?launch=cage"))!.Port);
        Assert.AreEqual(49201, WslEntry.FromGatewayReply(address, Reply("http://localhost:49201/?launch=cage"))!.Port);
        Assert.IsNull(WslEntry.FromGatewayReply(address, Reply("http://localhost:17778/", status: "existing")));
        Assert.IsNull(WslEntry.FromGatewayReply(address, Reply("http://localhost:17778/", protocol: 0)));
        Assert.IsNull(WslEntry.FromGatewayReply(address, Reply("http://localhost:17778/", pid: 1)));
        Assert.IsNull(WslEntry.FromGatewayReply(address, Reply("http://localhost:1023/")));
        Assert.IsNull(WslEntry.FromGatewayReply(address, Reply("https://localhost:17778/")));
        Assert.IsNull(WslEntry.FromGatewayReply(address, Reply("http://localhost.example:17778/")));
        Assert.IsNull(WslEntry.FromGatewayReply(address, Reply("http://localhost:17778/settings")));
        Assert.IsNull(WslEntry.FromGatewayReply(WslOptions.ParseLoopback("http://localhost:18888"), Reply("http://localhost:17778/")));
    }

    private sealed class ResponseHandler(Func<HttpRequestMessage, HttpResponseMessage> response) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
            => Task.FromResult(response(request));
    }
}
