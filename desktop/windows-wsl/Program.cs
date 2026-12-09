using System.IO.Pipes;
using System.Security.Principal;
using System.Text.Json;

namespace Cage.Wsl;

internal static class Program
{
    [STAThread]
    private static int Main(string[] args)
    {
        ApplicationConfiguration.Initialize();
        try
        {
            WslOptions options = WslOptions.Parse(args, Environment.GetEnvironmentVariable);
            string data = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "SuperCageWSL");
            Directory.CreateDirectory(data);
            if (options.SmokeOutput != null)
            {
                using var smoke = new WslWindow(options, data);
                Application.Run(smoke);
                return smoke.SmokePassed ? 0 : 1;
            }
            string user = WindowsIdentity.GetCurrent().User!.Value;
            string name = "CageWsl-" + user;
            using var mutex = new Mutex(true, @"Local\" + name, out bool first);
            if (!first)
            {
                Signal(name);
                return 0;
            }
            try
            {
                using var cancellation = new CancellationTokenSource();
                using var window = new WslWindow(options, data);
                Task? pipe = null;
                window.Shown += (_, _) => pipe ??= Listen(name, window, cancellation.Token);
                Application.Run(window);
                cancellation.Cancel();
                try { pipe?.GetAwaiter().GetResult(); } catch (OperationCanceledException) { }
                return 0;
            }
            finally { mutex.ReleaseMutex(); }
        }
        catch (Exception error) when (error is ArgumentException or IOException or UnauthorizedAccessException
            or InvalidOperationException or System.ComponentModel.Win32Exception)
        {
            int smokeArgument = Array.IndexOf(args, "--smoke-test");
            if (smokeArgument >= 0 && smokeArgument + 1 < args.Length && Path.IsPathFullyQualified(args[smokeArgument + 1]))
                try { File.WriteAllText(args[smokeArgument + 1], JsonSerializer.Serialize(new { ok = false, error = error.Message })); }
                catch (IOException) { }
            else MessageBox.Show(error.Message, "Super Cage WSL", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return 1;
        }
    }

    private static void Signal(string name)
    {
        try
        {
            using var pipe = new NamedPipeClientStream(".", name, PipeDirection.Out, PipeOptions.CurrentUserOnly);
            pipe.Connect(2200);
            pipe.WriteByte(1);
        }
        catch (Exception error) when (error is TimeoutException or IOException)
        {
            MessageBox.Show("Super Cage WSL 正在启动，请稍候。", "Super Cage WSL", MessageBoxButtons.OK, MessageBoxIcon.Information);
        }
    }

    private static async Task Listen(string name, WslWindow window, CancellationToken cancellation)
    {
        while (!cancellation.IsCancellationRequested)
        {
            using var pipe = new NamedPipeServerStream(name, PipeDirection.In, 1,
                PipeTransmissionMode.Byte, PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
            await pipe.WaitForConnectionAsync(cancellation).ConfigureAwait(false);
            byte[] command = new byte[1];
            using var readTimeout = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
            readTimeout.CancelAfter(TimeSpan.FromSeconds(2));
            try
            {
                if (await pipe.ReadAsync(command, readTimeout.Token).ConfigureAwait(false) == 1 && command[0] == 1
                    && !window.IsDisposed && window.IsHandleCreated)
                    window.BeginInvoke(window.Reveal);
            }
            catch (OperationCanceledException) when (!cancellation.IsCancellationRequested) { }
            catch (IOException) { }
            catch (InvalidOperationException) when (window.IsDisposed || !window.IsHandleCreated) { }
        }
    }
}
