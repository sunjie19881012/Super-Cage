using System.Text.Json;
using Cage.Windows;

namespace Cage.Wsl;

internal sealed record ShellWindowState(WindowPlacement? Placement = null, bool SidebarOpen = true, int SidebarWidth = 380)
{
    internal const int MinimumSidebarWidth = 280;
    internal const int MinimumWorkbenchWidth = 320;
    internal const int MaximumSidebarWidth = 1200;

    internal static int SidebarPixels(int preference, int clientWidth, int splitterWidth, int dpi)
    {
        int desired = ToPixels(Math.Clamp(preference, MinimumSidebarWidth, MaximumSidebarWidth), dpi);
        int available = Math.Max(0, clientWidth - splitterWidth);
        int minimum = Math.Min(ToPixels(MinimumSidebarWidth, dpi), available / 2);
        int maximum = Math.Max(minimum, available - ToPixels(MinimumWorkbenchWidth, dpi));
        return Math.Clamp(desired, minimum, maximum);
    }

    internal Rectangle Bounds(Rectangle work, int dpi) => WindowLayout.Bounds(work, dpi,
        Placement is { Width: > 0 and <= 32000, Height: > 0 and <= 32000, Dpi: >= 48 and <= 768 } value ? value : null);

    internal static int ToPixels(int logical, int dpi) => (int)Math.Round(logical * dpi / 96.0);
    internal static int ToLogical(int pixels, int dpi) => (int)Math.Round(pixels * 96.0 / dpi);

    internal static ShellWindowState Read(string path)
    {
        try
        {
            if (new FileInfo(path).Length > 16 * 1024) return new();
            ShellWindowState? state = JsonSerializer.Deserialize<ShellWindowState>(File.ReadAllText(path));
            return state is null ? new() : state with { SidebarWidth = NormalizeWidth(state.SidebarWidth) };
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException)
        {
            return new();
        }
    }

    internal void Write(string path)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        string stage = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        File.WriteAllText(stage, JsonSerializer.Serialize(this with { SidebarWidth = NormalizeWidth(SidebarWidth) }));
        File.Move(stage, path, overwrite: true);
    }

    private static int NormalizeWidth(int width) => Math.Clamp(width, MinimumSidebarWidth, MaximumSidebarWidth);
}
