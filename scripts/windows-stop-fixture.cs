using System;
using System.IO;
using System.Threading;

// Stands in for resources\cage.exe. The state folder lies outside the tested
// installation so that no fixture file takes part in the file transaction.
static class StopFixture
{
    static int Main(string[] args)
    {
        var state = Environment.GetEnvironmentVariable("CAGE_STOP_FIXTURE");
        if (string.IsNullOrEmpty(state) || args.Length == 0) return 2;
        if (args[0] == "serve")
        {
            File.WriteAllText(Path.Combine(state, "serving"), "1");
            while (!File.Exists(Path.Combine(state, "stop")) || File.Exists(Path.Combine(state, "linger"))) Thread.Sleep(50);
            return 0;
        }
        if (args[0] != "prepare-update") return 2;
        var config = Environment.GetEnvironmentVariable("CLAUDE_CAGE_CONFIG") ?? "";
        File.AppendAllText(Path.Combine(state, "handoffs"), string.Join(" ", args) + "|" + config + "\n");
        var id = Path.GetFileName(Path.GetDirectoryName(config) ?? "");
        var answer = Path.Combine(state, "answer-" + id);
        if (!File.Exists(answer)) answer = Path.Combine(state, "answer");
        var text = File.ReadAllText(answer);
        if (text == "hang") Thread.Sleep(Timeout.Infinite);
        if (text.Contains("prepared")) File.WriteAllText(Path.Combine(state, "stop"), "1");
        using (var output = Console.OpenStandardOutput())
        {
            var bytes = new System.Text.UTF8Encoding(false).GetBytes(text + "\n");
            output.Write(bytes, 0, bytes.Length);
        }
        return text.Contains("error") ? 1 : 0;
    }
}
