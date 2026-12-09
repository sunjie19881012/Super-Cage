using System.Text.Json;

namespace Cage.Wsl;

internal static class WslEntry
{
    internal static string? SingleJsonReply(string stdout)
    {
        // Go's encoder emits one compact JSON object. Ignore console notices
        // outside that record, and reject ambiguous output.
        string[] rows = stdout.Split('\n').Select(line => line.Trim().TrimStart('\uFEFF'))
            .Where(line => line.StartsWith('{') && line.EndsWith('}')).Take(2).ToArray();
        return rows.Length == 1 ? rows[0] : null;
    }

    internal static Uri? FromGatewayReply(Uri address, string json)
    {
        try
        {
            using var parsed = JsonDocument.Parse(json);
            string? value = parsed.RootElement.GetProperty("url").GetString();
            return WslOptions.InOrigin(address, value) && WslOptions.TryWebUrl(value, out Uri? entry)
                && entry!.AbsolutePath == "/" && entry.Fragment.Length == 65 && HasTicket(entry.Fragment[1..]) ? entry : null;
        }
        catch (Exception error) when (error is JsonException or InvalidOperationException or KeyNotFoundException) { return null; }
    }

    private static bool HasTicket(string? value) => value is { Length: 64 } && value.All(Uri.IsHexDigit);
}
