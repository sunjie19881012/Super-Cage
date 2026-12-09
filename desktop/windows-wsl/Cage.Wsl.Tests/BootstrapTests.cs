using System.Text.Json;
using Microsoft.VisualStudio.TestTools.UnitTesting;

namespace Cage.Wsl.Tests;

[TestClass]
public sealed class BootstrapTests
{
    private const string Hosts = """
        {"hosts":[{"id":"other","host":"127.0.0.1","port":22022,"config_path":"/home/jay/other"},
        {"id":"saved","host":"127.0.0.1","port":22022,"config_path":"/home/jay/.claude-cage-wsl/config.json"}]}
        """;
    private const string Connected = """
        {"connection_id":"selected","mode":"remote","connection":{"host_id":"saved","state":"connected"}}
        """;
    private const string Ready = """{"vm_running":true,"ready":true}""";
    private const string Booting = """{"vm_running":true,"ready":false}""";
    private static readonly Uri Address = new("http://localhost:17777");

    [TestMethod]
    public void LaunchPathsFavorBundledGatewayAndReuseOriginalConfig()
    {
        var paths = WslLaunchPaths.Resolve(@"C:\Package", _ => null, _ => true);
        Assert.IsTrue(paths.Bundled);
        Assert.AreEqual(@"C:\Package\resources\cage-windows-amd64.exe", paths.Gateway);
        Assert.IsTrue(paths.Config.EndsWith(@"super-cage\windows-client\config.json", StringComparison.Ordinal));
        Assert.AreEqual("Ubuntu-26.04", paths.Distro);
        var custom = new Dictionary<string, string> { ["CAGE_WSL_GATEWAY"] = @"D:\cage.exe",
            ["CAGE_WSL_CLIENT_CONFIG"] = @"D:\config.json", ["CAGE_WSL_DISTRO"] = " My Ubuntu " };
        paths = WslLaunchPaths.Resolve(@"C:\Package", key => custom.GetValueOrDefault(key), _ => true);
        Assert.IsFalse(paths.Bundled);
        Assert.AreEqual(@"D:\cage.exe", paths.Gateway);
        Assert.AreEqual(@"D:\config.json", paths.Config);
        Assert.AreEqual("My Ubuntu", paths.Distro);
        paths = WslLaunchPaths.Resolve(@"C:\Package", _ => null, path => !path.StartsWith(@"C:\Package", StringComparison.Ordinal));
        Assert.IsFalse(paths.Bundled);
        custom["CAGE_WSL_CLIENT_CONFIG"] = "./relative.json";
        Assert.ThrowsException<BootstrapException>(() => WslLaunchPaths.Resolve(@"C:\Package", key => custom.GetValueOrDefault(key), _ => true));
    }

    [TestMethod]
    public async Task HotConnectionOpensWithoutWaitingForWslOrStartingAnEnvironment()
    {
        var test = new Fixture(hot: true);
        test.Reply("client.context", Connected).Reply("client.hosts", Hosts).Ticket();
        var entry = await test.Open();
        Assert.AreEqual("selected", entry.Connection);
        CollectionAssert.AreEqual(new[] { 1, 2, 3, 4 }, test.Stages.Select(stage => stage.Number).ToArray());
        Assert.AreEqual(1, test.KeepAlive);
        Assert.AreEqual(0, test.Wakes);
        Assert.AreEqual(0, test.SshProbes);
        test.Reply("status", Ready).Reply("status", Ready);
        await test.Finish(entry.Connection);
        CollectionAssert.AreEqual(new[] { 1, 2, 3, 4, 5, 6, 6 }, test.Stages.Select(stage => stage.Number).ToArray());
        test.Done();
    }

    [TestMethod]
    public async Task ColdConnectionCancelsOnlyFailedCandidateAndOpensFallbackPort()
    {
        var test = new Fixture(hot: false);
        test.Reply("desktop", "{}").Reply("client.context", Context("old", "failed")).Reply("client.hosts", Hosts)
            .Reply("client.cancel", "{}", body => Assert.AreEqual("old", body.Str("candidate_id")))
            .Reply("client.candidate", """{"id":"new"}""", body =>
            {
                Assert.AreEqual("local", body.Str("connection_id"));
                Assert.AreEqual("saved", body.Str("host_id"));
            })
            .Reply("client.context", Context("new", "connecting")).Reply("client.context", Context("new", "connected"))
            .Reply("client.commit", Connected, body =>
            {
                Assert.AreEqual("keep", body.Str("local_action"));
                Assert.AreEqual("new", body.Str("candidate_id"));
            }).Ticket(port: 17778);
        var entry = await test.Open();
        Assert.AreEqual("selected", entry.Connection);
        Assert.AreEqual(17778, entry.Url.Port);
        Assert.AreEqual(1, test.Wakes);
        Assert.AreEqual(1, test.KeepAlive);
        Assert.AreEqual(2, test.SshProbes);
        Assert.AreEqual(4, test.Stages.Last().Number);
        test.Done();
    }

    [TestMethod]
    public async Task DoesNotCancelAUsersInProgressConnection()
    {
        var test = new Fixture(hot: false);
        test.Reply("desktop", "{}").Reply("client.context", Context("other", "connecting")).Reply("client.hosts", Hosts);
        await Assert.ThrowsExceptionAsync<BootstrapException>(async () => { await test.Open(); });
        Assert.AreEqual(0, test.SshProbes);
        test.Done();
    }

    [TestMethod]
    public async Task UnlockAndRunningJobAreWaitedForBeforeStartingAndPollingReadiness()
    {
        var test = new Fixture(hot: false);
        test.Error("status", "account_locked").Reply("status", """{"job":{"running":true}}""")
            .Reply("status", "{}")
            .Reply("environment.start", "{}")
            .Reply("status", Booting).Reply("status", Ready);
        await test.Finish("selected");
        CollectionAssert.AreEqual(new[] { 1500d, 1000d, 1000d }, test.Delays.ToArray());
        test.Done();
    }

    [TestMethod]
    public async Task RetriesOnlyOnceWhenInitializationFailsWhileVmIsAlreadyRunning()
    {
        var test = new Fixture(hot: false);
        test.Reply("status", "{}").Error("environment.start", "job_failed", """{"log":"无法初始化新容器账户"}""")
            .Reply("status", Booting).Reply("status", Booting)
            .Error("environment.start", "job_failed", """{"log":"无法初始化新容器账户"}""");
        await Assert.ThrowsExceptionAsync<BootstrapException>(() => test.Finish("selected"));
        CollectionAssert.AreEqual(new[] { 2500d }, test.Delays.ToArray());
        test.Done();
    }

    [TestMethod]
    public async Task NeverStartsTwiceWhenTheVmBecomesReadyDuringRetryDelay()
    {
        var test = new Fixture(hot: false);
        test.Reply("status", "{}").Error("environment.start", "job_failed", """{"log":"无法初始化新容器账户"}""")
            .Reply("status", Booting).Reply("status", Ready).Reply("status", Ready);
        await test.Finish("selected");
        test.Done();
    }

    private static string Context(string candidate, string state) => $$"""
        {"connection_id":"local","mode":"local","candidate":{"id":"{{candidate}}","mode":"remote",
          "connection":{"host_id":"saved","state":"{{state}}"} } }
        """;

    private sealed class Fixture
    {
        private sealed record Response(string Operation, LaunchReply Result, Action<JsonElement>? Inspect);
        private readonly Queue<Response> replies = new();
        private readonly WslBootstrapper bootstrap;
        private TimeSpan clock;
        internal List<BootstrapStage> Stages { get; } = [];
        internal List<double> Delays { get; } = [];
        internal int Wakes, KeepAlive, SshProbes;

        internal Fixture(bool hot)
        {
            bootstrap = new(new("gateway", "config", "distro", true), new WslLaunchRuntime
            {
                Health = (_, _) => Task.FromResult(hot),
                KeepAlive = distro => { Assert.AreEqual("distro", distro); KeepAlive++; },
                Wake = (_, _) => { Wakes++; return Task.FromResult(true); },
                ProbeSsh = _ => Task.FromResult(++SshProbes >= 2),
                Clock = () => clock,
                Delay = (duration, _) => { Delays.Add(duration.TotalMilliseconds); clock += duration; return Task.CompletedTask; },
                Run = (_, arguments, body, _, _) =>
                {
                    var expected = replies.Dequeue();
                    string actual = arguments[0] == "desktop" ? arguments.Count == 2 ? "desktop" : "ticket" : arguments[2];
                    Assert.AreEqual(expected.Operation, actual);
                    if (expected.Inspect != null)
                    {
                        CollectionAssert.AreEqual(new[] { "--input", "-" }, arguments.TakeLast(2).ToArray());
                        using var json = JsonDocument.Parse(body!);
                        expected.Inspect(json.RootElement);
                    }
                    if (actual is "status" or "environment.start")
                        CollectionAssert.AreEqual(new[] { "--scope", "selected", "--connection", "selected" }, arguments.Skip(3).Take(4).ToArray());
                    if (actual == "environment.start")
                        CollectionAssert.AreEqual(new[] { "--wait", "90s" }, arguments.TakeLast(2).ToArray());
                    return Task.FromResult(expected.Result);
                }
            });
        }

        internal Fixture Reply(string operation, string data, Action<JsonElement>? inspect = null)
        {
            replies.Enqueue(new(operation, new(0, $$"""{"status":"completed","data":{{data}} }"""), inspect));
            return this;
        }
        internal Fixture Error(string operation, string code, string data = "null")
        {
            replies.Enqueue(new(operation, new(1, $$"""{"status":"error","error":{"code":"{{code}}"},"data":{{data}} }"""), null));
            return this;
        }
        internal void Ticket(int port = 17777) => replies.Enqueue(new("ticket", new(0,
            $$"""{"status":"ready","controller":{"protocol":1,"pid":42},"url":"http://localhost:{{port}}/?launch=test#{{new string('a', 64)}}"}"""), null));
        internal Task<WorkbenchEntry> Open() => bootstrap.Open(Address, Stages.Add, _ => { }, CancellationToken.None);
        internal Task Finish(string connection) => bootstrap.Finish(connection, Stages.Add, CancellationToken.None);
        internal void Done() => Assert.AreEqual(0, replies.Count);
    }
}
